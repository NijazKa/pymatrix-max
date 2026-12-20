"""Offline receipt and sender regressions: real SQLite, PyMax and bridge handlers."""
from __future__ import annotations

import sys
import types
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if sys.platform == "win32":
    sys.modules.setdefault("pwd", types.ModuleType("pwd"))

from mautrix.types import ReceiptEvent
from mautrix.util.async_db import Database
from mautrix.util.async_db import UpgradeTable
from mautrix.util.logging import TraceLogger
from pymax import MessageReadEvent
from pymax.types.domain.message import Message
from pymax.dispatch.mapping import EventMapper, EventResolver
from pymax.protocol import Command, InboundFrame, Opcode

from mautrix_max import db
from mautrix_max.matrix import MatrixHandler
from mautrix_max.max_client import MaxClientWrapper
from mautrix_max.portal import Portal
from mautrix_max.puppet import Puppet
from mautrix_max.user import User
from enable_read_receipts import prepare, apply, load_yaml


def read(mark=1000, reader=99, unread=False):
    return MessageReadEvent(chat_id=42, user_id=reader, mark=mark, set_as_unread=unread)


class ReceiptChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Portal._receipt_locks.clear()
        self.database = Database.create("sqlite::memory:", upgrade_table=db.upgrade_table,
                                        log=TraceLogger("test.receipts.db"))
        await self.database.start()
        db.init(self.database)
        self.row = db.Portal(self.database, "42", "@alice:test", "!room:test", "Bob", True, "99")
        await self.row.insert()
        self.portal = Portal(self.row)
        self.portal._owner_admin_checked = True  # DM permission tests live in check_dm_admins.py.
        self.bot = self.intent("@maxbot:test")
        self.peer = self.puppet("99", "Bob")
        self.own = self.puppet("1", "Alice")
        self.puppets = {"99": self.peer, "1": self.own}
        self.patcher = patch.object(Puppet, "get_by_max_id", AsyncMock(side_effect=lambda uid, **kw: self.puppets.get(uid)))
        self.patcher.start()
        self.portal.az = NS(intent=self.bot, bot_mxid=self.bot.mxid)
        self.portal.bridge = NS(config={"bridge.group_messages_via_bot": True})
        self.portal._send_message = AsyncMock(side_effect=["$text", "$media", "$third"])
        self.portal._matrix_download_intent = AsyncMock(return_value=self.peer.intent)
        self.peer.intent.get_event_context = AsyncMock(return_value=NS(events_before=[]))
        self.client = NS(
            get_me=AsyncMock(return_value=NS(contact=NS(id=1))),
            get_message=AsyncMock(return_value=None),
            read_message=AsyncMock(), is_ready=True,
            get_user_info=AsyncMock(return_value=NS(name="profile")),
            download_avatar=AsyncMock(), download_attachment=AsyncMock(),
        )
        self.user = NS(mxid="@alice:test", max_client=self.client, is_whitelisted=True,
                       is_logged_in=AsyncMock(return_value=True))

    def intent(self, mxid):
        return NS(mxid=mxid, mark_read=AsyncMock(), ensure_joined=AsyncMock(),
                  create_room=AsyncMock(return_value="!room:test"),
                  set_room_name=AsyncMock(), upload_media=AsyncMock(return_value="mxc://test/photo"))

    def puppet(self, uid, name):
        return NS(max_user_id=uid, name=name, phone=None, avatar_url=None,
                  intent=self.intent(f"@max_{uid}:test"), update_info=AsyncMock(return_value=set()))

    async def asyncTearDown(self):
        self.patcher.stop()
        await self.database.stop()

    async def mapped(self, event="$a", mid="101", ts=1000):
        await self.portal._store_message_mapping(mid, event, primary=True, max_timestamp=ts)

    async def test_matrix_read_uses_message_id_dedupes_and_never_moves_back(self):
        await self.mapped()
        await self.mapped("$b", "102", 2000)
        await self.portal.handle_matrix_read(self.user, "$b")
        await self.portal.handle_matrix_read(self.user, "$b")
        await self.portal.handle_matrix_read(self.user, "$a")
        self.client.read_message.assert_awaited_once_with(42, 102)

    async def test_matrix_failed_request_can_retry(self):
        await self.mapped()
        self.client.read_message.side_effect = [RuntimeError("offline"), None]
        with self.assertRaises(RuntimeError):
            await self.portal.handle_matrix_read(self.user, "$a")
        await self.portal.handle_matrix_read(self.user, "$a")
        self.assertEqual(self.client.read_message.await_count, 2)

    async def test_marker_on_reaction_reads_previous_timeline_message(self):
        await self.mapped()
        await self.mapped("$b", "102", 2000)
        self.peer.intent.get_event_context.return_value = NS(events_before=[NS(event_id="$a")],
                                                            events_after=[NS(event_id="$b")])
        await self.portal.handle_matrix_read(self.user, "$reaction")
        self.client.read_message.assert_awaited_once_with(42, 101)

    async def test_matrix_old_mapping_resolves_remote_timestamp(self):
        await self.mapped(ts=None)
        self.client.get_message.return_value = NS(time=1000)
        await self.portal.handle_matrix_read(self.user, "$a")
        self.client.read_message.assert_awaited_once_with(42, 101)

    async def test_max_receipt_uses_timestamp_not_message_id(self):
        await self.mapped("$a", "117727462009805300", 1000)
        await self.mapped("$future", "117727462009805301", 2000)
        await self.portal.handle_max_read(self.user, read(1500))
        self.peer.intent.mark_read.assert_awaited_once_with("!room:test", "$a")

    async def test_own_echo_unknown_reader_and_unread_do_not_mark_peer_read(self):
        await self.mapped()
        for event in (read(reader=1), read(reader=77), read(unread=True), read(mark=0)):
            await self.portal.handle_max_read(self.user, event)
        self.peer.intent.mark_read.assert_not_awaited()

    async def test_max_receipt_before_outgoing_response_is_flushed(self):
        await self.portal.handle_max_read(self.user, read())
        self.peer.intent.mark_read.assert_not_awaited()
        await self.portal._store_outgoing_mapping("$sent", NS(id=101, time=1000, sender=1))
        self.peer.intent.mark_read.assert_awaited_once_with("!room:test", "$sent")

    async def test_split_media_receipt_advances_to_last_event(self):
        await self.mapped()
        await self.portal.handle_max_read(self.user, read())
        await self.portal._store_message_mapping("101", "$photo", primary=False, max_timestamp=1000)
        self.assertEqual(self.peer.intent.mark_read.await_args.args, ("!room:test", "$photo"))

    async def test_duplicate_stale_and_restarted_receipts(self):
        await self.mapped()
        await self.mapped("$b", "102", 2000)
        await self.portal.handle_max_read(self.user, read(2000))
        await self.portal.handle_max_read(self.user, read(1000))
        await self.portal.handle_max_read(self.user, read(2000))
        restarted = Portal(self.row)
        await restarted.handle_max_read(self.user, read(2000))
        self.peer.intent.mark_read.assert_awaited_once_with("!room:test", "$b")

    async def test_failed_matrix_delivery_can_retry(self):
        await self.mapped()
        self.peer.intent.mark_read.side_effect = [RuntimeError("offline"), None]
        with self.assertRaises(RuntimeError):
            await self.portal.handle_max_read(self.user, read())
        await self.portal.handle_max_read(self.user, read())
        self.assertEqual(self.peer.intent.mark_read.await_count, 2)

    async def test_old_mapping_incoming_is_hydrated(self):
        await self.mapped(ts=None)
        self.client.get_message.return_value = NS(time=1000)
        await self.portal.handle_max_read(self.user, read())
        self.peer.intent.mark_read.assert_awaited_once_with("!room:test", "$a")

    async def test_same_chat_other_account_is_isolated(self):
        other = Portal(db.Portal(self.database, "42", "@other:test", "!other:test", "Bob", True, "99"))
        await other._store_message_mapping("101", "$other", primary=True, max_timestamp=1000)
        await self.portal.handle_matrix_read(self.user, "$other")
        await self.portal.handle_max_read(self.user, read())
        self.client.read_message.assert_not_awaited()
        self.peer.intent.mark_read.assert_not_awaited()

    async def test_group_bot_receipts_do_not_create_reader_ghosts(self):
        self.portal.is_direct = False
        await self.portal.handle_max_read(self.user, read())
        Puppet.get_by_max_id.assert_not_awaited()

    async def test_matrix_permissions_and_thread_scope(self):
        handler = object.__new__(MatrixHandler)
        handler.log = TraceLogger("test.matrix")
        handler.allow_bridging_message = AsyncMock(return_value=False)
        self.portal.handle_matrix_read = AsyncMock()
        await handler.handle_read_receipt(self.user, self.portal, "$a", {})
        handler.allow_bridging_message.return_value = True
        await handler.handle_read_receipt(self.user, self.portal, "$a", {"thread_id": "$thread"})
        self.portal.handle_matrix_read.assert_not_awaited()
        await handler.handle_read_receipt(self.user, self.portal, "$a", {"thread_id": "main"})
        self.portal.handle_matrix_read.assert_awaited_once()

    async def test_real_matrix_receipt_dispatch_ignores_private(self):
        handler = object.__new__(MatrixHandler)
        handler.bridge = NS(get_user=AsyncMock(return_value=self.user),
                            get_portal=AsyncMock(return_value=self.portal))
        handler.az = NS(bridge_name="max")
        handler.handle_read_receipt = AsyncMock()
        for kind in ("m.read.private", "m.read"):
            await handler.handle_receipt(ReceiptEvent.deserialize({"type": "m.receipt", "room_id": "!room:test",
                "content": {"$a": {kind: {"@alice:test": {"ts": 1000}}}}}))
        handler.handle_read_receipt.assert_awaited_once()

    async def test_user_routes_read_without_creating_portal(self):
        with patch.object(Portal, "get_by_chat_id", AsyncMock(return_value=self.portal)):
            self.portal.handle_max_read = AsyncMock()
            await User.handle_max_read(self.user, read())
            Portal.get_by_chat_id.assert_awaited_once_with("42", self.user.mxid, create=False)
            self.portal.handle_max_read.assert_awaited_once()

    async def test_pymax_notification_and_wrapper_dispatch(self):
        frame = InboundFrame(cmd=Command.EVENT, opcode=Opcode.NOTIF_MARK, seq=1,
                             payload={"chatId": 42, "userId": 99, "mark": 1000, "setAsUnread": False})
        event = EventMapper(None).map(EventResolver().resolve(frame), frame)
        self.assertIsInstance(event, MessageReadEvent)
        wrapper = object.__new__(MaxClientWrapper)
        wrapper._on_message_read_cb = AsyncMock()
        await wrapper._handle_message_read(event, None)
        wrapper._on_message_read_cb.assert_awaited_once_with(event)

    async def send_remote(self, sender=1, **extra):
        message = Message.model_validate({"id": 101, "chatId": 42, "sender": sender,
            "time": 1000, "type": "MESSAGE", "text": "hello", **extra})
        chat = NS(is_dialog=True, participants={1: 0, 99: 0})
        await self.portal.handle_max_message(self.user, message, chat_info=chat)

    async def test_official_max_message_has_own_author_and_keeps_contact_room(self):
        await self.send_remote()
        self.assertIs(self.portal._send_message.await_args.args[0], self.own.intent)
        self.own.intent.ensure_joined.assert_awaited_once_with("!room:test", bot=self.peer.intent)
        self.assertEqual(self.portal.remote_user_id, "99")
        self.assertEqual(self.portal.name, "Bob")
        mapped = await db.Message.get_by_mx_event("!room:test", "$text")
        self.assertEqual(mapped.sender_max_id, "1")
        self.assertEqual(mapped.sender_name, "Alice")
        self.assertEqual(mapped.max_timestamp, 1000)

    async def test_official_max_first_message_creates_room_from_contact(self):
        self.portal.mxid = None
        self.portal.remote_user_id = None
        self.portal.sync_dm_contact_avatar = AsyncMock()
        await self.send_remote()
        self.peer.intent.create_room.assert_awaited_once()
        self.own.intent.create_room.assert_not_awaited()
        self.assertEqual(self.portal.remote_user_id, "99")
        self.assertIs(self.portal._send_message.await_args.args[0], self.own.intent)

    async def test_peer_message_and_echo_dedup(self):
        await self.send_remote(sender=99)
        await self.send_remote(sender=99)
        self.portal._send_message.assert_awaited_once()
        self.assertIs(self.portal._send_message.await_args.args[0], self.peer.intent)

    async def test_official_max_media_uses_own_author(self):
        self.client.download_attachment.return_value = NS(data=b"image", size=5, mime_type="image/jpeg",
            filename="photo.jpg", kind="image", width=10, height=10)
        message = NS(id=101, chat_id=42, sender=1, time=1000, text="", attaches=[NS()], link=None)
        await self.portal.handle_max_message(self.user, message, chat_info=NS(is_dialog=True))
        self.assertIs(self.portal._send_message.await_args.args[0], self.own.intent)


