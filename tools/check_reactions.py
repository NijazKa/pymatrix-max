"""Offline reaction regressions using real portal logic, PyMax models and SQLite.

Matrix and MAX transports are mocked; no accounts or network requests are used.
"""
from __future__ import annotations

import asyncio
import sys
import tempfile
import types
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
if sys.platform == "win32":
    # mautrix's optional Unix manhole imports pwd; these tests never use it.
    sys.modules.setdefault("pwd", types.ModuleType("pwd"))

from mautrix.types import EventType, ReactionEvent
from mautrix.util.async_db import Database
from mautrix.util.logging import TraceLogger
from pymax.types.domain.message import ReactionInfo
from pymax.types.events.reaction import ReactionUpdateEvent
from pymax.api.messages.service import MessageService
from pymax.exceptions import ApiError
from pymax.protocol import Command, InboundFrame, Opcode

from mautrix_max import db
from mautrix_max.portal import Portal
from mautrix_max.matrix import MatrixHandler
from mautrix_max.max_client import MaxClientWrapper
from mautrix_max.reaction_emoji import codepoints, max_reaction_id
from mautrix_max.reactions import Snapshot


def info(counts=None, own=None):
    counts = counts or {}
    return ReactionInfo.model_validate({
        "counters": [{"reaction": k, "count": v} for k, v in counts.items()],
        "totalCount": sum(counts.values()), "yourReaction": own,
    })


class SnapshotChecks(unittest.TestCase):
    def test_explicit_empty_push_and_query_are_zero_snapshots(self):
        query = ReactionInfo.model_validate({})
        snapshot = Snapshot.parse(query, authoritative=True)
        self.assertEqual(snapshot.counts, {})
        self.assertTrue(snapshot.own_known)
        push = ReactionUpdateEvent.model_validate({"chatId": 42, "messageId": 100, "reactionInfo": {}})
        snapshot = Snapshot.parse(push)
        self.assertEqual(snapshot.counts, {})
        self.assertTrue(snapshot.own_known)
        self.assertIsNone(snapshot.own)

    def test_wire_ids_normalize_presentation_without_changing_other_reactions(self):
        for original, expected in (("👍", "👍"), ("👍\ufe0f", "👍"), ("👍\ufe0e", "👍"),
                                   ("❤", "❤️"), ("❤\ufe0e", "❤️"), ("❤️", "❤️"),
                                   ("🔥\ufe0f", "🔥"), ("👍🏻", "👍🏻"), ("🤔", "🤔")):
            self.assertEqual(max_reaction_id(original), expected)
        self.assertEqual(codepoints("👍\ufe0f"), "U+1F44D U+FE0F")

    def test_partial_event_does_not_clear(self):
        snapshot = Snapshot.parse(ReactionUpdateEvent(chat_id=42, message_id=100))
        self.assertIsNone(snapshot.counts)
        self.assertFalse(snapshot.own_known)

    def test_zero_total_is_explicit_removal(self):
        value = ReactionUpdateEvent.model_validate({"chatId": 42, "messageId": 100, "totalCount": 0})
        self.assertEqual(Snapshot.parse(value).counts, {})

    def test_nested_info_and_presentation_selectors(self):
        event = ReactionUpdateEvent.model_validate({"chatId": 42, "messageId": 100,
            "reactionInfo": {"counters": [{"reaction": "❤", "count": 1},
                                          {"reaction": "❤️", "count": 2}]}})
        self.assertEqual(Snapshot.parse(event).counts, {"❤": 3})


