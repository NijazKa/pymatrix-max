"""Offline regressions for Matrix/MAX message editing."""
from __future__ import annotations

import asyncio
import logging
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if sys.platform == "win32":
    sys.modules.setdefault("pwd", types.ModuleType("pwd"))

from mautrix.bridge import BaseMatrixHandler
from mautrix.types import (
    EventType,
    ImageInfo,
    MediaMessageEventContent,
    MessageEvent,
    MessageType,
    TextMessageEventContent,
)
from mautrix.util.async_db import Database, UpgradeTable
from mautrix.util.logging import TraceLogger
from pymax.dispatch.enums import EventType as PymaxEventType
from pymax.dispatch.mapping import EventMapper, EventResolver
from pymax.protocol import Command, InboundFrame, Opcode
from pymax.types.domain.message import Message

from mautrix_max import db
from mautrix_max.edits import edit_fingerprint, max_edit_revision
from mautrix_max.matrix import MatrixHandler
from mautrix_max.max_client import (
    DownloadedMaxMedia,
    MaxClientWrapper,
    MaxEditError,
)
from mautrix_max.portal import Portal
from mautrix_max.puppet import Puppet
from mautrix_max.user import User


def max_message(
    *,
    message_id=101,
    sender=99,
    text="old",
    update_time=None,
    status=None,
    attaches=None,
    elements=None,
):
    payload = {
        "id": message_id,
        "chatId": 42,
        "sender": sender,
        "time": 1000,
        "type": "MESSAGE",
        "text": text,
    }
    if update_time is not None:
        payload["updateTime"] = update_time
    if status is not None:
        payload["status"] = status
    if attaches is not None:
        payload["attaches"] = attaches
    if elements is not None:
        payload["elements"] = elements
    return Message.model_validate(payload)


def mention_element(user_id):
    return {
        "type": "USER_MENTION",
        "from": 0,
        "length": 4,
        "userId": user_id,
    }


PHOTO_ATTACH = {
    "_type": "PHOTO",
    "baseUrl": "https://example.test/photo",
    "height": 10,
    "width": 10,
    "photoId": 1,
    "photoToken": "token",
}


class EditHelperChecks(unittest.IsolatedAsyncioTestCase):
    def test_pymax_maps_both_edit_opcodes_to_message_edit(self):
        for opcode in (Opcode.MSG_EDIT, Opcode.NOTIF_MESSAGE):
            with self.subTest(opcode=opcode):
                frame = InboundFrame(
                    cmd=Command.EVENT,
                    opcode=opcode,
                    seq=1,
                    payload={
                        "id": 101,
                        "chatId": 42,
                        "sender": 99,
                        "time": 1000,
                        "type": "MESSAGE",
                        "status": "EDITED",
                        "updateTime": 2222,
                        "text": "new",
                    },
                )
                event_type = EventResolver().resolve(frame)
                self.assertEqual(event_type, PymaxEventType.MESSAGE_EDIT)
                app = NS(api=NS(messages=NS()))
                message = EventMapper(app).map(event_type, frame)
                self.assertIsInstance(message, Message)
                self.assertEqual(message.id, 101)
                self.assertEqual(message.text, "new")
                self.assertEqual(max_edit_revision(message), 2222)

    def test_plain_message_stays_new(self):
        frame = InboundFrame(
            cmd=Command.EVENT,
            opcode=Opcode.NOTIF_MESSAGE,
            seq=1,
            payload={"id": 101, "chatId": 42, "time": 1000, "type": "MESSAGE"},
        )
        self.assertEqual(
            EventResolver().resolve(frame), PymaxEventType.MESSAGE_NEW,
        )

    def test_edit_revision_accepts_extra_fields_and_snake_case(self):
        self.assertEqual(max_edit_revision({"updateTime": 1234}), 1234)
        self.assertEqual(max_edit_revision({"edit_time": 3}), None)
        self.assertEqual(max_edit_revision(NS(edited_at=4321)), 4321)
        self.assertEqual(max_edit_revision(NS(update_time="true")), None)
        self.assertEqual(max_edit_revision(NS(updateTime=True)), None)

    def test_fingerprint_tracks_text_and_mentions(self):
        first = edit_fingerprint("hello", ["@bob:test"])
        self.assertEqual(first, edit_fingerprint("hello", ["@bob:test"]))
        self.assertNotEqual(first, edit_fingerprint("hello!", ["@bob:test"]))
        self.assertNotEqual(first, edit_fingerprint("hello", []))

    def test_mautrix_deserializes_replace_into_new_content(self):
        event = MessageEvent.deserialize({
            "type": "m.room.message",
            "event_id": "$edit:test",
            "sender": "@alice:test",
            "room_id": "!room:test",
            "origin_server_ts": 1,
            "content": {
                "msgtype": "m.text",
                "body": "* new text",
                "m.new_content": {
                    "msgtype": "m.text",
                    "body": "new text",
                    "m.mentions": {"user_ids": ["@bob:test"]},
                },
                "m.relates_to": {
                    "rel_type": "m.replace",
                    "event_id": "$original:test",
                },
            },
        })
        self.assertEqual(event.content.body, "new text")
        self.assertEqual(event.content.get_edit(), "$original:test")
        self.assertEqual(
            event.content.serialize()["m.mentions"],
            {"user_ids": ["@bob:test"]},
        )

    def test_edit_payload_has_full_new_content_and_only_new_outer_mentions(self):
        data = Portal._build_max_edit_content(
            original_type="m.text",
            original_content=None,
            new_text="new text",
            sender_name="Sender",
            group_relay=False,
            mention_user_ids=["@bob:test", "@alice:test"],
            previous_mentions=["@bob:test"],
            target_event_id="$orig",
        )
        self.assertEqual(data["body"], "* new text")
        self.assertEqual(data["msgtype"], "m.text")
        self.assertEqual(
            data["m.relates_to"],
            {"rel_type": "m.replace", "event_id": "$orig"},
        )
        new_content = data["m.new_content"]
        self.assertEqual(new_content["body"], "new text")
        self.assertNotIn("m.relates_to", new_content)
        self.assertEqual(
            new_content["m.mentions"],
            {"user_ids": ["@bob:test", "@alice:test"]},
        )
        self.assertEqual(data["m.mentions"], {"user_ids": ["@alice:test"]})

        without_new = Portal._build_max_edit_content(
            original_type="m.text",
            original_content=None,
            new_text="new text",
            sender_name="Sender",
            group_relay=False,
            mention_user_ids=["@bob:test"],
            previous_mentions=["@bob:test"],
            target_event_id="$orig",
        )
        self.assertNotIn("m.mentions", without_new)
        self.assertEqual(
            without_new["m.new_content"]["m.mentions"],
            {"user_ids": ["@bob:test"]},
        )


class MaxWrapperEditChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.message_callback = AsyncMock()
        self.edit_callback = AsyncMock()
        self.wrapper = MaxClientWrapper(
            "+70000000000",
            self.directory.name,
            self.message_callback,
            on_message_edit=self.edit_callback,
        )
        self.addAsyncCleanup(self.wrapper.stop)

    def prepare_ready_client(self):
        self.wrapper._ready.set()
        self.wrapper._task = asyncio.create_task(asyncio.Event().wait())
        self.wrapper.client._app = NS(connection=NS(is_open=True))
        self.wrapper.client.get_message = AsyncMock(
            return_value=NS(attaches=[], link=None)
        )
        self.wrapper.client.edit_message = AsyncMock(return_value=NS(id=101))

    async def test_edit_is_registered_and_routed_to_separate_callback(self):
        handlers = self.wrapper.client._router.handlers
        self.assertIn(PymaxEventType.MESSAGE_EDIT, handlers)
        self.assertIn(PymaxEventType.MESSAGE_NEW, handlers)
        edited = max_message(text="new", status="EDITED", update_time=2000)
        await self.wrapper._handle_message_edit(edited, self.wrapper.client)
        self.edit_callback.assert_awaited_once_with(edited)
        self.message_callback.assert_not_awaited()

        # Some MAX wire variants may still arrive through the NEW callback.
        await self.wrapper._handle_message(edited, self.wrapper.client)
        self.assertEqual(self.edit_callback.await_count, 2)
        self.message_callback.assert_not_awaited()

        plain = max_message(text="new")
        await self.wrapper._handle_message(plain, self.wrapper.client)
        self.message_callback.assert_awaited_once_with(plain)

    async def test_wrapper_edit_delegates_without_an_attachments_argument(self):
        self.prepare_ready_client()
        result = await self.wrapper.edit_message(42, 101, "new text")
        self.assertEqual(result.id, 101)
        self.wrapper.client.get_message.assert_awaited_once_with(42, 101)
        self.wrapper.client.edit_message.assert_awaited_once_with(
            chat_id=42, message_id=101, text="new text",
        )
        self.assertEqual(
            set(self.wrapper.client.edit_message.await_args.kwargs),
            {"chat_id", "message_id", "text"},
        )

    async def test_wrapper_refuses_attachments_previews_and_forwards(self):
        self.prepare_ready_client()
        cases = [
            NS(attaches=[NS(type="PHOTO")], link=None),
            NS(attaches=[NS(type="SHARE")], link=None),
            NS(attaches=[], link={"type": "FORWARD", "chatId": 42, "messageId": 5}),
        ]
        for current in cases:
            with self.subTest(current=current):
                self.wrapper.client.get_message = AsyncMock(return_value=current)
                with self.assertRaises(MaxEditError):
                    await self.wrapper.edit_message(42, 101, "new text")
                self.wrapper.client.edit_message.assert_not_awaited()

    async def test_wrapper_refuses_missing_message_empty_text_and_not_ready(self):
        with self.assertRaises(RuntimeError):
            await self.wrapper.edit_message(42, 101, "new text")
        self.prepare_ready_client()
        with self.assertRaises(MaxEditError):
            await self.wrapper.edit_message(42, 101, "")
        self.wrapper.client.get_message.assert_not_awaited()
        self.wrapper.client.get_message = AsyncMock(return_value=None)
        with self.assertRaises(MaxEditError):
            await self.wrapper.edit_message(42, 101, "new text")
        self.wrapper.client.edit_message.assert_not_awaited()


class EditPortalChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Portal.by_chat_id.clear()
        Portal.by_mxid.clear()
        for locks in (
            Portal._edit_locks, Portal._reaction_locks, Portal._receipt_locks,
            Portal._avatar_locks, Portal._dm_admin_locks,
        ):
            locks.clear()
        User.by_mxid.clear()
        Puppet.by_max_id.clear()
        self.database = Database.create(
            "sqlite::memory:",
            upgrade_table=db.upgrade_table,
            log=TraceLogger("test.edits.db"),
        )
        await self.database.start()
        db.init(self.database)
        self.row = db.Portal(
            self.database, "42", None, "!group:test", "Test group", False, None,
        )
        await self.row.insert()
        self.portal = Portal(self.row)
        self.bot = self._intent("@maxbot:test")
        self.portal.az = NS(intent=self.bot, bot_mxid=self.bot.mxid)
        self.portal.bridge = NS(config={"bridge.group_messages_via_bot": False})
        self.portal._owner_admin_checked = True
        self.sent_calls = []
        self.portal._send_message = AsyncMock(side_effect=self._capture_send)
        self.sender_puppet = self._puppet("99", "Sender")
        self.puppets = {"99": self.sender_puppet}
        self.puppet_patch = patch.object(
            Puppet, "get_by_max_id",
            AsyncMock(side_effect=lambda uid, **kwargs: self.puppets.get(str(uid))),
        )
        self.puppet_patch.start()
        self.alice_client = self._client(1)
        self.bob_client = self._client(2)
        self.alice = NS(
            mxid="@alice:test",
            max_client=self.alice_client,
            max_phone="+70000000000",
            is_whitelisted=True,
        )
        self.bob = NS(
            mxid="@bob:test",
            max_client=self.bob_client,
            max_phone="+70000000001",
            is_whitelisted=True,
        )
        User.by_mxid.update({"@alice:test": self.alice, "@bob:test": self.bob})
        await db.PortalUser.add("42", "@alice:test")
        await db.PortalUser.add("42", "@bob:test")
        self.photo = DownloadedMaxMedia(
            data=b"\xff\xd8\xffphoto",
            filename="photo.jpg",
            mime_type="image/jpeg",
            kind="image",
            width=10,
            height=10,
        )
        self.alice_client.download_attachment.return_value = self.photo
        self.chat = NS(
            is_dialog=False, title="Test group", participants={1: 0, 2: 0, 99: 0},
        )

    async def asyncTearDown(self):
        self.puppet_patch.stop()
        User.by_mxid.clear()
        Puppet.by_max_id.clear()
        await self.database.stop()

    def _intent(self, mxid):
        return NS(
            mxid=mxid,
            ensure_joined=AsyncMock(),
            mark_read=AsyncMock(),
            upload_media=AsyncMock(return_value="mxc://test/file"),
            invite_user=AsyncMock(),
            send_notice=AsyncMock(),
            get_event=AsyncMock(side_effect=RuntimeError("no original event")),
            download_media=AsyncMock(return_value=b"media"),
        )

    def _puppet(self, uid, name):
        return NS(
            max_user_id=uid,
            name=name,
            phone=None,
            avatar_url=None,
            intent=self._intent(f"@max_{uid}:test"),
            update_info=AsyncMock(return_value=set()),
        )

    def _client(self, uid):
        return NS(
            is_ready=True,
            get_me=AsyncMock(return_value=NS(contact=NS(id=uid))),
            get_user_info=AsyncMock(return_value=NS(names=[NS(name="Sender")])),
            download_avatar=AsyncMock(),
            download_attachment=AsyncMock(),
            send_message=AsyncMock(return_value=NS(id=501, sender=uid, time=3000)),
            send_media=AsyncMock(),
            edit_message=AsyncMock(return_value=NS(
                id=501, sender=uid, time=3000, updateTime=4000,
            )),
        )

    async def _capture_send(self, intent, content, event_type=EventType.ROOM_MESSAGE, **kwargs):
        event_id = f"$sent{len(self.sent_calls) + 1}"
        self.sent_calls.append(NS(intent=intent, content=content, event_type=event_type))
        return event_id

    def last_content(self):
        content = self.sent_calls[-1].content
        return content.serialize() if hasattr(content, "serialize") else content

    async def _seed_max(self, **kwargs):
        message = max_message(**kwargs)
        await self.portal.handle_max_message(self.alice, message, chat_info=self.chat)
        return await db.Message.get_primary_by_max_id(
            "42", None, str(message.id),
        )

    async def _edit_max(self, source=None, **kwargs):
        if "status" not in kwargs:
            kwargs["status"] = "EDITED"
        message = max_message(**kwargs)
        await self.portal.handle_max_message_edit(
            source or self.alice, message, chat_info=self.chat,
        )
        return message

    async def _seed_outgoing(self, *, text="old", event_id="$mxorig"):
        content = TextMessageEventContent(msgtype=MessageType.TEXT, body=text)
        await self.portal.handle_matrix_message(self.alice, content, event_id)
        return await db.Message.get_by_mx_event("!group:test", event_id)

    async def _edit_from_matrix(self, sender=None, *, body="new", event_id="$mxedit", target="$mxorig", content=None):
        sender = sender or self.alice
        content = content or TextMessageEventContent(msgtype=MessageType.TEXT, body=body)
        await self.portal.handle_matrix_edit(sender, content, event_id, target)

    async def test_max_edit_becomes_valid_matrix_replace_from_original_ghost(self):
        target = await self._seed_max(text="old")
        self.assertEqual(target.mx_event, "$sent1")
        self.assertEqual(target.origin, "max")
        self.assertEqual(target.mx_msgtype, "m.text")
        self.assertEqual(target.matrix_mentions, "[]")

        message = await self._edit_max(text="new", update_time=2000)
        self.assertEqual(len(self.sent_calls), 2)
        sent = self.sent_calls[-1]
        self.assertIs(sent.intent, self.sender_puppet.intent)
        self.assertEqual(sent.event_type, EventType.ROOM_MESSAGE)
        data = self.last_content()
        self.assertEqual(data["m.relates_to"], {
            "rel_type": "m.replace", "event_id": "$sent1",
        })
        self.assertEqual(data["body"], "* new")
        self.assertEqual(data["m.new_content"]["body"], "new")
        self.assertEqual(data["m.new_content"]["msgtype"], "m.text")
        self.assertEqual(data["m.new_content"]["m.mentions"], {"user_ids": []})
        self.assertNotIn("m.mentions", data)

        stored = await db.Message.get_primary_by_max_id("42", None, "101")
        self.assertEqual(stored.edit_fingerprint, edit_fingerprint("new"))
        self.assertEqual(stored.edit_max_timestamp, 2000)
        edit = await db.MessageEdit.get_by_mx_event("!group:test", "$sent2")
        self.assertIsNotNone(edit)
        self.assertEqual(edit.origin, "max")
        self.assertEqual(edit.target_mx_event, "$sent1")
        self.assertEqual(edit.sender_mxid, "@max_99:test")
        self.assertTrue(message.model_extra.get("updateTime") == 2000)

    async def test_duplicate_and_stale_max_edits_do_not_emit_events(self):
        await self._seed_max(text="old")
        await self._edit_max(text="new", update_time=2000)
        await self._edit_max(text="new", update_time=2000)
        # Another bridge account in the same shared MAX chat sees the same push.
        await self._edit_max(source=self.bob, text="new", update_time=2000)
        await self._edit_max(text="stale", update_time=1500)
        self.assertEqual(len(self.sent_calls), 2)
        await self._edit_max(text="newest", update_time=3000)
        self.assertEqual(len(self.sent_calls), 3)
        self.assertEqual(
            self.last_content()["m.new_content"]["body"], "newest",
        )

    async def test_max_edit_accepts_only_original_author_and_known_message(self):
        await self._seed_max(text="old")
        await self._edit_max(sender=100, message_id=101, text="hijack", update_time=2000)
        await self._edit_max(sender=99, message_id=999, text="orphan", update_time=2000)
        self.assertEqual(len(self.sent_calls), 1)

    async def test_compact_max_edit_without_sender_uses_original_author(self):
        await self._seed_max(text="old")
        await self._edit_max(sender=None, text="new", update_time=2000)
        self.assertEqual(len(self.sent_calls), 2)
        self.assertIs(self.sent_calls[-1].intent, self.sender_puppet.intent)
        self.assertEqual(
            self.last_content()["m.new_content"]["body"], "new",
        )

    async def test_matrix_edit_of_max_message_is_refused_with_notice(self):
        await self._seed_max(text="old")
        await self._edit_from_matrix(event_id="$mxedit", target="$sent1")
        self.alice_client.edit_message.assert_not_awaited()
        self.bot.send_notice.assert_awaited_once()
        self.assertIn("только в MAX", self.bot.send_notice.await_args.args[1])
        self.assertIsNone(await db.MessageEdit.get_by_mx_event(
            "!group:test", "$mxedit",
        ))

    async def test_max_edit_text_and_mentions_update_new_content(self):
        await self._seed_max(
            text="@Bob old", elements=[mention_element(2)],
        )
        target = await db.Message.get_primary_by_max_id("42", None, "101")
        self.assertEqual(target.matrix_mentions, '["@bob:test"]')

        await self._edit_max(
            text="@Bob new", elements=[mention_element(2)], update_time=2000,
        )
        first = self.last_content()
        self.assertEqual(first["m.new_content"]["body"], "@Bob new")
        self.assertEqual(
            first["m.new_content"]["m.mentions"], {"user_ids": ["@bob:test"]},
        )
        self.assertNotIn("m.mentions", first)

        await self._edit_max(
            text="@Alice @Bob hi",
            elements=[mention_element(1), mention_element(2)],
            update_time=3000,
        )
        second = self.last_content()
        self.assertEqual(
            set(second["m.new_content"]["m.mentions"]["user_ids"]),
            {"@alice:test", "@bob:test"},
        )
        self.assertEqual(
            second["m.mentions"], {"user_ids": ["@alice:test"]},
        )

        await self._edit_max(text="no mentions", update_time=4000)
        third = self.last_content()
        self.assertEqual(
            third["m.new_content"]["m.mentions"], {"user_ids": []},
        )
        self.assertNotIn("m.mentions", third)

    async def test_max_photo_caption_edit_preserves_media_content(self):
        await self._seed_max(
            message_id=150, text="", attaches=[PHOTO_ATTACH],
        )
        original = self.sent_calls[0].content
        self.assertIsInstance(original, MediaMessageEventContent)
        self.assertEqual(original.msgtype, MessageType.IMAGE)
        self.sender_puppet.intent.get_event.side_effect = None
        self.sender_puppet.intent.get_event.return_value = NS(content=original)
        target = await db.Message.get_primary_by_max_id("42", None, "150")
        self.assertEqual(target.mx_msgtype, "m.image")

        await self._edit_max(
            message_id=150, text="New caption", update_time=2000,
        )
        edited = self.last_content()
        for content in (edited, edited["m.new_content"]):
            self.assertEqual(content["msgtype"], "m.image")
            self.assertEqual(content["url"], original.url)
            self.assertEqual(content["filename"], "photo.jpg")
            self.assertEqual(content["info"]["mimetype"], "image/jpeg")
        self.assertEqual(edited["body"], "* New caption")
        self.assertEqual(edited["m.new_content"]["body"], "New caption")
        self.assertEqual(
            edited["m.new_content"]["m.mentions"], {"user_ids": []},
        )
        self.assertEqual(
            edited["m.relates_to"],
            {"rel_type": "m.replace", "event_id": target.mx_event},
        )

        await self._edit_max(message_id=150, text="", update_time=3000)
        cleared = self.last_content()
        self.assertEqual(cleared["m.new_content"]["body"], "photo.jpg")
        self.assertEqual(cleared["m.new_content"]["url"], original.url)

    async def test_max_relay_edit_keeps_bot_sender_and_name_prefix(self):
        self.portal.bridge.config["bridge.group_messages_via_bot"] = True
        target = await self._seed_max(text="old")
        self.assertEqual(target.sender_mxid, "@maxbot:test")
        self.assertIs(self.sent_calls[0].intent, self.bot)
        self.assertEqual(self.sent_calls[0].content.body, "Sender: old")
        # Changing relay mode later must not change who authored old events.
        self.portal.bridge.config["bridge.group_messages_via_bot"] = False
        await self._edit_max(text="new", update_time=2000)
        self.assertIs(self.sent_calls[-1].intent, self.bot)
        data = self.last_content()
        self.assertEqual(data["body"], "* Sender: new")
        self.assertEqual(data["m.new_content"]["body"], "Sender: new")

    async def test_max_ghost_edit_survives_switch_to_relay_mode(self):
        target = await self._seed_max(text="old")
        self.assertEqual(target.sender_mxid, "@max_99:test")
        self.portal.bridge.config["bridge.group_messages_via_bot"] = True
        await self._edit_max(text="new", update_time=2000)
        self.assertIs(self.sent_calls[-1].intent, self.sender_puppet.intent)
        data = self.last_content()
        self.assertEqual(data["body"], "* new")
        self.assertEqual(data["m.new_content"]["body"], "new")

    async def test_legacy_mapping_recovers_sender_type_and_previous_mentions(self):
        await self._seed_max(
            text="@Bob old", elements=[mention_element(2)],
        )
        original = self.sent_calls[0].content
        await self.database.execute(
            "UPDATE message_map SET sender_mxid=NULL, mx_msgtype=NULL, "
            "matrix_mentions=NULL WHERE max_message_id='101'"
        )
        self.sender_puppet.intent.get_event.side_effect = None
        self.sender_puppet.intent.get_event.return_value = NS(
            sender="@max_99:test", content=original,
        )
        await self._edit_max(
            text="@Bob new", elements=[mention_element(2)], update_time=2000,
        )
        self.assertIs(self.sent_calls[-1].intent, self.sender_puppet.intent)
        data = self.last_content()
        self.assertEqual(data["m.new_content"]["body"], "@Bob new")
        self.assertEqual(
            data["m.new_content"]["m.mentions"], {"user_ids": ["@bob:test"]},
        )
        # The previously mentioned user is not pinged again by this first edit.
        self.assertNotIn("m.mentions", data)

    async def test_dm_edit_diagnostic_comes_from_bridge_bot_not_contact(self):
        row = db.Portal(
            self.database, "77", "@alice:test", "!dm:test", "Contact", True, "99",
        )
        await row.insert()
        dm = Portal(row)
        dm.az = self.portal.az
        dm.bridge = self.portal.bridge
        dm._owner_admin_checked = True
        dm._send_message = AsyncMock(return_value="$dm")
        # Make the contact puppet visible to Portal.main_intent. Before the
        # fix, the error notice was sent by this human contact's ghost.
        Puppet.by_max_id["99"] = self.sender_puppet
        self.assertIs(dm.main_intent, self.sender_puppet.intent)
        await db.Message(
            db=self.database,
            chat_id="77",
            receiver="@alice:test",
            max_message_id="101",
            mx_room="!dm:test",
            mx_event="$dmorig",
            is_primary=True,
            sender_max_id="99",
            sender_name="Sender",
            origin="max",
            sender_mxid="@max_99:test",
            mx_msgtype="m.text",
            matrix_mentions="[]",
        ).insert()
        await dm.handle_matrix_edit(
            self.alice,
            TextMessageEventContent(msgtype=MessageType.TEXT, body="new"),
            "$mxedit",
            "$dmorig",
        )
        self.bot.ensure_joined.assert_awaited_once_with(
            "!dm:test", bot=self.sender_puppet.intent,
        )
        self.bot.send_notice.assert_awaited_once()
        self.assertEqual(self.bot.send_notice.await_args.args[0], "!dm:test")
        self.assertIn("только в MAX", self.bot.send_notice.await_args.args[1])
        self.sender_puppet.intent.send_notice.assert_not_awaited()
        self.assertIsNone(await db.MessageEdit.get_by_mx_event(
            "!dm:test", "$mxedit",
        ))

    async def test_matrix_edit_is_sent_to_original_max_message_once(self):
        target = await self._seed_outgoing()
        self.assertEqual(target.origin, "matrix")
        self.assertEqual(target.sender_mxid, "@alice:test")
        self.assertEqual(target.mx_msgtype, "m.text")
        self.assertEqual(target.max_message_id, "501")

        await self._edit_from_matrix(body="new")
        self.alice_client.edit_message.assert_awaited_once_with(
            chat_id=42, message_id=501, text="new",
        )
        self.assertEqual(self.sent_calls, [])  # no new Matrix message
        stored = await db.Message.get_by_mx_event("!group:test", "$mxorig")
        self.assertEqual(stored.edit_fingerprint, edit_fingerprint("new"))
        edit = await db.MessageEdit.get_by_mx_event("!group:test", "$mxedit")
        self.assertIsNotNone(edit)
        self.assertEqual(edit.origin, "matrix")
        self.assertEqual(edit.sender_mxid, "@alice:test")
        self.assertEqual(edit.target_mx_event, "$mxorig")
        self.assertEqual(edit.max_message_id, "501")

        # Appservice retries carry the same event ID and must not hit MAX again.
        await self._edit_from_matrix(body="changed by retry")
        self.alice_client.edit_message.assert_awaited_once()
        # A fresh Matrix event with the same final text is a harmless no-op.
        await self._edit_from_matrix(body="new", event_id="$mxnoop")
        self.alice_client.edit_message.assert_awaited_once()
        self.assertIsNotNone(await db.MessageEdit.get_by_mx_event(
            "!group:test", "$mxnoop",
        ))

    async def test_matrix_edit_requires_original_author(self):
        await self._seed_outgoing()
        await self._edit_from_matrix(self.bob, event_id="$bobedit")
        self.bob_client.edit_message.assert_not_awaited()
        self.alice_client.edit_message.assert_not_awaited()

    async def test_matrix_edit_rejects_non_text_original_and_empty_text(self):
        await db.Message(
            db=self.database,
            chat_id="42",
            receiver=None,
            max_message_id="700",
            mx_room="!group:test",
            mx_event="$mxphoto",
            is_primary=True,
            sender_max_id="1",
            sender_name=None,
            max_timestamp=3000,
            origin="matrix",
            sender_mxid="@alice:test",
            mx_msgtype="m.image",
        ).insert()
        photo_edit = MediaMessageEventContent(
            msgtype=MessageType.IMAGE,
            body="new caption",
            filename="p.jpg",
            url="mxc://test/photo",
            info=ImageInfo(mimetype="image/jpeg", width=10, height=10),
        )
        await self._edit_from_matrix(
            content=photo_edit, event_id="$mxphotoedit", target="$mxphoto",
        )
        self.alice_client.edit_message.assert_not_awaited()
        self.bot.send_notice.assert_awaited_once()
        self.assertIn("вложений", self.bot.send_notice.await_args.args[1])

        self.bot.send_notice.reset_mock()
        target = await self._seed_outgoing(text="old", event_id="$mxempty")
        await self._edit_from_matrix(
            body="", event_id="$mxemptyedit", target=target.mx_event,
        )
        self.alice_client.edit_message.assert_not_awaited()
        self.bot.send_notice.assert_awaited_once()
        self.assertIn("пустым текстом", self.bot.send_notice.await_args.args[1])

    async def test_matrix_edit_failure_is_reported_and_can_be_retried(self):
        await self._seed_outgoing()
        self.alice_client.edit_message.side_effect = MaxEditError(
            "В MAX это сообщение содержит вложения"
        )
        await self._edit_from_matrix(body="new", event_id="$mxretry")
        self.alice_client.edit_message.assert_awaited_once()
        self.bot.send_notice.assert_awaited_once()
        self.assertIn("вложения", self.bot.send_notice.await_args.args[1])
        self.assertIsNone(await db.MessageEdit.get_by_mx_event(
            "!group:test", "$mxretry",
        ))

        self.alice_client.edit_message.side_effect = None
        self.alice_client.edit_message.return_value = NS(
            id=501, sender=1, time=3000, updateTime=4100,
        )
        await self._edit_from_matrix(body="new", event_id="$mxretry")
        self.assertEqual(self.alice_client.edit_message.await_count, 2)
        self.assertIsNotNone(await db.MessageEdit.get_by_mx_event(
            "!group:test", "$mxretry",
        ))

    async def test_max_edit_echo_of_matrix_message_is_ignored(self):
        await self._seed_outgoing()
        await self._edit_from_matrix(body="new", event_id="$mxedit")
        calls_before = len(self.sent_calls)
        await self._edit_max(message_id=501, sender=1, text="new", update_time=4000)
        self.assertEqual(len(self.sent_calls), calls_before)


