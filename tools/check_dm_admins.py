"""Offline regressions for Matrix owner admin rights in direct chat rooms."""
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

from mautrix.types import PowerLevelStateEventContent
from mautrix.util.async_db import Database
from mautrix.util.logging import TraceLogger

from mautrix_max import db
from mautrix_max.portal import Portal
from mautrix_max.puppet import Puppet


class DirectOwnerAdminChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Portal.by_chat_id.clear()
        Portal.by_mxid.clear()
        Portal._avatar_locks.clear()
        Portal._reaction_locks.clear()
        Portal._receipt_locks.clear()
        Portal._dm_admin_locks.clear()
        self.database = Database.create(
            "sqlite::memory:",
            upgrade_table=db.upgrade_table,
            log=TraceLogger("test.dm_admins.db"),
        )
        await self.database.start()
        db.init(self.database)
        self.row = db.Portal(
            self.database, "42", "@alice:test", "!room:test", "Bob", True, "99",
        )
        await self.row.insert()
        self.portal = Portal(self.row)
        self.bot = NS(mxid="@maxbot:test")
        self.portal.az = NS(intent=self.bot, bot_mxid=self.bot.mxid)
        self.portal.bridge = NS(config={"bridge.group_messages_via_bot": False})
        self.owner = "@alice:test"
        self.ghost_mxid = "@max_99:test"
        self.ghost = self.make_puppet("99", "Bob")
        self.puppets = {"99": self.ghost}
        self.puppet_patch = patch.object(
            Puppet,
            "get_by_max_id",
            AsyncMock(side_effect=lambda uid, **kwargs: self.puppets.get(str(uid))),
        )
        self.puppet_patch.start()

    async def asyncTearDown(self):
        self.puppet_patch.stop()
        await self.database.stop()

    def make_puppet(self, uid, name):
        intent = NS(
            mxid=f"@max_{uid}:test",
            create_room=AsyncMock(return_value="!newdm:test"),
            get_power_levels=AsyncMock(),
            set_power_levels=AsyncMock(),
            ensure_joined=AsyncMock(),
            send_state_event=AsyncMock(),
            get_state_event=AsyncMock(
                return_value=NS(avatar_url="mxc://test/avatar", displayname=name)
            ),
            set_room_avatar=AsyncMock(),
            set_room_topic=AsyncMock(),
            set_room_name=AsyncMock(),
        )
        return NS(
            max_user_id=uid,
            name=name,
            phone=None,
            avatar_url=None,
            intent=intent,
            update_info=AsyncMock(return_value=set()),
        )

    def levels(self, **users):
        return PowerLevelStateEventContent(users=users)

    async def test_new_dm_creation_gives_invited_matrix_owner_admin_power(self):
        self.portal.mxid = None
        self.portal.remote_user_id = None
        self.row.mxid = None
        self.row.remote_user_id = None
        levels = self.levels(**{self.ghost_mxid: 100, self.owner: 0})
        self.ghost.intent.get_power_levels.return_value = levels
        self.portal.sync_dm_contact_topic = AsyncMock()
        self.portal.sync_dm_contact_avatar = AsyncMock()
        source = NS(mxid=self.owner, max_client=NS())

        room_id = await self.portal.create_matrix_room(
            source,
            dm_puppet=self.ghost,
            chat_info=NS(is_dialog=True),
        )

        self.assertEqual(room_id, "!newdm:test")
        self.ghost.intent.create_room.assert_awaited_once_with(
            name="Bob", invitees=[self.owner], is_direct=True,
        )
        self.ghost.intent.get_power_levels.assert_awaited_once_with(
            "!newdm:test", ignore_cache=True, ensure_joined=False,
        )
        self.assertEqual(levels.users[self.owner], 100)
        self.assertEqual(levels.users[self.ghost_mxid], 100)
        self.ghost.intent.set_power_levels.assert_awaited_once_with(
            "!newdm:test", levels,
        )
        self.assertTrue(self.portal._owner_admin_checked)

    async def test_existing_dm_owner_is_promoted_keeping_ghost_as_cocreator(self):
        levels = self.levels(**{self.ghost_mxid: 100, self.owner: 0})
        self.ghost.intent.get_power_levels.return_value = levels
        self.assertTrue(await self.portal.ensure_dm_owner_admin())
        self.assertEqual(levels.users[self.owner], 100)
        self.assertEqual(levels.users[self.ghost_mxid], 100)
        self.ghost.intent.set_power_levels.assert_awaited_once_with(
            "!room:test", levels,
        )
        self.assertTrue(self.portal._owner_admin_checked)
        self.assertFalse(await self.portal.ensure_dm_owner_admin())
        self.assertEqual(self.ghost.intent.get_power_levels.await_count, 1)
        self.assertEqual(self.ghost.intent.set_power_levels.await_count, 1)

    async def test_owner_already_admin_is_not_downgraded_or_written_again(self):
        levels = self.levels(**{self.ghost_mxid: 100, self.owner: 150})
        self.ghost.intent.get_power_levels.return_value = levels
        self.assertFalse(await self.portal.ensure_dm_owner_admin())
        self.assertEqual(levels.users[self.owner], 150)
        self.ghost.intent.set_power_levels.assert_not_awaited()
        self.assertTrue(self.portal._owner_admin_checked)
        self.assertFalse(await self.portal.ensure_dm_owner_admin())
        self.assertEqual(self.ghost.intent.get_power_levels.await_count, 1)

    async def test_room_v12_without_explicit_creator_mapping_is_supported(self):
        levels = self.levels()  # New room versions may omit the creator here.
        self.ghost.intent.get_power_levels.return_value = levels
        self.assertTrue(await self.portal.ensure_dm_owner_admin())
        self.assertEqual(levels.users, {self.owner: 100})
        self.assertNotIn(self.ghost_mxid, levels.users)
        self.ghost.intent.set_power_levels.assert_awaited_once_with(
            "!room:test", levels,
        )

    async def test_transient_power_level_failure_is_retried(self):
        levels = self.levels(**{self.ghost_mxid: 100, self.owner: 0})
        self.ghost.intent.get_power_levels.side_effect = [RuntimeError("offline"), levels]
        with self.assertLogs("mau.portal", level="WARNING") as logs:
            self.assertFalse(await self.portal.ensure_dm_owner_admin())
        self.assertTrue(any("Не удалось выдать права администратора" in line for line in logs.output))
        self.assertFalse(self.portal._owner_admin_checked)
        self.ghost.intent.set_power_levels.assert_not_awaited()
        self.assertTrue(await self.portal.ensure_dm_owner_admin())
        self.assertEqual(self.ghost.intent.get_power_levels.await_count, 2)
        self.ghost.intent.set_power_levels.assert_awaited_once()

    async def test_group_portal_is_not_elevated(self):
        self.portal.is_direct = False
        self.assertFalse(await self.portal.ensure_dm_owner_admin())
        self.ghost.intent.get_power_levels.assert_not_awaited()
        self.ghost.intent.set_power_levels.assert_not_awaited()

    async def test_startup_reconciliation_only_scans_direct_portals_with_rooms(self):
        await db.Portal(
            self.database, "-100", None, "!group:test", "MAX group", False, None,
        ).insert()
        await db.Portal(
            self.database, "43", "@alice:test", None, "Pending Bob", True, "100",
        ).insert()
        rows = await db.Portal.all_direct_with_rooms()
        self.assertEqual([(row.chat_id, row.receiver) for row in rows], [("42", self.owner)])

        levels = self.levels(**{self.ghost_mxid: 100, self.owner: 0})
        self.ghost.intent.get_power_levels.return_value = levels
        lookup = AsyncMock(return_value=self.portal)
        with patch.object(Portal, "get_by_chat_id", lookup):
            checked, granted = await Portal.ensure_all_dm_admins()
        self.assertEqual((checked, granted), (1, 1))
        lookup.assert_awaited_once_with("42", self.owner, create=False, is_direct=True)
        self.assertEqual(levels.users[self.owner], 100)
        self.ghost.intent.set_power_levels.assert_awaited_once_with(
            "!room:test", levels,
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)
