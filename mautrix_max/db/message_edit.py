from __future__ import annotations

from dataclasses import dataclass
import time

from mautrix.types import EventID, RoomID, UserID
from mautrix.util.async_db import Database


@dataclass
class MessageEdit:
    """One Matrix edit event processed by the bridge.

    Matrix edit event IDs are unique and retries carry the same ID. Keeping
    them in the database makes forwarding an edit to MAX idempotent across
    appservice retries and bridge restarts.
    """

    db: Database

    mx_event: EventID
    mx_room: RoomID
    target_mx_event: EventID
    chat_id: str
    receiver: UserID | None
    max_message_id: str
    sender_mxid: UserID
    origin: str
    created_at: int = 0

    @staticmethod
    def _receiver_key(receiver: UserID | None) -> str:
        return str(receiver) if receiver else ""

    @classmethod
    def _from_row(cls, row) -> "MessageEdit":
        receiver = row["receiver"] or None
        return cls(
            db=cls.db,
            mx_event=EventID(row["mx_event"]),
            mx_room=RoomID(row["mx_room"]),
            target_mx_event=EventID(row["target_mx_event"]),
            chat_id=row["chat_id"],
            receiver=UserID(receiver) if receiver else None,
            max_message_id=row["max_message_id"],
            sender_mxid=UserID(row["sender_mxid"]),
            origin=row["origin"],
            created_at=row["created_at"],
        )

    @classmethod
    async def get_by_mx_event(
        cls,
        mx_room: RoomID,
        mx_event: EventID,
    ) -> "MessageEdit | None":
        row = await cls.db.fetchrow(
            "SELECT mx_event, mx_room, target_mx_event, chat_id, receiver, "
            "max_message_id, sender_mxid, origin, created_at "
            "FROM message_edit WHERE mx_room=$1 AND mx_event=$2",
            mx_room,
            mx_event,
        )
        return cls._from_row(row) if row else None

    async def insert(self) -> None:
        if not self.created_at:
            self.created_at = time.time_ns()
        await self.db.execute(
            "INSERT INTO message_edit "
            "(mx_event, mx_room, target_mx_event, chat_id, receiver, "
            "max_message_id, sender_mxid, origin, created_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) "
            "ON CONFLICT (mx_event) DO NOTHING",
            self.mx_event,
            self.mx_room,
            self.target_mx_event,
            self.chat_id,
            self._receiver_key(self.receiver),
            self.max_message_id,
            self.sender_mxid,
            self.origin,
            self.created_at,
        )