class ReactionChecks(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        Portal._reaction_locks.clear()
        self.database = Database.create("sqlite::memory:", upgrade_table=db.upgrade_table,
                                        log=TraceLogger("test.reactions.db"))
        await self.database.start()
        db.init(self.database)
        self.events = []
        self.counter = 0
        self.bot = self.make_intent("@maxbot:test")
        self.remote = self.make_intent("@max_99:test")
        self.portal = Portal(db.Portal(self.database, "42", None, "!room:test", "Group", False))
        self.portal.az = SimpleNamespace(intent=self.bot, bot_mxid=self.bot.mxid)
        self.portal.get_dm_puppet = AsyncMock(return_value=SimpleNamespace(mxid=self.remote.mxid, intent=self.remote))
        self.client = SimpleNamespace(is_ready=True, add_reaction=AsyncMock(return_value=None),
            remove_reaction=AsyncMock(return_value=None), get_reactions=AsyncMock(return_value=None))
        self.user = SimpleNamespace(mxid="@alice:test", max_client=self.client)
        await self.store_target()

    def make_intent(self, mxid):
        async def send(room, event_type, content, **kwargs):
            self.counter += 1
            event_id = f"$mirror{self.counter}"
            self.events.append((mxid, event_id, event_type, content.relates_to.key))
            self.assertEqual(room, "!room:test")
            self.assertEqual(content.relates_to.event_id, "$message")
            return event_id
        return SimpleNamespace(mxid=mxid, api=SimpleNamespace(is_real_user=False),
            send_message_event=AsyncMock(side_effect=send), redact=AsyncMock(),
            ensure_joined=AsyncMock(), send_notice=AsyncMock())

    async def store_target(self):
        await db.Message(self.database, "42", self.portal.receiver, "100", "!room:test",
                         "$message", is_primary=True).insert()

    async def asyncTearDown(self):
        await self.database.stop()

    async def active(self, origin="max_group", sender=None):
        return await db.Reaction.get_all_active("42", self.portal.receiver, "100",
                                                sender or self.bot.mxid, origin)

    async def push(self, value=None, event=None):
        self.client.get_reactions.return_value = {"100": value} if value is not None else None
        await self.portal.handle_max_reaction_update(
            self.user, event or ReactionUpdateEvent(chat_id=42, message_id=100))

    async def outgoing(self, emoji="👍", event="$own1"):
        await self.portal.handle_matrix_reaction(self.user, "$message", emoji, event)

    async def test_group_multiple_counts_update_and_remove(self):
        await self.push(info({"👍": 3, "❤️": 2}))
        self.assertEqual({r.reaction for r in await self.active()}, {"👍 ×3", "❤️ ×2"})
        self.assertTrue(all(e[0] == self.bot.mxid and e[2] == EventType.REACTION for e in self.events))
        await self.push(info({"👍": 1}))
        self.assertEqual({r.reaction for r in await self.active()}, {"👍 ×1"})
        self.assertEqual(self.bot.redact.await_count, 2)
        await self.push(info())
        self.assertEqual(await self.active(), [])

    async def test_concurrent_group_accounts_and_restart_do_not_duplicate(self):
        self.client.get_reactions.return_value = {"100": info({"👍": 3})}
        event = ReactionUpdateEvent(chat_id=42, message_id=100)
        other = SimpleNamespace(mxid="@bob:test", max_client=self.client)
        await asyncio.gather(*(self.portal.handle_max_reaction_update(u, event)
                               for u in (self.user, other, self.user)))
        restarted = Portal(self.portal._db_row)
        restarted.az = self.portal.az
        await restarted.handle_max_reaction_update(self.user, event)
        self.assertEqual(len(self.events), 1)

    async def test_concurrent_portal_instances_share_reaction_lock(self):
        second = Portal(self.portal._db_row)
        second.az = self.portal.az
        self.assertIs(second._reaction_lock, self.portal._reaction_lock)
        self.client.get_reactions.return_value = {"100": info({"👍": 3})}
        event = ReactionUpdateEvent(chat_id=42, message_id=100)
        await asyncio.gather(self.portal.handle_max_reaction_update(self.user, event),
                             second.handle_max_reaction_update(self.user, event))
        self.assertEqual(len(self.events), 1)

    async def test_query_failure_falls_back_to_explicit_push(self):
        self.client.get_reactions.side_effect = RuntimeError("offline query")
        event = ReactionUpdateEvent.model_validate({"chatId": 42, "messageId": 100,
            "counters": [{"reaction": "👍", "count": 4}]})
        with self.assertLogs("mau.max.reactions", level="WARNING"):
            await self.push(event=event)
        self.assertEqual((await self.active())[0].reaction, "👍 ×4")

    async def test_empty_query_and_partial_push_preserve_state(self):
        await self.push(info({"👍": 3}))
        await self.push()
        self.assertEqual((await self.active())[0].reaction, "👍 ×3")
        self.bot.redact.assert_not_awaited()

    async def test_matrix_failure_is_retried_without_duplicate_counters(self):
        await self.push(info({"👍": 3}))
        self.bot.redact.side_effect = RuntimeError("Matrix unavailable")
        with self.assertLogs("mau.max.reactions", level="WARNING"):
            await self.push(info({"👍": 2}))
        self.assertEqual((await self.active())[0].reaction, "👍 ×3")
        self.assertEqual(len(self.events), 1)
        self.bot.redact.side_effect = None
        await self.push(info({"👍": 2}))
        self.assertEqual((await self.active())[0].reaction, "👍 ×2")

    async def test_outgoing_replace_dedup_and_stale_redaction(self):
        await self.outgoing()
        await self.outgoing("❤️", "$own2")
        await self.outgoing()  # Replayed inactive old event.
        self.assertEqual(self.client.add_reaction.await_count, 2)
        self.bot.redact.assert_awaited_once()
        await self.portal.handle_matrix_reaction_redaction(self.user, "$own1", "$redact1")
        self.client.remove_reaction.assert_not_awaited()
        current = await self.active("matrix", self.user.mxid)
        self.assertEqual([r.reaction for r in current], ["❤️"])
        await self.portal.handle_matrix_reaction_redaction(self.user, "$own2", "$redact2")
        self.client.remove_reaction.assert_awaited_once_with(chat_id=42, message_id="100")
        self.assertEqual(await self.active("matrix", self.user.mxid), [])

    async def test_outgoing_failures_keep_previous_state(self):
        await self.outgoing()
        self.client.add_reaction.side_effect = RuntimeError("denied")
        with self.assertRaises(RuntimeError):
            await self.outgoing("❤️", "$own2")
        self.assertEqual((await self.active("matrix", self.user.mxid))[0].reaction, "👍")
        self.client.remove_reaction.side_effect = RuntimeError("offline")
        with self.assertRaises(RuntimeError):
            await self.portal.handle_matrix_reaction_redaction(self.user, "$own1", "$redact")
        self.assertTrue((await db.Reaction.get_by_mx_event("!room:test", "$own1")).active)

    async def test_group_ack_updates_counters_immediately(self):
        self.client.add_reaction.return_value = info({"👍": 4}, "👍")
        await self.outgoing()
        self.assertEqual((await self.active())[0].reaction, "👍 ×4")
        self.client.remove_reaction.return_value = info({"👍": 3})
        await self.portal.handle_matrix_reaction_redaction(self.user, "$own1", "$redact")
        self.assertEqual((await self.active())[0].reaction, "👍 ×3")

    async def test_clicking_current_or_cached_counter_sends_only_emoji(self):
        await self.push(info({"👍": 3}))
        await self.push(info({"👍": 4}))
        await self.outgoing("👍 ×3")
        self.client.add_reaction.assert_awaited_once_with(chat_id=42, message_id="100", reaction="👍")
        await self.outgoing("👍 ×4", "$own2")
        self.assertEqual(self.client.add_reaction.await_args.kwargs["reaction"], "👍")

    async def test_reaction_to_secondary_attachment_keeps_counter_on_primary(self):
        await db.Message(self.database, "42", None, "100", "!room:test", "$attachment").insert()
        self.client.add_reaction.return_value = info({"👍": 2}, "👍")
        await self.portal.handle_matrix_reaction(self.user, "$attachment", "👍", "$own1")
        self.assertEqual((await self.active())[0].target_mx_event, "$message")

    async def test_disconnected_redaction_keeps_mapping_for_reconciliation(self):
        await self.outgoing()
        self.client.is_ready = False
        with self.assertRaises(RuntimeError):
            await self.portal.handle_matrix_reaction_redaction(self.user, "$own1", "$redact")
        self.assertTrue((await db.Reaction.get_by_mx_event("!room:test", "$own1")).active)
        self.client.remove_reaction.assert_not_awaited()

    async def test_other_user_cannot_remove_own_matrix_reaction(self):
        await self.outgoing()
        other = SimpleNamespace(mxid="@bob:test", max_client=self.client)
        await self.portal.handle_matrix_reaction_redaction(other, "$own1", "$redact")
        self.client.remove_reaction.assert_not_awaited()

    async def test_redacting_mirrored_counter_never_changes_max(self):
        await self.push(info({"👍": 3}))
        current = (await self.active())[0]
        await self.portal.handle_matrix_reaction_redaction(self.user, current.mx_event, "$redact")
        self.client.remove_reaction.assert_not_awaited()
        await self.push(info({"👍": 3}))
        self.assertEqual(len(self.events), 2)

    async def test_native_max_change_retires_own_matrix_event(self):
        await self.outgoing()
        await self.push(info({"❤️": 1}, "❤️"))
        self.assertFalse((await db.Reaction.get_by_mx_event("!room:test", "$own1")).active)
        self.bot.redact.assert_awaited_once()
        await self.portal.handle_matrix_reaction_redaction(self.user, "$own1", "$redact")
        self.client.remove_reaction.assert_not_awaited()

    async def make_dm(self):
        self.portal.is_direct = True
        self.portal.receiver = self.user.mxid
        self.portal.remote_user_id = "99"
        await self.store_target()

    async def test_dm_subtracts_own_and_replaces_contact_reaction(self):
        await self.make_dm()
        await self.push(info({"👍": 2}, "👍"))
        self.assertEqual((await self.active("max", self.remote.mxid))[0].reaction, "👍")
        await self.push(info({"👍": 1, "❤️": 1}, "👍"))
        self.assertEqual((await self.active("max", self.remote.mxid))[0].reaction, "❤️")
        self.remote.redact.assert_awaited_once()
        await self.push(info({"👍": 1}, "👍"))
        self.assertEqual(await self.active("max", self.remote.mxid), [])

    async def test_dm_unknown_own_is_not_attributed_to_contact(self):
        await self.make_dm()
        event = ReactionUpdateEvent.model_validate({"chatId": 42, "messageId": 100,
            "counters": [{"reaction": "👍", "count": 1}]})
        await self.push(event=event)
        self.assertEqual(self.events, [])

    async def test_dm_emoji_presentation_is_equivalent(self):
        await self.make_dm()
        await self.push(info({"❤": 1}, "❤️"))
        self.assertEqual(await self.active("max", self.remote.mxid), [])
        self.assertEqual((await self.active("max_self"))[0].reaction, "❤️")

    async def test_native_own_dm_reaction_add_replace_remove_and_no_duplicate(self):
        await self.make_dm()
        await self.push(info({"👍": 1}, "👍"))
        self.bot.ensure_joined.assert_awaited_with("!room:test", bot=self.remote)
        self.assertEqual((await self.active("max_self"))[0].reaction, "👍")
        self.assertEqual(await self.active("max", self.remote.mxid), [])
        await self.push(info({"👍": 1}, "👍"))
        self.assertEqual(len(self.events), 1)
        await self.push(info({"❤️": 1}, "❤️"))
        self.assertEqual((await self.active("max_self"))[0].reaction, "❤️")
        await self.push(info())
        self.assertEqual(await self.active("max_self"), [])
        self.assertEqual(self.bot.redact.await_count, 2)

    async def test_reported_empty_query_removes_native_own_dm_reaction(self):
        await self.make_dm()
        await self.push(info({"❤️": 1}, "❤️"))
        event = ReactionUpdateEvent.model_validate({"chatId": 42, "messageId": 100, "reactionInfo": {}})
        await self.push(ReactionInfo.model_validate({}), event)
        self.assertEqual(await self.active("max_self"), [])
        self.bot.redact.assert_awaited_once()
        self.client.remove_reaction.assert_not_awaited()

    async def test_reported_empty_query_removes_matrix_origin_dm_reaction(self):
        await self.make_dm()
        await self.outgoing()
        event = ReactionUpdateEvent.model_validate({"chatId": 42, "messageId": 100, "reactionInfo": {}})
        await self.push(ReactionInfo.model_validate({}), event)
        self.assertEqual(await self.active("matrix", self.user.mxid), [])
        self.bot.redact.assert_awaited_once()
        self.client.remove_reaction.assert_not_awaited()

    async def test_empty_query_removes_contact_dm_reaction(self):
        await self.make_dm()
        await self.push(info({"👍": 1}))
        await self.push(ReactionInfo.model_validate({}))
        self.assertEqual(await self.active("max", self.remote.mxid), [])
        self.remote.redact.assert_awaited_once()

    async def test_empty_query_removes_all_group_counters(self):
        await self.push(info({"👍": 3, "❤️": 2}))
        await self.push(ReactionInfo.model_validate({}))
        self.assertEqual(await self.active(), [])
        self.assertEqual(self.bot.redact.await_count, 2)

    async def test_explicit_empty_push_removes_when_query_fails(self):
        await self.make_dm()
        await self.push(info({"👍": 1}, "👍"))
        self.client.get_reactions.side_effect = RuntimeError("query failed")
        event = ReactionUpdateEvent.model_validate({"chatId": 42, "messageId": 100, "reactionInfo": {}})
        with self.assertLogs("mau.max.reactions", level="WARNING"):
            await self.push(event=event)
        self.assertEqual(await self.active("max_self"), [])

    async def test_missing_query_entry_and_partial_push_do_not_remove_dm_reaction(self):
        await self.make_dm()
        await self.push(info({"👍": 1}, "👍"))
        await self.push()
        self.assertEqual((await self.active("max_self"))[0].reaction, "👍")
        self.bot.redact.assert_not_awaited()

    async def test_reported_max_push_is_visible_when_query_has_no_result(self):
        await self.make_dm()
        event = ReactionUpdateEvent.model_validate({
            "chatId": 42, "messageId": 100, "reactionInfo": {
                "counters": [{"reaction": "👍", "count": 1}],
                "yourReaction": "👍", "totalCount": 1,
            },
        })
        await self.push(event=event)
        self.assertEqual((await self.active("max_self"))[0].reaction, "👍")

    async def test_native_own_dm_reaction_without_counts_is_visible(self):
        await self.make_dm()
        event = ReactionUpdateEvent.model_validate({"chatId": 42, "messageId": 100, "yourReaction": "👍"})
        await self.push(event=event)
        self.assertEqual((await self.active("max_self"))[0].reaction, "👍")

    async def test_dm_matrix_origin_is_not_duplicated_by_bot(self):
        await self.make_dm()
        await self.outgoing("👍\ufe0f")
        await self.push(info({"👍": 1}, "👍"))
        self.assertEqual(await self.active("max_self"), [])
        self.assertEqual((await self.active("matrix", self.user.mxid))[0].reaction, "👍")
        self.bot.ensure_joined.assert_not_awaited()

    async def test_dm_matrix_reaction_replaces_native_own_bot_reaction(self):
        await self.make_dm()
        await self.push(info({"👍": 1}, "👍"))
        await self.outgoing("❤️")
        self.assertEqual(await self.active("max_self"), [])
        await self.push(info({"❤️": 1}, "❤️"))
        self.assertEqual(await self.active("max_self"), [])

    async def test_bot_join_failure_does_not_hide_contact_reaction(self):
        await self.make_dm()
        self.bot.ensure_joined.side_effect = RuntimeError("forbidden")
        with self.assertLogs("mau.max.reactions", level="ERROR"):
            await self.push(info({"👍": 1, "❤️": 1}, "👍"))
        self.assertEqual((await self.active("max", self.remote.mxid))[0].reaction, "❤️")
        self.assertEqual(await self.active("max_self"), [])

    async def wire_client(self, invoke):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        wrapper = MaxClientWrapper("+70000000000", directory.name, AsyncMock())
        self.addAsyncCleanup(wrapper.stop)
        app = SimpleNamespace(connection=SimpleNamespace(is_open=True), invoke=AsyncMock(side_effect=invoke))
        app.api = SimpleNamespace(messages=MessageService(app))
        wrapper.client._app = app
        wrapper._ready.set()
        wrapper._task = asyncio.create_task(asyncio.Event().wait())
        self.user.max_client = wrapper
        return app

    async def matrix_event(self, key):
        handler = object.__new__(MatrixHandler)
        handler.log = TraceLogger("test.reactions.matrix")
        handler._get_reaction_context = AsyncMock(return_value=(self.portal, self.user))
        event = ReactionEvent.deserialize({"type": "m.reaction", "room_id": "!room:test",
            "event_id": "$wire", "sender": self.user.mxid, "origin_server_ts": 1,
            "content": {"m.relates_to": {"rel_type": "m.annotation", "event_id": "$message", "key": key}}})
        await handler.handle_event(event)

    async def test_real_matrix_handler_wrapper_and_pymax_build_correct_wire_request(self):
        async def invoke(opcode, payload):
            self.assertEqual(opcode, Opcode.MSG_REACTION)
            self.assertEqual(payload, {"chatId": 42, "messageId": 100,
                                      "reaction": {"reactionType": "EMOJI", "id": "👍"}})
            self.assertIs(type(payload["messageId"]), int)
            return InboundFrame(cmd=Command.RESPONSE, opcode=opcode, seq=1,
                payload={"reactionInfo": {"counters": [{"reaction": "👍", "count": 1}],
                                          "yourReaction": "👍", "totalCount": 1}})
        app = await self.wire_client(invoke)
        await self.matrix_event("👍\ufe0f")
        app.invoke.assert_awaited_once()
        self.assertEqual((await self.active("matrix", self.user.mxid))[0].reaction, "👍")

    async def test_unknown_like_is_reported_in_matrix_without_success_mapping(self):
        async def invoke(opcode, payload):
            raise ApiError(opcode=int(opcode), error="error.message.like.unknown.like")
        await self.wire_client(invoke)
        with self.assertLogs(level="WARNING"):
            await self.matrix_event("👍")
        self.bot.send_notice.assert_awaited_once()
        self.assertIn("error.message.like.unknown.like", self.bot.send_notice.await_args.args[1])
        self.assertEqual(await self.active("matrix", self.user.mxid), [])

    async def test_dm_rejects_another_accounts_reactions(self):
        await self.make_dm()
        other = SimpleNamespace(mxid="@bob:test", max_client=self.client)
        await self.portal.handle_matrix_reaction(other, "$message", "👍", "$other")
        await self.portal.handle_max_reaction_update(other, ReactionUpdateEvent(chat_id=42, message_id=100))
        self.client.add_reaction.assert_not_awaited()
        self.client.get_reactions.assert_not_awaited()

    async def test_unknown_message_is_ignored(self):
        await self.portal.handle_matrix_reaction(self.user, "$missing", "👍", "$other")
        await self.portal.handle_max_reaction_update(self.user, ReactionUpdateEvent(chat_id=42, message_id=999))
        self.client.add_reaction.assert_not_awaited()
        self.client.get_reactions.assert_not_awaited()


if __name__ == "__main__":
    unittest.main(verbosity=2)
