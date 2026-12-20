"""Offline regressions for individual MAX ghost senders in shared chats."""
from __future__ import annotations

import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
TOOLS = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(TOOLS))
if sys.platform == "win32":
    sys.modules.setdefault("pwd", types.ModuleType("pwd"))

from mautrix.types import (
    EventType,
    MediaMessageEventContent,
    MessageType,
    TextMessageEventContent,
)
from mautrix.util.async_db import Database
from mautrix.util.logging import TraceLogger
from pymax import MessageReadEvent
from pymax.types.domain.message import Message

from enable_group_ghosts import apply, load_yaml, prepare
from mautrix_max import db
from mautrix_max.config import Config
from mautrix_max.portal import Portal
from mautrix_max.puppet import Puppet


def read(mark=1000, reader=99, unread=False):
    return MessageReadEvent(chat_id=42, user_id=reader, mark=mark, set_as_unread=unread)


class GroupGhostChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Portal._receipt_locks.clear()
        Portal._reaction_locks.clear()
        self.database = Database.create(
            "sqlite::memory:",
            upgrade_table=db.upgrade_table,
            log=TraceLogger("test.group_ghosts.db"),
        )
        await self.database.start()
        db.init(self.database)
        self.row = db.Portal(
            self.database, "42", None, "!group:test", "Test group", False, None,
        )
        await self.row.insert()
        self.portal = Portal(self.row)
        self.bot = self.intent("@maxbot:test")
        self.bot.create_room = AsyncMock(return_value="!created:test")
        self.portal.az = NS(intent=self.bot, bot_mxid=self.bot.mxid)
        self.portal.bridge = NS(config={"bridge.group_messages_via_bot": False})
        self.portal._send_message = AsyncMock(side_effect=["$g1", "$g2", "$g3"])
        self.bob = self.puppet("99", "Боб")
        self.carol = self.puppet("100", "Кэрол")
        self.puppets = {"99": self.bob, "100": self.carol}
        self.puppet_lookup = AsyncMock(
            side_effect=lambda uid, **kwargs: self.puppets.get(str(uid))
        )
        self.puppet_patch = patch.object(
            Puppet, "get_by_max_id", self.puppet_lookup,
        )
        self.puppet_patch.start()
        self.client = NS(
            get_user_info=AsyncMock(return_value=NS(names=[NS(name="Боб из MAX")])),
            download_avatar=AsyncMock(),
            download_attachment=AsyncMock(),
            get_me=AsyncMock(return_value=NS(contact=NS(id=1))),
            get_message=AsyncMock(return_value=None),
        )
        self.user = NS(mxid="@alice:test", max_client=self.client)

    async def asyncTearDown(self):
        self.puppet_patch.stop()
        await self.database.stop()

    def intent(self, mxid):
        return NS(
            mxid=mxid,
            ensure_joined=AsyncMock(),
            mark_read=AsyncMock(),
            upload_media=AsyncMock(return_value="mxc://test/photo"),
            invite_user=AsyncMock(),
        )

    def puppet(self, uid, name):
        return NS(
            max_user_id=uid,
            name=name,
            phone=None,
            avatar_url=None,
            intent=self.intent(f"@max_{uid}:test"),
            update_info=AsyncMock(return_value={"name", "avatar"}),
        )

    async def send_remote(
        self, sender=99, message_id=101, timestamp=1000, text="Привет", **extra
    ):
        message = Message.model_validate({
            "id": message_id,
            "chatId": 42,
            "sender": sender,
            "time": timestamp,
            "type": "MESSAGE",
            "text": text,
            **extra,
        })
        chat = NS(
            is_dialog=False, title="Test group", participants={1: 0, 99: 0, 100: 0},
        )
        await self.portal.handle_max_message(self.user, message, chat_info=chat)

    async def test_group_message_is_sent_by_author_ghost_with_profile(self):
        await self.send_remote()
        self.portal._send_message.assert_awaited_once()
        intent, content, event_type = self.portal._send_message.await_args.args
        self.assertIs(intent, self.bob.intent)
        self.assertIsInstance(content, TextMessageEventContent)
        self.assertEqual(content.body, "Привет")
        self.assertEqual(content.msgtype, MessageType.TEXT)
        self.assertEqual(event_type, EventType.ROOM_MESSAGE)
        self.bob.intent.ensure_joined.assert_awaited_once_with("!group:test")
        self.client.get_user_info.assert_awaited_once_with(99)
        self.bob.update_info.assert_awaited_once_with(
            self.client.get_user_info.return_value,
            avatar_loader=self.client.download_avatar,
        )
        mapped = await db.Message.get_by_mx_event("!group:test", "$g1")
        self.assertEqual(mapped.sender_max_id, "99")
        self.assertEqual(mapped.sender_name, "Боб")
        self.assertEqual(mapped.max_timestamp, 1000)
        self.assertIsNone(mapped.receiver)

    async def test_each_group_author_uses_own_ghost_without_prefixes(self):
        await self.send_remote(sender=99, message_id=101)
        await self.send_remote(sender=100, message_id=102, text="Второе")
        calls = self.portal._send_message.await_args_list
        self.assertEqual(len(calls), 2)
        self.assertIs(calls[0].args[0], self.bob.intent)
        self.assertEqual(calls[0].args[1].body, "Привет")
        self.assertIs(calls[1].args[0], self.carol.intent)
        self.assertEqual(calls[1].args[1].body, "Второе")
        self.assertEqual(self.puppet_lookup.await_args_list[0].args, ("99",))
        self.assertEqual(self.puppet_lookup.await_args_list[1].args, ("100",))

    async def test_existing_relay_room_uses_ghost_for_the_next_message(self):
        # The room already exists and was created by the bridge bot in relay
        # mode. The next incoming event must still be sent by its author ghost.
        self.assertEqual(self.portal.mxid, "!group:test")
        self.assertIs(self.portal.main_intent, self.bot)
        await self.send_remote(sender=100, text="После переключения")
        self.bot.create_room.assert_not_awaited()
        self.carol.intent.ensure_joined.assert_awaited_once_with("!group:test")
        self.assertIs(self.portal._send_message.await_args.args[0], self.carol.intent)
        self.assertEqual(
            self.portal._send_message.await_args.args[1].body, "После переключения",
        )

    async def test_new_group_room_keeps_bot_as_creator_and_joins_author(self):
        row = db.Portal(
            self.database, "43", None, None, "Новая группа", False, None,
        )
        await row.insert()
        portal = Portal(row)
        portal.az = self.portal.az
        portal.bridge = self.portal.bridge
        portal._send_message = AsyncMock(return_value="$new")
        await db.PortalUser.add("43", "@bob:test")
        message = NS(
            id=201, chat_id=43, sender=99, time=2000, text="Первое сообщение",
            link=None, attaches=[], type="MESSAGE",
        )
        await portal.handle_max_message(
            self.user, message,
            chat_info=NS(is_dialog=False, title="Новая группа", participants={}),
        )
        self.bot.create_room.assert_awaited_once()
        room_call = self.bot.create_room.await_args
        self.assertEqual(room_call.kwargs["name"], "Новая группа")
        self.assertFalse(room_call.kwargs["is_direct"])
        self.assertEqual(set(room_call.kwargs["invitees"]), {"@alice:test", "@bob:test"})
        self.assertEqual(portal.mxid, "!created:test")
        self.bob.intent.ensure_joined.assert_awaited_once_with("!created:test")
        self.assertIs(portal._send_message.await_args.args[0], self.bob.intent)

    async def test_explicit_relay_remains_opt_in_and_does_not_register_ghost(self):
        self.portal.bridge = NS(config={"bridge.group_messages_via_bot": True})
        await self.send_remote(sender=99)
        self.puppet_lookup.assert_not_awaited()
        self.assertIs(self.portal._send_message.await_args.args[0], self.bot)
        self.assertEqual(
            self.portal._send_message.await_args.args[1].body, "Боб из MAX: Привет",
        )

    async def test_group_media_uses_author_ghost_without_relay_header_notice(self):
        self.client.download_attachment.return_value = NS(
            data=b"image", size=5, mime_type="image/jpeg", filename="photo.jpg",
            kind="image", width=10, height=10, duration_ms=None,
        )
        message = NS(
            id=301, chat_id=42, sender=99, time=3000, text="",
            attaches=[NS()], link=None, type="MESSAGE",
        )
        chat = NS(is_dialog=False, title="Test group", participants={99: 0})
        await self.portal.handle_max_message(self.user, message, chat_info=chat)
        self.portal._send_message.assert_awaited_once()
        intent, content, _ = self.portal._send_message.await_args.args
        self.assertIs(intent, self.bob.intent)
        self.assertIsInstance(content, MediaMessageEventContent)
        self.assertEqual(content.msgtype, MessageType.IMAGE)
        self.assertEqual(content.body, "photo.jpg")
        self.assertEqual(content.filename, "photo.jpg")
        self.bob.intent.upload_media.assert_awaited_once()

    async def test_group_read_receipt_marks_reader_ghost_in_default_mode(self):
        await self.portal._store_message_mapping(
            "101", "$g1", primary=True, sender_max_id="99",
            sender_name="Боб", max_timestamp=1000,
        )
        await self.portal.handle_max_read(self.user, read())
        self.bob.intent.ensure_joined.assert_awaited_once_with("!group:test")
        self.bob.intent.mark_read.assert_awaited_once_with("!group:test", "$g1")
        state = await db.ReadReceipt.get("42", None, "99", "max")
        self.assertEqual(state["mark"], 1000)
        self.assertEqual(state["mx_event"], "$g1")


