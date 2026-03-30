from __future__ import annotations

import re
import threading
import time
from dataclasses import replace

import copilot_python_repl_mcp.manager as manager_module
from copilot_python_repl_mcp.manager import SessionManager


SESSION_ID_PATTERN = re.compile(r"[a-z0-9]{6}")


def test_execute_creates_session_and_reuses_state(manager):
    owner = object()

    first = manager.execute(
        owner_key=owner,
        code="x = 10\nprint(x + 5)",
        timeout_seconds=1.0,
    )
    assert first.ok is True
    assert first.status == "ok"
    assert first.stdout == "15\n"
    assert first.stderr == ""
    assert first.session_id is not None
    assert SESSION_ID_PATTERN.fullmatch(first.session_id)
    assert first.commentary == f"Started session {first.session_id}."

    second = manager.execute(
        owner_key=owner,
        code="print(x + 7)",
        timeout_seconds=1.0,
    )
    assert second.ok is True
    assert second.status == "ok"
    assert second.stdout == "17\n"
    assert second.stderr == ""
    assert second.session_id == first.session_id
    assert second.commentary is None


def test_expired_session_creates_replacement_with_commentary(manager):
    owner = object()
    created = manager.execute(
        owner_key=owner,
        code="value = 3",
        timeout_seconds=1.0,
    )
    old_session_id = created.session_id
    assert old_session_id is not None

    time.sleep(0.55)

    result = manager.execute(
        owner_key=owner,
        code="print('fresh session')",
        timeout_seconds=1.0,
    )
    assert result.ok is True
    assert result.status == "ok"
    assert result.session_id is not None
    assert result.session_id != old_session_id
    assert result.stdout == "fresh session\n"
    assert result.commentary == f"Session expired; now {result.session_id}."


def test_timeout_preserves_state_for_interruptible_python(manager):
    owner = object()
    created = manager.execute(
        owner_key=owner,
        code="value = 1",
        timeout_seconds=1.0,
    )
    old_session_id = created.session_id
    assert old_session_id is not None

    timed_out = manager.execute(
        owner_key=owner,
        code="while True:\n    value += 1",
        timeout_seconds=0.2,
    )
    assert timed_out.ok is False
    assert timed_out.status == "timeout"
    assert timed_out.session_id is not None
    assert timed_out.session_id == old_session_id
    assert timed_out.interrupt_reason == "timeout"
    assert timed_out.state_preserved is True
    assert timed_out.stderr
    assert "Session state was preserved" in timed_out.stderr
    assert timed_out.commentary is None

    preserved = manager.execute(
        owner_key=owner,
        code="print(value > 1)",
        timeout_seconds=1.0,
    )
    assert preserved.ok is True
    assert preserved.session_id == timed_out.session_id
    assert preserved.stdout == "True\n"
    assert preserved.commentary is None


def test_reset_session_creates_new_id_and_clears_state(manager):
    owner = object()
    created = manager.execute(
        owner_key=owner,
        code="x = 99",
        timeout_seconds=1.0,
    )
    session_id = created.session_id
    assert session_id is not None

    reset = manager.reset_session(owner_key=owner)
    assert reset.ok is True
    assert reset.status == "ok"
    assert reset.session_id is not None
    assert reset.session_id != session_id
    assert reset.commentary == f"Reset session; now {reset.session_id}."

    missing_name = manager.execute(
        owner_key=owner,
        code="print('x' in globals())",
        timeout_seconds=1.0,
    )
    assert missing_name.ok is True
    assert missing_name.status == "ok"
    assert missing_name.session_id == reset.session_id
    assert missing_name.stdout == "False\n"
    assert missing_name.commentary is None


def test_reset_session_without_prior_session_creates_one(manager):
    owner = object()
    reset = manager.reset_session(owner_key=owner)
    assert reset.ok is True
    assert reset.status == "ok"
    assert reset.session_id is not None
    assert SESSION_ID_PATTERN.fullmatch(reset.session_id)
    assert reset.commentary == f"Started session {reset.session_id}."


def test_reset_session_while_busy_returns_busy(manager):
    owner = object()
    created = manager.execute(
        owner_key=owner,
        code="value = 1",
        timeout_seconds=1.0,
    )
    session_id = created.session_id
    assert session_id is not None

    done: list[object] = []

    def worker() -> None:
        done.append(
            manager.execute(
                owner_key=owner,
                code="import time\ntime.sleep(0.4)\nprint(value)",
                timeout_seconds=1.0,
            )
        )

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    deadline = time.time() + 2.0
    while time.time() < deadline:
        session = manager._sessions[session_id]
        if session.status == "busy":
            break
        time.sleep(0.01)
    else:
        raise AssertionError("Session never entered busy state")

    busy = manager.reset_session(owner_key=owner)
    assert busy.ok is False
    assert busy.status == "busy"
    assert busy.session_id == session_id
    assert busy.commentary is None

    thread.join(timeout=2.0)
    assert done
    assert done[0].ok is True


def test_exception_traceback_is_folded_into_stderr(manager):
    owner = object()
    result = manager.execute(owner_key=owner, code="1 / 0", timeout_seconds=1.0)
    assert result.ok is False
    assert result.status == "exception"
    assert result.session_id is not None
    assert "ZeroDivisionError" in result.stderr
    assert "Traceback" in result.stderr
    assert result.commentary == f"Started session {result.session_id}."