class MatrixHandlerEditChecks(unittest.IsolatedAsyncioTestCase):
    async def test_replace_is_intercepted_before_generic_message_handling(self):
        sender = NS(mxid="@alice:test")
        portal = NS(handle_matrix_edit=AsyncMock())
        handler = object.__new__(MatrixHandler)
        handler.bridge = NS(get_user=AsyncMock(return_value=sender))
        handler.require_e2ee = False
        handler.log = logging.getLogger("test.matrix.edit")
        handler.allow_message = AsyncMock(return_value=True)
        handler.get_portal = AsyncMock(return_value=portal)
        handler.allow_bridging_message = AsyncMock(return_value=True)
        event = MessageEvent.deserialize({
            "type": "m.room.message",
            "event_id": "$mxedit",
            "sender": "@alice:test",
            "room_id": "!group:test",
            "origin_server_ts": 1,
            "content": {
                "msgtype": "m.text",
                "body": "* new",
                "m.new_content": {"msgtype": "m.text", "body": "new"},
                "m.relates_to": {
                    "rel_type": "m.replace",
                    "event_id": "$mxorig",
                },
            },
        })
        with patch.object(
            BaseMatrixHandler, "handle_message", new_callable=AsyncMock,
        ) as generic:
            await MatrixHandler.handle_message(handler, event)
        generic.assert_not_awaited()
        portal.handle_matrix_edit.assert_awaited_once()
        kwargs = portal.handle_matrix_edit.await_args.kwargs
        self.assertIs(kwargs["sender"], sender)
        self.assertEqual(kwargs["event_id"], "$mxedit")
        self.assertEqual(kwargs["target_event_id"], "$mxorig")
        self.assertEqual(kwargs["content"].body, "new")

        normal = NS(
            type=EventType.ROOM_MESSAGE,
            content=TextMessageEventContent(msgtype=MessageType.TEXT, body="hi"),
            sender="@alice:test",
            room_id="!group:test",
            event_id="$normal",
        )
        with patch.object(
            BaseMatrixHandler, "handle_message", new_callable=AsyncMock,
        ) as generic:
            await MatrixHandler.handle_message(handler, normal)
        generic.assert_awaited_once_with(normal, was_encrypted=False)

    async def test_edit_from_unauthorized_user_is_not_sent(self):
        sender = NS(mxid="@mallory:test")
        portal = NS(handle_matrix_edit=AsyncMock())
        handler = object.__new__(MatrixHandler)
        handler.bridge = NS(get_user=AsyncMock(return_value=sender))
        handler.require_e2ee = False
        handler.log = logging.getLogger("test.matrix.edit")
        handler.allow_message = AsyncMock(return_value=False)
        handler.get_portal = AsyncMock(return_value=portal)
        handler.allow_bridging_message = AsyncMock(return_value=True)
        event = NS(
            type=EventType.ROOM_MESSAGE,
            sender="@mallory:test",
            room_id="!group:test",
            event_id="$bad",
            content=NS(get_edit=lambda: "$orig"),
        )
        await MatrixHandler.handle_message(handler, event)
        portal.handle_matrix_edit.assert_not_awaited()

    async def test_send_then_quick_edit_are_processed_in_order(self):
        order = []
        sender = NS(mxid="@alice:test")
        portal = NS(
            handle_matrix_edit=AsyncMock(
                side_effect=lambda *args, **kwargs: order.append("edit")
            )
        )
        handler = object.__new__(MatrixHandler)
        handler.bridge = NS(get_user=AsyncMock(return_value=sender))
        handler.require_e2ee = False
        handler.log = logging.getLogger("test.matrix.edit.order")
        handler.allow_message = AsyncMock(return_value=True)
        handler.get_portal = AsyncMock(return_value=portal)
        handler.allow_bridging_message = AsyncMock(return_value=True)
        normal = NS(
            type=EventType.ROOM_MESSAGE,
            content=TextMessageEventContent(msgtype=MessageType.TEXT, body="old"),
            sender="@alice:test",
            room_id="!group:test",
            event_id="$orig",
        )
        edit = NS(
            type=EventType.ROOM_MESSAGE,
            sender="@alice:test",
            room_id="!group:test",
            event_id="$edit",
            content=NS(get_edit=lambda: "$orig"),
        )

        async def slow_send(_event, was_encrypted=False):
            order.append("send-start")
            await asyncio.sleep(0.05)
            order.append("send-end")

        with patch.object(
            BaseMatrixHandler, "handle_message", new=AsyncMock(side_effect=slow_send),
        ):
            # These tasks are created in Matrix delivery order. Without the
            # per-room lock the edit runs while the original send is pending.
            send_task = asyncio.create_task(MatrixHandler.handle_message(handler, normal))
            edit_task = asyncio.create_task(MatrixHandler.handle_message(handler, edit))
            await asyncio.gather(send_task, edit_task)
        self.assertEqual(order, ["send-start", "send-end", "edit"])


