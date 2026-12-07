"""Reaction synchronization for a portal; all entry points share its lock."""
from __future__ import annotations

import logging
from dataclasses import dataclass

from mautrix.types import EventType, ReactionEventContent, RelatesTo, RelationType

from . import db
from .reaction_emoji import codepoints, emoji_key, max_reaction_id

log = logging.getLogger("mau.max.reactions")


@dataclass
class Snapshot:
    counts: dict[str, int] | None
    own: str | None
    own_known: bool

    @classmethod
    def parse(cls, value, *, authoritative: bool = False) -> "Snapshot":
        if value is None:
            return cls(None, None, False)
        fields = getattr(value, "model_fields_set", set())
        counters = getattr(value, "counters", None)
        # MAX represents removal of the final reaction with an explicit empty
        # snapshot: messagesReactions[message_id]={}, or reactionInfo={} in a
        # push. PyMax fills defaults but retains the nested push in model_extra.
        # A push with no reactionInfo at all remains unknown, not empty.
        empty_snapshot = (authoritative and not fields) or (
            (getattr(value, "model_extra", None) or {}).get("reactionInfo") == {}
        )
        # A partial push's default total_count=0 does not mean reactions vanished.
        known = empty_snapshot or (counters is not None and "counters" in fields) or (
            "total_count" in fields and value.total_count == 0
        )
        counts = None
        if known:
            counts = {}
            spellings = {}
            for counter in counters or []:
                emoji = counter.reaction
                count = counter.count
                if emoji and count > 0:
                    key = spellings.setdefault(emoji_key(emoji), emoji)
                    counts[key] = counts.get(key, 0) + count
        own_known = (authoritative and known) or "your_reaction" in fields or counts == {}
        return cls(counts, getattr(value, "your_reaction", None), own_known)


