from __future__ import annotations

import os
import re
import socket
import subprocess
import time
from pathlib import Path

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
VENV_PYTHON = ROOT / ".venv" / "Scripts" / "python.exe"
BATCH_LAUNCHER = ROOT / "copilot-python-repl-mcp.bat"
SESSION_ID_PATTERN = re.compile(r"[a-z0-9]{6}")


def _server_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC)
    env["PYTHON_REPL_MCP_TRANSPORT"] = "stdio"
    env["PYTHON_REPL_MCP_TOOL_TIMEOUT_SECONDS"] = "5"
    env["PYTHON_REPL_MCP_DEFAULT_TIMEOUT_SECONDS"] = "1"
    env["PYTHON_REPL_MCP_MAX_TIMEOUT_SECONDS"] = "2"
    env["PYTHON_REPL_MCP_IDLE_TTL_SECONDS"] = "60"
    env["PYTHON_REPL_MCP_LOG_LEVEL"] = "WARNING"
    env["PYTHON_REPL_MCP_DEBUG_PRINT_LOGS"] = "false"
    return env


def _reserve_tcp_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.mark.skipif(os.name != "nt", reason="Windows batch launcher test")
def test_batch_launcher_preserves_default_http_transport():
    port = _reserve_tcp_port()
    env = os.environ.copy()
    env.pop("PYTHON_REPL_MCP_TRANSPORT", None)
    env["PYTHON_REPL_MCP_PORT"] = str(port)
    env["PYTHON_REPL_MCP_DEBUG_PRINT_LOGS"] = "false"

    process = subprocess.Popen(
        [str(BATCH_LAUNCHER)],
        cwd=ROOT,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.time() + 10.0
        while time.time() < deadline:
            if process.poll() is not None:
                stderr = process.stderr.read() if process.stderr is not None else ""
                raise AssertionError(f"batch launcher exited early: {stderr}")

            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
                probe.settimeout(0.2)
                if probe.connect_ex(("127.0.0.1", port)) == 0:
                    return
            time.sleep(0.1)

        raise AssertionError("batch launcher did not open the configured HTTP port")
    finally:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


@pytest.mark.anyio
async def test_stdio_server_python_and_reset_session():
    params = StdioServerParameters(
        command=str(VENV_PYTHON),
        args=["-m", "copilot_python_repl_mcp"],
        env=_server_env(),
        cwd=str(ROOT),
    )

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {tool.name for tool in tools.tools} == {"python", "reset_session"}

            python_tool = next(tool for tool in tools.tools if tool.name == "python")
            assert "session_id" not in python_tool.inputSchema.get("properties", {})
            assert "timeout_seconds" not in python_tool.inputSchema.get("properties", {})

            first = await session.call_tool("python", {"code": "x = 4\nprint(x + 1)"})
            first_data = first.structuredContent
            assert first_data == {
                "ok": True,
                "status": "ok",
                "stdout": "5\n",
                "stdout_truncated": False,
                "stdout_length": 2,
                "stderr": "",
                "stderr_truncated": False,
                "stderr_length": 0,
                "result_type": "none",
                "interrupt_reason": None,
                "state_preserved": None,
                "session_id": first_data["session_id"],
                "session_status": "ready",
                "commentary": f"Started session {first_data['session_id']}.",
            }
            first_session_id = first_data["session_id"]
            assert SESSION_ID_PATTERN.fullmatch(first_session_id)

            second = await session.call_tool("python", {"code": "print(x + 10)"})
            second_data = second.structuredContent
            assert second_data == {
                "ok": True,
                "status": "ok",
                "stdout": "14\n",
                "stdout_truncated": False,
                "stdout_length": 3,
                "stderr": "",
                "stderr_truncated": False,
                "stderr_length": 0,
                "result_type": "none",
                "interrupt_reason": None,
                "state_preserved": None,
                "session_id": first_session_id,
                "session_status": "ready",
                "commentary": None,
            }

            reset = await session.call_tool("reset_session", {})
            reset_data = reset.structuredContent
            assert reset_data["ok"] is True
            assert reset_data["status"] == "ok"
            assert reset_data["session_id"] != first_session_id
            assert SESSION_ID_PATTERN.fullmatch(reset_data["session_id"])
            assert reset_data["commentary"] == f"Reset session; now {reset_data['session_id']}."

            third = await session.call_tool("python", {"code": "print('x' in globals())"})
            third_data = third.structuredContent
            assert third_data == {
                "ok": True,
                "status": "ok",
                "stdout": "False\n",
                "stdout_truncated": False,
                "stdout_length": 6,
                "stderr": "",
                "stderr_truncated": False,
                "stderr_length": 0,
                "result_type": "none",
                "interrupt_reason": None,
                "state_preserved": None,
                "session_id": reset_data["session_id"],
                "session_status": "ready",
                "commentary": None,
            }


@pytest.mark.anyio
async def test_stdio_server_timeout_replaces_non_interruptible_session():
    params = StdioServerParameters(
        command=str(VENV_PYTHON),
        args=["-m", "copilot_python_repl_mcp"],
        env=_server_env(),
        cwd=str(ROOT),
    )

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()

            created = await session.call_tool("python", {"code": "value = 1"})
            created_data = created.structuredContent
            first_session_id = created_data["session_id"]

            timed_out = await session.call_tool(
                "python",
                {"code": "value = 1\nimport time\ntime.sleep(5.5)"},
            )
            timed_out_data = timed_out.structuredContent
            assert timed_out_data["ok"] is False
            assert timed_out_data["status"] == "timeout"
            assert timed_out_data["session_id"] != first_session_id
            assert timed_out_data["interrupt_reason"] == "timeout"
            assert timed_out_data["state_preserved"] is False
            assert "could not be interrupted safely" in timed_out_data["stderr"]
            assert timed_out_data["commentary"] == f"Session timed out; now {timed_out_data['session_id']}."

            replacement = await session.call_tool("python", {"code": "print('value' in globals())"})
            replacement_data = replacement.structuredContent
            assert replacement_data == {
                "ok": True,
                "status": "ok",
                "stdout": "False\n",
                "stdout_truncated": False,
                "stdout_length": 6,
                "stderr": "",
                "stderr_truncated": False,
                "stderr_length": 0,
                "result_type": "none",
                "interrupt_reason": None,
                "state_preserved": None,
                "session_id": timed_out_data["session_id"],
                "session_status": "ready",
                "commentary": None,
            }


@pytest.mark.anyio
@pytest.mark.skipif(os.name != "nt", reason="Windows batch launcher test")
async def test_batch_launcher_supports_explicit_stdio_transport():
    env = _server_env()
    env["PYTHON_REPL_MCP_TRANSPORT"] = "stdio"
    env["PYTHON_REPL_MCP_DEBUG_PRINT_LOGS"] = "false"
    params = StdioServerParameters(
        command=str(BATCH_LAUNCHER),
        args=[],
        env=env,
        cwd=str(ROOT),
    )

    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            await session.initialize()
            tools = await session.list_tools()
            assert {tool.name for tool in tools.tools} == {"python", "reset_session"}