class EditMigrationChecks(unittest.IsolatedAsyncioTestCase):
    async def test_v12_mapping_gets_origin_and_edit_tables(self):
        old = UpgradeTable()
        old.upgrades = db.upgrade_table.upgrades[:12]
        database = Database.create(
            "sqlite::memory:",
            upgrade_table=old,
            log=TraceLogger("test.edits.migration"),
        )
        await database.start()
        try:
            await database.execute(
                "INSERT INTO portal (chat_id, receiver, mxid, name, is_direct) "
                "VALUES ('42', NULL, '!group:test', 'MAX group', FALSE)"
            )
            await database.execute(
                "INSERT INTO message_map (chat_id, receiver, max_message_id, "
                "mx_room, mx_event, is_primary, sender_max_id, sender_name) "
                "VALUES ('42', '', '101', '!group:test', '$maxold', TRUE, '99', 'Bob'), "
                "('42', '', '501', '!group:test', '$mxold', TRUE, '1', NULL)"
            )
            await db.upgrade_table.upgrade(database)
            db.init(database)
            self.assertEqual(
                (await database.fetchrow("SELECT version FROM version"))["version"],
                13,
            )
            incoming = await db.Message.get_by_mx_event("!group:test", "$maxold")
            outgoing = await db.Message.get_by_mx_event("!group:test", "$mxold")
            self.assertEqual(incoming.origin, "max")
            self.assertEqual(outgoing.origin, "matrix")
            self.assertIsNone(incoming.edit_fingerprint)
            self.assertIsNone(outgoing.edit_max_timestamp)
            self.assertIsNone(incoming.matrix_mentions)

            await db.MessageEdit(
                db=database,
                mx_event="$edit:test",
                mx_room="!group:test",
                target_mx_event="$mxold",
                chat_id="42",
                receiver=None,
                max_message_id="501",
                sender_mxid="@alice:test",
                origin="matrix",
            ).insert()
            stored = await db.MessageEdit.get_by_mx_event(
                "!group:test", "$edit:test",
            )
            self.assertEqual(stored.target_mx_event, "$mxold")
            self.assertEqual(stored.sender_mxid, "@alice:test")
        finally:
            await database.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
