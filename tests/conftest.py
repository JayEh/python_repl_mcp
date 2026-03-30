from __future__ import annotations

from dataclasses import replace

import pytest

from copilot_python_repl_mcp.config import load_config
from copilot_python_repl_mcp.manager import SessionManager


@pytest.fixture()
def test_config():
    base = load_config()
    return replace(
        base,
        debug_print_logs=False,
        default_timeout_seconds=1.0,
        max_timeout_seconds=2.0,
        idle_ttl_seconds=0.35,
        worker_start_timeout_seconds=5.0,
        worker_shutdown_timeout_seconds=0.5,
        cleanup_interval_seconds=0.05,
        tombstone_ttl_seconds=60.0,
        stdout_max_chars=5_000,
        stderr_max_chars=5_000,
        traceback_max_chars=5_000,
        result_repr_max_chars=5_000,
        result_json_max_chars=5_000,
        worker_stderr_buffer_chars=5_000,
    )


@pytest.fixture()
def manager(test_config):
    manager = SessionManager(test_config)
    try:
        yield manager
    finally:
        manager.shutdown()
