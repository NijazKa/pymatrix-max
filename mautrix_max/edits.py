"""Bidirectional message edits for Matrix and MAX."""
from __future__ import annotations

import hashlib
import json
import logging

from mautrix.types import (
    EventType,
    MediaMessageEventContent,
    MessageType,
    TextMessageEventContent,
    UserID,
)

from . import db
from .max_client import MaxEditError
from .mentions import add_matrix_mentions, resolve_matrix_mention_users
from .puppet import Puppet

log = logging.getLogger("mau.max.edits")


def _field(value, key: str, default=None):
    if value is None:
        return default
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def _msgtype_value(value) -> str | None:
    if value is None:
        return None
    raw = getattr(value, "value", value)
    return str(raw) if raw else None


def _is_media_msgtype(value) -> bool:
    if not value:
        return False
    try:
        return bool(MessageType(value).is_media)
    except Exception:
        return False


def _is_text_msgtype(value) -> bool:
    if not value:
        return False
    try:
        return bool(MessageType(value).is_text)
    except Exception:
        return False


def max_edit_revision(message) -> int | None:
    """Return MAX's ``updateTime`` for an edited message, if it is available."""
    containers = (message, _field(message, "model_extra", None) or {})
    for container in containers:
        for key in ("updateTime", "update_time", "editedAt", "edited_at"):
            value = _field(container, key, None)
            if isinstance(value, bool):
                continue
            if isinstance(value, str) and value.isdigit():
                value = int(value)
            if isinstance(value, int) and value > 0:
                return value
    return None