class ConfigurationChecks(unittest.TestCase):
    def test_enable_preserves_tokens_and_namespaces_and_is_idempotent(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            config, registration = root / "config.yaml", root / "registration.yaml"
            config.write_text("appservice:\n  id: max\n  as_token: test-as\n  hs_token: test-hs\n  ephemeral_events: false\n", encoding="utf-8")
            registration.write_text("id: max\nas_token: test-as\nhs_token: test-hs\nnamespaces:\n  users: []\n", encoding="utf-8")
            before, _ = load_yaml(registration)
            identifier, updates = prepare(config, registration, "max")
            self.assertEqual(identifier, "max")
            apply(updates)
            after, _ = load_yaml(registration)
            for key, value in before.items():
                self.assertEqual(after[key], value)
            self.assertTrue(after["receive_ephemeral"])
            self.assertTrue(after["de.sorunome.msc2409.push_ephemeral"])
            cfg, _ = load_yaml(config)
            self.assertTrue(cfg["appservice"]["ephemeral_events"])
            self.assertEqual(prepare(config, registration)[1], [])
            self.assertEqual(len(list(root.glob("*.before-receipts-*"))), 2)

    def test_wrong_registration_fails_before_editing(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "registration.yaml"
            original = "id: other\nas_token: test-as\nhs_token: test-hs\nnamespaces:\n  users: []\n"
            path.write_text(original, encoding="utf-8")
            with self.assertRaises(ValueError):
                prepare(None, path, "max")
            self.assertEqual(path.read_text(encoding="utf-8"), original)


class MigrationChecks(unittest.IsolatedAsyncioTestCase):
    async def test_v10_messages_survive_upgrade_with_unknown_timestamp(self):
        old = UpgradeTable()
        old.upgrades = db.upgrade_table.upgrades[:10]
        database = Database.create("sqlite::memory:", upgrade_table=old,
                                   log=TraceLogger("test.migration.db"))
        await database.start()
        try:
            await database.execute(
                "INSERT INTO message_map (chat_id, receiver, max_message_id, mx_room, mx_event, is_primary) "
                "VALUES ('42', '@alice:test', '101', '!room:test', '$old', TRUE)"
            )
            await db.upgrade_table.upgrade(database)
            db.init(database)
            target = await db.Message.get_by_mx_event("!room:test", "$old")
            self.assertEqual(target.max_message_id, "101")
            self.assertIsNone(target.max_timestamp)
            self.assertEqual(target.bridge_order, 0)
            self.assertEqual((await database.fetchrow("SELECT version FROM version"))["version"], 12)
        finally:
            await database.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
