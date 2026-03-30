from __future__ import annotations

import os
import sys
from dataclasses import dataclass
from typing import Literal

from . import __version__

LogLevel = Literal["DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"]
Transport = Literal["stdio", "streamable-http", "sse"]


def _env_float(name: str, default: float, *, minimum: float | None = None) -> float:
    raw = os.environ.get(name)
    if raw is None:
        value = default
    else:
        try:
            value = float(raw)
        except ValueError as exc:
            raise ValueError(f"{name} must be a float, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _env_int(name: str, default: int, *, minimum: int | None = None) -> int:
    raw = os.environ.get(name)
    if raw is None:
        value = default
    else:
        try:
            value = int(raw)
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer, got {raw!r}") from exc
    if minimum is not None and value < minimum:
        raise ValueError(f"{name} must be >= {minimum}, got {value}")
    return value


def _env_choice(name: str, default: str, allowed: set[str]) -> str:
    raw = os.environ.get(name, default)
    if raw not in allowed:
        allowed_text = ", ".join(sorted(allowed))
        raise ValueError(f"{name} must be one of {{{allowed_text}}}, got {raw!r}")
    return raw


def _env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    normalized = raw.strip().lower()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"{name} must be a boolean, got {raw!r}")


@dataclass(frozen=True)
class ServerConfig:
    server_name: str
    server_version: str
    log_level: LogLevel
    transport: Transport
    host: str
    port: int
    debug_print_logs: bool
    debug_print_max_chars: int
    python_executable: str
    tool_timeout_seconds: float
    default_timeout_seconds: float
    max_timeout_seconds: float
    idle_ttl_seconds: float
    max_sessions: int
    worker_start_timeout_seconds: float
    worker_shutdown_timeout_seconds: float
    cleanup_interval_seconds: float
    tombstone_ttl_seconds: float
    stdout_max_chars: int
    stderr_max_chars: int
    traceback_max_chars: int
    result_repr_max_chars: int
    result_json_max_chars: int
    worker_stderr_buffer_chars: int
    protocol_message_max_bytes: int


_ALLOWED_LOG_LEVELS: set[str] = {"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"}


def load_config() -> ServerConfig:
    default_timeout_seconds = _env_float(
        "PYTHON_REPL_MCP_DEFAULT_TIMEOUT_SECONDS",
        30.0,
        minimum=0.001,
    )
    tool_timeout_seconds = _env_float(
        "PYTHON_REPL_MCP_TOOL_TIMEOUT_SECONDS",
        60.0,
        minimum=0.001,
    )
    max_timeout_seconds = _env_float(
        "PYTHON_REPL_MCP_MAX_TIMEOUT_SECONDS",
        120.0,
        minimum=default_timeout_seconds,
    )
    idle_ttl_seconds = _env_float(
        "PYTHON_REPL_MCP_IDLE_TTL_SECONDS",
        3600.0,
        minimum=1.0,
    )
    worker_start_timeout_seconds = _env_float(
        "PYTHON_REPL_MCP_WORKER_START_TIMEOUT_SECONDS",
        10.0,
        minimum=0.5,
    )
    worker_shutdown_timeout_seconds = _env_float(
        "PYTHON_REPL_MCP_WORKER_SHUTDOWN_TIMEOUT_SECONDS",
        1.0,
        minimum=0.1,
    )
    cleanup_interval_seconds = _env_float(
        "PYTHON_REPL_MCP_CLEANUP_INTERVAL_SECONDS",
        30.0,
        minimum=1.0,
    )
    tombstone_ttl_seconds = _env_float(
        "PYTHON_REPL_MCP_TOMBSTONE_TTL_SECONDS",
        86400.0,
        minimum=1.0,
    )

    config = ServerConfig(
        server_name=os.environ.get("PYTHON_REPL_MCP_SERVER_NAME", "copilotPythonRepl"),
        server_version=__version__,
        log_level=_env_choice(
            "PYTHON_REPL_MCP_LOG_LEVEL",
            "WARNING",
            _ALLOWED_LOG_LEVELS,
        ),
        transport=_env_choice(
            "PYTHON_REPL_MCP_TRANSPORT",
            "streamable-http",
            {"stdio", "streamable-http", "sse"},
        ),
        host=os.environ.get("PYTHON_REPL_MCP_HOST", "127.0.0.1"),
        port=_env_int("PYTHON_REPL_MCP_PORT", 8001, minimum=1),
        debug_print_logs=_env_bool("PYTHON_REPL_MCP_DEBUG_PRINT_LOGS", True),
        debug_print_max_chars=_env_int(
            "PYTHON_REPL_MCP_DEBUG_PRINT_MAX_CHARS",
            2_000,
            minimum=128,
        ),
        python_executable=os.environ.get("PYTHON_REPL_MCP_PYTHON_EXECUTABLE", sys.executable),
        tool_timeout_seconds=tool_timeout_seconds,
        default_timeout_seconds=default_timeout_seconds,
        max_timeout_seconds=max_timeout_seconds,
        idle_ttl_seconds=idle_ttl_seconds,
        max_sessions=_env_int("PYTHON_REPL_MCP_MAX_SESSIONS", 32, minimum=1),
        worker_start_timeout_seconds=worker_start_timeout_seconds,
        worker_shutdown_timeout_seconds=worker_shutdown_timeout_seconds,
        cleanup_interval_seconds=cleanup_interval_seconds,
        tombstone_ttl_seconds=tombstone_ttl_seconds,
        stdout_max_chars=_env_int("PYTHON_REPL_MCP_STDOUT_MAX_CHARS", 8_000, minimum=256),
        stderr_max_chars=_env_int("PYTHON_REPL_MCP_STDERR_MAX_CHARS", 4_000, minimum=256),
        traceback_max_chars=_env_int("PYTHON_REPL_MCP_TRACEBACK_MAX_CHARS", 4_000, minimum=256),
        result_repr_max_chars=_env_int("PYTHON_REPL_MCP_RESULT_REPR_MAX_CHARS", 2_000, minimum=128),
        result_json_max_chars=_env_int("PYTHON_REPL_MCP_RESULT_JSON_MAX_CHARS", 8_000, minimum=256),
        worker_stderr_buffer_chars=_env_int(
            "PYTHON_REPL_MCP_WORKER_STDERR_BUFFER_CHARS",
            4_000,
            minimum=256,
        ),
        protocol_message_max_bytes=_env_int(
            "PYTHON_REPL_MCP_PROTOCOL_MESSAGE_MAX_BYTES",
            10 * 1024 * 1024,
            minimum=1024,
        ),
    )

    return config
