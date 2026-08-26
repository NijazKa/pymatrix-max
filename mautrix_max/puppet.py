from __future__ import annotations

import hashlib
import logging
import re
from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import urlsplit

from mautrix.bridge import BasePuppet
from mautrix.types import UserID

from . import db as db_module

log = logging.getLogger("mau.puppet")

USERNAME_TEMPLATE = "max_{userid}"
_username_regex = re.compile(
    "^" + re.escape(USERNAME_TEMPLATE).replace(r"\{userid\}", r"(.+)") + "$"
)

AvatarLoader = Callable[[str], Awaitable[Any]]


class Puppet(BasePuppet):
    by_max_id: dict[str, "Puppet"] = {}
    by_custom_mxid: dict[UserID, "Puppet"] = {}

    max_user_id: str
    name: str | None
    phone: str | None
    avatar_url: str | None
    avatar_source: str | None
    custom_mxid: UserID | None
    _db_row: db_module.Puppet | None = None

    def __init__(self, max_user_id: str) -> None:
        self.max_user_id = max_user_id
        self.is_registered = False

        self.default_mxid = self.get_mxid_from_id(max_user_id)
        self.default_mxid_intent = self.az.intent.user(self.default_mxid)
        self.custom_mxid = None
        self.access_token = None
        self.base_url = None
        self.intent = self.default_mxid_intent
        self.name = None
        self.phone = None
        self.avatar_url = None
        self.avatar_source = None
        super().__init__()

    @classmethod
    def get_mxid_from_id(cls, max_user_id: str) -> UserID:
        localpart = USERNAME_TEMPLATE.format(userid=max_user_id)
        return UserID(f"@{localpart}:{cls.az.domain}")

    @classmethod
    def get_id_from_mxid(cls, mxid: UserID) -> str | None:
        try:
            localpart = mxid[1 : mxid.index(":")]
        except ValueError:
            return None
        match = _username_regex.match(localpart)
        return match.group(1) if match else None

    @classmethod
    async def get_by_mxid(cls, mxid: UserID) -> "Puppet | None":
        max_user_id = cls.get_id_from_mxid(mxid)
        if not max_user_id:
            return None
        return await cls.get_by_max_id(max_user_id, create=False)

    @classmethod
    async def get_by_max_id(cls, max_user_id: str, create: bool = True) -> "Puppet | None":
        if max_user_id in cls.by_max_id:
            return cls.by_max_id[max_user_id]

        row = await db_module.Puppet.get_by_max_id(max_user_id)
        puppet = cls(max_user_id)
        if row:
            puppet._db_row = row
            puppet.name = row.name
            puppet.phone = row.phone
            puppet.avatar_url = row.avatar_url
            puppet.avatar_source = row.avatar_source
            puppet.custom_mxid = row.custom_mxid
            puppet.intent = puppet.default_mxid_intent
        elif create:
            puppet._db_row = db_module.Puppet(
                db=db_module.Puppet.db,
                max_user_id=max_user_id,
                mxid=puppet.default_mxid,
                name=None,
                phone=None,
                avatar_url=None,
                avatar_source=None,
                custom_mxid=None,
            )
            await puppet._db_row.insert()
        else:
            return None

        # Кэшируем ДО ensure_registered(). State store mautrix во время
        # проверки регистрации вызывает bridge.get_puppet(), который снова
        # попадает сюда. Без раннего кэширования возникает бесконечная рекурсия.
        cls.by_max_id[max_user_id] = puppet
        if puppet.custom_mxid:
            cls.by_custom_mxid[puppet.custom_mxid] = puppet

        try:
            await puppet.intent.ensure_registered()
        except Exception:
            # Не оставляем в кэше частично инициализированный объект: следующая
            # попытка сможет создать/зарегистрировать puppet заново.
            cls.by_max_id.pop(max_user_id, None)
            if puppet.custom_mxid:
                cls.by_custom_mxid.pop(puppet.custom_mxid, None)
            raise

        return puppet

    @classmethod
    async def get_by_custom_mxid(cls, mxid: UserID) -> "Puppet | None":
        if mxid in cls.by_custom_mxid:
            return cls.by_custom_mxid[mxid]
        row = await db_module.Puppet.get_by_custom_mxid(mxid)
        if not row:
            return None
        puppet = cls(row.max_user_id)
        puppet._db_row = row
        puppet.name = row.name
        puppet.phone = row.phone
        puppet.avatar_url = row.avatar_url
        puppet.avatar_source = row.avatar_source
        puppet.custom_mxid = row.custom_mxid
        puppet.intent = puppet.default_mxid_intent

        # Аналогично get_by_max_id(): state store должен увидеть уже
        # закэшированный puppet во время ensure_registered().
        cls.by_custom_mxid[mxid] = puppet
        cls.by_max_id[row.max_user_id] = puppet

        try:
            await puppet.intent.ensure_registered()
        except Exception:
            cls.by_custom_mxid.pop(mxid, None)
            cls.by_max_id.pop(row.max_user_id, None)
            raise

        return puppet

    async def save(self) -> None:
        if not self._db_row:
            return
        self._db_row.name = self.name
        self._db_row.phone = self.phone
        self._db_row.avatar_url = self.avatar_url
        self._db_row.avatar_source = self.avatar_source
        self._db_row.custom_mxid = self.custom_mxid
        await self._db_row.save()

    @staticmethod
    def display_name_from_info(info) -> str | None:
        if info is None:
            return None
        if isinstance(info, dict):
            direct_name = info.get("name")
            names = info.get("names") or []
        else:
            direct_name = getattr(info, "name", None)
            names = getattr(info, "names", None) or []
        if direct_name:
            return str(direct_name).strip() or None

        for item in names:
            if isinstance(item, dict):
                full = item.get("name")
                first_value = item.get("first_name", item.get("firstName"))
                last_value = item.get("last_name", item.get("lastName"))
            else:
                full = getattr(item, "name", None)
                first_value = getattr(item, "first_name", None)
                last_value = getattr(item, "last_name", None)
            if full and str(full).strip():
                return str(full).strip()
            first = str(first_value or "").strip()
            last = str(last_value or "").strip()
            combined = " ".join(part for part in (first, last) if part)
            if combined:
                return combined
        return None

    @staticmethod
    def phone_from_info(info) -> str | None:
        """Нормализовать телефон, если MAX вернул его в профиле контакта."""
        if info is None:
            return None
        raw_phone = (
            info.get("phone") if isinstance(info, dict) else getattr(info, "phone", None)
        )
        if raw_phone is None:
            return None

        digits = re.sub(r"\D+", "", str(raw_phone))
        if not digits:
            return None
        return f"+{digits}"

    @staticmethod
    def _info_value(info, *keys: str):
        if info is None:
            return None
        if isinstance(info, dict):
            for key in keys:
                if key in info:
                    return info.get(key)
            return None
        for key in keys:
            value = getattr(info, key, None)
            if value is not None:
                return value
        return None

    @classmethod
    def _avatar_container(cls, info):
        """Return the object that actually carries MAX avatar fields."""
        if info is None:
            return None
        direct_url = cls._info_value(
            info,
            "base_raw_url",
            "baseRawUrl",
            "base_url",
            "baseUrl",
            "photo_url",
            "photoUrl",
            "avatar_url",
            "avatarUrl",
        )
        if direct_url:
            return info
        return cls._info_value(info, "contact") or info

    @classmethod
    def avatar_remote_info(cls, info) -> tuple[str | None, str | None]:
        """Extract a downloadable avatar URL and a stable remote fingerprint.

        MAX generally provides ``photo_id`` plus ``base_url``/``base_raw_url``.
        The URL may contain short-lived tokens, so the database stores only a
        non-secret fingerprint based on photo ID/update time or URL host/path.
        """
        container = cls._avatar_container(info)
        raw_url = cls._info_value(
            container,
            "base_raw_url",
            "baseRawUrl",
            "base_url",
            "baseUrl",
            "photo_url",
            "photoUrl",
            "avatar_url",
            "avatarUrl",
        )
        if isinstance(raw_url, (list, tuple)):
            raw_url = next((item for item in raw_url if isinstance(item, str) and item), None)
        if not isinstance(raw_url, str) or not raw_url.strip():
            return None, None
        url = raw_url.strip()

        photo_id = cls._info_value(container, "photo_id", "photoId")
        update_time = cls._info_value(container, "update_time", "updateTime")
        if photo_id not in (None, "", 0, "0"):
            fingerprint = f"photo:{photo_id}"
            if update_time not in (None, "", 0, "0"):
                fingerprint += f":updated:{update_time}"
            return url, fingerprint

        parsed = urlsplit("https:" + url if url.startswith("//") else url)
        stable_url = f"{parsed.hostname or ''}{parsed.path or ''}"
        digest = hashlib.sha256(stable_url.encode("utf-8")).hexdigest()[:24]
        fingerprint = f"url:{digest}"
        if update_time not in (None, "", 0, "0"):
            fingerprint += f":updated:{update_time}"
        return url, fingerprint

    async def _sync_avatar(self, info, avatar_loader: AvatarLoader) -> bool:
        remote_url, remote_source = self.avatar_remote_info(info)
        if not remote_url or not remote_source:
            return False
        if self.avatar_url and self.avatar_source == remote_source:
            return False

        try:
            media = await avatar_loader(remote_url)
            if media is None:
                return False
            mime_type = str(getattr(media, "mime_type", "") or "")
            if not mime_type.startswith("image/"):
                raise ValueError(f"MAX avatar has non-image MIME type {mime_type!r}")
            data = getattr(media, "data", None)
            filename = str(getattr(media, "filename", None) or f"max_avatar_{self.max_user_id}")
            if not isinstance(data, bytes) or not data:
                raise ValueError("MAX avatar download returned empty data")

            await self.intent.ensure_registered()
            mxc = await self.intent.upload_media(
                data,
                mime_type=mime_type,
                filename=filename,
                size=len(data),
            )
            await self.intent.set_avatar_url(mxc)
        except Exception as exc:
            # Avatar errors must never block the actual bridged message.
            log.warning(
                "Не удалось синхронизировать аватар MAX user %s: %s",
                self.max_user_id,
                exc,
            )
            log.debug("Подробности ошибки аватара", exc_info=True)
            return False

        self.avatar_url = str(mxc)
        self.avatar_source = remote_source
        await self.save()
        log.info(
            "Аватар MAX-пользователя синхронизирован: user=%s mxc=%s source=%s",
            self.max_user_id,
            self.avatar_url,
            self.avatar_source,
        )
        return True

    async def update_info(
        self,
        info,
        *,
        avatar_loader: AvatarLoader | None = None,
    ) -> set[str]:
        """Синхронизировать имя, телефон и доступный аватар ghost из MAX."""
        changed: set[str] = set()
        display_name = self.display_name_from_info(info)
        phone = self.phone_from_info(info)

        if display_name and display_name != self.name:
            self.name = display_name
            changed.add("name")

        # Если MAX перестал возвращать номер, удаляем ранее сохранённое значение.
        if phone != self.phone:
            self.phone = phone
            changed.add("phone")

        if "name" in changed and self.name:
            await self.intent.ensure_registered()
            await self.intent.set_displayname(self.name)
        if changed:
            await self.save()

        if avatar_loader is not None and await self._sync_avatar(info, avatar_loader):
            changed.add("avatar")

        return changed
