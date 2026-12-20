from __future__ import annotations

from dataclasses import dataclass

from mautrix.types import RoomID, UserID
from mautrix.util.async_db import Database


@dataclass
class Portal:
    db: Database

    chat_id: str
    receiver: UserID | None
    mxid: RoomID | None
    name: str | None
    is_direct: bool
    remote_user_id: str | None = None
    avatar_url: str | None = None
    avatar_source: str | None = None

    @classmethod
    async def get_by_chat_id(cls, chat_id: str, receiver: UserID | None) -> "Portal | None":
        row = await cls.db.fetchrow(
            "SELECT chat_id, receiver, mxid, name, is_direct, remote_user_id, "
            "avatar_url, avatar_source "
            "FROM portal WHERE chat_id=$1 AND receiver IS NOT DISTINCT FROM $2",
            chat_id,
            receiver,
        )
        return cls._from_row(row) if row else None

    @classmethod
    async def get_by_mxid(cls, mxid: RoomID) -> "Portal | None":
        row = await cls.db.fetchrow(
            "SELECT chat_id, receiver, mxid, name, is_direct, remote_user_id, "
            "avatar_url, avatar_source "
            "FROM portal WHERE mxid=$1",
            mxid,
        )
        return cls._from_row(row) if row else None

    @classmethod
    async def all_direct_with_rooms(cls) -> list["Portal"]:
        rows = await cls.db.fetch(
            "SELECT chat_id, receiver, mxid, name, is_direct, remote_user_id, "
            "avatar_url, avatar_source "
            "FROM portal "
            "WHERE is_direct=TRUE AND mxid IS NOT NULL "
            "AND receiver IS NOT NULL AND remote_user_id IS NOT NULL"
        )
        return [cls._from_row(row) for row in rows]

    @classmethod
    def _from_row(cls, row) -> "Portal":
        return cls(
            db=cls.db,
            chat_id=row["chat_id"],
            receiver=row["receiver"],
            mxid=row["mxid"],
            name=row["name"],
            is_direct=bool(row["is_direct"]),
            remote_user_id=row["remote_user_id"],
            avatar_url=row["avatar_url"],
            avatar_source=row["avatar_source"],
        )

    async def insert(self) -> None:
        await self.db.execute(
            "INSERT INTO portal "
            "(chat_id, receiver, mxid, name, is_direct, remote_user_id, "
            "avatar_url, avatar_source) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8)",
            self.chat_id,
            self.receiver,
            self.mxid,
            self.name,
            self.is_direct,
            self.remote_user_id,
            self.avatar_url,
            self.avatar_source,
        )

    async def save(self) -> None:
        await self.db.execute(
            "UPDATE portal SET mxid=$3, name=$4, is_direct=$5, remote_user_id=$6, "
            "avatar_url=$7, avatar_source=$8 "
            "WHERE chat_id=$1 AND receiver IS NOT DISTINCT FROM $2",
            self.chat_id,
            self.receiver,
            self.mxid,
            self.name,
            self.is_direct,
            self.remote_user_id,
            self.avatar_url,
            self.avatar_source,
        )

    async def delete(self) -> None:
        await self.db.execute(
            "DELETE FROM portal WHERE chat_id=$1 AND receiver IS NOT DISTINCT FROM $2",
            self.chat_id,
            self.receiver,
        )
