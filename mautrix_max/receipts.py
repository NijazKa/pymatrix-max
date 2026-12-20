from __future__ import annotations

import logging

from mautrix.types import EventType, RoomEventFilter

from . import db
from .puppet import Puppet

log = logging.getLogger("mau.max.receipts")


def message_timestamp(message) -> int | None:
    value = getattr(message, "time", None)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else None


class ReceiptBridge:
    async def handle_matrix_read(self, source, event_id) -> None:
        if not self.mxid:
            return
        async with self._receipt_lock:
            target = await db.Message.get_by_mx_event(self.mxid, event_id)
            if target is None:
                # Clients can put the marker on a reaction or a service event.
                # Only walk backwards in Matrix's actual timeline; receipt ts
                # is the time of reading, not the time of the read message.
                try:
                    intent = await self._matrix_download_intent()
                    context = await intent.get_event_context(
                        self.mxid, event_id, limit=40,
                        filter=RoomEventFilter(types=[EventType.ROOM_MESSAGE]),
                    )
                    for event in context.events_before:
                        target = await db.Message.get_by_mx_event(self.mxid, event.event_id)
                        if target is not None:
                            break
                except Exception:
                    log.debug("Cannot resolve Matrix receipt context", exc_info=True)
                if target is None:
                    log.debug("Matrix read receipt has no message mapping: room=%s event=%s", self.mxid, event_id)
                    return
            if target.chat_id != self.chat_id or target.receiver != self.receiver:
                return
            if not target.max_timestamp:
                message = await source.max_client.get_message(int(self.chat_id), target.max_message_id)
                target.max_timestamp = message_timestamp(message)
                if target.max_timestamp:
                    await db.Message.set_timestamp(
                        self.chat_id, self.receiver, target.max_message_id, target.max_timestamp,
                    )
            if not target.max_timestamp:
                log.warning("Cannot resolve MAX read timestamp: chat=%s message=%s", self.chat_id, target.max_message_id)
                return
            previous = await db.ReadReceipt.get(self.chat_id, self.receiver, source.mxid, "matrix")
            if previous and previous["mark"] >= target.max_timestamp:
                return
            await source.max_client.read_message(int(self.chat_id), int(target.max_message_id))
            await db.ReadReceipt.put(
                self.chat_id, self.receiver, source.mxid, "matrix", target.max_timestamp, event_id,
            )
            log.info("Matrix -> MAX read: chat=%s message=%s", self.chat_id, target.max_message_id)

    async def handle_max_read(self, source, event) -> None:
        if event.set_as_unread or event.mark <= 0 or str(event.chat_id) != self.chat_id:
            return
        me = await source.max_client.get_me()
        own_id = getattr(getattr(me, "contact", None), "id", None)
        if own_id is None:
            own_id = getattr(me, "id", None)
        reader = str(event.user_id)
        if own_id is None or reader == str(own_id):
            # Own-account sync and the echo of Matrix->MAX are not receipts
            # from the other person. Never attribute them to the DM contact.
            return
        if self.is_direct:
            if reader != self.remote_user_id:
                return
        elif self._group_messages_via_bot():
            # One bot identity cannot represent individual group readers.
            log.debug("MAX group read receipt skipped in bot relay mode: chat=%s", self.chat_id)
            return
        async with self._receipt_lock:
            previous = await db.ReadReceipt.get(self.chat_id, self.receiver, reader, "max")
            if previous and previous["mark"] > event.mark:
                return
            await db.ReadReceipt.put(
                self.chat_id, self.receiver, reader, "max", event.mark,
                previous["mx_event"] if previous else None,
            )
            if await db.Message.latest_at_mark(self.chat_id, self.receiver, event.mark) is None:
                # Older bridge versions did not store MAX times. Resolve a
                # bounded set of recent mappings from MAX, never guess from IDs.
                for row in await db.Message.recent_without_timestamp(self.chat_id, self.receiver):
                    try:
                        message = await source.max_client.get_message(int(self.chat_id), row["max_message_id"])
                        timestamp = message_timestamp(message)
                        if timestamp:
                            await db.Message.set_timestamp(self.chat_id, self.receiver, row["max_message_id"], timestamp)
                    except Exception:
                        log.debug("Cannot resolve legacy receipt target", exc_info=True)
            await self._flush_max_receipts_locked()

    async def flush_max_receipts(self) -> None:
        # Called after every mapping, including outgoing messages: the read
        # notification can arrive before a send response or a media upload.
        try:
            async with self._receipt_lock:
                await self._flush_max_receipts_locked()
        except Exception:
            log.exception("Failed to flush MAX read receipts: chat=%s", self.chat_id)

    async def _flush_max_receipts_locked(self) -> None:
        if not self.mxid or (not self.is_direct and self._group_messages_via_bot()):
            return
        for state in await db.ReadReceipt.incoming(self.chat_id, self.receiver):
            if self.is_direct and state["reader"] != self.remote_user_id:
                continue
            target = await db.Message.latest_at_mark(self.chat_id, self.receiver, state["mark"])
            if target is None or target.mx_event == state["mx_event"]:
                continue
            puppet = await Puppet.get_by_max_id(state["reader"])
            if puppet is None:
                continue
            if not self.is_direct:
                await puppet.intent.ensure_joined(self.mxid)
            await puppet.intent.mark_read(self.mxid, target.mx_event)
            await db.ReadReceipt.put(
                self.chat_id, self.receiver, state["reader"], "max", state["mark"], target.mx_event,
            )
            log.info("MAX -> Matrix read: chat=%s reader=%s event=%s mark=%s", self.chat_id, state["reader"], target.mx_event, state["mark"])
