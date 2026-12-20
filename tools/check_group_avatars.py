"""Offline regressions for MAX group/channel avatar synchronization."""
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

from mautrix.util.async_db import Database
from mautrix.util.async_db import UpgradeTable
from mautrix.util.logging import TraceLogger
from pymax.dispatch.enums import EventType as DispatchEventType
from pymax.dispatch.mapping import EventMapper
from pymax.protocol import Command, InboundFrame, Opcode
from pymax.types.domain.chat import Chat

from mautrix_max import db
from mautrix_max.max_client import DownloadedMaxMedia
from mautrix_max.portal import Portal
from mautrix_max.user import User


def chat_payload(**extra):
    return {
        "id": -100,
        "type": "CHAT",
        "status": "ACTIVE",
        "owner": 1,
        "title": "MAX group",
        **extra,
    }


def chat_update_frame(**extra):
    return InboundFrame(
        cmd=Command.EVENT,
        opcode=Opcode.NOTIF_CHAT,
        seq=1,
        payload={"chat": chat_payload(**extra)},
    )


class GroupAvatarChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Portal.by_chat_id.clear()
        Portal.by_mxid.clear()
        Portal._avatar_locks.clear()
        Portal._reaction_locks.clear()
        Portal._receipt_locks.clear()
        self.database = Database.create(
            "sqlite::memory:",
            upgrade_table=db.upgrade_table,
            log=TraceLogger("test.group_avatars.db"),
        )
        await self.database.start()
        db.init(self.database)
        self.row = db.Portal(
            self.database, "-100", None, "!group:test", "MAX group", False, None,
        )
        await self.row.insert()
        self.portal = Portal(self.row)
        self.bot = NS(
            mxid="@maxbot:test",
            upload_media=AsyncMock(return_value="mxc://test/group-avatar"),
            set_room_avatar=AsyncMock(),
            invite_user=AsyncMock(),
            create_room=AsyncMock(return_value="!newgroup:test"),
        )
        self.portal.az = NS(intent=self.bot, bot_mxid=self.bot.mxid)
        self.portal.bridge = NS(config={"bridge.group_messages_via_bot": False})
        self.media = DownloadedMaxMedia(
            data=b"\x89PNG\r\n\x1a\ngroup-icon",
            filename="group.png",
            mime_type="image/png",
            kind="image",
        )
        self.download = AsyncMock(return_value=self.media)
        self.source = NS(
            mxid="@alice:test",
            max_phone="+70000000000",
            max_client=NS(download_avatar=self.download),
        )

    async def asyncTearDown(self):
        await self.database.stop()

    async def test_group_avatar_is_uploaded_set_persisted_and_not_downloaded_again(self):
        icon_url = "https://i.oneme.ru/i?r=group-icon-one"
        chat = Chat.model_validate(chat_payload(baseRawIconUrl=icon_url))
        self.assertTrue(self.portal.chat_icon_fields_present(chat))
        self.assertTrue(
            await self.portal.sync_group_avatar(self.source, chat, clear_if_missing=True)
        )
        self.download.assert_awaited_once_with(icon_url)
        self.bot.upload_media.assert_awaited_once_with(
            self.media.data,
            mime_type="image/png",
            filename="group.png",
            size=len(self.media.data),
        )
        self.bot.set_room_avatar.assert_awaited_once_with(
            "!group:test", "mxc://test/group-avatar"
        )
        self.assertEqual(self.portal.avatar_url, "mxc://test/group-avatar")
        self.assertTrue(self.portal.avatar_source.startswith("url:"))
        self.assertEqual(
            self.portal.bridge_info["channel"]["avatar_url"],
            "mxc://test/group-avatar",
        )
        stored = await db.Portal.get_by_chat_id("-100", None)
        self.assertEqual(stored.avatar_url, "mxc://test/group-avatar")
        self.assertEqual(stored.avatar_source, self.portal.avatar_source)

        self.assertFalse(
            await self.portal.sync_group_avatar(self.source, chat, clear_if_missing=True)
        )
        restarted = Portal(stored)
        restarted.az = self.portal.az
        restarted.bridge = self.portal.bridge
        self.assertFalse(
            await restarted.sync_group_avatar(self.source, chat, clear_if_missing=True)
        )
        self.assertEqual(self.download.await_count, 1)
        self.assertEqual(self.bot.upload_media.await_count, 1)
        self.assertEqual(self.bot.set_room_avatar.await_count, 1)

    async def test_changed_group_icon_replaces_matrix_avatar(self):
        first = Chat.model_validate(chat_payload(
            baseRawIconUrl="https://i.oneme.ru/i?r=old-group-icon",
        ))
        await self.portal.sync_group_avatar(self.source, first)
        first_source = self.portal.avatar_source

        self.bot.upload_media.return_value = "mxc://test/new-group-avatar"
        self.download.return_value = DownloadedMaxMedia(
            data=b"\x89PNG\r\n\x1a\nnew-group-icon",
            filename="new-group.png",
            mime_type="image/png",
            kind="image",
        )
        second = Chat.model_validate(chat_payload(
            baseRawIconUrl="https://i.oneme.ru/i?r=new-group-icon",
        ))
        self.assertTrue(await self.portal.sync_group_avatar(self.source, second))
        self.download.assert_awaited_with("https://i.oneme.ru/i?r=new-group-icon")
        self.assertEqual(
            self.bot.set_room_avatar.await_args.args,
            ("!group:test", "mxc://test/new-group-avatar"),
        )
        self.assertEqual(self.portal.avatar_url, "mxc://test/new-group-avatar")
        self.assertNotEqual(self.portal.avatar_source, first_source)
        stored = await db.Portal.get_by_chat_id("-100", None)
        self.assertEqual(stored.avatar_url, "mxc://test/new-group-avatar")

    async def test_partial_update_keeps_avatar_but_explicit_removal_clears_it(self):
        initial = Chat.model_validate(chat_payload(
            baseRawIconUrl="https://i.oneme.ru/i?r=present",
        ))
        await self.portal.sync_group_avatar(self.source, initial)
        self.bot.set_room_avatar.reset_mock()

        partial = Chat.model_validate(chat_payload(title="Only title changed"))
        self.assertFalse(self.portal.chat_icon_fields_present(partial))
        self.assertFalse(await self.portal.sync_group_avatar(
            self.source,
            partial,
            clear_if_missing=self.portal.chat_icon_fields_present(partial),
        ))
        self.bot.set_room_avatar.assert_not_awaited()
        self.assertEqual(self.portal.avatar_url, "mxc://test/group-avatar")

        removed = Chat.model_validate(chat_payload(baseRawIconUrl="", baseIconUrl=""))
        self.assertTrue(self.portal.chat_icon_fields_present(removed))
        self.assertTrue(await self.portal.sync_group_avatar(
            self.source,
            removed,
            clear_if_missing=self.portal.chat_icon_fields_present(removed),
        ))
        self.bot.set_room_avatar.assert_awaited_once_with("!group:test", None)
        self.assertIsNone(self.portal.avatar_url)
        self.assertIsNone(self.portal.avatar_source)
        stored = await db.Portal.get_by_chat_id("-100", None)
        self.assertIsNone(stored.avatar_url)
        self.assertIsNone(stored.avatar_source)

    async def test_download_failure_is_nonfatal_and_retries_on_next_sync(self):
        self.download.side_effect = [RuntimeError("icon CDN offline"), self.media]
        chat = Chat.model_validate(chat_payload(
            baseRawIconUrl="https://i.oneme.ru/i?r=retry",
        ))
        with self.assertLogs("mau.portal", level="WARNING") as logs:
            self.assertFalse(await self.portal.sync_group_avatar(self.source, chat))
        self.assertTrue(any("Не удалось синхронизировать аватар MAX-группы" in line for line in logs.output))
        self.bot.upload_media.assert_not_awaited()
        self.bot.set_room_avatar.assert_not_awaited()
        self.assertIsNone(self.portal.avatar_url)
        self.assertTrue(await self.portal.sync_group_avatar(self.source, chat))
        self.assertEqual(self.download.await_count, 2)
        self.assertEqual(self.portal.avatar_url, "mxc://test/group-avatar")

    async def test_direct_portals_do_not_use_group_avatar_sync(self):
        self.portal.is_direct = True
        chat = Chat.model_validate(chat_payload(
            baseRawIconUrl="https://i.oneme.ru/i?r=personal",
        ))
        self.assertFalse(await self.portal.sync_group_avatar(self.source, chat))
        self.download.assert_not_awaited()

    async def test_new_group_room_gets_avatar_during_creation(self):
        self.portal.mxid = None
        self.portal._db_row.mxid = None
        chat = Chat.model_validate(chat_payload(
            title="New MAX group",
            baseRawIconUrl="https://i.oneme.ru/i?r=brand-new",
        ))
        room_id = await self.portal.create_matrix_room(
            self.source, chat_info=chat,
        )
        self.assertEqual(room_id, "!newgroup:test")
        self.bot.create_room.assert_awaited_once()
        self.bot.set_room_avatar.assert_awaited_once_with(
            "!newgroup:test", "mxc://test/group-avatar",
        )
        stored = await db.Portal.get_by_chat_id("-100", None)
        self.assertEqual(stored.avatar_url, "mxc://test/group-avatar")

    async def test_pymax_chat_update_dispatch_reaches_handler_and_updates_avatar(self):
        frame = chat_update_frame(
            title="Renamed MAX group",
            baseRawIconUrl="https://i.oneme.ru/i?r=chat-update-icon",
        )
        fake_app = NS(api=NS(messages=NS(), chats=NS()))
        chat = EventMapper(fake_app).map(DispatchEventType.CHAT_UPDATE, frame)
        self.assertIsInstance(chat, Chat)
        self.assertEqual(chat.base_raw_icon_url, "https://i.oneme.ru/i?r=chat-update-icon")
        self.assertIn("base_raw_icon_url", chat.model_fields_set)

        self.portal.ensure_matrix_user = AsyncMock(return_value=True)
        fake_user = NS(
            mxid="@alice:test",
            max_phone="+70000000000",
            max_client=self.source.max_client,
            _handle_blocked_chat_event=AsyncMock(return_value=False),
            _chat_is_direct=User._chat_is_direct,
            _chat_is_active_member=User._chat_is_active_member,
            _chat_membership_status=User._chat_membership_status,
        )
        lookup = AsyncMock(return_value=self.portal)
        with patch.object(Portal, "get_by_chat_id", lookup):
            await User.handle_max_chat_update(fake_user, chat)
        lookup.assert_awaited_once_with(
            chat_id="-100", receiver="@alice:test", create=True, is_direct=False,
        )
        self.assertEqual(self.portal.name, "Renamed MAX group")
        self.download.assert_awaited_once_with("https://i.oneme.ru/i?r=chat-update-icon")
        self.bot.set_room_avatar.assert_awaited_once_with(
            "!group:test", "mxc://test/group-avatar",
        )
        self.portal.ensure_matrix_user.assert_awaited_once()
        stored = await db.Portal.get_by_chat_id("-100", None)
        self.assertEqual(stored.name, "Renamed MAX group")
        self.assertEqual(stored.avatar_url, "mxc://test/group-avatar")

    async def test_startup_group_sync_backfills_existing_room_avatar(self):
        chat = Chat.model_validate(chat_payload(
            baseRawIconUrl="https://i.oneme.ru/i?r=startup-icon",
        ))
        self.portal.ensure_matrix_user = AsyncMock(return_value=True)
        get_known = AsyncMock(return_value=[chat])
        fake_user = NS(
            mxid="@alice:test",
            max_phone="+70000000000",
            max_client=NS(
                is_ready=True,
                get_known_chats=get_known,
                download_avatar=self.download,
            ),
            _chat_is_direct=User._chat_is_direct,
            _chat_is_active_member=User._chat_is_active_member,
            _chat_membership_status=User._chat_membership_status,
        )
        with patch.object(Portal, "get_by_chat_id", AsyncMock(return_value=self.portal)):
            stats = await User.sync_group_portals(fake_user)
        self.assertEqual(stats["portals"], 1)
        self.assertEqual(stats["associated"], 1)
        get_known.assert_awaited_once_with(refresh=False)
        self.download.assert_awaited_once_with("https://i.oneme.ru/i?r=startup-icon")
        self.assertEqual(self.portal.avatar_url, "mxc://test/group-avatar")

    async def test_partial_chat_update_refreshes_full_chat_to_find_new_icon(self):
        partial = Chat.model_validate(chat_payload(title="Partial title"))
        self.assertFalse(self.portal.chat_icon_fields_present(partial))
        fresh = Chat.model_validate(chat_payload(
            title="Fresh MAX title",
            baseRawIconUrl="https://i.oneme.ru/i?r=fresh-after-partial",
        ))
        get_chat = AsyncMock(return_value=fresh)
        self.portal.ensure_matrix_user = AsyncMock(return_value=True)
        fake_user = NS(
            mxid="@alice:test",
            max_phone="+70000000000",
            max_client=NS(
                download_avatar=self.download,
                get_chat_info=get_chat,
            ),
            _handle_blocked_chat_event=AsyncMock(return_value=False),
            _chat_is_direct=User._chat_is_direct,
            _chat_is_active_member=User._chat_is_active_member,
            _chat_membership_status=User._chat_membership_status,
        )
        with patch.object(Portal, "get_by_chat_id", AsyncMock(return_value=self.portal)):
            await User.handle_max_chat_update(fake_user, partial)
        get_chat.assert_awaited_once_with(-100)
        self.download.assert_awaited_once_with(
            "https://i.oneme.ru/i?r=fresh-after-partial"
        )
        self.assertEqual(self.portal.name, "Fresh MAX title")
        self.assertEqual(self.portal.avatar_url, "mxc://test/group-avatar")
        self.bot.set_room_avatar.assert_awaited_once_with(
            "!group:test", "mxc://test/group-avatar",
        )


