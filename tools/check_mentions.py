"""Offline regressions for MAX mention elements and Matrix m.mentions metadata."""
from __future__ import annotations

import sys
import types
import unittest
from pathlib import Path
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock, patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
if sys.platform == "win32":
    sys.modules.setdefault("pwd", types.ModuleType("pwd"))

from mautrix.types import TextMessageEventContent, MessageType
from mautrix.util.async_db import Database
from mautrix.util.logging import TraceLogger
from pymax.types.domain.message import Message

from mautrix_max import db
from mautrix_max.max_client import DownloadedMaxMedia
from mautrix_max.mentions import (
    MATRIX_MENTIONS_KEY,
    add_matrix_mentions,
    extract_max_mention_user_ids,
    own_max_user_id,
)
from mautrix_max.portal import Portal
from mautrix_max.puppet import Puppet
from mautrix_max.user import User


def max_message(
    *, message_id=101, sender=99, text="Привет", elements=None, attaches=None,
):
    if attaches is not None:
        return NS(
            id=message_id,
            chat_id=42,
            sender=sender,
            time=1000,
            type="MESSAGE",
            text=text,
            elements=elements or [],
            attaches=attaches,
            link=None,
        )
    payload = {
        "id": message_id,
        "chatId": 42,
        "sender": sender,
        "time": 1000,
        "type": "MESSAGE",
        "text": text,
    }
    if elements is not None:
        payload["elements"] = elements
    return Message.model_validate(payload)


def mention_element(user_id, *, key="userId"):
    return {
        "type": "USER_MENTION",
        "from": 0,
        "length": 4,
        key: user_id,
    }


class MentionFormatChecks(unittest.IsolatedAsyncioTestCase):
    def test_pymax_internal_user_mention_keeps_user_id(self):
        message = max_message(
            text="@Bob привет",
            elements=[mention_element(2)],
        )
        self.assertEqual(message.elements[0].type, "USER_MENTION")
        self.assertEqual(message.elements[0].model_extra["userId"], 2)
        self.assertEqual(extract_max_mention_user_ids(message), ["2"])

    def test_nested_attributes_bot_spelling_and_duplicates(self):
        message = max_message(elements=[
            {
                "type": "USER_MENTION",
                "from": 0,
                "length": 4,
                "attributes": {"userId": 98},
            },
            {
                "type": "user_mention",
                "from": 5,
                "length": 4,
                "user_id": "97",
            },
            mention_element("0097"),
            {"type": "STRONG", "from": 10, "length": 4, "userId": 123},
        ])
        self.assertEqual(extract_max_mention_user_ids(message), ["98", "97"])

    def test_dict_messages_invalid_ids_and_plain_text_are_ignored(self):
        self.assertEqual(extract_max_mention_user_ids({
            "elements": [
                {"type": "USER_MENTION", "userId": 5},
                {"type": "MENTION", "user_id": "6"},
                {"type": "USER_MENTION", "userId": True},
                {"type": "USER_MENTION", "userId": 0},
                {"type": "USER_MENTION", "userId": "not-a-number"},
            ],
        }), ["5", "6"])
        self.assertEqual(extract_max_mention_user_ids(max_message(text="@Bob")), [])

    def test_add_matrix_mentions_sets_standard_field_and_empty_list(self):
        content = TextMessageEventContent(msgtype=MessageType.TEXT, body="Привет")
        add_matrix_mentions(content, ["@bob:test", "@alice:test", "@bob:test"])
        self.assertEqual(
            content.serialize()[MATRIX_MENTIONS_KEY],
            {"user_ids": ["@bob:test", "@alice:test"]},
        )
        plain = TextMessageEventContent(msgtype=MessageType.TEXT, body="Привет @Bob")
        add_matrix_mentions(plain, [])
        self.assertEqual(
            plain.serialize()[MATRIX_MENTIONS_KEY], {"user_ids": []},
        )

    async def test_own_max_user_id_supports_profile_shapes(self):
        self.assertEqual(
            await own_max_user_id(NS(get_me=AsyncMock(return_value=NS(contact=NS(id=1))))),
            "1",
        )
        self.assertEqual(
            await own_max_user_id(NS(get_me=AsyncMock(return_value=NS(id=2)))),
            "2",
        )
        self.assertEqual(
            await own_max_user_id(NS(get_me=AsyncMock(return_value=NS(
                profile=NS(id=3),
            )))),
            "3",
        )
        self.assertIsNone(await own_max_user_id(
            NS(get_me=AsyncMock(side_effect=RuntimeError("offline")))
        ))


class MentionPortalChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Portal.by_chat_id.clear()
        Portal.by_mxid.clear()
        Portal._avatar_locks.clear()
        Portal._reaction_locks.clear()
        Portal._receipt_locks.clear()
        Portal._dm_admin_locks.clear()
        User.by_mxid.clear()
        self.database = Database.create(
            "sqlite::memory:",
            upgrade_table=db.upgrade_table,
            log=TraceLogger("test.mentions.db"),
        )
        await self.database.start()
        db.init(self.database)
        self.row = db.Portal(
            self.database, "42", None, "!group:test", "Test group", False, None,
        )
        await self.row.insert()
        self.portal = Portal(self.row)
        self.bot = self.intent("@maxbot:test")
        self.portal.az = NS(intent=self.bot, bot_mxid=self.bot.mxid)
        self.portal.bridge = NS(config={"bridge.group_messages_via_bot": False})
        self.portal._send_message = AsyncMock(
            side_effect=["$m1", "$m2", "$m3", "$m4"]
        )
        self.portal._owner_admin_checked = True
        self.sender = self.puppet("99", "Sender")
        self.puppets = {"99": self.sender}
        self.puppet_patch = patch.object(
            Puppet,
            "get_by_max_id",
            AsyncMock(side_effect=lambda uid, **kwargs: self.puppets.get(str(uid))),
        )
        self.puppet_patch.start()
        self.alice_client = self.client_for(1)
        self.alice_client.get_user_info.return_value = NS(names=[NS(name="Sender")])
        self.alice = NS(
            mxid="@alice:test",
            max_client=self.alice_client,
            max_phone="+70000000000",
        )
        self.bob = NS(mxid="@bob:test", max_client=self.client_for(2))
        User.by_mxid.update({"@alice:test": self.alice, "@bob:test": self.bob})
        await db.PortalUser.add("42", "@alice:test")
        await db.PortalUser.add("42", "@bob:test")
        self.image = DownloadedMaxMedia(
            data=b"\xff\xd8\xffimage",
            filename="photo.jpg",
            mime_type="image/jpeg",
            kind="image",
            width=10,
            height=10,
        )
        self.alice_client.download_attachment.return_value = self.image

    async def asyncTearDown(self):
        self.puppet_patch.stop()
        User.by_mxid.clear()
        await self.database.stop()

    def intent(self, mxid):
        return NS(
            mxid=mxid,
            ensure_joined=AsyncMock(),
            upload_media=AsyncMock(return_value="mxc://test/file"),
            set_room_avatar=AsyncMock(),
            mark_read=AsyncMock(),
        )

    def puppet(self, uid, name):
        return NS(
            max_user_id=uid,
            name=name,
            phone=None,
            avatar_url=None,
            intent=self.intent(f"@max_{uid}:test"),
            update_info=AsyncMock(return_value=set()),
        )

    def client_for(self, uid):
        return NS(
            is_ready=True,
            get_me=AsyncMock(return_value=NS(contact=NS(id=uid))),
            get_user_info=AsyncMock(return_value=NS(name="Sender")),
            download_avatar=AsyncMock(),
            download_attachment=AsyncMock(),
        )

    async def send_group(self, message):
        chat = NS(
            is_dialog=False, title="Test group", participants={1: 0, 2: 0, 99: 0},
        )
        await self.portal.handle_max_message(self.alice, message, chat_info=chat)

    def sent_content(self, index=0):
        return self.portal._send_message.await_args_list[index].args[1].serialize()

    async def test_group_mention_pings_exactly_the_mentioned_matrix_user(self):
        await self.send_group(max_message(
            text="@Bob привет", elements=[mention_element(2)],
        ))
        self.portal._send_message.assert_awaited_once()
        data = self.sent_content()
        self.assertEqual(data["body"], "@Bob привет")
        self.assertEqual(data[MATRIX_MENTIONS_KEY], {"user_ids": ["@bob:test"]})

    async def test_unmarked_at_name_gets_empty_intentional_mentions(self):
        await self.send_group(max_message(text="Привет @Bob, это просто текст"))
        self.assertEqual(
            self.sent_content()[MATRIX_MENTIONS_KEY], {"user_ids": []},
        )

    async def test_multiple_mentioned_bridge_accounts_are_all_included(self):
        await self.send_group(max_message(
            text="@Alice @Bob привет",
            elements=[mention_element(1), mention_element(2)],
        ))
        self.assertEqual(
            set(self.sent_content()[MATRIX_MENTIONS_KEY]["user_ids"]),
            {"@alice:test", "@bob:test"},
        )

    async def test_unrelated_or_unavailable_account_does_not_break_message(self):
        self.bob.max_client = NS(
            is_ready=False,
            get_me=AsyncMock(side_effect=RuntimeError("offline")),
        )
        await self.send_group(max_message(
            text="@Unknown привет", elements=[mention_element(999)],
        ))
        self.assertEqual(
            self.sent_content()[MATRIX_MENTIONS_KEY], {"user_ids": []},
        )
        self.portal._send_message.assert_awaited_once()

    async def test_media_only_message_puts_mentions_on_first_media_event(self):
        await self.send_group(max_message(
            text="", elements=[mention_element(2)], attaches=[NS()],
        ))
        self.portal._send_message.assert_awaited_once()
        data = self.sent_content()
        self.assertEqual(data["msgtype"], "m.image")
        self.assertEqual(data[MATRIX_MENTIONS_KEY], {"user_ids": ["@bob:test"]})

    async def test_caption_and_attachments_do_not_duplicate_mentions(self):
        await self.send_group(max_message(
            text="@Bob смотри",
            elements=[mention_element(2)],
            attaches=[NS(), NS()],
        ))
        self.assertEqual(self.portal._send_message.await_count, 3)
        first = self.sent_content(0)
        self.assertEqual(first[MATRIX_MENTIONS_KEY], {"user_ids": ["@bob:test"]})
        self.assertNotIn(MATRIX_MENTIONS_KEY, self.sent_content(1))
        self.assertNotIn(MATRIX_MENTIONS_KEY, self.sent_content(2))

    async def test_direct_mention_maps_owner_max_id_to_matrix_receiver(self):
        row = db.Portal(
            self.database, "77", "@alice:test", "!dm:test", "Contact", True, "99",
        )
        await row.insert()
        portal = Portal(row)
        portal.az = self.portal.az
        portal.bridge = self.portal.bridge
        portal._send_message = AsyncMock(return_value="$dm")
        portal._owner_admin_checked = True
        message = Message.model_validate({
            "id": 201,
            "chatId": 77,
            "sender": 99,
            "time": 2000,
            "type": "MESSAGE",
            "text": "@Alice привет",
            "elements": [mention_element(1)],
        })
        await portal.handle_max_message(
            self.alice, message,
            chat_info=NS(is_dialog=True, participants={1: 0, 99: 0}),
        )
        content = portal._send_message.await_args.args[1].serialize()
        self.assertEqual(content[MATRIX_MENTIONS_KEY], {"user_ids": ["@alice:test"]})

        portal._send_message = AsyncMock(return_value="$dm2")
        other = Message.model_validate({
            "id": 202,
            "chatId": 77,
            "sender": 99,
            "time": 2100,
            "type": "MESSAGE",
            "text": "@Contact привет",
            "elements": [mention_element(99)],
        })
        await portal.handle_max_message(
            self.alice, other,
            chat_info=NS(is_dialog=True, participants={1: 0, 99: 0}),
        )
        content = portal._send_message.await_args.args[1].serialize()
        self.assertEqual(content[MATRIX_MENTIONS_KEY], {"user_ids": []})


if __name__ == "__main__":
    unittest.main(verbosity=2)