class GroupSettingsChecks(unittest.TestCase):
    def test_example_configs_and_missing_value_use_individual_ghosts(self):
        package_template = ROOT / "mautrix_max/example-config.yaml"
        source_template = ROOT / "example-config.yaml"
        # Public checkouts have both templates. Server hotfix overlays
        # intentionally preserve the deployment's package template, so only
        # assert its default content when the repository root template exists.
        if source_template.is_file():
            for template in (package_template, source_template):
                cfg, _ = load_yaml(template)
                self.assertIs(
                    cfg["bridge"]["group_messages_via_bot"], False, str(template)
                )
        for value in (False, "false", "0", "no", "off", "", None, 0, []):
            portal = NS(bridge=NS(config={"bridge.group_messages_via_bot": value}))
            self.assertFalse(Portal._group_messages_via_bot(portal), repr(value))
        for config in ({}, {"bridge.group_messages_via_bot": None}):
            portal = NS(bridge=NS(config=config))
            self.assertFalse(Portal._group_messages_via_bot(portal), repr(config))
        for value in (True, "true", "TRUE", "1", "yes", " on "):
            portal = NS(bridge=NS(config={"bridge.group_messages_via_bot": value}))
            self.assertTrue(Portal._group_messages_via_bot(portal), repr(value))

    def test_enable_group_ghosts_preserves_settings_and_is_idempotent(self):
        original = (
            "# Local comments and custom settings must survive.\n"
            "appservice:\n"
            "  id: custom\n"
            "  as_token: placeholder-as-token\n"
            "bridge:\n"
            "  group_messages_via_bot: true  # previous relay mode\n"
            "  custom_flag: keep-me\n"
        )
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text(original, encoding="utf-8")
            before, _ = load_yaml(path)
            text = prepare(path)
            self.assertIsNotNone(text)
            apply(path, text)
            after, _ = load_yaml(path)
            self.assertIs(after["bridge"]["group_messages_via_bot"], False)
            self.assertEqual(after["appservice"], before["appservice"])
            self.assertEqual(after["bridge"]["custom_flag"], "keep-me")
            self.assertIn("Local comments", path.read_text(encoding="utf-8"))
            backups = list(Path(directory).glob("config.yaml.before-group-ghosts-*"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_text(encoding="utf-8"), original)
            self.assertIsNone(prepare(path))

    def test_enable_group_ghosts_adds_missing_setting(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("bridge:\n  permissions:\n    '*': user\n", encoding="utf-8")
            text = prepare(path)
            self.assertIsNotNone(text)
            apply(path, text)
            data, _ = load_yaml(path)
            self.assertIs(data["bridge"]["group_messages_via_bot"], False)
            self.assertEqual(data["bridge"]["permissions"], {"*": "user"})

    def test_actual_false_overrides_old_template_true_during_config_update(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            old_template = root / "old-template.yaml"
            old_template.write_text(
                "bridge:\n  group_messages_via_bot: true\n", encoding="utf-8"
            )
            actual = root / "config.yaml"
            actual.write_text(
                "bridge:\n  group_messages_via_bot: false\n", encoding="utf-8"
            )
            config = Config(
                str(actual), str(root / "registration.yaml"), str(old_template)
            )
            config.load()
            config.update(save=False)
            self.assertIs(config["bridge.group_messages_via_bot"], False)


if __name__ == "__main__":
    unittest.main(verbosity=2)
