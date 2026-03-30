from __future__ import annotations

import datetime as _dt
import json
import secrets
import string
import threading
from dataclasses import dataclass
from typing import Any

UTC = _dt.timezone.utc
SESSION_ID_ALPHABET = string.ascii_lowercase + string.digits


@dataclass(frozen=True)
class TruncatedText:
    text: str
    truncated: bool


@dataclass(frozen=True)
class JsonSerializationResult:
    value: Any | None
    available: bool
    omitted_reason: str | None


class RingTextBuffer:
    def __init__(self, max_chars: int) -> None:
        self._max_chars = max_chars
        self._lock = threading.Lock()
        self._buffer = ""
        self._start_offset = 0
        self._end_offset = 0

    def clear(self) -> None:
        with self._lock:
            self._buffer = ""
            self._start_offset = 0
            self._end_offset = 0

    def append(self, text: str) -> None:
        if not text:
            return
        with self._lock:
            self._buffer += text
            self._end_offset += len(text)
            overflow = len(self._buffer) - self._max_chars
            if overflow > 0:
                self._buffer = self._buffer[overflow:]
                self._start_offset += overflow

    def cursor(self) -> int:
        with self._lock:
            return self._end_offset

    def since(self, cursor: int) -> tuple[str, bool]:
        with self._lock:
            if cursor < self._start_offset:
                return self._buffer, True
            start = cursor - self._start_offset
            return self._buffer[start:], False

    def snapshot(self) -> str:
        with self._lock:
            return self._buffer


def utc_now() -> _dt.datetime:
    return _dt.datetime.now(tz=UTC)


def format_datetime(value: _dt.datetime | None) -> str | None:
    if value is None:
        return None
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def new_session_id() -> str:
    return "".join(secrets.choice(SESSION_ID_ALPHABET) for _ in range(6))


def new_request_id() -> str:
    return secrets.token_hex(16)


def truncate_middle(text: str | None, max_chars: int) -> TruncatedText:
    if text is None:
        return TruncatedText(text="", truncated=False)
    if len(text) <= max_chars:
        return TruncatedText(text=text, truncated=False)
    if max_chars < 20:
        return TruncatedText(text=text[:max_chars], truncated=True)
    marker = "\n... [truncated] ...\n"
    remaining = max_chars - len(marker)
    if remaining <= 0:
        return TruncatedText(text=text[:max_chars], truncated=True)
    head = remaining // 2
    tail = remaining - head
    return TruncatedText(text=f"{text[:head]}{marker}{text[-tail:]}", truncated=True)


def ensure_json_serializable(value: Any, max_chars: int) -> JsonSerializationResult:
    try:
        encoded = json.dumps(value, ensure_ascii=False, allow_nan=False)
    except (TypeError, ValueError):
        return JsonSerializationResult(value=None, available=False, omitted_reason="not_json_serializable")
    if len(encoded) > max_chars:
        return JsonSerializationResult(value=None, available=False, omitted_reason="too_large")
    return JsonSerializationResult(value=value, available=True, omitted_reason=None)


def safe_repr(value: Any) -> tuple[str, bool]:
    try:
        return repr(value), False
    except Exception as exc:  # pragma: no cover - rare but deliberate defensive behavior
        return f"<repr failed: {type(exc).__name__}: {exc}>", True
