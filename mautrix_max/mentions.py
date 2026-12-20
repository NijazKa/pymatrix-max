"""Native MAX mention elements and Matrix ``m.mentions`` metadata."""
from __future__ import annotations

from . import db as db_module

MATRIX_MENTIONS_KEY = "m.mentions"
_MAX_MENTION_TYPES = {"USER_MENTION", "MENTION"}
_MAX_MENTION_KEYS = ("userId", "user_id")


def _field(value, key: str, default=None):
    if value is None:
        return default
    if isinstance(value, dict):
        return value.get(key, default)
    extra = getattr(value, "model_extra", None)
    if isinstance(extra, dict) and key in extra:
        return extra[key]
    return getattr(value, key, default)


def _max_user_id(value) -> str | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, int):
        return str(value) if value > 0 else None
    if isinstance(value, str):
        text = value.strip()
        if text.isdigit() and int(text) > 0:
            return str(int(text))
    return None


def extract_max_mention_user_ids(message) -> list[str]:
    """Return mentioned MAX user IDs from an incoming Message payload.

    MAX uses ``{"type": "USER_MENTION", "userId": 123}`` internally. The
    Bot API spelling ``user_mention``/``user_id`` and nested ``attributes``
    are accepted as well because PyMax preserves extra element fields.
    """
    elements = _field(message, "elements", None) or []
    result: list[str] = []
    for element in elements:
        element_type = _field(element, "type", "")
        if str(element_type or "").upper() not in _MAX_MENTION_TYPES:
            continue
        for container in (element, _field(element, "attributes", None)):
            for key in _MAX_MENTION_KEYS:
                user_id = _max_user_id(_field(container, key, None))
                if user_id is not None and user_id not in result:
                    result.append(user_id)
    return result


def add_matrix_mentions(content, user_ids) -> None:
    """Attach intentional-mention metadata to Matrix message event content.

    Always includes the object, even with an empty list, so homeservers do not
    fall back to legacy display-name matching for unmentioned plain text.
    """
    normalized: list[str] = []
    for user_id in user_ids:
        value = str(user_id)
        if value and value not in normalized:
            normalized.append(value)
    content[MATRIX_MENTIONS_KEY] = {"user_ids": normalized}


async def own_max_user_id(client) -> str | None:
    """Read the authenticated MAX account ID from a wrapper without I/O."""
    if client is None:
        return None
    try:
        me = await client.get_me()
    except Exception:
        return None
    for container in (
        getattr(me, "contact", None),
        me,
        getattr(me, "profile", None),
    ):
        user_id = _max_user_id(_field(container, "id", None))
        if user_id is not None:
            return user_id
    return None


async def resolve_matrix_mention_users(portal, source, message) -> list[str]:
    """Map MAX mentions to real Matrix accounts participating in this portal."""
    mentioned = set(extract_max_mention_user_ids(message))
    if not mentioned:
        return []

    from .user import User

    targets: list[str] = []
    if portal.is_direct:
        receiver = portal.receiver
        if not receiver:
            return []
        user = source if getattr(source, "mxid", None) == receiver else User.by_mxid.get(receiver)
        if user is None:
            try:
                user = await User.get_by_mxid(receiver, create=False)
            except Exception:
                user = None
        if user is None:
            return []
        own_id = await own_max_user_id(getattr(user, "max_client", None))
        return [str(receiver)] if own_id in mentioned else []

    candidates = set(await db_module.PortalUser.get_users(portal.chat_id))
    source_mxid = getattr(source, "mxid", None)
    if source_mxid:
        candidates.add(source_mxid)
    for mxid in sorted(candidates):
        user = source if mxid == source_mxid else User.by_mxid.get(mxid)
        if user is None:
            try:
                user = await User.get_by_mxid(mxid, create=False)
            except Exception:
                user = None
        if user is None:
            continue
        client = getattr(user, "max_client", None)
        if client is None or not getattr(client, "is_ready", False):
            continue
        own_id = await own_max_user_id(client)
        if own_id in mentioned and str(mxid) not in targets:
            targets.append(str(mxid))
    return targets