def edit_fingerprint(text: str, mention_user_ids=()) -> str:
    """Identify the effective content the bridge last delivered for a message."""
    mentions = sorted({str(user_id) for user_id in mention_user_ids if user_id})
    encoded = json.dumps(
        [str(text or ""), mentions],
        ensure_ascii=False,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _stored_mentions(target) -> list[str] | None:
    raw = getattr(target, "matrix_mentions", None)
    if raw is None:
        return None
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        log.warning(
            "Некорректное сохранённое состояние упоминаний сообщения MAX %s",
            getattr(target, "max_message_id", None),
        )
        return []
    if not isinstance(parsed, list):
        return []
    return [str(item) for item in parsed if item]


def _mentions_from_matrix_content(content) -> list[str]:
    """Read final Matrix mentions from an original event for legacy rows."""
    if content is None:
        return []
    if hasattr(content, "serialize"):
        raw_content = content.serialize()
    elif isinstance(content, dict):
        raw_content = content
    else:
        return []
    raw_mentions = raw_content.get("m.mentions") if isinstance(raw_content, dict) else None
    if isinstance(raw_mentions, dict):
        values = raw_mentions.get("user_ids") or []
    else:
        values = getattr(raw_mentions, "user_ids", None) or []
    if not isinstance(values, (list, tuple, set)):
        return []
    return [str(value) for value in values if value]


class EditBridge:
    async def handle_matrix_edit(
        self,
        sender,
        content,
        event_id,
        target_event_id,
    ) -> None:
        """Forward a Matrix ``m.replace`` edit to the original MAX message."""
        async with self._edit_lock:
            if not self.mxid or not target_event_id:
                return
            if self.is_direct and self.receiver != sender.mxid:
                log.warning(
                    "%s попытался отредактировать сообщение в чужой личной комнате %s",
                    sender.mxid,
                    self.mxid,
                )
                return
            # Appservice transactions may retry; an already forwarded edit is
            # just as idempotent by event ID as a Matrix reaction is.
            if await db.MessageEdit.get_by_mx_event(self.mxid, event_id):
                return
            target = await db.Message.get_by_mx_event(self.mxid, target_event_id)
            if (
                target is None
                or target.mx_room != self.mxid
                or target.chat_id != self.chat_id
                or target.receiver != self.receiver
            ):
                log.info(
                    "Matrix edit skipped: no matching MAX message; room=%s event=%s target=%s",
                    self.mxid,
                    event_id,
                    target_event_id,
                )
                await self._notify_matrix_edit(
                    "Не удалось изменить сообщение: связь с исходным сообщением MAX не найдена."
                )
                return

            origin = target.origin or ("max" if target.sender_name else "matrix")
            if origin != "matrix":
                log.info(
                    "Matrix edit ignored: message came from MAX; chat=%s target=%s",
                    self.chat_id,
                    target_event_id,
                )
                await self._notify_matrix_edit(
                    "Это сообщение пришло из MAX. Изменить его можно только в MAX."
                )
                return

            original_sender = str(target.sender_mxid) if target.sender_mxid else None
            original_msgtype = target.mx_msgtype
            if original_sender is None or original_msgtype is None:
                try:
                    original_event = await self.main_intent.get_event(
                        self.mxid, target.mx_event
                    )
                except Exception:
                    log.warning(
                        "Не удалось определить исходное событие Matrix для edit: room=%s event=%s",
                        self.mxid,
                        target.mx_event,
                        exc_info=True,
                    )
                else:
                    original_content = _field(original_event, "content", None)
                    if original_sender is None:
                        original_sender = str(_field(original_event, "sender", "") or "") or None
                    if original_msgtype is None:
                        original_msgtype = _msgtype_value(
                            _field(original_content, "msgtype", None)
                        )

            if original_sender is None or original_sender != sender.mxid:
                log.warning(
                    "Matrix edit ignored: sender is not the original author; "
                    "room=%s event=%s target=%s",
                    self.mxid,
                    event_id,
                    target_event_id,
                )
                return

            if not _is_text_msgtype(original_msgtype):
                log.info(
                    "Matrix edit of non-text message is not supported: room=%s target=%s type=%s",
                    self.mxid,
                    target_event_id,
                    original_msgtype,
                )
                await self._notify_matrix_edit(
                    "Редактирование вложений и подписей из Matrix пока не поддерживается: "
                    "изменён только текст сообщений."
                )
                return
            new_msgtype = _msgtype_value(_field(content, "msgtype", None))
            if new_msgtype and not _is_text_msgtype(new_msgtype):
                await self._notify_matrix_edit(
                    "Редактирование вложений и подписей из Matrix пока не поддерживается: "
                    "изменён только текст сообщений."
                )
                return
            new_text = str(_field(content, "body", "") or "")
            if not new_text:
                await self._notify_matrix_edit(
                    "MAX не позволяет сохранить сообщение с пустым текстом. "
                    "Введите новый текст или отправьте новое сообщение."
                )
                return
            if not getattr(sender, "max_client", None) or not sender.max_client.is_ready:
                await self._notify_matrix_edit(
                    "Не удалось изменить сообщение в MAX: ваш MAX-аккаунт не подключён."
                )
                return

            fingerprint = edit_fingerprint(new_text)
            if target.edit_fingerprint == fingerprint:
                await self._store_matrix_edit(
                    event_id, target, sender.mxid, origin="matrix",
                )
                return

            try:
                edited = await sender.max_client.edit_message(
                    chat_id=int(self.chat_id),
                    message_id=int(target.max_message_id),
                    text=new_text,
                )
            except MaxEditError as exc:
                log.warning(
                    "Matrix -> MAX edit refused: chat=%s message=%s reason=%s",
                    self.chat_id,
                    target.max_message_id,
                    exc,
                )
                await self._notify_matrix_edit(str(exc))
                return
            except Exception:
                log.exception(
                    "Matrix -> MAX edit failed: chat=%s message=%s event=%s",
                    self.chat_id,
                    target.max_message_id,
                    event_id,
                )
                await self._notify_matrix_edit(
                    "MAX не принял изменение сообщения. Исходный текст в MAX не изменён."
                )
                return

            target.edit_fingerprint = fingerprint
            revision = max_edit_revision(edited)
            if revision is not None:
                target.edit_max_timestamp = revision
            await target.save_edit_state()
            await self._store_matrix_edit(
                event_id, target, sender.mxid, origin="matrix",
            )
            log.info(
                "Matrix -> MAX edit: chat=%s message=%s event=%s",
                self.chat_id,
                target.max_message_id,
                event_id,
            )

    async def handle_max_message_edit(self, source, message, chat_info=None) -> None:
        """Bridge an edited MAX message as an ``m.replace`` Matrix event."""
        message_chat_id = _field(message, "chat_id", None)
        if message_chat_id is None or str(message_chat_id) != self.chat_id:
            return
        max_message_id = str(_field(message, "id", None) or "")
        if not max_message_id:
            return

        async with self._edit_lock:
            if not self.mxid:
                return
            if self.is_direct and self.receiver != source.mxid:
                return
            try:
                target = await db.Message.get_primary_by_max_id(
                    self.chat_id, self.receiver, max_message_id,
                )
            except Exception:
                log.exception(
                    "Не удалось найти исходное сообщение для MAX edit: chat=%s message=%s",
                    self.chat_id,
                    max_message_id,
                )
                return
            if target is None or target.mx_room != self.mxid:
                log.debug(
                    "MAX edit skipped: no Matrix message for chat=%s message=%s",
                    self.chat_id,
                    max_message_id,
                )
                return

            origin = target.origin or ("max" if target.sender_name else None)
            if origin != "max":
                if origin == "matrix":
                    log.info(
                        "MAX edit ignored for Matrix-originated message: chat=%s message=%s",
                        self.chat_id,
                        max_message_id,
                    )
                else:
                    log.warning(
                        "MAX edit skipped: message origin is unknown; chat=%s message=%s",
                        self.chat_id,
                        max_message_id,
                    )
                return

            message_sender = _field(message, "sender", None)
            if target.sender_max_id is None:
                log.warning(
                    "MAX edit skipped: original MAX author is unknown; chat=%s message=%s",
                    self.chat_id,
                    max_message_id,
                )
                return
            # MAX only lets the author edit a message. Some compact push
            # payloads omit sender, so verify it only when MAX supplied it.
            if (
                message_sender is not None
                and str(message_sender) != str(target.sender_max_id)
            ):
                log.warning(
                    "MAX edit ignored: sender does not match original MAX author; "
                    "chat=%s message=%s sender=%s original=%s",
                    self.chat_id,
                    max_message_id,
                    message_sender,
                    target.sender_max_id,
                )
                return

            new_text = str(_field(message, "text", "") or "").strip()
            mention_user_ids = await resolve_matrix_mention_users(self, source, message)
            fingerprint = edit_fingerprint(new_text, mention_user_ids)
            revision = max_edit_revision(message)
            if target.edit_fingerprint == fingerprint:
                if revision is not None and (
                    target.edit_max_timestamp is None
                    or revision > target.edit_max_timestamp
                ):
                    # The content is already mirrored, but remember the newer
                    # revision so an older duplicate cannot overwrite it.
                    target.edit_max_timestamp = revision
                    await target.save_edit_state()
                log.debug(
                    "MAX edit already mirrored: chat=%s message=%s",
                    self.chat_id,
                    max_message_id,
                )
                return
            if (
                revision is not None
                and target.edit_max_timestamp is not None
                and revision < target.edit_max_timestamp
            ):
                log.info(
                    "Stale MAX edit skipped: chat=%s message=%s revision=%s latest=%s",
                    self.chat_id,
                    max_message_id,
                    revision,
                    target.edit_max_timestamp,
                )
                return

            # A replacement event must have the same sender as the target.
            # The original writer may differ from the current relay setting
            # (for example after enabling group ghosts in an existing room),
            # so use the writer stored with the original mapping.
            bot = self.az.intent
            bot_mxid = str(bot.mxid)
            original_sender = (
                str(target.sender_mxid) if target.sender_mxid else None
            )
            original_event = None
            if original_sender is None:
                # Pre-v13 rows do not have sender_mxid. The bot can read every
                # shared room, while a DM may contain only the two ghosts.
                for reader in (bot,):
                    try:
                        original_event = await reader.get_event(
                            self.mxid, target.mx_event
                        )
                    except Exception:
                        log.debug(
                            "Не удалось прочитать исходное событие Matrix через %s: "
                            "room=%s event=%s",
                            reader.mxid,
                            self.mxid,
                            target.mx_event,
                            exc_info=True,
                        )
                    else:
                        break
                if original_event is None:
                    legacy_puppet = await Puppet.get_by_max_id(target.sender_max_id)
                    if legacy_puppet is not None:
                        try:
                            original_event = await legacy_puppet.intent.get_event(
                                self.mxid, target.mx_event
                            )
                        except Exception:
                            log.debug(
                                "Не удалось прочитать исходное событие Matrix через ghost %s: "
                                "room=%s event=%s",
                                legacy_puppet.intent.mxid,
                                self.mxid,
                                target.mx_event,
                                exc_info=True,
                            )
                if original_event is None:
                    log.warning(
                        "MAX edit skipped: cannot read original Matrix event to "
                        "determine its sender; room=%s event=%s",
                        self.mxid,
                        target.mx_event,
                    )
                    return
                original_sender = str(
                    _field(original_event, "sender", "") or ""
                ) or None
                if original_sender is None:
                    log.warning(
                        "MAX edit skipped: original Matrix event has no sender; "
                        "room=%s event=%s",
                        self.mxid,
                        target.mx_event,
                    )
                    return

            relay_style = not self.is_direct and original_sender == bot_mxid
            if original_sender == bot_mxid:
                send_intent = bot
                sender_name = target.sender_name or (
                    await self._resolve_group_sender_name(
                        source, target.sender_max_id, chat_info,
                    )
                )
            else:
                if not target.sender_max_id:
                    log.warning(
                        "MAX edit skipped: original author is unknown; chat=%s message=%s",
                        self.chat_id,
                        max_message_id,
                    )
                    return
                puppet = await Puppet.get_by_max_id(target.sender_max_id)
                if (
                    puppet is None
                    or str(puppet.intent.mxid) != original_sender
                ):
                    log.warning(
                        "MAX edit skipped: cannot reproduce original Matrix sender; "
                        "room=%s target=%s stored_sender=%s author=%s",
                        self.mxid,
                        target.mx_event,
                        original_sender,
                        target.sender_max_id,
                    )
                    return
                send_intent = puppet.intent
                sender_name = (
                    target.sender_name
                    or puppet.name
                    or f"MAX {target.sender_max_id}"
                )

            original_type = target.mx_msgtype
            previous_mentions = _stored_mentions(target)
            original_content = (
                _field(original_event, "content", None)
                if original_event is not None
                else None
            )
            needs_original_event = (
                original_type is None
                or _is_media_msgtype(original_type)
                or previous_mentions is None
            )
            if needs_original_event and original_content is None:
                try:
                    original_event = await send_intent.get_event(
                        self.mxid, target.mx_event
                    )
                except Exception:
                    log.warning(
                        "Не удалось получить исходное Matrix-событие для MAX edit: "
                        "room=%s event=%s",
                        self.mxid,
                        target.mx_event,
                        exc_info=True,
                    )
                else:
                    original_content = _field(original_event, "content", None)
            if original_content is not None:
                if original_type is None:
                    original_type = _msgtype_value(
                        _field(original_content, "msgtype", None)
                    )
                if previous_mentions is None:
                    previous_mentions = _mentions_from_matrix_content(
                        original_content
                    )

            if original_type is None:
                log.warning(
                    "MAX edit skipped: cannot determine original Matrix type; "
                    "room=%s event=%s",
                    self.mxid,
                    target.mx_event,
                )
                return
            if previous_mentions is None:
                previous_mentions = []
            try:
                content = self._build_max_edit_content(
                    original_type=original_type,
                    original_content=original_content,
                    new_text=new_text,
                    sender_name=sender_name,
                    group_relay=relay_style,
                    mention_user_ids=mention_user_ids,
                    previous_mentions=previous_mentions,
                    target_event_id=target.mx_event,
                )
            except ValueError as exc:
                log.warning(
                    "MAX edit skipped: %s; room=%s message=%s",
                    exc,
                    self.mxid,
                    max_message_id,
                )
                return

            edit_event_id = await self._send_message(
                send_intent, content, EventType.ROOM_MESSAGE
            )
            target.edit_fingerprint = fingerprint
            if revision is not None:
                target.edit_max_timestamp = revision
            target.matrix_mentions = json.dumps(
                sorted(set(mention_user_ids)), ensure_ascii=False
            )
            await target.save_edit_state()
            await self._store_matrix_edit(
                edit_event_id, target, send_intent.mxid, origin="max",
            )
            log.info(
                "MAX -> Matrix edit: chat=%s message=%s target=%s edit=%s",
                self.chat_id,
                max_message_id,
                target.mx_event,
                edit_event_id,
            )

    @staticmethod
    def _build_max_edit_content(
        *,
        original_type: str,
        original_content,
        new_text: str,
        sender_name: str,
        group_relay: bool,
        mention_user_ids,
        previous_mentions,
        target_event_id,
    ):
        if _is_media_msgtype(original_type):
            if original_content is None or not hasattr(original_content, "set_edit"):
                raise ValueError("нет исходного медиа-события Matrix")
            # Mautrix content contains ExtensibleEnum values that deepcopy
            # cannot reconstruct. Round-trip through its JSON representation
            # instead; this also preserves voice flags and unknown keys.
            raw = (
                original_content.serialize()
                if hasattr(original_content, "serialize")
                else dict(original_content)
            )
            raw.pop("m.relates_to", None)
            raw.pop("m.new_content", None)
            content = MediaMessageEventContent.deserialize(raw)
            if new_text:
                content.body = (
                    f"{sender_name}: {new_text}" if group_relay else new_text
                )
            else:
                # Clearing a MAX caption restores the original filename body.
                content.body = str(_field(original_content, "body", "") or "")
            # The bridge emits plain body text; stale HTML from another client
            # must not override the edited caption in m.new_content.
            if hasattr(content, "format"):
                content.format = None
            if hasattr(content, "formatted_body"):
                content.formatted_body = None
        else:
            body = f"{sender_name}: {new_text}" if group_relay else new_text
            content = TextMessageEventContent(
                msgtype=MessageType.TEXT,
                body=body,
            )

        add_matrix_mentions(content, mention_user_ids)
        content.set_edit(target_event_id)
        data = content.serialize()
        new_content = data.get("m.new_content")
        if not isinstance(new_content, dict):
            raise ValueError("не удалось собрать m.new_content")

        final_mentions = [str(user_id) for user_id in mention_user_ids if user_id]
        new_content["m.mentions"] = {"user_ids": final_mentions}
        # Matrix push rules inspect the outer m.mentions only for users newly
        # mentioned by this edit; the complete final set lives in new_content.
        previous = set(previous_mentions or [])
        newly_mentioned = [
            user_id for user_id in final_mentions if user_id not in previous
        ]
        if newly_mentioned:
            data["m.mentions"] = {"user_ids": newly_mentioned}
        else:
            data.pop("m.mentions", None)
        return data

    async def _store_matrix_edit(
        self,
        edit_event_id,
        target,
        sender_mxid,
        *,
        origin: str,
    ) -> None:
        await db.MessageEdit(
            db=db.MessageEdit.db,
            mx_event=edit_event_id,
            mx_room=self.mxid,
            target_mx_event=target.mx_event,
            chat_id=self.chat_id,
            receiver=self.receiver,
            max_message_id=target.max_message_id,
            sender_mxid=UserID(str(sender_mxid)),
            origin=origin,
        ).insert()

    async def _notify_matrix_edit(self, text: str) -> None:
        if not self.mxid:
            return
        try:
            # Portal.main_intent is the remote contact's ghost in a DM. A
            # diagnostic must come from the system bot, never from the contact.
            bot = self.az.intent
            if self.is_direct:
                # A DM created by the contact ghost does not automatically
                # contain the bot. Invite the bot via that admin ghost, the
                # same pattern used for mirrored own-account reactions.
                inviter = await self.get_dm_puppet()
                if inviter is None:
                    raise RuntimeError("DM contact ghost is not available")
                await bot.ensure_joined(self.mxid, bot=inviter.intent)
            else:
                await bot.ensure_joined(self.mxid)
            await bot.send_notice(self.mxid, text)
        except Exception:
            log.warning(
                "Не удалось отправить уведомление об ошибке редактирования в %s",
                self.mxid,
                exc_info=True,
            )