class GroupAvatarMigrationChecks(unittest.IsolatedAsyncioTestCase):
    async def test_v11_portal_survives_upgrade_with_empty_avatar_state(self):
        old = UpgradeTable()
        old.upgrades = db.upgrade_table.upgrades[:11]
        database = Database.create(
            "sqlite::memory:",
            upgrade_table=old,
            log=TraceLogger("test.group_avatars.migration"),
        )
        await database.start()
        try:
            await database.execute(
                "INSERT INTO portal "
                "(chat_id, receiver, mxid, name, is_direct, remote_user_id) "
                "VALUES ('-100', NULL, '!group:test', 'MAX group', FALSE, NULL)"
            )
            await db.upgrade_table.upgrade(database)
            db.init(database)
            row = await db.Portal.get_by_chat_id("-100", None)
            self.assertEqual(row.mxid, "!group:test")
            self.assertIsNone(row.avatar_url)
            self.assertIsNone(row.avatar_source)
            self.assertEqual(
                (await database.fetchrow("SELECT version FROM version"))["version"], 13,
            )
            row.avatar_url = "mxc://test/group-avatar"
            row.avatar_source = "url:abc"
            await row.save()
            reloaded = await db.Portal.get_by_chat_id("-100", None)
            self.assertEqual(reloaded.avatar_url, "mxc://test/group-avatar")
            self.assertEqual(reloaded.avatar_source, "url:abc")
        finally:
            await database.stop()


if __name__ == "__main__":
    unittest.main(verbosity=2)
