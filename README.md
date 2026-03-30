# copilot-python-repl-mcp

Stateful local Python REPL MCP server for VS Code / GitHub Copilot.

## What it does

- `python(code)` is the main tool.
- Each MCP client gets one hidden REPL session. The agent never manages session IDs directly.
- The first `python` call lazily creates that session and returns a short session ID.
- `reset_session()` replaces the current session with a fresh empty one and returns a new short session ID.
- Sessions expire after an idle timeout.
- Each session runs in its own worker process.
- Each `python` call has a fixed 30-second wall-clock timeout by default.
- Timeout behavior has two paths:
- Normal timeout (`interruptible`): code that can be interrupted in-process keeps the REPL session alive under the same `session_id` and returns `state_preserved=true`. Variables and imports persist for subsequent calls.
- Blocking call timeout (`uninterruptible`): operations such as `time.sleep()`, blocking file I/O, or blocking network waits cannot be interrupted in-process. In that fallback path the worker process is killed and replaced, `state_preserved=false`, a new `session_id` is assigned, and all in-memory state is lost.

`python` returns `ok`, `status`, `stdout`, `stdout_truncated`, `stdout_length`, `stderr`, `stderr_truncated`, `stderr_length`, `result_type`, `interrupt_reason`, `state_preserved`, `session_id`, and optional `commentary`. `stdout` includes both regular printed output and REPL-style echo for bare top-level expressions. Every top-level bare expression echoes in execution order, not just the last one. Use `print(...)` when you want explicit formatting or selective output.

By default, `stdout` is capped at 8000 chars, `stderr` at 4000, tracebacks at 4000, and echoed repr values at 2000. The truncation flags and length fields tell you when output was cut and how large it was before truncation.

## Tool surface

- `python`
- `reset_session`

## Install

```bash
python -m pip install .
```

Or with uv:

```bash
uv pip install .
```

## Run

```bash
python -m copilot_python_repl_mcp
```

Or:

```bash
copilot-python-repl-mcp
```

Default transport is `streamable-http`.

If you want to run it as a local stdio MCP server for VS Code / Copilot, set `PYTHON_REPL_MCP_TRANSPORT=stdio`.

On Windows, this repo also includes [`copilot-python-repl-mcp.bat`](./copilot-python-repl-mcp.bat). It uses the workspace `.venv`, prepends `src` to `PYTHONPATH` so the package runs without being installed into that venv, and otherwise preserves the package default transport. Set `PYTHON_REPL_MCP_TRANSPORT=stdio` explicitly when using the batch launcher as a stdio MCP server.

## VS Code / Copilot configuration

Add this to your MCP configuration file:

```json
{
  "servers": {
    "pythonRepl": {
      "command": "/absolute/path/to/python",
      "args": ["-m", "copilot_python_repl_mcp"],
      "env": {
        "PYTHON_REPL_MCP_TRANSPORT": "stdio"
      }
    }
  }
}
```

If you installed the console script and prefer that form:

```json
{
  "servers": {
    "pythonRepl": {
      "command": "/absolute/path/to/copilot-python-repl-mcp",
      "env": {
        "PYTHON_REPL_MCP_TRANSPORT": "stdio"
      }
    }
  }
}
```

## Environment variables

All limits are explicit. Invalid values fail fast at server startup.

