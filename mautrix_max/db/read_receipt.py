from __future__ import annotations

from typing import ClassVar

from mautrix.util.async_db import Database


class ReadReceipt:
    db: ClassVar[Database]

    @classmethod
    async def get(cls, chat_id, receiver, reader, direction):
        return await cls.db.fetchrow(
            "SELECT mark, mx_event FROM read_receipt "
            "WHERE chat_id=$1 AND receiver=$2 AND reader=$3 AND direction=$4",
            chat_id, str(receiver or ""), reader, direction,
        )

    @classmethod
    async def put(cls, chat_id, receiver, reader, direction, mark, mx_event=None):
        await cls.db.execute(
            "INSERT INTO read_receipt (chat_id, receiver, reader, direction, mark, mx_event) "
            "VALUES ($1, $2, $3, $4, $5, $6) "
            "ON CONFLICT (chat_id, receiver, reader, direction) DO UPDATE SET "
            "mark=excluded.mark, mx_event=excluded.mx_event "
            "WHERE excluded.mark >= read_receipt.mark",
            chat_id, str(receiver or ""), reader, direction, mark, mx_event,
        )

    @classmethod
    async def incoming(cls, chat_id, receiver):
        return await cls.db.fetch(
            "SELECT reader, mark, mx_event FROM read_receipt "
            "WHERE chat_id=$1 AND receiver=$2 AND direction='max'",
            chat_id, str(receiver or ""),
        )

    @classmethod
    async def delete_by_portal(cls, chat_id, receiver):
        await cls.db.execute(
            "DELETE FROM read_receipt WHERE chat_id=$1 AND receiver=$2",
            chat_id, str(receiver or ""),
        )