def test_top_level_await_works(manager):
    owner = object()
    result = manager.execute(
        owner_key=owner,
        code="import asyncio\nresult = await asyncio.sleep(0, result=25)\nprint(result)",
        timeout_seconds=1.0,
    )
    assert result.ok is True
    assert result.status == "ok"
    assert result.stdout == "25\n"


def test_input_is_blocked(manager):
    owner = object()
    result = manager.execute(
        owner_key=owner,
        code="input('prompt: ')",
        timeout_seconds=1.0,
    )
    assert result.ok is False
    assert result.status == "exception"
    assert "disabled" in result.stderr


def test_stdout_is_captured_and_truncated(manager, test_config):
    owner = object()
    payload = "print('x' * 6000)"
    result = manager.execute(owner_key=owner, code=payload, timeout_seconds=1.0)
    assert result.ok is True
    assert result.status == "ok"
    assert result.stdout
    assert len(result.stdout) <= test_config.stdout_max_chars
    assert result.stdout.startswith("x")


def test_busy_session_returns_busy(manager):
    owner = object()
    created = manager.execute(
        owner_key=owner,
        code="value = 1",
        timeout_seconds=1.0,
    )
    session_id = created.session_id
    assert session_id is not None

    done: list[object] = []

    def worker() -> None:
        done.append(
            manager.execute(
                owner_key=owner,
                code="import time\ntime.sleep(0.4)\nprint(value)",
                timeout_seconds=1.0,
            )
        )

    thread = threading.Thread(target=worker, daemon=True)
    thread.start()

    deadline = time.time() + 2.0
    while time.time() < deadline:
        session = manager._sessions[session_id]
        if session.status == "busy":
            break
        time.sleep(0.01)
    else:
        raise AssertionError("Session never entered busy state")

    busy = manager.execute(
        owner_key=owner,
        code="print(value + 1)",
        timeout_seconds=1.0,
    )
    assert busy.ok is False
    assert busy.status == "busy"
    assert busy.session_id == session_id
    assert "already executing code" in busy.stderr
    assert busy.commentary is None

    thread.join(timeout=2.0)
    assert done
    assert done[0].ok is True


def test_invalid_timeout_returns_invalid_request(manager):
    owner = object()
    result = manager.execute(
        owner_key=owner,
        code="print('hello')",
        timeout_seconds=0,
    )
    assert result.ok is False
    assert result.status == "invalid_request"
    assert result.session_id is None
    assert "greater than 0" in result.stderr


def test_distinct_owners_are_isolated(manager):
    owner_a = object()
    owner_b = object()

    first = manager.execute(
        owner_key=owner_a,
        code="x = 7\nprint('owner a ready')",
        timeout_seconds=1.0,
    )
    second = manager.execute(
        owner_key=owner_b,
        code="print('x' in globals())",
        timeout_seconds=1.0,
    )
    third = manager.execute(
        owner_key=owner_a,
        code="print(x)",
        timeout_seconds=1.0,
    )

    assert first.session_id is not None
    assert second.session_id is not None
    assert first.session_id != second.session_id
    assert second.stdout == "False\n"
    assert third.session_id == first.session_id
    assert third.stdout == "7\n"


def test_session_id_collision_retries_until_unique(manager, monkeypatch):
    owner_a = object()
    owner_b = object()

    first = manager.execute(
        owner_key=owner_a,
        code="print('owner a')",
        timeout_seconds=1.0,
    )
    assert first.session_id is not None

    replacement_id = "zzzzzz"
    ids = iter([first.session_id, replacement_id])
    monkeypatch.setattr(manager_module, "new_session_id", lambda: next(ids))

    second = manager.execute(
        owner_key=owner_b,
        code="print('owner b')",
        timeout_seconds=1.0,
    )
    assert second.ok is True
    assert second.session_id == replacement_id


def test_capacity_exhausted_is_explicit(test_config):
    small = replace(test_config, max_sessions=1)
    manager = SessionManager(small)
    try:
        first = manager.execute(owner_key=object(), code="print(1)", timeout_seconds=1.0)
        assert first.ok is True

        second = manager.execute(owner_key=object(), code="print(2)", timeout_seconds=1.0)
        assert second.ok is False
        assert second.status == "worker_error"
        assert second.session_id is None
    finally:
        manager.shutdown()


def test_debug_print_logs_show_code_and_output(test_config, capsys):
    debug_config = replace(
        test_config,
        debug_print_logs=True,
        debug_print_max_chars=500,
    )
    manager = SessionManager(debug_config)
    try:
        result = manager.execute(
            owner_key=object(),
            code="print('hello from repl')\n6 * 7",
            timeout_seconds=1.0,
        )
        assert result.ok is True
    finally:
        manager.shutdown()

    captured = capsys.readouterr()
    assert "manager_execute_request" in captured.err
    assert "session_execute_start" in captured.err
    assert "print('hello from repl')" in captured.err
    assert "session_execute_result" in captured.err
    assert "hello from repl" in captured.err
    assert "result_repr='42'" in captured.err
