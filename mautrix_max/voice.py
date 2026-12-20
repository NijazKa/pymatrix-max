"""Voice-message metadata shared by the Matrix and MAX sides of the bridge."""
from __future__ import annotations

import base64
import binascii
import json
import math
import re
import struct
from typing import Any

MATRIX_VOICE_BODY = "Voice message"
MATRIX_VOICE_MARKERS = (
    "org.matrix.msc3245.voice",
    "org.matrix.msc2516.voice",
    "m.voice",
)
MATRIX_AUDIO_METADATA = (
    "org.matrix.msc1767.audio",
    "m.audio",
)
MATRIX_WAVEFORM_KEY = "org.matrix.msc1767.audio"
MATRIX_VOICE_KEY = "org.matrix.msc3245.voice"

_WAVEFORM_MIN_POINTS = 30
_WAVEFORM_MAX_POINTS = 120
_WAVEFORM_DEFAULT_POINTS = 80
_WAVEFORM_SCALE = 1024
_MISSING = object()


def _content_get(content, key: str, default=None):
    if isinstance(content, dict):
        return content.get(key, default)
    try:
        return content[key]
    except (KeyError, AttributeError, TypeError):
        return default


def _attr_value(value, key: str, default=None):
    if isinstance(value, dict):
        return value.get(key, default)
    return getattr(value, key, default)


def positive_duration_ms(value) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, float) and not math.isfinite(value):
        return None
    try:
        result = int(value)
    except (TypeError, ValueError, OverflowError):
        return None
    return result if result > 0 else None


def _is_audio_message(content) -> bool:
    msgtype = getattr(content, "msgtype", None)
    if msgtype is None:
        msgtype = _content_get(content, "msgtype")
    return getattr(msgtype, "value", msgtype) == "m.audio"


def is_matrix_voice(content) -> bool:
    """Return whether a Matrix ``m.audio`` event is a native voice message."""
    if not _is_audio_message(content):
        return False
    for key in MATRIX_VOICE_MARKERS:
        marker = _content_get(content, key, _MISSING)
        if marker is not _MISSING and marker is not None:
            return True
    return False


def matrix_voice_duration_ms(content) -> int | None:
    """Read duration in milliseconds from the standard or MSC1767 field."""
    info = _attr_value(content, "info")
    duration = positive_duration_ms(_attr_value(info, "duration"))
    if duration is not None:
        return duration
    for key in MATRIX_AUDIO_METADATA:
        metadata = _content_get(content, key)
        duration = positive_duration_ms(_attr_value(metadata, "duration"))
        if duration is not None:
            return duration
    return None


