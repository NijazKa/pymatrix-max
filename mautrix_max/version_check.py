from __future__ import annotations

import asyncio
import json
import logging
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp

from pymax import __version__ as PYMAX_VENDOR_VERSION
from pymax.config import APP_VERSIONS

from . import __version__ as BRIDGE_VERSION

log = logging.getLogger("mau.version")

PYMAX_PYPI_JSON = "https://pypi.org/pypi/maxapi-python/json"
BRIDGE_GITHUB_LATEST = "https://api.github.com/repos/NijazKa/pymatrix-max/releases/latest"
# The vendored tree contains local bridge patches. This is the newest upstream
# PyMax auth/session compatibility level that has been reviewed and merged.
PYMAX_COMPAT_BASELINE = "2.4.0"


_VERSION_RE = re.compile(r"\d+")


def version_tuple(value: str | None) -> tuple[int, ...]:
    """Turn common release strings (v2.4.0, 2.4.0+local) into comparable tuples."""
    if not value:
        return ()
    core = str(value).strip().lstrip("vV").split("+", 1)[0].split("-", 1)[0]
    numbers = _VERSION_RE.findall(core)
    return tuple(int(number) for number in numbers[:4])


def is_newer(candidate: str | None, current: str | None) -> bool:
    candidate_tuple = version_tuple(candidate)
    current_tuple = version_tuple(current)
    if not candidate_tuple or not current_tuple:
        return False
    length = max(len(candidate_tuple), len(current_tuple))
    candidate_tuple += (0,) * (length - len(candidate_tuple))
    current_tuple += (0,) * (length - len(current_tuple))
    return candidate_tuple > current_tuple


@dataclass
class VersionStatus:
    bridge_current: str = BRIDGE_VERSION
    bridge_latest: str | None = None
    pymax_vendor: str = PYMAX_VENDOR_VERSION
    pymax_compat: str = PYMAX_COMPAT_BASELINE
    pymax_latest: str | None = None
    max_app_version: str = "unknown"
    max_build: int | None = None
    checked_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat(timespec="seconds")
    )
    errors: list[str] = field(default_factory=list)

    @property
    def bridge_update_available(self) -> bool:
        return is_newer(self.bridge_latest, self.bridge_current)

    @property
    def pymax_update_available(self) -> bool:
        # Compare against the reviewed upstream compatibility baseline, not the
        # vendored package's historical __version__. Our vendor contains local
        # patches and intentionally is not a byte-for-byte upstream release.
        return is_newer(self.pymax_latest, self.pymax_compat)

    @property
    def update_available(self) -> bool:
        return self.bridge_update_available or self.pymax_update_available

    def format_matrix(self) -> str:
        lines = [
            "**Версии MaxBridge**",
            f"- pymatrix-max: `{self.bridge_current}`"
            + (f" → `{self.bridge_latest}`" if self.bridge_latest else ""),
            f"- vendored PyMax: `{self.pymax_vendor}` (совместимость upstream `{self.pymax_compat}`)"
            + (f" → upstream `{self.pymax_latest}`" if self.pymax_latest else ""),
            f"- MAX Android identity: `{self.max_app_version}`"
            + (f" build `{self.max_build}`" if self.max_build is not None else ""),
        ]

        if self.bridge_update_available:
            lines.append("- ⚠️ Доступна новая версия `pymatrix-max`.")
        if self.pymax_update_available:
            lines.append(
                "- ⚠️ Вышла новая upstream-версия PyMax. Не обновляйте vendor вслепую: "
                "нужно перенести изменения поверх локальных патчей моста."
            )
        if not self.update_available and not self.errors:
            lines.append("- ✅ Проверенные версии актуальны.")
        if self.errors:
            lines.append("- Проверка сети завершилась частично: " + "; ".join(self.errors))

        lines.append(f"- Проверено: `{self.checked_at}`")
        return "\n".join(lines)


async def _fetch_json(
    session: aiohttp.ClientSession,
    url: str,
) -> tuple[int, Any]:
    async with session.get(url) as response:
        status = response.status
        if status == 404:
            return status, None
        response.raise_for_status()
        return status, await response.json(content_type=None)


async def check_versions() -> VersionStatus:
    status = VersionStatus()

    if APP_VERSIONS:
        status.max_app_version = str(APP_VERSIONS[0][0])
        try:
            status.max_build = int(APP_VERSIONS[0][1])
        except (TypeError, ValueError):
            status.max_build = None

    timeout = aiohttp.ClientTimeout(total=12, connect=5)
    headers = {
        "User-Agent": f"pymatrix-max/{BRIDGE_VERSION} version-watch",
        "Accept": "application/json",
    }

    async with aiohttp.ClientSession(timeout=timeout, headers=headers) as session:
        try:
            _, payload = await _fetch_json(session, PYMAX_PYPI_JSON)
            if isinstance(payload, dict):
                info = payload.get("info")
                if isinstance(info, dict) and info.get("version"):
                    status.pymax_latest = str(info["version"])
                else:
                    status.errors.append("PyPI не вернул версию PyMax")
        except Exception as exc:
            log.warning("Не удалось проверить последнюю версию PyMax: %s", exc)
            status.errors.append(f"PyPI: {type(exc).__name__}")

        try:
            http_status, payload = await _fetch_json(session, BRIDGE_GITHUB_LATEST)
            if http_status == 404:
                # A repository without GitHub Releases is not an error. Local
                # version reporting and PyPI monitoring still work.
                status.bridge_latest = None
            elif isinstance(payload, dict):
                tag = payload.get("tag_name")
                if tag:
                    status.bridge_latest = str(tag).lstrip("vV")
                else:
                    status.errors.append("GitHub не вернул tag_name")
        except Exception as exc:
            log.warning("Не удалось проверить релиз pymatrix-max: %s", exc)
            status.errors.append(f"GitHub: {type(exc).__name__}")

    return status


