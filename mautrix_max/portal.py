from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import mimetypes
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit
from weakref import WeakValueDictionary

from mautrix.appservice import IntentAPI
from mautrix.bridge import BasePortal
from mautrix.errors.base import IntentError
from mautrix.types import (
    AudioInfo,
    EventID,
    EventType,
    FileInfo,
    ImageInfo,
    MediaMessageEventContent,
    MemberStateEventContent,
    Membership,
    MessageEventContent,
    MessageType,
    RoomID,
    TextMessageEventContent,
    UserID,
    VideoInfo,
)
from pymax import Message as MaxMessage

from . import db as db_module
from .edits import EditBridge
from .puppet import Puppet
from .reactions import ReactionBridge
from .receipts import ReceiptBridge, message_timestamp
from .mentions import add_matrix_mentions, resolve_matrix_mention_users
from .voice import (
    add_matrix_voice_metadata,
    is_matrix_voice,
    matrix_voice_duration_ms,
)

log = logging.getLogger("mau.portal")


def _message_type_value(value) -> str | None:
    if value is None:
        return None
    return str(getattr(value, "value", value))


class Portal(ReceiptBridge, ReactionBridge, EditBridge, BasePortal):
    by_chat_id: dict[tuple[str, str | None], "Portal"] = {}
    by_mxid: dict[RoomID, "Portal"] = {}
    _reaction_locks: WeakValueDictionary = WeakValueDictionary()
    _receipt_locks: WeakValueDictionary = WeakValueDictionary()
    _avatar_locks: WeakValueDictionary = WeakValueDictionary()
    _dm_admin_locks: WeakValueDictionary = WeakValueDictionary()
    _edit_locks: WeakValueDictionary = WeakValueDictionary()

    chat_id: str
    receiver: UserID | None
    mxid: RoomID | None
    name: str | None
    is_direct: bool
    remote_user_id: str | None
    avatar_url: str | None
    avatar_source: str | None
    _db_row: db_module.Portal

    def __init__(self, db_row: db_module.Portal) -> None:
        # Concurrent DB lookups can temporarily construct two instances before
        # either caller observes the portal cache. Serialize them by remote key.
        self._reaction_lock = self._reaction_locks.setdefault(
            (db_row.chat_id, db_row.receiver), asyncio.Lock(),
        )
        self._receipt_lock = self._receipt_locks.setdefault(
            (db_row.chat_id, db_row.receiver), asyncio.Lock(),
        )
        self._avatar_lock = self._avatar_locks.setdefault(
            (db_row.chat_id, db_row.receiver), asyncio.Lock(),
        )
        self._dm_admin_lock = self._dm_admin_locks.setdefault(
            (db_row.chat_id, db_row.receiver), asyncio.Lock(),
        )
        self._edit_lock = self._edit_locks.setdefault(
            (db_row.chat_id, db_row.receiver), asyncio.Lock(),
        )
        self._db_row = db_row
        self.chat_id = db_row.chat_id
        self.receiver = db_row.receiver
        self.mxid = db_row.mxid
        self.name = db_row.name
        self.is_direct = db_row.is_direct
        self.remote_user_id = db_row.remote_user_id
        self.avatar_url = db_row.avatar_url
        self.avatar_source = db_row.avatar_source
        self._owner_admin_checked = False
        self.encrypted = False
        self.relay_user_id = None
        self._relay_user = None
        super().__init__()

    @property
    def main_intent(self) -> IntentAPI:
        if self.is_direct and self.remote_user_id:
            puppet = Puppet.by_max_id.get(self.remote_user_id)
            if puppet is not None:
                return puppet.intent
        return self.az.intent

    @property
    def bridge_info_state_key(self) -> str:
        receiver = self.receiver or "shared"
        return f"net.maunium.max://max/{receiver}/{self.chat_id}"

    @property
    def bridge_info(self) -> dict[str, Any]:
        return {
            "bridgebot": self.az.bot_mxid,
            "creator": self.main_intent.mxid,
            "protocol": {"id": "max", "displayname": "MAX", "avatar_url": None},
            "channel": {
                "id": self.chat_id,
                "displayname": self.name or self.chat_id,
                "avatar_url": self.avatar_url,
            },
        }

    async def save(self) -> None:
        self._db_row.mxid = self.mxid
        self._db_row.name = self.name
        self._db_row.is_direct = self.is_direct
        self._db_row.remote_user_id = self.remote_user_id
        self._db_row.avatar_url = self.avatar_url
        self._db_row.avatar_source = self.avatar_source
        await self._db_row.save()

    async def delete(self) -> None:
        Portal.by_chat_id.pop(
            self._cache_key(self.chat_id, self.receiver, self.is_direct), None
        )
        if self.mxid:
            Portal.by_mxid.pop(self.mxid, None)
        await db_module.Message.delete_by_portal(self.chat_id, self.receiver)
        await db_module.Reaction.delete_by_portal(self.chat_id, self.receiver)
        await db_module.ReadReceipt.delete_by_portal(self.chat_id, self.receiver)
        if not self.is_direct:
            await db_module.PortalUser.delete_by_chat(self.chat_id)
        await self._db_row.delete()

    async def get_dm_puppet(self) -> Puppet | None:
        if not self.remote_user_id:
            return None
        return await Puppet.get_by_max_id(self.remote_user_id, create=False)

    async def ensure_dm_owner_admin(self) -> bool:
        """Give the Matrix owner of this DM admin power in the room.

        The ghost contact creates a DM and therefore starts with power level
        100. The invited Matrix user receives the default power level 0 and
        cannot rename the room or change its avatar. Keep the ghost as creator
        and co-admin, and give the human owner an equal level 100.
        """
        if not self.is_direct or self.mxid is None or not self.receiver:
            return False
        if self._owner_admin_checked:
            return False
        async with self._dm_admin_lock:
            if self._owner_admin_checked:
                return False
            try:
                puppet = await self.get_dm_puppet()
                if puppet is None:
                    log.warning(
                        "Не найден ghost для выдачи прав в личной комнате: room=%s user=%s",
                        self.mxid,
                        self.receiver,
                    )
                    return False
                levels = await puppet.intent.get_power_levels(
                    self.mxid, ignore_cache=True, ensure_joined=False,
                )
                if levels.get_user_level(self.receiver) >= 100:
                    self._owner_admin_checked = True
                    return False
                levels.set_user_level(self.receiver, 100)
                await puppet.intent.set_power_levels(self.mxid, levels)
            except Exception as exc:
                log.warning(
                    "Не удалось выдать права администратора владельцу личной комнаты: "
                    "room=%s user=%s error=%s",
                    self.mxid,
                    self.receiver,
                    type(exc).__name__,
                )
                log.debug("Подробности выдачи прав в DM", exc_info=True)
                return False
            self._owner_admin_checked = True
            log.info(
                "Владелец личной Matrix-комнаты получил права администратора: "
                "room=%s user=%s",
                self.mxid,
                self.receiver,
            )
            return True

    @classmethod
    async def ensure_all_dm_admins(cls) -> tuple[int, int]:
        """Upgrade DM rooms created before the human owner received admin power."""
        rows = await db_module.Portal.all_direct_with_rooms()
        checked = 0
        granted = 0
        for row in rows:
            try:
                portal = await cls.get_by_chat_id(
                    row.chat_id,
                    row.receiver,
                    create=False,
                    is_direct=True,
                )
                if portal is None or portal.mxid is None:
                    continue
                checked += 1
                if await portal.ensure_dm_owner_admin():
                    granted += 1
            except Exception:
                log.exception(
                    "Ошибка проверки прав владельца личной комнаты: chat=%s room=%s",
                    row.chat_id,
                    row.mxid,
                )
        return checked, granted

    async def remember_matrix_user(self, mxid: UserID) -> None:
        """Associate a Matrix/MAX account with this shared group portal."""
        if self.is_direct:
            return
        await db_module.PortalUser.add(self.chat_id, mxid)

    async def forget_matrix_user(self, mxid: UserID) -> bool:
        """Remove a Matrix/MAX account from this shared group portal."""
        if self.is_direct:
            return False
        return await db_module.PortalUser.remove(self.chat_id, mxid)

    async def ensure_matrix_user(
        self,
        mxid: UserID,
        *,
        reason: str = "Доступ к общему MAX-чату",
    ) -> bool:
        """Persist access and invite the Matrix user to an existing room.

        Invitation failures are deliberately non-fatal: an incoming MAX
        message must still be bridged even when Matrix temporarily rejects the
        invite. The association remains in ``portal_user`` and later events or
        startup reconciliation will retry it.
        """
        if self.is_direct:
            return False

        await self.remember_matrix_user(mxid)
        if self.mxid is None:
            return False

        try:
            await self.main_intent.invite_user(
                self.mxid,
                mxid,
                reason=reason,
                check_cache=True,
            )
        except Exception:
            log.warning(
                "Не удалось пригласить Matrix-пользователя в общий MAX portal: "
                "chat=%s room=%s mxid=%s",
                self.chat_id,
                self.mxid,
                mxid,
                exc_info=True,
            )
            return False

        log.debug(
            "Проверено приглашение Matrix-пользователя в MAX portal: "
            "chat=%s room=%s mxid=%s",
            self.chat_id,
            self.mxid,
            mxid,
        )
        return True

    @classmethod
    def _cache_key(
        cls,
        chat_id: str,
        receiver: UserID | None,
        is_direct: bool,
    ) -> tuple[str, str | None]:
        return (chat_id, str(receiver) if is_direct and receiver else None)

    @classmethod
    async def get_by_chat_id(
        cls,
        chat_id: str,
        receiver: UserID | None,
        create: bool = True,
        is_direct: bool = True,
    ) -> "Portal | None":
        effective_receiver = receiver if is_direct else None
        cache_key = cls._cache_key(chat_id, receiver, is_direct)
        if cache_key in cls.by_chat_id:
            return cls.by_chat_id[cache_key]

        row = await db_module.Portal.get_by_chat_id(chat_id, effective_receiver)
        if not row:
            if not create:
                return None
            row = db_module.Portal(
                db=db_module.Portal.db,
                chat_id=chat_id,
                receiver=effective_receiver,
                mxid=None,
                name=None,
                is_direct=is_direct,
                remote_user_id=None,
            )
            await row.insert()

        portal = cls(row)
        cls.by_chat_id[cache_key] = portal
        if portal.mxid:
            cls.by_mxid[portal.mxid] = portal
        return portal

    @classmethod
    async def get_by_mxid(cls, mxid: RoomID) -> "Portal | None":
        if mxid in cls.by_mxid:
            return cls.by_mxid[mxid]
        row = await db_module.Portal.get_by_mxid(mxid)
        if not row:
            return None
        portal = cls(row)
        cls.by_mxid[mxid] = portal
        cls.by_chat_id[cls._cache_key(row.chat_id, row.receiver, row.is_direct)] = portal
        return portal

    def _group_messages_via_bot(self) -> bool:
        """Return whether shared chats should use the bridge bot as sender.

        Individual ghosts are the default: each author's MAX ghost sends the
        event with the author's display name and avatar. Relay mode remains an
        explicit opt-in for deployments that do not want to register ghosts
        for group participants; it prefixes the author's name to the body.
        Direct chats always use their dedicated contact ghost.
        """
        try:
            value = self.bridge.config["bridge.group_messages_via_bot"]
        except Exception:
            return False
        if isinstance(value, bool):
            return value
        if isinstance(value, str):
            return value.strip().lower() in {"1", "true", "yes", "on"}
        return False

    @staticmethod
    def _display_name_from_info(info) -> str | None:
        if info is None:
            return None
        if isinstance(info, dict):
            direct = str(info.get("name") or "").strip()
            if direct:
                return direct
            contact = info.get("contact")
        else:
            name = Puppet.display_name_from_info(info)
            if name:
                return name
            contact = getattr(info, "contact", None)

        if isinstance(contact, dict):
            return str(contact.get("name") or "").strip() or None
        return Puppet.display_name_from_info(contact)

    async def _resolve_group_sender_name(
        self,
        source: "User",
        sender_max_id: str | None,
        chat_info,
    ) -> str:
        """Resolve a group sender name without creating/registering a puppet."""
        if not sender_max_id:
            return self.name or f"MAX {self.chat_id}"

        participants = getattr(chat_info, "participants", None) or {}
        candidates = [participants.get(sender_max_id)]
        try:
            candidates.append(participants.get(int(sender_max_id)))
        except (TypeError, ValueError):
            pass

        for candidate in candidates:
            name = self._display_name_from_info(candidate)
            if name:
                return name

        # Existing local metadata may belong to a real DM. Reading the bridge
        # row directly is safe: unlike Puppet.get_by_max_id(), it does not
        # register a Matrix user.
        try:
            row = await db_module.Puppet.get_by_max_id(sender_max_id)
        except Exception:
            row = None
        if row is not None and row.name:
            return row.name

        try:
            info = await source.max_client.get_user_info(int(sender_max_id))
        except Exception:
            log.debug(
                "Не удалось получить имя участника MAX-группы %s",
                sender_max_id,
                exc_info=True,
            )
        else:
            name = self._display_name_from_info(info)
            if name:
                return name

        return f"MAX {sender_max_id}"

    def _media_max_size(self) -> int:
        try:
            value = self.bridge.config["bridge.media.max_size"]
            return int(value)
        except Exception:
            return 100 * 1024 * 1024

    @staticmethod
    def _chat_is_direct(chat_info, fallback: bool) -> bool:
        # PyMax Chat exposes a reliable boolean property in current versions.
        is_dialog = getattr(chat_info, "is_dialog", None)
        if isinstance(is_dialog, bool):
            return is_dialog

        chat_type = getattr(chat_info, "type", None)
        value = getattr(chat_type, "value", chat_type)
        if value is None:
            return fallback

        normalized = str(value).upper()
        return normalized in {
            "DIALOG",
            "DIRECT",
            "DM",
            "CHATTYPE.DIALOG",
        }

    @staticmethod
    def _placeholder_name(name: str | None) -> bool:
        if not name:
            return True
        lowered = name.lower()
        return lowered.startswith("max_") or lowered.isdigit()

    @staticmethod
    def _dm_contact_topic(puppet: Puppet) -> str | None:
        if not puppet.phone:
            return None
        return f"Телефон MAX: {puppet.phone}"

    async def sync_dm_contact_topic(
        self,
        puppet: Puppet,
        *,
        clear_if_missing: bool = False,
    ) -> bool:
        """Обновить или очистить тему личной комнаты по данным контакта MAX."""
        if not self.is_direct or self.mxid is None:
            return False
        topic = self._dm_contact_topic(puppet)
        if topic is None:
            if not clear_if_missing:
                return False
            topic = ""

        try:
            await puppet.intent.set_room_topic(self.mxid, topic)
        except IntentError:
            log.debug(
                "Ghost %s не может изменить тему комнаты %s; телефон сохранён в БД",
                puppet.intent.mxid,
                self.mxid,
            )
            return False
        return True

    async def sync_dm_contact_avatar(
        self,
        puppet: Puppet,
        *,
        clear_if_missing: bool = False,
    ) -> bool:
        """Синхронизировать аватар ghost и явный аватар личной комнаты.

        Глобальный Matrix-профиль и состояние участника комнаты — разные
        источники данных для клиентов. Кроме того, именованная DM-комната в
        Element использует ``m.room.avatar`` для заголовка. Поэтому после
        загрузки MAX-аватара явно обновляем оба state-события.
        """
        if not self.is_direct or self.mxid is None:
            return False

        desired_avatar = puppet.avatar_url
        if not desired_avatar and not clear_if_missing:
            return False

        desired_name = puppet.name or f"MAX {puppet.max_user_id}"
        changed = False

        # Ensure the room membership profile has the fresh avatar before the
        # next message is sent. Synapse normally propagates global profile
        # changes automatically, but that propagation can race with a command
        # reply or an incoming bridged message.
        current_member_avatar = None
        current_member_name = None
        try:
            member = await puppet.intent.get_state_event(
                self.mxid,
                EventType.ROOM_MEMBER,
                str(puppet.intent.mxid),
            )
            if isinstance(member, dict):
                current_member_avatar = member.get("avatar_url")
                current_member_name = member.get("displayname")
            else:
                current_member_avatar = getattr(member, "avatar_url", None)
                current_member_name = getattr(member, "displayname", None)
        except Exception:
            log.debug(
                "Не удалось прочитать m.room.member для %s в %s",
                puppet.intent.mxid,
                self.mxid,
                exc_info=True,
            )

        if (
            str(current_member_avatar or "") != str(desired_avatar or "")
            or str(current_member_name or "") != desired_name
        ):
            try:
                await puppet.intent.send_state_event(
                    self.mxid,
                    EventType.ROOM_MEMBER,
                    MemberStateEventContent(
                        membership=Membership.JOIN,
                        displayname=desired_name,
                        avatar_url=desired_avatar,
                    ),
                    state_key=str(puppet.intent.mxid),
                )
                changed = True
            except Exception:
                log.warning(
                    "Не удалось обновить room member avatar ghost %s в %s",
                    puppet.intent.mxid,
                    self.mxid,
                    exc_info=True,
                )

        # The portal is created with an explicit room name. Element therefore
        # does not always derive the room header avatar from the other member,
        # so keep m.room.avatar in sync too.
        current_room_avatar = None
        try:
            room_avatar = await puppet.intent.get_state_event(
                self.mxid, EventType.ROOM_AVATAR
            )
            if isinstance(room_avatar, dict):
                current_room_avatar = room_avatar.get("url")
            else:
                current_room_avatar = getattr(room_avatar, "url", None)
        except Exception:
            # A missing m.room.avatar state event is normal for old DM rooms.
            pass

        if str(current_room_avatar or "") != str(desired_avatar or ""):
            try:
                await puppet.intent.set_room_avatar(self.mxid, desired_avatar)
                changed = True
            except IntentError:
                log.debug(
                    "Ghost %s не может изменить аватар комнаты %s",
                    puppet.intent.mxid,
                    self.mxid,
                )
            except Exception:
                log.warning(
                    "Не удалось обновить аватар личной комнаты %s",
                    self.mxid,
                    exc_info=True,
                )

        if changed:
            log.info(
                "Аватар личной Matrix-комнаты синхронизирован: room=%s "
                "user=%s avatar=%s",
                self.mxid,
                puppet.intent.mxid,
                desired_avatar,
            )
        return changed

    _GROUP_ICON_FIELD_NAMES = {
        "base_raw_icon_url",
        "base_icon_url",
        "icon_url",
        "icon",
    }
    _GROUP_ICON_JSON_KEYS = {
        "baseRawIconUrl",
        "base_raw_icon_url",
        "baseIconUrl",
        "base_icon_url",
        "iconUrl",
        "icon_url",
        "icon",
    }

    @classmethod
    def chat_icon_fields_present(cls, chat_info) -> bool:
        """Whether this chat payload explicitly carries group icon fields.

        Partial chat updates must not erase an existing room avatar just
        because the icon was not included. Real PyMax ``Chat`` objects expose
        the set of fields received from MAX.
        """
        if chat_info is None:
            return False
        if isinstance(chat_info, dict):
            return any(key in chat_info for key in cls._GROUP_ICON_JSON_KEYS)
        fields = getattr(chat_info, "model_fields_set", None)
        if isinstance(fields, (set, frozenset)):
            return bool(fields & cls._GROUP_ICON_FIELD_NAMES)
        # Test doubles and older simple objects are treated as full snapshots.
        return True

    @staticmethod
    def _group_icon_remote_candidates(chat_info) -> list[tuple[str, str]]:
        raw_values: list[str] = []
        for key in (
            "base_raw_icon_url",
            "baseRawIconUrl",
            "base_icon_url",
            "baseIconUrl",
            "icon_url",
            "iconUrl",
        ):
            value = Portal._info_value(chat_info, key, None)
            if isinstance(value, str) and value.strip():
                raw_values.append(value.strip())

        icon = Portal._info_value(chat_info, "icon", None)
        icon_url = (
            icon.get("url") if isinstance(icon, dict)
            else getattr(icon, "url", None)
        )
        if isinstance(icon, str):
            icon_url = icon
        if isinstance(icon_url, str) and icon_url.strip():
            raw_values.append(icon_url.strip())

        candidates: list[tuple[str, str]] = []
        seen: set[str] = set()
        for raw_url in raw_values:
            url = "https:" + raw_url if raw_url.startswith("//") else raw_url
            parsed = urlsplit(url)
            if parsed.scheme.lower() not in {"http", "https"} or not parsed.hostname:
                continue
            normalized = urlunsplit((
                parsed.scheme.lower(),
                parsed.netloc.lower(),
                parsed.path,
                parsed.query,
                "",
            ))
            if normalized in seen:
                continue
            seen.add(normalized)
            digest = hashlib.sha256(normalized.encode("utf-8")).hexdigest()[:32]
            candidates.append((normalized, f"url:{digest}"))
        return candidates

    async def sync_group_avatar(
        self,
        source: "User",
        chat_info,
        *,
        clear_if_missing: bool = False,
    ) -> bool:
        """Download the MAX group/channel icon and set Matrix ``m.room.avatar``.

        The stored URL fingerprint makes the operation idempotent across bridge
        restarts and across different Matrix accounts sharing one group portal.
        """
        if self.is_direct or self.mxid is None:
            return False
        async with self._avatar_lock:
            candidates = self._group_icon_remote_candidates(chat_info)
            if not candidates:
                if not clear_if_missing or not (self.avatar_url or self.avatar_source):
                    return False
                try:
                    await self.main_intent.set_room_avatar(self.mxid, None)
                    self.avatar_url = None
                    self.avatar_source = None
                    await self.save()
                except Exception as exc:
                    log.warning(
                        "Не удалось очистить аватар MAX-группы: room=%s chat=%s error=%s",
                        self.mxid,
                        self.chat_id,
                        type(exc).__name__,
                    )
                    log.debug("Подробности очистки аватара группы", exc_info=True)
                    return False
                log.info(
                    "Аватар MAX-группы очищен: room=%s chat=%s",
                    self.mxid,
                    self.chat_id,
                )
                return True

            if self.avatar_url and any(
                self.avatar_source == fingerprint
                for _, fingerprint in candidates
            ):
                return False

            for remote_url, fingerprint in candidates:
                try:
                    media = await source.max_client.download_avatar(remote_url)
                    if media is None:
                        raise ValueError("MAX group icon download returned no data")
                    mime_type = str(getattr(media, "mime_type", "") or "").lower()
                    if not mime_type.startswith("image/"):
                        raise ValueError(
                            f"MAX group icon has unsupported MIME type {mime_type!r}"
                        )
                    data = getattr(media, "data", None)
                    if not isinstance(data, bytes) or not data:
                        raise ValueError("MAX group icon download returned empty data")
                    filename = str(
                        getattr(media, "filename", None)
                        or f"max_group_avatar_{self.chat_id}"
                    )
                    mxc = await self.main_intent.upload_media(
                        data,
                        mime_type=mime_type,
                        filename=filename,
                        size=len(data),
                    )
                    await self.main_intent.set_room_avatar(self.mxid, mxc)
                    self.avatar_url = str(mxc)
                    self.avatar_source = fingerprint
                    await self.save()
                except Exception as exc:
                    log.warning(
                        "Не удалось синхронизировать аватар MAX-группы: "
                        "room=%s chat=%s error=%s",
                        self.mxid,
                        self.chat_id,
                        type(exc).__name__,
                    )
                    log.debug("Подробности загрузки аватара группы", exc_info=True)
                    continue
                log.info(
                    "Аватар MAX-группы синхронизирован: room=%s chat=%s avatar=%s",
                    self.mxid,
                    self.chat_id,
                    mxc,
                )
                return True
            return False

    async def _resolve_direct_puppet(
        self,
        source: "User",
        puppet: Puppet | None,
        chat_info,
    ) -> tuple[Puppet | None, set[str]]:
        """Найти ghost собеседника и вернуть изменения его профиля."""
        if self.remote_user_id:
            return await Puppet.get_by_max_id(self.remote_user_id), set()

        remote_user_id: str | None = None
        changes: set[str] = set()

        own_user_id: str | None = None
        try:
            me = await source.max_client.get_me()
            contact = getattr(me, "contact", None)
            raw_own_id = getattr(contact, "id", None)
            if raw_own_id is None:
                raw_own_id = getattr(me, "id", None)
            if raw_own_id is not None:
                own_user_id = str(raw_own_id)
        except Exception:
            log.debug(
                "Не удалось определить собственный MAX user ID для %s",
                source.mxid,
                exc_info=True,
            )

        if puppet is not None and puppet.max_user_id != own_user_id:
            remote_user_id = puppet.max_user_id

        if not remote_user_id:
            participants = getattr(chat_info, "participants", None) or {}
            participant_ids = [str(value) for value in participants.keys()]
            for participant_id in participant_ids:
                if participant_id != own_user_id:
                    remote_user_id = participant_id
                    break

        if not remote_user_id:
            return None, changes

        puppet = await Puppet.get_by_max_id(remote_user_id)
        if puppet is None:
            return None, changes

        self.remote_user_id = puppet.max_user_id

        try:
            user_info = await source.max_client.get_user_info(int(remote_user_id))
            changes |= await puppet.update_info(
                user_info, avatar_loader=source.max_client.download_avatar
            )
        except Exception:
            log.debug(
                "Не удалось обновить профиль MAX user %s",
                remote_user_id,
                exc_info=True,
            )

        return puppet, changes

    @staticmethod
    def _reply_mapping(value: Any) -> dict[str, Any] | None:
        """Convert PyMax/Pydantic reply metadata to a plain mapping."""
        if isinstance(value, dict):
            return value

        model_dump = getattr(value, "model_dump", None)
        if callable(model_dump):
            try:
                dumped = model_dump(by_alias=True, exclude_none=True)
            except TypeError:
                dumped = model_dump()
            if isinstance(dumped, dict):
                return dumped

        value_dict = getattr(value, "__dict__", None)
        return value_dict if isinstance(value_dict, dict) else None

    @staticmethod
    def _reply_scalar_id(value: Any) -> str | None:
        if value is None or isinstance(value, bool):
            return None
        if isinstance(value, (str, int)):
            value = str(value).strip()
            return value or None
        return None

    @classmethod
    def _reply_id_from_value(
        cls,
        value: Any,
        *,
        allow_generic_id: bool = False,
        depth: int = 0,
    ) -> str | None:
        """Extract a MAX message ID from one reply/quote container.

        MAX uses more than one inbound representation. Besides the outbound
        ``{type: REPLY, messageId: ...}`` shape, push events may contain a
        complete quoted message under ``link.message``. Keep the traversal
        limited to explicit reply containers to avoid confusing the current
        message ID with the replied-to ID.
        """
        if depth > 4:
            return None

        if allow_generic_id:
            scalar = cls._reply_scalar_id(value)
            if scalar:
                return scalar

        data = cls._reply_mapping(value)
        if not data:
            return None

        direct_id_keys = (
            "messageId",
            "message_id",
            "msgId",
            "msg_id",
            "replyMessageId",
            "reply_message_id",
            "replyToMessageId",
            "reply_to_message_id",
        )
        for key in direct_id_keys:
            message_id = cls._reply_scalar_id(data.get(key))
            if message_id:
                return message_id

        if allow_generic_id:
            for key in ("id", "mid"):
                message_id = cls._reply_scalar_id(data.get(key))
                if message_id:
                    return message_id

        # Incoming MAX replies commonly contain the complete original message
        # rather than a top-level messageId.
        nested_message_keys = (
            "message",
            "linkedMessage",
            "linked_message",
            "replyMessage",
            "reply_message",
            "quotedMessage",
            "quoted_message",
            "quoteMessage",
            "quote_message",
        )
        for key in nested_message_keys:
            if key not in data:
                continue
            message_id = cls._reply_id_from_value(
                data[key],
                allow_generic_id=True,
                depth=depth + 1,
            )
            if message_id:
                return message_id

        # Some clients add another reply/link wrapper around the quoted
        # message object.
        for key in ("reply", "replyTo", "reply_to", "quote", "link"):
            if key not in data:
                continue
            message_id = cls._reply_id_from_value(
                data[key],
                allow_generic_id=True,
                depth=depth + 1,
            )
            if message_id:
                return message_id

        return None

    @classmethod
    def _max_reply_metadata(cls, message) -> dict[str, Any]:
        data = cls._reply_mapping(message) or {}
        keys = (
            "link",
            "reply",
            "replyTo",
            "reply_to",
            "replyMessage",
            "reply_message",
            "replyMessageId",
            "reply_message_id",
            "quotedMessage",
            "quoted_message",
            "quote",
        )
        return {key: data[key] for key in keys if key in data and data[key] is not None}

    @classmethod
    def _max_reply_id(cls, message) -> str | None:
        """Extract the replied-to MAX message ID from all known wire shapes."""
        data = cls._reply_mapping(message) or {}

        # Explicit top-level reply fields don't need a link type discriminator.
        for key in (
            "replyTo",
            "reply_to",
            "reply",
            "replyMessage",
            "reply_message",
            "replyMessageId",
            "reply_message_id",
            "quotedMessage",
            "quoted_message",
            "quote",
        ):
            if key not in data:
                continue
            message_id = cls._reply_id_from_value(
                data[key],
                allow_generic_id=True,
            )
            if message_id:
                return message_id

        link = data.get("link", getattr(message, "link", None))
        link_data = cls._reply_mapping(link)
        if not link_data:
            return None

        link_type = link_data.get(
            "type",
            link_data.get("linkType", link_data.get("link_type")),
        )
        link_type = getattr(link_type, "value", link_type)
        normalized_type = str(link_type or "").upper()

        # Do not turn FORWARD links into Matrix replies. A missing type is
        # accepted only when the container itself clearly contains reply data.
        if normalized_type and "REPLY" not in normalized_type and "QUOTE" not in normalized_type:
            return None
        if not normalized_type and not any(
            key in link_data
            for key in (
                "messageId",
                "message_id",
                "message",
                "reply",
                "replyTo",
                "reply_to",
                "quotedMessage",
                "quoted_message",
            )
        ):
            return None

        return cls._reply_id_from_value(link_data)

    @classmethod
    def _max_forward_link(cls, message) -> dict[str, Any] | None:
        """Return MAX forward metadata without treating it as a reply."""
        data = cls._reply_mapping(message) or {}
        link = data.get("link", getattr(message, "link", None))
        link_data = cls._reply_mapping(link)
        if not link_data:
            return None

        link_type = link_data.get(
            "type",
            link_data.get("linkType", link_data.get("link_type")),
        )
        link_type = getattr(link_type, "value", link_type)
        if "FORWARD" not in str(link_type or "").upper():
            return None
        return link_data

    @classmethod
    def _forward_scalar_id(cls, data: dict[str, Any], keys: tuple[str, ...]) -> int | None:
        for key in keys:
            value = data.get(key)
            if isinstance(value, bool) or value is None:
                continue
            try:
                return int(value)
            except (TypeError, ValueError):
                continue
        return None

    @classmethod
    def _coerce_forwarded_message(
        cls,
        value: Any,
        *,
        source_chat_id: int | None,
        source_message_id: int | None,
        fallback_message,
    ) -> MaxMessage | None:
        """Parse an inline forwarded message stored inside ``link``.

        Different MAX clients send either a complete nested Message or only a
        reference. Fill harmless required fields from the outer message so
        Pydantic can still parse the useful text and typed attachments.
        """
        data = cls._reply_mapping(value)
        if not data:
            return None

        prepared = dict(data)
        if "attachments" in prepared and "attaches" not in prepared:
            prepared["attaches"] = prepared["attachments"]
        prepared.setdefault(
            "id",
            source_message_id or getattr(fallback_message, "id", 0),
        )
        prepared.setdefault(
            "chatId",
            source_chat_id or getattr(fallback_message, "chat_id", None),
        )
        prepared.setdefault("time", getattr(fallback_message, "time", 0) or 0)
        prepared.setdefault("type", getattr(fallback_message, "type", "MESSAGE") or "MESSAGE")

        try:
            return MaxMessage.model_validate(prepared)
        except Exception:
            log.debug(
                "Не удалось разобрать inline MAX forward message: keys=%s",
                sorted(str(key) for key in prepared),
                exc_info=True,
            )
            return None

    async def _resolve_forwarded_message(
        self,
        source: "User",
        message,
    ) -> tuple[MaxMessage | None, dict[str, Any] | None]:
        """Resolve content referenced by a MAX ``FORWARD`` link.

        Prefer inline content (zero network requests). If the push contains
        only ``chatId`` and ``messageId``, request that single source message.
        """
        link_data = self._max_forward_link(message)
        if link_data is None:
            return None, None

        source_chat_id = self._forward_scalar_id(
            link_data,
            ("chatId", "chat_id", "sourceChatId", "source_chat_id"),
        )
        source_message_id = self._forward_scalar_id(
            link_data,
            ("messageId", "message_id", "msgId", "msg_id"),
        )

        inline_candidates: list[Any] = []
        for key in (
            "message",
            "forwardedMessage",
            "forwarded_message",
            "linkedMessage",
            "linked_message",
            "originalMessage",
            "original_message",
        ):
            value = link_data.get(key)
            if value is not None:
                inline_candidates.append(value)

        messages = link_data.get("messages")
        if isinstance(messages, (list, tuple)):
            inline_candidates.extend(messages)

        # Some wire variants put text/attaches directly into the link object.
        if any(key in link_data for key in ("text", "attaches", "attachments")):
            inline_candidates.append(link_data)

        for candidate in inline_candidates:
            candidate_data = self._reply_mapping(candidate) or {}
            if source_chat_id is None:
                source_chat_id = self._forward_scalar_id(
                    candidate_data,
                    ("chatId", "chat_id", "sourceChatId", "source_chat_id"),
                )
            if source_message_id is None:
                source_message_id = self._forward_scalar_id(
                    candidate_data,
                    ("messageId", "message_id", "msgId", "msg_id", "id"),
                )
            forwarded = self._coerce_forwarded_message(
                candidate,
                source_chat_id=source_chat_id,
                source_message_id=source_message_id,
                fallback_message=message,
            )
            if forwarded is not None and (
                str(getattr(forwarded, "text", "") or "").strip()
                or (getattr(forwarded, "attaches", None) or [])
            ):
                return forwarded, link_data

        if source_chat_id is not None and source_message_id is not None:
            try:
                forwarded = await source.max_client.get_message(
                    source_chat_id,
                    source_message_id,
                )
            except Exception:
                log.debug(
                    "Не удалось получить исходное MAX forward message: "
                    "target_chat=%s source_chat=%s source_message=%s",
                    self.chat_id,
                    source_chat_id,
                    source_message_id,
                    exc_info=True,
                )
            else:
                if forwarded is not None:
                    return forwarded, link_data

        log.warning(
            "MAX forward не удалось разрешить: chat=%s message=%s link_keys=%s",
            self.chat_id,
            getattr(message, "id", None),
            sorted(str(key) for key in link_data),
        )
        return None, link_data

    async def _resolve_forward_sender_name(
        self,
        source: "User",
        forwarded: MaxMessage | None,
        link_data: dict[str, Any] | None,
    ) -> str | None:
        """Resolve the original author displayed by MAX for a forward."""
        containers: list[dict[str, Any]] = []
        if link_data:
            containers.append(link_data)
        if forwarded is not None:
            forwarded_data = self._reply_mapping(forwarded)
            if forwarded_data:
                containers.append(forwarded_data)

        for data in containers:
            for key in (
                "senderName",
                "sender_name",
                "authorName",
                "author_name",
                "fromName",
                "from_name",
            ):
                value = data.get(key)
                if isinstance(value, str) and value.strip():
                    return value.strip()

            for key in ("sender", "author", "from", "user"):
                value = data.get(key)
                value_data = self._reply_mapping(value)
                name = self._display_name_from_info(value_data or value)
                if name:
                    return name

        sender_id = getattr(forwarded, "sender", None) if forwarded is not None else None
        if sender_id is None and link_data:
            sender_id = self._forward_scalar_id(
                link_data,
                ("senderId", "sender_id", "authorId", "author_id", "fromId", "from_id"),
            )
            if sender_id is None:
                sender_id = self._forward_scalar_id(
                    link_data,
                    ("sender", "author", "from", "user"),
                )
        if sender_id is not None:
            try:
                info = await source.max_client.get_user_info(int(sender_id))
            except Exception:
                log.debug(
                    "Не удалось получить автора пересланного MAX-сообщения %s",
                    sender_id,
                    exc_info=True,
                )
            else:
                name = self._display_name_from_info(info)
                if name:
                    return name
            return f"MAX {sender_id}"

        return None

    async def _matrix_reply_target(self, message) -> EventID | None:
        reply_to_max = self._max_reply_id(message)
        if not reply_to_max:
            metadata = self._max_reply_metadata(message)
            if metadata:
                log.debug(
                    "MAX reply metadata не распознаны в чате %s: %r",
                    self.chat_id,
                    metadata,
                )
            return None

        mapped = await db_module.Message.get_primary_by_max_id(
            self.chat_id,
            self.receiver,
            reply_to_max,
        )
        if mapped is None:
            log.debug(
                "Не найден Matrix event для MAX reply %s в чате %s",
                reply_to_max,
                self.chat_id,
            )
            return None

        log.debug(
            "MAX reply сопоставлен: chat=%s max_message=%s mx_event=%s",
            self.chat_id,
            reply_to_max,
            mapped.mx_event,
        )
        return mapped.mx_event

    async def _store_message_mapping(
        self,
        max_message_id: str,
        mx_event: EventID,
        *,
        primary: bool,
        sender_max_id: str | None = None,
        sender_name: str | None = None,
        max_timestamp: int | None = None,
        origin: str | None = None,
        sender_mxid: str | None = None,
        mx_msgtype: str | None = None,
        mention_user_ids: list[str] | None = None,
    ) -> None:
        if not self.mxid:
            raise RuntimeError("Нельзя сохранить mapping до создания Matrix-комнаты")
        await db_module.Message(
            db=db_module.Message.db,
            chat_id=self.chat_id,
            receiver=self.receiver,
            max_message_id=max_message_id,
            mx_room=self.mxid,
            mx_event=mx_event,
            is_primary=primary,
            sender_max_id=sender_max_id,
            sender_name=sender_name,
            max_timestamp=max_timestamp,
            origin=origin,
            sender_mxid=sender_mxid,
            mx_msgtype=mx_msgtype,
            matrix_mentions=(
                json.dumps(sorted(set(mention_user_ids)), ensure_ascii=False)
                if mention_user_ids is not None
                else None
            ),
        ).insert()
        await self.flush_max_receipts()

    async def _send_max_content_to_matrix(
        self,
        intent: IntentAPI,
        content: MessageEventContent,
        *,
        max_message_id: str,
        reply_to: EventID | None,
        primary: bool,
        sender_max_id: str | None = None,
        sender_name: str | None = None,
        max_timestamp: int | None = None,
        mention_user_ids: list[str] | None = None,
    ) -> EventID:
        if reply_to:
            content.set_reply(reply_to)
        event_id = await self._send_message(intent, content, EventType.ROOM_MESSAGE)
        await self._store_message_mapping(
            max_message_id,
            event_id,
            primary=primary,
            sender_max_id=sender_max_id,
            sender_name=sender_name,
            max_timestamp=max_timestamp,
            origin="max",
            sender_mxid=str(intent.mxid),
            mx_msgtype=_message_type_value(content.msgtype),
            mention_user_ids=mention_user_ids if primary else None,
        )
        return event_id

    async def handle_max_message(self, source: "User", message, chat_info=None) -> None:
        if message.chat_id is None:
            log.debug("Игнорирую MAX-сообщение без chat_id")
            return

        max_message_id = str(getattr(message, "id", "") or "")
        if not max_message_id:
            log.warning("Игнорирую MAX-сообщение без message.id в чате %s", self.chat_id)
            return

        if await db_module.Message.exists_by_max_id(
            self.chat_id,
            self.receiver,
            max_message_id,
        ):
            log.debug(
                "MAX-сообщение %s в чате %s уже сопоставлено, пропускаю эхо/дубликат",
                max_message_id,
                self.chat_id,
            )
            return

        if chat_info is None:
            chat_info = await source.max_client.get_chat_info(int(self.chat_id))

        detected_direct = self._chat_is_direct(chat_info, self.is_direct)
        # Never downgrade an existing two-user portal to a group portal. Older
        # rooms may already have been created by a ghost and intentionally do
        # not contain the bridge bot.
        if self.mxid:
            self.is_direct = self.is_direct or detected_direct
        else:
            self.is_direct = detected_direct

        raw_sender_id = getattr(message, "sender", None)
        sender_max_id = str(raw_sender_id) if raw_sender_id is not None else None
        sender_name: str | None = None
        puppet: Puppet | None = None
        profile_changes: set[str] = set()
        dm_puppet: Puppet | None = None
        group_relay = not self.is_direct and self._group_messages_via_bot()

        if self.is_direct:
            if sender_max_id is not None:
                puppet = await Puppet.get_by_max_id(sender_max_id)
                if puppet is not None:
                    try:
                        user_info = await source.max_client.get_user_info(int(sender_max_id))
                        profile_changes |= await puppet.update_info(
                            user_info,
                            avatar_loader=source.max_client.download_avatar,
                        )
                    except Exception:
                        log.exception("Не удалось обновить профиль MAX user %s", sender_max_id)

            sender_puppet = puppet
            dm_puppet, resolved_changes = await self._resolve_direct_puppet(
                source, puppet, chat_info
            )
            # The room's contact and the event's author are separate identities.
            # In particular, messages sent on another MAX device use our own
            # ghost, while room name/avatar/topic still belong to the contact.
            if sender_puppet is not dm_puppet:
                profile_changes = set()
            profile_changes |= resolved_changes
            if dm_puppet is None:
                # Не используем bridge bot как отправителя в DM: иначе он станет
                # третьим участником комнаты или не сможет в неё вступить.
                log.warning(
                    "Не удалось определить ghost собеседника для личного чата %s; "
                    "сообщение временно пропущено",
                    self.chat_id,
                )
                return

            if not self.remote_user_id:
                self.remote_user_id = dm_puppet.max_user_id
                await self.save()
            if self._placeholder_name(self.name):
                self.name = dm_puppet.name or f"MAX {dm_puppet.max_user_id}"
            if sender_puppet is None:
                log.warning("MAX DM message without sender skipped: chat=%s message=%s", self.chat_id, max_message_id)
                return
            puppet = sender_puppet
            sender_name = puppet.name or f"MAX {puppet.max_user_id}"
        else:
            self.name = getattr(chat_info, "title", None) or self.name or f"MAX {self.chat_id}"
            if group_relay:
                # Relay explicitly opts out of per-author ghosts. Do not
                # instantiate Puppet here: get_by_max_id() registers a Synapse
                # user even when the message will be sent by the bridge bot.
                sender_name = await self._resolve_group_sender_name(
                    source, sender_max_id, chat_info
                )
            else:
                if sender_max_id is not None:
                    puppet = await Puppet.get_by_max_id(sender_max_id)
                    if puppet is not None:
                        try:
                            user_info = await source.max_client.get_user_info(int(sender_max_id))
                            profile_changes |= await puppet.update_info(
                                user_info,
                                avatar_loader=source.max_client.download_avatar,
                            )
                        except Exception:
                            log.exception("Не удалось обновить профиль MAX user %s", sender_max_id)
                if puppet is None:
                    log.warning(
                        "MAX-событие без определяемого отправителя для чата %s пропущено",
                        self.chat_id,
                    )
                    return
                sender_name = puppet.name or f"MAX {puppet.max_user_id}"

        if group_relay:
            send_intent = self.az.intent
        else:
            if puppet is None and self.remote_user_id:
                puppet = await Puppet.get_by_max_id(self.remote_user_id)
            if puppet is None:
                log.warning(
                    "MAX-событие без определяемого отправителя для чата %s пропущено",
                    self.chat_id,
                )
                return
            send_intent = puppet.intent

        room_created = not self.mxid
        if room_created:
            await self.create_matrix_room(
                source,
                dm_puppet if self.is_direct else (puppet if not group_relay else None),
                chat_info,
            )
        elif not self.is_direct and not self.avatar_url:
            # Backfill existing relay/ghost rooms after this update. Further
            # changes arrive through MAX chat_update and periodic syncgroups,
            # so normal messages do not re-download signed icon URLs.
            await self.sync_group_avatar(source, chat_info, clear_if_missing=False)
        if self.is_direct:
            # New rooms are fixed during creation; existing rooms are upgraded
            # once lazily if startup reconciliation could not reach them.
            await self.ensure_dm_owner_admin()

        # The bot creates shared rooms and is already joined. In the default
        # ghost mode the author's puppet must join before sending the event,
        # including when an existing room was originally created in relay mode.
        if not self.is_direct and not group_relay:
            await send_intent.ensure_joined(self.mxid)
        elif self.is_direct:
            if puppet.max_user_id != dm_puppet.max_user_id:
                await send_intent.ensure_joined(self.mxid, bot=dm_puppet.intent)
            if "phone" in profile_changes:
                await self.sync_dm_contact_topic(dm_puppet, clear_if_missing=True)
            if "avatar" in profile_changes:
                await self.sync_dm_contact_avatar(dm_puppet, clear_if_missing=True)

        if (
            self.is_direct
            and dm_puppet is not None
            and dm_puppet.name
            and self._placeholder_name(self._db_row.name)
        ):
            self.name = dm_puppet.name
            try:
                await dm_puppet.intent.set_room_name(self.mxid, self.name)
            except IntentError:
                log.debug(
                    "Ghost %s не может изменить имя комнаты %s; "
                    "сохраняю имя portal и продолжаю доставку сообщения",
                    send_intent.mxid,
                    self.mxid,
                )
            await self.save()

        reply_to_event = await self._matrix_reply_target(message)
        forwarded_message, forward_link = await self._resolve_forwarded_message(
            source,
            message,
        )
        content_message = forwarded_message or message
        forward_sender_name = (
            await self._resolve_forward_sender_name(
                source,
                forwarded_message,
                forward_link,
            )
            if forward_link is not None
            else None
        )
        forward_label = (
            f"Переслано от {forward_sender_name}"
            if forward_sender_name
            else "Пересланное сообщение"
        )
        primary_sent = False
        relay_header_sent = False

        message_text = str(getattr(content_message, "text", "") or "").strip()
        attachments = getattr(content_message, "attaches", None) or []
        mention_user_ids = await resolve_matrix_mention_users(self, source, message)
        log_text = message_text
        if len(log_text) > 2000:
            log_text = f"{log_text[:2000]}… <обрезано, всего {len(message_text)} символов>"
        log.info(
            "MAX→Matrix: account=%s phone=%s chat=%s message=%s sender=%s "
            "sender_name=%r relay=%s reply_max=%s reply_event=%s "
            "forwarded=%s forward_sender=%r text=%r attachments=%s",
            source.mxid,
            getattr(source, "max_phone", None) or "неизвестен",
            self.chat_id,
            max_message_id,
            sender_max_id,
            sender_name,
            group_relay,
            self._max_reply_id(message),
            reply_to_event,
            forward_link is not None,
            forward_sender_name,
            log_text,
            [type(attachment).__name__ for attachment in attachments],
        )
        if mention_user_ids:
            log.info(
                "MAX mention mapped to Matrix users: chat=%s message=%s users=%s",
                self.chat_id,
                max_message_id,
                mention_user_ids,
            )
        if message_text:
            bridged_text = (
                f"{forward_label}\n\n{message_text}"
                if forward_link is not None
                else message_text
            )
            body = f"{sender_name}: {bridged_text}" if group_relay else bridged_text
            content = TextMessageEventContent(
                msgtype=MessageType.TEXT,
                body=body,
            )
            add_matrix_mentions(content, mention_user_ids)
            await self._send_max_content_to_matrix(
                send_intent,
                content,
                max_message_id=max_message_id,
                reply_to=reply_to_event,
                primary=True,
                sender_max_id=sender_max_id,
                sender_name=sender_name,
                max_timestamp=message_timestamp(message),
                mention_user_ids=mention_user_ids,
            )
            primary_sent = True

        for attachment in attachments:
            try:
                try:
                    media = await source.max_client.download_attachment(
                        content_message,
                        attachment,
                        max_size=self._media_max_size(),
                    )
                except Exception:
                    if content_message is message:
                        raise
                    # Forwarded attachments are represented differently by
                    # MAX clients. Some attachment IDs are downloadable only
                    # with the new forwarded message ID, not the source ID.
                    log.debug(
                        "Повторяю загрузку MAX forward attachment через "
                        "целевое message ID: chat=%s message=%s attachment=%s",
                        self.chat_id,
                        max_message_id,
                        type(attachment).__name__,
                        exc_info=True,
                    )
                    media = await source.max_client.download_attachment(
                        message,
                        attachment,
                        max_size=self._media_max_size(),
                    )
                if media is None:
                    log.debug("Неподдерживаемое вложение MAX: %s", type(attachment).__name__)
                    continue

                # Media event bodies are not shown as captions by every Matrix
                # client. For attachment-only group messages, send one compact
                # sender header without making it the reply target.
                if not message_text and not relay_header_sent and (
                    group_relay or forward_link is not None
                ):
                    if group_relay and forward_link is not None:
                        header_body = f"{sender_name}: {forward_label}"
                    elif group_relay:
                        header_body = f"{sender_name}: вложение"
                    else:
                        header_body = forward_label
                    header = TextMessageEventContent(
                        msgtype=MessageType.NOTICE,
                        body=header_body,
                    )
                    await self._send_max_content_to_matrix(
                        send_intent,
                        header,
                        max_message_id=max_message_id,
                        reply_to=None,
                        primary=False,
                        sender_max_id=sender_max_id,
                        sender_name=sender_name,
                        max_timestamp=message_timestamp(message),
                    )
                    relay_header_sent = True

                mxc = await send_intent.upload_media(
                    media.data,
                    mime_type=media.mime_type,
                    filename=media.filename,
                    size=media.size,
                )

                if media.kind == "image":
                    info = ImageInfo(
                        mimetype=media.mime_type,
                        size=media.size,
                        width=media.width,
                        height=media.height,
                    )
                    msgtype = MessageType.IMAGE
                elif media.kind == "video":
                    info = VideoInfo(
                        mimetype=media.mime_type,
                        size=media.size,
                        width=media.width,
                        height=media.height,
                        duration=media.duration_ms,
                    )
                    msgtype = MessageType.VIDEO
                elif media.kind == "audio":
                    info = AudioInfo(
                        mimetype=media.mime_type,
                        size=media.size,
                        duration=media.duration_ms,
                    )
                    msgtype = MessageType.AUDIO
                else:
                    info = FileInfo(mimetype=media.mime_type, size=media.size)
                    msgtype = MessageType.FILE

                media_body = (
                    f"{sender_name}: {media.filename}" if group_relay else media.filename
                )
                content = MediaMessageEventContent(
                    msgtype=msgtype,
                    body=media_body,
                    filename=media.filename,
                    url=mxc,
                    info=info,
                )
                if media.kind == "audio" and media.is_voice and not group_relay:
                    add_matrix_voice_metadata(
                        content,
                        duration_ms=media.duration_ms,
                        waveform=media.waveform,
                    )
                if not primary_sent:
                    add_matrix_mentions(content, mention_user_ids)
                await self._send_max_content_to_matrix(
                    send_intent,
                    content,
                    max_message_id=max_message_id,
                    reply_to=reply_to_event if not primary_sent else None,
                    primary=not primary_sent,
                    sender_max_id=sender_max_id,
                    sender_name=sender_name,
                    max_timestamp=message_timestamp(message),
                    mention_user_ids=mention_user_ids if not primary_sent else None,
                )
                primary_sent = True
            except Exception:
                log.exception(
                    "Не удалось передать вложение MAX %s в Matrix",
                    type(attachment).__name__,
                )

        if forward_link is not None and not primary_sent:
            # Never silently drop a forward when the source message cannot be
            # fetched or contains an unsupported attachment type.
            content = TextMessageEventContent(
                msgtype=MessageType.NOTICE,
                body=f"{sender_name}: {forward_label}" if group_relay else forward_label,
            )
            if not primary_sent:
                add_matrix_mentions(content, mention_user_ids)
            await self._send_max_content_to_matrix(
                send_intent,
                content,
                max_message_id=max_message_id,
                reply_to=reply_to_event,
                primary=True,
                sender_max_id=sender_max_id,
                sender_name=sender_name,
                max_timestamp=message_timestamp(message),
                mention_user_ids=mention_user_ids,
            )

    async def create_matrix_room(
        self,
        source: "User",
        dm_puppet: Puppet | None = None,
        chat_info=None,
    ) -> RoomID:
        # Для !max add ID личного чата вычисляется локально из двух MAX user
        # ID. Такого диалога может ещё не быть в списке чатов, поэтому не
        # требуем get_chat() перед созданием Matrix-комнаты, если ghost уже
        # известен и portal явно помечен как direct.
        if chat_info is None and not (self.is_direct and dm_puppet is not None):
            chat_info = await source.max_client.get_chat_info(int(self.chat_id))

        detected_direct = self._chat_is_direct(chat_info, self.is_direct)
        self.is_direct = self.is_direct or detected_direct
        if self.is_direct and dm_puppet is not None:
            self.remote_user_id = dm_puppet.max_user_id
            self.name = dm_puppet.name or f"MAX {dm_puppet.max_user_id}"
            room_intent = dm_puppet.intent
        else:
            self.name = getattr(chat_info, "title", None) or self.name or f"MAX {self.chat_id}"
            room_intent = self.az.intent

        if self.is_direct:
            invitees = [source.mxid]
        else:
            await self.remember_matrix_user(source.mxid)
            invitees = await db_module.PortalUser.get_users(self.chat_id)
            if source.mxid not in invitees:
                invitees.append(source.mxid)

        room_id = await room_intent.create_room(
            name=self.name,
            invitees=invitees,
            is_direct=self.is_direct,
        )
        self.mxid = room_id
        if self.is_direct and dm_puppet is not None:
            await self.ensure_dm_owner_admin()
            await self.sync_dm_contact_topic(dm_puppet)
            await self.sync_dm_contact_avatar(dm_puppet)
        await self.save()
        Portal.by_mxid[room_id] = self
        if not self.is_direct:
            await self.sync_group_avatar(
                source,
                chat_info,
                clear_if_missing=self.chat_icon_fields_present(chat_info),
            )
        return room_id

    @staticmethod
    def _info_value(info, key: str, default=None):
        if info is None:
            return default
        if isinstance(info, dict):
            return info.get(key, default)
        return getattr(info, key, default)

    async def _matrix_download_intent(self) -> IntentAPI:
        if self.is_direct:
            puppet = await self.get_dm_puppet()
            if puppet is not None:
                return puppet.intent
        return self.main_intent

    async def _max_reply_target(self, message: MessageEventContent) -> int | None:
        try:
            reply_event_id = message.get_reply_to()
        except AttributeError:
            reply_event_id = None

        if not reply_event_id or not self.mxid:
            return None

        mapped = await db_module.Message.get_by_mx_event(self.mxid, reply_event_id)
        if mapped is None:
            log.debug(
                "Не найден MAX message ID для Matrix reply %s в комнате %s",
                reply_event_id,
                self.mxid,
            )
            return None

        try:
            return int(mapped.max_message_id)
        except (TypeError, ValueError):
            log.warning("Некорректный MAX message ID в БД: %r", mapped.max_message_id)
            return None

    async def _store_outgoing_mapping(
        self,
        event_id: EventID,
        sent_message,
        *,
        sender_mxid: str | None = None,
        mx_msgtype: str | None = None,
    ) -> None:
        max_message_id = getattr(sent_message, "id", None)
        if max_message_id is None:
            log.warning(
                "MAX не вернул ID отправленного сообщения для Matrix event %s",
                event_id,
            )
            return

        await self._store_message_mapping(
            str(max_message_id),
            event_id,
            primary=True,
            sender_max_id=str(sent_message.sender) if getattr(sent_message, "sender", None) is not None else None,
            max_timestamp=message_timestamp(sent_message),
            origin="matrix",
            sender_mxid=sender_mxid,
            mx_msgtype=mx_msgtype,
        )

    async def handle_matrix_message(
        self,
        sender: "User",
        message: MessageEventContent,
        event_id: EventID,
    ) -> None:
        if self.is_direct and self.receiver and sender.mxid != self.receiver:
            log.warning(
                "%s попытался написать в чужой личный MAX-чат %s, игнорирую",
                sender.mxid,
                self.chat_id,
            )
            return

        if not sender.max_client or not sender.max_client.is_ready:
            log.debug("%s не залогинен в MAX, сообщение не отправлено", sender.mxid)
            return
        if self.is_direct:
            await self.ensure_dm_owner_admin()

        reply_to_max = await self._max_reply_target(message)
        try:
            message.trim_reply_fallback()
        except AttributeError:
            pass

        msgtype = getattr(message, "msgtype", MessageType.TEXT)
        if getattr(msgtype, "is_text", False):
            sent_message = await sender.max_client.send_message(
                chat_id=int(self.chat_id),
                text=message.body,
                reply_to=reply_to_max,
            )
            await self._store_outgoing_mapping(
                event_id,
                sent_message,
                sender_mxid=sender.mxid,
                mx_msgtype=_message_type_value(msgtype),
            )
            return

        if not getattr(msgtype, "is_media", False):
            log.debug("Неподдерживаемый Matrix msgtype: %s", msgtype)
            return

        media_message = message
        if not isinstance(media_message, MediaMessageEventContent):
            log.warning("Matrix media content имеет неожиданный тип %s", type(message).__name__)
            return
        if media_message.file is not None:
            log.warning("Зашифрованные Matrix-медиа пока не поддерживаются")
            return
        if not media_message.url:
            log.warning("Matrix media event без url")
            return

        native_voice = is_matrix_voice(media_message)
        download_intent = await self._matrix_download_intent()
        data = await download_intent.download_media(media_message.url)
        max_size = self._media_max_size()
        if len(data) > max_size:
            raise ValueError(f"Matrix-медиа больше лимита {max_size} байт")

        info = media_message.info
        mime_type = self._info_value(info, "mimetype", None) or "application/octet-stream"
        default_ext = mimetypes.guess_extension(mime_type) or ".bin"
        filename = media_message.filename or media_message.body or f"matrix_media{default_ext}"
        filename = Path(filename).name
        if not Path(filename).suffix:
            filename += default_ext

        if msgtype == MessageType.IMAGE:
            kind = "image"
        elif msgtype == MessageType.VIDEO:
            kind = "video"
        elif msgtype == MessageType.AUDIO:
            kind = "voice" if native_voice else "audio"
        else:
            kind = "file"

        caption = ""
        if (
            not native_voice
            and media_message.filename
            and media_message.body != media_message.filename
        ):
            caption = media_message.body
        voice_duration = (
            matrix_voice_duration_ms(media_message) if native_voice else None
        )

        sent_message = await sender.max_client.send_media(
            chat_id=int(self.chat_id),
            data=data,
            filename=filename,
            kind=kind,
            caption=caption,
            reply_to=reply_to_max,
            duration_ms=voice_duration,
        )
        await self._store_outgoing_mapping(
            event_id,
            sent_message,
            sender_mxid=sender.mxid,
            mx_msgtype=_message_type_value(msgtype),
        )