def ogg_opus_duration_ms(data: bytes | bytearray | memoryview) -> int | None:
    """Read an Ogg/Opus duration from page granule positions without ffmpeg.

    Matrix voice messages are specified as Ogg/Opus. MAX accepts the same
    container for native voice notes. Parsing only the headers avoids depending
    on FFmpeg or the optional tinytag package in the production image.
    """
    if not isinstance(data, (bytes, bytearray, memoryview)):
        return None
    payload = bytes(data)
    total = len(payload)
    offset = 0
    serial = None
    preskip = 0
    last_granule = None

    while offset + 27 <= total and payload[offset : offset + 4] == b"OggS":
        segment_count = payload[offset + 26]
        table_start = offset + 27
        body_start = table_start + segment_count
        if body_start > total:
            return None
        body_size = sum(payload[table_start:body_start])
        body_end = body_start + body_size
        if body_end > total:
            return None

        granule = struct.unpack_from("<Q", payload, offset + 6)[0]
        stream_serial = struct.unpack_from("<I", payload, offset + 14)[0]
        body = payload[body_start:body_end]
        if serial is None and body.startswith(b"OpusHead"):
            serial = stream_serial
            if len(body) >= 12:
                preskip = struct.unpack_from("<H", body, 10)[0]
        if serial == stream_serial and granule != 0xFFFFFFFFFFFFFFFF:
            last_granule = granule
        offset = body_end

    if serial is None or last_granule is None or last_granule == 0:
        return None
    samples = last_granule - preskip if last_granule > preskip else last_granule
    if samples <= 0:
        return None
    # Ogg/Opus granule positions count samples at 48 kHz.
    return max(1, (samples * 1000 + 24000) // 48000)


def _number_list(value: Any) -> list[int]:
    if not isinstance(value, (list, tuple)):
        raise ValueError("not a list")
    result = []
    for item in value:
        if isinstance(item, bool) or not isinstance(item, (int, float)):
            raise ValueError("not numeric")
        if isinstance(item, float) and not math.isfinite(item):
            raise ValueError("not finite")
        result.append(int(item))
    if not result:
        raise ValueError("empty")
    return result


def _decoded_wave_candidates(raw) -> list[list[int]]:
    if raw is None:
        return []
    if isinstance(raw, (bytes, bytearray, memoryview)):
        data = list(bytes(raw))
        return [data] if data else []
    if isinstance(raw, (list, tuple)):
        try:
            return [_number_list(raw)]
        except ValueError:
            return []
    if not isinstance(raw, str):
        return []

    text = raw.strip()
    if not text:
        return []
    candidates: list[list[int]] = []

    if text.startswith("["):
        try:
            candidates.append(_number_list(json.loads(text)))
        except (ValueError, TypeError, json.JSONDecodeError):
            pass
    if "," in text or re.fullmatch(r"\d+(?:\s+\d+)+", text):
        try:
            candidates.append([int(token) for token in re.split(r"[,\s]+", text) if token])
        except (ValueError, OverflowError):
            pass

    compact = re.sub(r"\s+", "", text)
    if len(compact) >= 2 and len(compact) % 2 == 0 and re.fullmatch(r"[0-9a-fA-F]+", compact):
        try:
            decoded = bytes.fromhex(compact)
        except ValueError:
            pass
        else:
            if decoded:
                candidates.append(list(decoded))

    padded = compact + "=" * (-len(compact) % 4)
    try:
        decoded = base64.b64decode(padded, validate=True)
    except (binascii.Error, ValueError):
        pass
    else:
        if decoded:
            candidates.append(list(decoded))

    # Pydantic decodes a wire-level bin string as UTF-8 before it reaches us.
    # Re-encoding restores the original byte values for an unencoded waveform.
    encoded = text.encode("utf-8")
    if encoded:
        candidates.append(list(encoded))
    return candidates


def matrix_waveform_from_max(raw) -> list[int]:
    """Convert MAX waveform bytes/text into Element-compatible 0..1024 bars."""
    candidates = _decoded_wave_candidates(raw)
    in_range = [
        values for values in candidates
        if _WAVEFORM_MIN_POINTS <= len(values) <= _WAVEFORM_MAX_POINTS
    ]
    if in_range:
        values = min(
            in_range,
            key=lambda item: abs(len(item) - _WAVEFORM_DEFAULT_POINTS),
        )
    elif candidates:
        values = max(candidates, key=len)
    else:
        return [0] * _WAVEFORM_DEFAULT_POINTS

    values = [max(0, value) for value in values]
    largest = max(values, default=0)
    if 0 < largest <= 255:
        values = [round(value * _WAVEFORM_SCALE / 255) for value in values]
    elif largest > _WAVEFORM_SCALE:
        values = [
            round(value * _WAVEFORM_SCALE / largest) for value in values
        ]
    else:
        values = [min(value, _WAVEFORM_SCALE) for value in values]

    if len(values) < _WAVEFORM_MIN_POINTS:
        repeat = math.ceil(_WAVEFORM_MIN_POINTS / len(values))
        values = [value for value in values for _ in range(repeat)]
    if len(values) > _WAVEFORM_MAX_POINTS:
        step = math.ceil(len(values) / _WAVEFORM_MAX_POINTS)
        values = values[::step]
    return values


def add_matrix_voice_metadata(
    content,
    *,
    duration_ms: int | None,
    waveform: list[int] | None = None,
) -> None:
    """Mark an existing Matrix ``m.audio`` content as a native voice message."""
    duration = positive_duration_ms(duration_ms)
    bars = list(waveform) if waveform else [0] * _WAVEFORM_DEFAULT_POINTS
    audio = {"waveform": bars}
    if duration is not None:
        audio["duration"] = duration
    content.body = MATRIX_VOICE_BODY
    content[MATRIX_WAVEFORM_KEY] = audio
    content[MATRIX_VOICE_KEY] = {}