- `PYTHON_REPL_MCP_DEFAULT_TIMEOUT_SECONDS` default `15`
- `PYTHON_REPL_MCP_TOOL_TIMEOUT_SECONDS` default `30`
- `PYTHON_REPL_MCP_MAX_TIMEOUT_SECONDS` default `120`
- `PYTHON_REPL_MCP_IDLE_TTL_SECONDS` default `3600`
- `PYTHON_REPL_MCP_MAX_SESSIONS` default `32`
- `PYTHON_REPL_MCP_WORKER_START_TIMEOUT_SECONDS` default `10`
- `PYTHON_REPL_MCP_WORKER_SHUTDOWN_TIMEOUT_SECONDS` default `1`
- `PYTHON_REPL_MCP_CLEANUP_INTERVAL_SECONDS` default `30`
- `PYTHON_REPL_MCP_TOMBSTONE_TTL_SECONDS` default `86400`
- `PYTHON_REPL_MCP_STDOUT_MAX_CHARS` default `8000`
- `PYTHON_REPL_MCP_STDERR_MAX_CHARS` default `4000`
- `PYTHON_REPL_MCP_TRACEBACK_MAX_CHARS` default `4000`
- `PYTHON_REPL_MCP_RESULT_REPR_MAX_CHARS` default `2000`
- `PYTHON_REPL_MCP_RESULT_JSON_MAX_CHARS` default `8000`
- `PYTHON_REPL_MCP_WORKER_STDERR_BUFFER_CHARS` default `4000`
- `PYTHON_REPL_MCP_PROTOCOL_MESSAGE_MAX_BYTES` default `10485760`
- `PYTHON_REPL_MCP_LOG_LEVEL` default `WARNING`
- `PYTHON_REPL_MCP_DEBUG_PRINT_LOGS` default `true`
- `PYTHON_REPL_MCP_DEBUG_PRINT_MAX_CHARS` default `2000`
- `PYTHON_REPL_MCP_SERVER_NAME` default `copilotPythonRepl`
- `PYTHON_REPL_MCP_PYTHON_EXECUTABLE` default current interpreter
- `PYTHON_REPL_MCP_HOST` default `127.0.0.1`
- `PYTHON_REPL_MCP_PORT` default `8001`
- `PYTHON_REPL_MCP_TRANSPORT` default `streamable-http`

When `PYTHON_REPL_MCP_DEBUG_PRINT_LOGS=true`, the server prints debug traces to `stderr`, not `stdout`, so stdio MCP traffic stays valid. The debug output includes session selection, worker start/stop, code previews, execution status, result repr, and captured stdout/stderr previews. Set `PYTHON_REPL_MCP_DEBUG_PRINT_LOGS=false` if you want to silence it.

## Behavior notes

- Session state lives inside the worker process for that session.
- `os.chdir()` persists inside the session because the worker is persistent.
- `input()` and raw stdin reads are disabled.
- Python-level `stdout` and `stderr` are captured and returned.
- Every bare top-level expression is echoed into `stdout` like a REPL, not just the final one.
- `_` tracks the last non-`None` bare-expression result displayed by the REPL.
- Timeout behavior has two paths.
- Normal timeout (`interruptible`) stops execution in-process, preserves session state under the same `session_id`, and returns `state_preserved=true`.
- Blocking call timeout (`uninterruptible`) covers operations such as `time.sleep()`, blocking file I/O, or blocking network waits. In that fallback path the worker is replaced, `interrupt_reason` is still `timeout`, `state_preserved=false`, a new `session_id` is returned, and in-memory state is lost.
- Very large outputs are truncated before they are returned, and the response reports truncation flags plus original output lengths.
- `result_type` reports whether the last top-level bare expression produced a value, produced `None`, or was absent; non-OK calls use `exception`, `timeout`, `busy`, `invalid_request`, or `worker_error`.
- `interrupt_reason="timeout"` identifies timeout-driven interruption explicitly, and `state_preserved` tells you whether the REPL state survived that timeout.
- Session execution is serialized per client session. If the same live session is already running code, a second `python` call returns `status="busy"`.
- Concurrency across different client sessions is allowed.
- `reset_session` replaces the current session with a fresh one and returns the new `session_id`.
- `commentary` is only present when the returned `session_id` changed since that client's previous tool call.

## Development / verification

Run tests:

```bash
PYTHONPATH=src pytest -q
```

This project was verified with:

- direct manager tests
- end-to-end stdio MCP integration tests using the official Python MCP client
- a clean-venv install smoke test using `python -m copilot_python_repl_mcp`