def _state_path(bridge) -> Path:
    session_dir = bridge.config["bridge.max.session_dir"] or "./sessions"
    return Path(session_dir) / "version-watch-state.json"


def _load_state(bridge) -> dict[str, str]:
    path = _state_path(bridge)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except FileNotFoundError:
        return {}
    except Exception:
        log.exception("Не удалось прочитать состояние version-watch из %s", path)
        return {}


def _save_state(bridge, data: dict[str, str]) -> None:
    path = _state_path(bridge)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temp = path.with_suffix(path.suffix + ".tmp")
        temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        temp.replace(path)
        path.chmod(0o600)
    except Exception:
        log.exception("Не удалось сохранить состояние version-watch в %s", path)


async def _admin_management_rooms(bridge) -> list[tuple[str, str]]:
    from . import db as db_module

    rows = await db_module.User.all_with_management_room()
    rooms: list[tuple[str, str]] = []
    seen: set[str] = set()

    for row in rows:
        if not row.management_room:
            continue
        _, _, _, is_admin = bridge.config.get_permissions(str(row.mxid))
        if not is_admin:
            continue
        room_id = str(row.management_room)
        if room_id in seen:
            continue
        seen.add(room_id)
        rooms.append((str(row.mxid), room_id))

    return rooms


async def notify_if_needed(bridge, status: VersionStatus) -> bool:
    """Notify admin management rooms once for each newly-seen upstream release."""
    state = _load_state(bridge)
    changed: list[str] = []

    if status.pymax_update_available and status.pymax_latest:
        if state.get("notified_pymax") != status.pymax_latest:
            changed.append("pymax")

    if status.bridge_update_available and status.bridge_latest:
        if state.get("notified_bridge") != status.bridge_latest:
            changed.append("bridge")

    if not changed:
        return False

    rooms = await _admin_management_rooms(bridge)
    if not rooms:
        log.warning("Найдены обновления %s, но нет management-комнат администраторов", changed)
        return False

    message = "**MaxBridge: обнаружено обновление**\n\n" + status.format_matrix()
    sent = False
    for mxid, room_id in rooms:
        try:
            await bridge.az.intent.send_notice(room_id, message)
            sent = True
            log.info("Уведомление version-watch отправлено: mxid=%s room=%s", mxid, room_id)
        except Exception:
            log.exception("Не удалось отправить version-watch уведомление в %s", room_id)

    if sent:
        if "pymax" in changed and status.pymax_latest:
            state["notified_pymax"] = status.pymax_latest
        if "bridge" in changed and status.bridge_latest:
            state["notified_bridge"] = status.bridge_latest
        _save_state(bridge, state)

    return sent


async def version_watch_loop(bridge) -> None:
    enabled = bridge.config["bridge.version_check.enabled"]
    if enabled is False:
        log.info("Фоновая проверка версий отключена")
        return

    try:
        interval_hours = float(bridge.config["bridge.version_check.interval_hours"] or 24)
    except (TypeError, ValueError):
        interval_hours = 24.0
    interval_seconds = max(interval_hours, 1.0) * 3600

    try:
        initial_delay = float(bridge.config["bridge.version_check.initial_delay_seconds"] or 60)
    except (TypeError, ValueError):
        initial_delay = 60.0
    initial_delay = max(initial_delay, 0.0)

    log.info(
        "Version-watch запущен: interval=%.1fh initial_delay=%.0fs",
        interval_seconds / 3600,
        initial_delay,
    )

    if initial_delay:
        await asyncio.sleep(initial_delay)

    while True:
        try:
            status = await check_versions()
            log.info(
                "Проверка версий: bridge=%s latest_bridge=%s pymax_vendor=%s "
                "pymax_compat=%s latest_pymax=%s max_app=%s build=%s errors=%s",
                status.bridge_current,
                status.bridge_latest,
                status.pymax_vendor,
                status.pymax_compat,
                status.pymax_latest,
                status.max_app_version,
                status.max_build,
                status.errors,
            )
            await notify_if_needed(bridge, status)
        except asyncio.CancelledError:
            raise
        except Exception:
            log.exception("Ошибка фоновой проверки версий")

        await asyncio.sleep(interval_seconds)
