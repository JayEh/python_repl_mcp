from __future__ import annotations

import atexit
import json
from functools import lru_cache
from typing import Annotated

from mcp.server.fastmcp import Context, FastMCP
from mcp.types import CallToolResult, TextContent

from .config import load_config
from .debug import emit_debug_event
from .manager import SessionManager
from .models import ExecuteResponse, ResetSessionResponse


@lru_cache(maxsize=1)
def get_manager() -> SessionManager:
    manager = SessionManager(load_config())
    atexit.register(manager.shutdown)
    return manager


_CONFIG = load_config()
mcp = FastMCP(
    _CONFIG.server_name,
    instructions=(
        "Stateful local Python REPL. Use python to run code inside your implicit session. "
        "Every bare top-level expression echoes into stdout in execution order, not just the last one, "
        "and print(...) is still useful for explicit formatting. "
        "The python tool always returns stdout, stderr, and session_id. "
        "Failures are marked with the MCP error flag and include error_type; timeouts may also include state_preserved. "
        "Session changes include session_event, and truncation is only reported when a stream was shortened. "
        "Default output caps are 8000 chars for stdout, 4000 for stderr, 4000 for tracebacks, and 2000 for echoed repr values. "
        "Each MCP client gets its own hidden session, which persists until reset or idle expiry. "
        "Each python call has a fixed runtime limit, 60 seconds by default. "
        "Timeouts have two paths. Interruptible code is stopped in-process and keeps the same session alive with state_preserved=true. "
        "Uninterruptible blocking operations such as time.sleep(), blocking file I/O, or blocking network waits cannot be stopped in-process. "
        "In that fallback path the worker is killed and replaced, state_preserved=false, a new session_id is returned, and in-memory state is lost."
    ),
    log_level=_CONFIG.log_level,
    host=_CONFIG.host,
    port=_CONFIG.port,
)


def _tool_result_from_execute_response(response: ExecuteResponse) -> CallToolResult:
    structured = response.to_structured_content()
    return CallToolResult(
        content=[TextContent(type="text", text=json.dumps(structured, indent=2))],
        structuredContent=structured,
        isError=response.error_type is not None,
    )


@mcp.tool()
def python(
    code: str,
    ctx: Context,
) -> Annotated[CallToolResult, ExecuteResponse]:
    """
    Execute Python code inside a persistent, per-client REPL session.

    This is a stateful REPL, not a one-shot script runner:
    - Variables, imports, and in-process state persist across calls for the same client.
    - Use `reset_session()` to clear that state and start with a fresh session.
    - Every bare top-level expression echoes into `stdout` automatically, in execution order, like a REPL displayhook.
    - Use `print(...)` when you want explicit formatting or selective output.
    - `_` tracks the last non-`None` bare-expression result displayed by the REPL.
    - The response always includes `stdout`, `stderr`, and `session_id`.
    - Failures set the MCP tool result `isError=true` and include `error_type`.
    - Timeouts may also include `state_preserved`, session changes include `session_event`, and truncation is only reported when a stream was shortened.
    - Default output caps are 8000 chars for `stdout`, 4000 for `stderr`, 4000 for tracebacks, and 2000 for echoed repr values.
    - Code runs locally and can read or write files and otherwise affect the local machine state.
    - Keep output compact. Large outputs are less useful than storing data in variables and inspecting only what you need.
    - Each call has a fixed timeout determined by server configuration; the default is 60 seconds.
    - Timeout behavior has two paths.
    - Normal timeout (`interruptible`): code that can be interrupted in-process keeps the same session alive and returns `state_preserved=true`. Variables and imports persist for later calls.
    - Blocking call timeout (`uninterruptible`): operations such as `time.sleep()`, blocking file I/O, or blocking network waits cannot be interrupted in-process.
    - In that fallback path the worker is killed and replaced, `state_preserved=false`, a new `session_id` is returned, and all in-memory state such as variables and imports is lost.

    Strategic REPL use:
    - Treat the REPL as persistent working memory, not just a place to run isolated snippets.
    - Load or derive data once when possible, keep it in variables, and continue processing within the REPL across later calls.
    - Prefer iterating on stored state and intermediate results inside the REPL over repeatedly reacquiring, reparsing, or recomputing the same inputs.

    Args:
        code: Python code to execute.
    """
    response = get_manager().execute(owner_key=ctx.session, code=code, timeout_seconds=_CONFIG.tool_timeout_seconds)
    return _tool_result_from_execute_response(response)


@mcp.tool()
def reset_session(ctx: Context) -> ResetSessionResponse:
    """Replace the caller's current REPL session with a fresh empty session."""
    return get_manager().reset_session(owner_key=ctx.session)


def main() -> None:
    emit_debug_event(
        _CONFIG.debug_print_logs,
        "server_start",
        fields={
            "server_name": _CONFIG.server_name,
            "transport": _CONFIG.transport,
            "host": _CONFIG.host,
            "port": _CONFIG.port,
            "python_executable": _CONFIG.python_executable,
            "tool_timeout_seconds": _CONFIG.tool_timeout_seconds,
            "log_level": _CONFIG.log_level,
        },
        max_chars=_CONFIG.debug_print_max_chars,
    )
    mcp.run(transport=_CONFIG.transport)  # type: ignore[arg-type]
