from __future__ import annotations

import importlib
import sys


def test_server_defaults_to_streamable_http(monkeypatch):
    monkeypatch.delenv("PYTHON_REPL_MCP_TRANSPORT", raising=False)
    monkeypatch.delenv("PYTHON_REPL_MCP_HOST", raising=False)
    monkeypatch.delenv("PYTHON_REPL_MCP_PORT", raising=False)
    monkeypatch.delenv("PYTHON_REPL_MCP_TOOL_TIMEOUT_SECONDS", raising=False)
    monkeypatch.setenv("PYTHON_REPL_MCP_DEBUG_PRINT_LOGS", "false")

    sys.modules.pop("copilot_python_repl_mcp.server", None)
    server = importlib.import_module("copilot_python_repl_mcp.server")
    server = importlib.reload(server)

    assert server._CONFIG.transport == "streamable-http"
    assert server._CONFIG.host == "127.0.0.1"
    assert server._CONFIG.port == 8001
    assert server._CONFIG.tool_timeout_seconds == 30.0
    assert server.mcp.settings.host == "127.0.0.1"
    assert server.mcp.settings.port == 8001


def test_server_uses_project_host_port_env(monkeypatch):
    monkeypatch.setenv("PYTHON_REPL_MCP_TRANSPORT", "streamable-http")
    monkeypatch.setenv("PYTHON_REPL_MCP_HOST", "127.0.0.1")
    monkeypatch.setenv("PYTHON_REPL_MCP_PORT", "8001")
    monkeypatch.setenv("PYTHON_REPL_MCP_TOOL_TIMEOUT_SECONDS", "45")
    monkeypatch.setenv("PYTHON_REPL_MCP_DEBUG_PRINT_LOGS", "false")

    sys.modules.pop("copilot_python_repl_mcp.server", None)
    server = importlib.import_module("copilot_python_repl_mcp.server")
    server = importlib.reload(server)

    assert server._CONFIG.transport == "streamable-http"
    assert server._CONFIG.host == "127.0.0.1"
    assert server._CONFIG.port == 8001
    assert server._CONFIG.tool_timeout_seconds == 45.0
    assert server.mcp.settings.host == "127.0.0.1"
    assert server.mcp.settings.port == 8001