class ReactionBridge:
    async def handle_matrix_reaction(
        self, sender, target_event_id, reaction: str, reaction_event_id,
    ) -> None:
        async with self._reaction_lock:
            if self.is_direct and self.receiver != sender.mxid:
                return
            if not self.mxid or not sender.max_client or not sender.max_client.is_ready:
                return
            if await db.Reaction.get_by_mx_event(self.mxid, reaction_event_id):
                return  # Includes inactive events: replay must not replace a newer reaction.
            target = await db.Message.get_by_mx_event(self.mxid, target_event_id)
            if target is None or target.chat_id != self.chat_id or target.receiver != self.receiver:
                log.info("Matrix reaction skipped: no matching message; chat=%s event=%s target=%s",
                         self.chat_id, reaction_event_id, target_event_id)
                return
            reaction = reaction.strip()
            if not reaction:
                return
            if not self.is_direct and await db.Reaction.is_group_counter(
                self.chat_id, self.receiver, target.max_message_id, self.az.intent.mxid, reaction,
            ):
                # Clicking a Matrix counter creates another reaction with that full
                # key. MAX needs only the emoji, without the displayed total.
                reaction = reaction.rsplit(" ×", 1)[0]
            log.info("Matrix reaction received: chat=%s event=%s target=%s codepoints=%s",
                     self.chat_id, reaction_event_id, target_event_id, codepoints(reaction))
            reaction = max_reaction_id(reaction)
            info = await sender.max_client.add_reaction(
                chat_id=int(self.chat_id), message_id=target.max_message_id,
                reaction=reaction,
            )
            previous = await db.Reaction.get_all_active(
                self.chat_id, self.receiver, target.max_message_id, sender.mxid, "matrix",
            )
            for current in previous:
                # Protect the new MAX reaction from a later redaction of the old event,
                # even if Matrix currently refuses to remove that old event.
                await current.deactivate()
                await self._redact_reaction(self.main_intent, current)
            await self._store_reaction(
                target, reaction_event_id, sender.mxid, reaction, "matrix",
            )
            if self.is_direct:
                primary = await db.Message.get_primary_by_max_id(
                    self.chat_id, self.receiver, target.max_message_id,
                )
                if primary:
                    await self._sync_mirrored(primary, self.az.intent, "max_self", set())
            log.info("Matrix -> MAX reaction: chat=%s message=%s emoji=%s",
                     self.chat_id, target.max_message_id, reaction)
            await self._sync_group_ack(target, info)

    async def handle_matrix_reaction_redaction(
        self, sender, redacted_event_id, redaction_event_id,
    ) -> bool:
        async with self._reaction_lock:
            if not self.mxid:
                return False
            current = await db.Reaction.get_by_mx_event(self.mxid, redacted_event_id)
            if current is None:
                return False
            if current.origin != "matrix":
                await current.deactivate()
                return True  # Removing a mirrored counter must never remove a MAX reaction.
            if current.sender_mxid != sender.mxid:
                return True
            if self.is_direct and self.receiver != sender.mxid:
                return True
            if not current.active:
                return True
            if not sender.max_client or not sender.max_client.is_ready:
                raise RuntimeError("MAX is disconnected; reaction removal was not sent")
            info = await sender.max_client.remove_reaction(
                chat_id=int(self.chat_id), message_id=current.max_message_id,
            )
            await current.deactivate()
            log.info("Matrix -> MAX reaction removed: chat=%s message=%s",
                     self.chat_id, current.max_message_id)
            target = await db.Message.get_primary_by_max_id(
                self.chat_id, self.receiver, current.max_message_id,
            )
            if target:
                await self._sync_group_ack(target, info)
            return True

    async def handle_max_reaction_update(self, source, event, chat_info=None) -> None:
        async with self._reaction_lock:
            if not self.mxid or (self.is_direct and self.receiver != source.mxid):
                return
            message_id = str(getattr(event, "message_id", "") or "")
            target = await db.Message.get_primary_by_max_id(
                self.chat_id, self.receiver, message_id,
            )
            if target is None:
                log.info("MAX reaction skipped: no matching Matrix message; chat=%s message=%s",
                         self.chat_id, message_id)
                return
            # Fetch under the lock: concurrent account pushes can contain old totals.
            info = None
            try:
                data = await source.max_client.get_reactions(
                    chat_id=int(self.chat_id), message_ids=[message_id],
                )
                if data:
                    info = data.get(message_id) or data.get(int(message_id))
            except Exception:
                log.warning("MAX reaction query failed; using push fields: chat=%s message=%s",
                            self.chat_id, message_id, exc_info=True)
            snapshot = Snapshot.parse(info, authoritative=True) if info is not None else Snapshot.parse(event)
            log.info("MAX reaction snapshot: chat=%s message=%s query=%s counters_known=%s own_known=%s own=%s",
                     self.chat_id, message_id, info is not None, snapshot.counts is not None,
                     snapshot.own_known, codepoints(snapshot.own or ""))
            current = None
            if snapshot.own_known:
                current = await db.Reaction.get_active(
                    self.chat_id, self.receiver, message_id, source.mxid, "matrix",
                )
                if current and emoji_key(current.reaction) != emoji_key(snapshot.own):
                    await current.deactivate()
                    if await self._redact_reaction(self.main_intent, current):
                        log.info("MAX -> Matrix reaction removed: chat=%s message=%s event=%s origin=matrix",
                                 self.chat_id, message_id, current.mx_event)
                    current = None
            puppet = None
            if self.is_direct and snapshot.own_known:
                puppet = await self.get_dm_puppet()
                if puppet is not None:
                    try:
                        await self._sync_dm_self(target, puppet, snapshot.own, current)
                    except Exception:
                        log.exception("Cannot mirror own MAX reaction; chat=%s message=%s",
                                      self.chat_id, message_id)
            if snapshot.counts is None:
                return
            if not self.is_direct:
                await self._sync_mirrored(
                    target, self.az.intent, "max_group",
                    {f"{emoji} ×{count}" for emoji, count in snapshot.counts.items()},
                )
                return
            if not snapshot.own_known:
                return  # Cannot identify the DM contact by subtracting an unknown own reaction.
            if puppet is None:
                return
            remote = [emoji for emoji, count in snapshot.counts.items()
                      if count - int(bool(snapshot.own) and emoji_key(emoji) == emoji_key(snapshot.own)) > 0]
            if len(remote) > 1:
                log.warning("Ambiguous DM reaction counters: chat=%s message=%s", self.chat_id, message_id)
                return
            await self._sync_mirrored(target, puppet.intent, "max", set(remote))

    async def _sync_dm_self(self, target, puppet, own: str | None, matrix_mapping) -> None:
        # A native MAX reaction has no event from the real Matrix user. Represent
        # it with the bridge bot, keeping it distinct from the contact's ghost.
        desired = {own} if own and matrix_mapping is None else set()
        existing = await db.Reaction.get_all_active(
            self.chat_id, self.receiver, target.max_message_id, self.az.intent.mxid, "max_self",
        )
        if not desired and not existing:
            return
        await self.az.intent.ensure_joined(self.mxid, bot=puppet.intent)
        await self._sync_mirrored(target, self.az.intent, "max_self", desired)

    async def _sync_group_ack(self, target, info) -> None:
        if self.is_direct:
            return
        snapshot = Snapshot.parse(info, authoritative=True)
        if snapshot.counts is not None:
            # MAX attachments may have several Matrix events; counters consistently
            # belong on the primary event, including when reacting to another part.
            target = await db.Message.get_primary_by_max_id(
                self.chat_id, self.receiver, target.max_message_id,
            )
            if target is None:
                return
            await self._sync_mirrored(
                target, self.az.intent, "max_group",
                {f"{emoji} ×{count}" for emoji, count in snapshot.counts.items()},
            )

    async def _redact_reaction(self, intent, current) -> bool:
        try:
            await intent.redact(self.mxid, current.mx_event, reason="MAX reaction changed")
            return True
        except Exception:
            log.warning("Cannot redact Matrix reaction %s; chat=%s",
                        current.mx_event, self.chat_id, exc_info=True)
            return False

    async def _sync_mirrored(self, target, intent, origin: str, desired: set[str]) -> None:
        current = await db.Reaction.get_all_active(
            self.chat_id, self.receiver, target.max_message_id, intent.mxid, origin,
        )
        existing = set()
        for item in current:
            if item.reaction in desired and item.reaction not in existing:
                existing.add(item.reaction)
                continue
            if not await self._redact_reaction(intent, item):
                return  # Retain mapping to retry; do not duplicate an unremoved counter.
            await item.deactivate()
            log.info("MAX -> Matrix reaction removed: chat=%s message=%s event=%s origin=%s",
                     self.chat_id, target.max_message_id, item.mx_event, origin)
        for emoji in sorted(desired - existing):
            content = ReactionEventContent()
            content.relates_to = RelatesTo(
                rel_type=RelationType.ANNOTATION, event_id=target.mx_event, key=emoji,
            )
            event_id = await self._send_message(intent, content, EventType.REACTION)
            await self._store_reaction(target, event_id, intent.mxid, emoji, origin)
            log.info("MAX -> Matrix reaction: chat=%s message=%s key=%s",
                     self.chat_id, target.max_message_id, emoji)

    async def _store_reaction(self, target, event_id, sender_id, emoji, origin) -> None:
        await db.Reaction(
            db=db.Reaction.db, mx_event=event_id, mx_room=self.mxid,
            target_mx_event=target.mx_event, chat_id=self.chat_id, receiver=self.receiver,
            max_message_id=target.max_message_id, sender_mxid=sender_id,
            reaction=emoji, origin=origin, active=True,
        ).insert()
