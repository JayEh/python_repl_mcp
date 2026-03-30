from __future__ import annotations

import sys
import threading
from typing import Any

from .utils import format_datetime, truncate_middle, utc_now

_PRINT_LOCK = threading.Lock()


def _format_header(timestamp: str, event: str, fields: dict[str, Any] | None = None) -> str:
    prefix = f"[python-repl-mcp {timestamp}] {event}"
    if not fields:
        return prefix
    parts: list[str] = []
    for key, value in fields.items():
        if value is None:
            continue
        parts.append(f"{key}={value!r}")
    if not parts:
        return prefix
    return f"{prefix} {' '.join(parts)}"


def emit_debug_event(
    enabled: bool,
    event: str,
    *,
    fields: dict[str, Any] | None = None,
    text_fields: dict[str, str | None] | None = None,
    max_chars: int = 2_000,
) -> None:
    if not enabled:
        return

    timestamp = format_datetime(utc_now()) or ""
    lines = [_format_header(timestamp, event, fields)]
    if text_fields:
        for label, raw_text in text_fields.items():
            if not raw_text:
                continue
            preview = truncate_middle(raw_text.replace("\r\n", "\n"), max_chars)
            lines.append(_format_header(timestamp, f"{event}.{label}"))
            for line in preview.text.splitlines() or [""]:
                lines.append(f"  {line}")

    with _PRINT_LOCK:
        for line in lines:
            print(line, file=sys.stderr, flush=True)
