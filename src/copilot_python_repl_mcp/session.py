from __future__ import annotations

import datetime as dt
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import ServerConfig
from .debug import emit_debug_event
from .models import (
    InternalExecuteResult,
    SessionSummary,
    ToolError,
    WorkerAckResponse,
    WorkerErrorResponse,
    WorkerExecRequest,
    WorkerExecResponse,
    WorkerHello,
    WorkerShutdownRequest,
)
from .protocol import JsonLineSocket, ProtocolError
from .utils import RingTextBuffer, format_datetime, new_request_id, truncate_middle, utc_now


class WorkerStartError(RuntimeError):
    pass


EXECUTION_TIMEOUT_GRACE_SECONDS = 0.5


@dataclass(frozen=True)
class ResetResult:
    ok: bool
    error: ToolError | None = None


class SessionHandle:
    def __init__(self, *, session_id: str, config: ServerConfig) -> None:
        self.session_id = session_id
        self.config = config
        self.created_at = utc_now()
        self.last_used_at = self.created_at
        self._expiry_monotonic = time.monotonic() + config.idle_ttl_seconds
        self.execution_count = 0
        self.status: str = "ready"
        self.current_cwd = os.getcwd()
        self.python_executable = config.python_executable
        self.python_version = sys.version

        self._lifecycle_lock = threading.RLock()
        self._execute_lock = threading.Lock()
        self._stderr_buffer = RingTextBuffer(config.worker_stderr_buffer_chars)
        self._stderr_thread: threading.Thread | None = None
        self._process: subprocess.Popen[str] | None = None
        self._protocol: JsonLineSocket | None = None
        self._worker_pid: int | None = None
        self._startup_token: str | None = None

        with self._lifecycle_lock:
            self._start_worker_locked()

    def is_busy(self) -> bool:
        return self._execute_lock.locked()

    def is_expired(self) -> bool:
        with self._lifecycle_lock:
            if self.status != "ready":
                return False
            return time.monotonic() >= self._expiry_monotonic

    def expires_at(self) -> dt.datetime:
        with self._lifecycle_lock:
            remaining = max(0.0, self._expiry_monotonic - time.monotonic())
        return utc_now() + dt.timedelta(seconds=remaining)

    def summary(self) -> SessionSummary:
        with self._lifecycle_lock:
            return SessionSummary(
                session_id=self.session_id,
                status=self.status,
                execution_count=self.execution_count,
                created_at=format_datetime(self.created_at) or "",
                last_used_at=format_datetime(self.last_used_at) or "",
                expires_at=format_datetime(self.expires_at()) or "",
                cwd=self.current_cwd,
                python_executable=self.python_executable,
                python_version=self.python_version,
            )

    def execute(self, *, code: str, timeout_seconds: float) -> InternalExecuteResult:
        if not self._execute_lock.acquire(blocking=False):
            emit_debug_event(
                self.config.debug_print_logs,
                "session_execute_busy",
                fields={
                    "session_id": self.session_id,
                    "timeout_seconds": timeout_seconds,
                },
                max_chars=self.config.debug_print_max_chars,
            )
            return InternalExecuteResult(
                ok=False,
                status="busy",
                requested_session_status="live",
                session=self.summary(),
                timeout_seconds=timeout_seconds,
                error=ToolError(
                    code="session_busy",
                    message=f"Session {self.session_id} is already executing code.",
                ),
            )

        diagnostics_cursor = self._stderr_buffer.cursor()
        try:
            emit_debug_event(
                self.config.debug_print_logs,
                "session_execute_start",
                fields={
                    "session_id": self.session_id,
                    "timeout_seconds": timeout_seconds,
                    "execution_count": self.execution_count + 1,
                },
                text_fields={"code": code},
                max_chars=self.config.debug_print_max_chars,
            )
            with self._lifecycle_lock:
                if self.status != "ready" or self._protocol is None:
                    emit_debug_event(
                        self.config.debug_print_logs,
                        "session_execute_not_ready",
                        fields={
                            "session_id": self.session_id,
                            "status": self.status,
                        },
                        max_chars=self.config.debug_print_max_chars,
                    )
                    return InternalExecuteResult(
                        ok=False,
                        status="worker_error",
                        requested_session_status="live",
                        session=self.summary(),
                        timeout_seconds=timeout_seconds,
                        error=ToolError(
                            code="session_not_ready",
                            message=f"Session {self.session_id} is not ready for execution.",
                        ),
                    )
                self.status = "busy"
                protocol = self._protocol

            request = WorkerExecRequest(
                request_id=new_request_id(),
                code=code,
                timeout_seconds=timeout_seconds,
            )
            try:
                protocol.send_message(request.model_dump(mode="json"))
            except ProtocolError as exc:
                with self._lifecycle_lock:
                    self.status = "ready"
                    self._touch_locked()
                diagnostics, diagnostics_truncated, diagnostics_length = self._collect_diagnostics(
                    diagnostics_cursor
                )
                emit_debug_event(
                    self.config.debug_print_logs,
                    "session_execute_request_too_large",
                    fields={
                        "session_id": self.session_id,
                        "error": str(exc),
                    },
                    max_chars=self.config.debug_print_max_chars,
                )
                return InternalExecuteResult(
                    ok=False,
                    status="invalid_request",
                    requested_session_status="live",
                    session=self.summary(),
                    timeout_seconds=timeout_seconds,
                    worker_diagnostics=diagnostics,
                    worker_diagnostics_truncated=diagnostics_truncated,
                    worker_diagnostics_length=diagnostics_length,
                    error=ToolError(
                        code="request_too_large",
                        message=str(exc),
                    ),
                )

            try:
                raw_response = protocol.read_message(
                    timeout_seconds=timeout_seconds + EXECUTION_TIMEOUT_GRACE_SECONDS
                )
            except TimeoutError:
                diagnostics, diagnostics_truncated, diagnostics_length = self._collect_diagnostics(
                    diagnostics_cursor
                )
                with self._lifecycle_lock:
                    self._terminate_worker_locked(graceful=False, force=True)
                    self.status = "dead"
                emit_debug_event(
                    self.config.debug_print_logs,
                    "session_execute_timeout",
                    fields={
                        "session_id": self.session_id,
                        "timeout_seconds": timeout_seconds,
                        "grace_seconds": EXECUTION_TIMEOUT_GRACE_SECONDS,
                        "state_preserved": False,
                    },
                    text_fields={"worker_diagnostics": diagnostics},
                    max_chars=self.config.debug_print_max_chars,
                )
                return InternalExecuteResult(
                    ok=False,
                    status="timeout",
                    requested_session_status="live",
                    session=self.summary(),
                    timeout_seconds=timeout_seconds,
                    result_type="timeout",
                    interrupt_reason="timeout",
                    state_preserved=False,
                    worker_diagnostics=diagnostics,
                    worker_diagnostics_truncated=diagnostics_truncated,
                    worker_diagnostics_length=diagnostics_length,
                    error=ToolError(
                        code="execution_timeout",
                        message=(
                            f"Execution exceeded {timeout_seconds:.3f} seconds and could not be "
                            "interrupted safely. The worker process was killed and in-memory state was lost."
                        ),
                    ),
                )
            except (EOFError, OSError, ProtocolError) as exc:
                diagnostics, diagnostics_truncated, diagnostics_length = self._collect_diagnostics(
                    diagnostics_cursor
                )
                with self._lifecycle_lock:
                    self._terminate_worker_locked(graceful=False, force=True)
                    self.status = "dead"
                emit_debug_event(
                    self.config.debug_print_logs,
                    "session_execute_worker_error",
                    fields={
                        "session_id": self.session_id,
                        "error": str(exc),
                    },
                    text_fields={"worker_diagnostics": diagnostics},
                    max_chars=self.config.debug_print_max_chars,
                )
                return InternalExecuteResult(
                    ok=False,
                    status="worker_error",
                    requested_session_status="live",
                    session=self.summary(),
                    timeout_seconds=timeout_seconds,
                    worker_diagnostics=diagnostics,
                    worker_diagnostics_truncated=diagnostics_truncated,
                    worker_diagnostics_length=diagnostics_length,
                    error=ToolError(
                        code="worker_communication_error",
                        message=f"Worker communication failed: {exc}",
                    ),
                )

            diagnostics, diagnostics_truncated, diagnostics_length = self._collect_diagnostics(
                diagnostics_cursor
            )
            if not isinstance(raw_response, dict):
                with self._lifecycle_lock:
                    self._terminate_worker_locked(graceful=False, force=True)
                    self.status = "dead"
                emit_debug_event(
                    self.config.debug_print_logs,
                    "session_execute_invalid_worker_response",
                    fields={
                        "session_id": self.session_id,
                        "raw_response_type": type(raw_response).__name__,
                    },
                    max_chars=self.config.debug_print_max_chars,
                )
                return InternalExecuteResult(
                    ok=False,
                    status="worker_error",
                    requested_session_status="live",
                    session=self.summary(),
                    timeout_seconds=timeout_seconds,
                    worker_diagnostics=diagnostics,
                    worker_diagnostics_truncated=diagnostics_truncated,
                    worker_diagnostics_length=diagnostics_length,
                    error=ToolError(
                        code="invalid_worker_response",
                        message=f"Worker returned a non-object response: {raw_response!r}",
                    ),
                )

            kind = raw_response.get("kind")
            if kind == "error":
                response = WorkerErrorResponse.model_validate(raw_response)
                with self._lifecycle_lock:
                    self.status = "ready"
                    self._touch_locked()
                emit_debug_event(
                    self.config.debug_print_logs,
                    "session_execute_worker_reported_error",
                    fields={
                        "session_id": self.session_id,
                        "error_code": response.error_code,
                        "error_message": response.error_message,
                    },
                    text_fields={"worker_diagnostics": diagnostics},
                    max_chars=self.config.debug_print_max_chars,
                )
                return InternalExecuteResult(
                    ok=False,
                    status="worker_error",
                    requested_session_status="live",
                    session=self.summary(),
                    timeout_seconds=timeout_seconds,
                    worker_diagnostics=diagnostics,
                    worker_diagnostics_truncated=diagnostics_truncated,
                    worker_diagnostics_length=diagnostics_length,
                    error=ToolError(code=response.error_code, message=response.error_message),
                )

            try:
                response = WorkerExecResponse.model_validate(raw_response)
            except Exception as exc:
                with self._lifecycle_lock:
                    self._terminate_worker_locked(graceful=False, force=True)
                    self.status = "dead"
                emit_debug_event(
                    self.config.debug_print_logs,
                    "session_execute_unvalidated_worker_response",
                    fields={
                        "session_id": self.session_id,
                        "error": str(exc),
                    },
                    text_fields={"worker_diagnostics": diagnostics},
                    max_chars=self.config.debug_print_max_chars,
                )
                return InternalExecuteResult(
                    ok=False,
                    status="worker_error",
                    requested_session_status="live",
                    session=self.summary(),
                    timeout_seconds=timeout_seconds,
                    worker_diagnostics=diagnostics,
                    worker_diagnostics_truncated=diagnostics_truncated,
                    worker_diagnostics_length=diagnostics_length,
                    error=ToolError(
                        code="invalid_worker_response",
                        message=f"Unable to validate worker response: {exc}",
                    ),
                )

            if response.request_id != request.request_id:
                with self._lifecycle_lock:
                    self._terminate_worker_locked(graceful=False, force=True)
                    self.status = "dead"
                emit_debug_event(
                    self.config.debug_print_logs,
                    "session_execute_request_id_mismatch",
                    fields={
                        "session_id": self.session_id,
                        "expected_request_id": request.request_id,
                        "actual_request_id": response.request_id,
                    },
                    text_fields={"worker_diagnostics": diagnostics},
                    max_chars=self.config.debug_print_max_chars,
                )
                return InternalExecuteResult(
                    ok=False,
                    status="worker_error",
                    requested_session_status="live",
                    session=self.summary(),
                    timeout_seconds=timeout_seconds,
                    worker_diagnostics=diagnostics,
                    worker_diagnostics_truncated=diagnostics_truncated,
                    worker_diagnostics_length=diagnostics_length,
                    error=ToolError(
                        code="request_id_mismatch",
                        message=(
                            f"Worker response request_id {response.request_id!r} did not match "
                            f"{request.request_id!r}."
                        ),
                    ),
                )

            with self._lifecycle_lock:
                self.execution_count = response.execution_count
                self.current_cwd = response.cwd
                self.status = "ready"
                self._touch_locked()
            session_summary = self.summary()

            emit_debug_event(
                self.config.debug_print_logs,
                "session_execute_result",
                fields={
                    "session_id": self.session_id,
                    "status": response.status,
                    "execution_count": response.execution_count,
                    "elapsed_seconds": round(response.elapsed_seconds, 6),
                    "cwd": response.cwd,
                    "result_repr": response.result_repr,
                    "result_type": response.result_type,
                    "interrupt_reason": response.interrupt_reason,
                    "state_preserved": response.state_preserved,
                    "exception_type": response.exception_type,
                    "exception_message": response.exception_message,
                    "stdout_truncated": response.stdout_truncated,
                    "stderr_truncated": response.stderr_truncated,
                    "traceback_truncated": response.traceback_truncated,
                },
                text_fields={
                    "stdout": response.stdout,
                    "stderr": response.stderr,
                    "traceback": response.traceback,
                    "worker_diagnostics": diagnostics,
                },
                max_chars=self.config.debug_print_max_chars,
            )

            if response.status == "ok":
                return InternalExecuteResult(
                    ok=True,
                    status="ok",
                    requested_session_status="live",
                    session=session_summary,
                    execution_count=response.execution_count,
                    elapsed_seconds=response.elapsed_seconds,
                    timeout_seconds=timeout_seconds,
                    cwd=response.cwd,
                    code_filename=response.code_filename,
                    result_repr=response.result_repr,
                    result_repr_truncated=response.result_repr_truncated,
                    result_repr_failed=response.result_repr_failed,
                    result_json=response.result_json,
                    result_json_available=response.result_json_available,
                    result_json_omitted_reason=response.result_json_omitted_reason,
                    result_type=response.result_type,
                    stdout=response.stdout,
                    stdout_truncated=response.stdout_truncated,
                    stdout_length=response.stdout_length,
                    stderr=response.stderr,
                    stderr_truncated=response.stderr_truncated,
                    stderr_length=response.stderr_length,
                    worker_diagnostics=diagnostics,
                    worker_diagnostics_truncated=diagnostics_truncated,
                    worker_diagnostics_length=diagnostics_length,
                )

            if response.status == "timeout":
                return InternalExecuteResult(
                    ok=False,
                    status="timeout",
                    requested_session_status="live",
                    session=session_summary,
                    execution_count=response.execution_count,
                    elapsed_seconds=response.elapsed_seconds,
                    timeout_seconds=timeout_seconds,
                    cwd=response.cwd,
                    code_filename=response.code_filename,
                    result_type=response.result_type,
                    stdout=response.stdout,
                    stdout_truncated=response.stdout_truncated,
                    stdout_length=response.stdout_length,
                    stderr=response.stderr,
                    stderr_truncated=response.stderr_truncated,
                    stderr_length=response.stderr_length,
                    interrupt_reason=response.interrupt_reason,
                    state_preserved=response.state_preserved,
                    worker_diagnostics=diagnostics,
                    worker_diagnostics_truncated=diagnostics_truncated,
                    worker_diagnostics_length=diagnostics_length,
                    error=ToolError(
                        code="execution_timeout",
                        message=response.exception_message
                        or (
                            f"Execution exceeded {timeout_seconds:.3f} seconds and was interrupted. "
                            "Session state was preserved."
                        ),
                    ),
                )

            return InternalExecuteResult(
                ok=False,
                status="exception",
                requested_session_status="live",
                session=session_summary,
                execution_count=response.execution_count,
                elapsed_seconds=response.elapsed_seconds,
                timeout_seconds=timeout_seconds,
                cwd=response.cwd,
                code_filename=response.code_filename,
                result_type=response.result_type,
                stdout=response.stdout,
                stdout_truncated=response.stdout_truncated,
                stdout_length=response.stdout_length,
                stderr=response.stderr,
                stderr_truncated=response.stderr_truncated,
                stderr_length=response.stderr_length,
                worker_diagnostics=diagnostics,
                worker_diagnostics_truncated=diagnostics_truncated,
                worker_diagnostics_length=diagnostics_length,
                exception_type=response.exception_type,
                exception_message=response.exception_message,
                traceback=response.traceback,
                traceback_truncated=response.traceback_truncated,
                traceback_length=response.traceback_length,
            )
        finally:
            with self._lifecycle_lock:
                if self.status == "busy":
                    self.status = "ready"
            self._execute_lock.release()

    def reset(self) -> ResetResult:
        if not self._execute_lock.acquire(blocking=False):
            emit_debug_event(
                self.config.debug_print_logs,
                "session_reset_busy",
                fields={"session_id": self.session_id},
                max_chars=self.config.debug_print_max_chars,
            )
            return ResetResult(
                ok=False,
                error=ToolError(
                    code="session_busy",
                    message=f"Session {self.session_id} is already executing code.",
                ),
            )
        try:
            with self._lifecycle_lock:
                if self.status == "closed":
                    emit_debug_event(
                        self.config.debug_print_logs,
                        "session_reset_closed",
                        fields={"session_id": self.session_id},
                        max_chars=self.config.debug_print_max_chars,
                    )
                    return ResetResult(
                        ok=False,
                        error=ToolError(
                            code="session_closed",
                            message=f"Session {self.session_id} is already closed.",
                        ),
                    )
                restart_error = self._restart_worker_locked(graceful=True, force=False)
                if restart_error is not None:
                    emit_debug_event(
                        self.config.debug_print_logs,
                        "session_reset_worker_start_failed",
                        fields={
                            "session_id": self.session_id,
                            "error": restart_error.message,
                        },
                        max_chars=self.config.debug_print_max_chars,
                    )
                    return ResetResult(
                        ok=False,
                        error=restart_error,
                    )
                emit_debug_event(
                    self.config.debug_print_logs,
                    "session_reset_ok",
                    fields={"session_id": self.session_id},
                    max_chars=self.config.debug_print_max_chars,
                )
                return ResetResult(ok=True)
        finally:
            self._execute_lock.release()

    def close(self, *, force: bool = False) -> ToolError | None:
        acquired = False
        if not force:
            acquired = self._execute_lock.acquire(blocking=False)
            if not acquired:
                emit_debug_event(
                    self.config.debug_print_logs,
                    "session_close_busy",
                    fields={
                        "session_id": self.session_id,
                        "force": force,
                    },
                    max_chars=self.config.debug_print_max_chars,
                )
                return ToolError(
                    code="session_busy",
                    message=f"Session {self.session_id} is already executing code.",
                )

        try:
            with self._lifecycle_lock:
                if self.status == "closed":
                    return None
                self.status = "closed"
                emit_debug_event(
                    self.config.debug_print_logs,
                    "session_close_start",
                    fields={
                        "session_id": self.session_id,
                        "force": force,
                    },
                    max_chars=self.config.debug_print_max_chars,
                )
                self._terminate_worker_locked(graceful=not force, force=force)
                return None
        finally:
            if acquired:
                self._execute_lock.release()

    def _collect_diagnostics(self, cursor: int) -> tuple[str | None, bool, int]:
        diagnostics, lost_prefix = self._stderr_buffer.since(cursor)
        diagnostics_length = len(diagnostics)
        truncated = truncate_middle(diagnostics, self.config.stderr_max_chars)
        if not truncated.text:
            return None, lost_prefix or truncated.truncated, diagnostics_length
        return truncated.text, lost_prefix or truncated.truncated, diagnostics_length

    def _touch_locked(self) -> None:
        self.last_used_at = utc_now()
        self._expiry_monotonic = time.monotonic() + self.config.idle_ttl_seconds

    def _restart_worker_locked(self, *, graceful: bool, force: bool) -> ToolError | None:
        self._terminate_worker_locked(graceful=graceful, force=force)
        self.execution_count = 0
        self._stderr_buffer.clear()
        try:
            self._start_worker_locked()
        except WorkerStartError as exc:
            self.status = "dead"
            return ToolError(code="worker_start_failed", message=str(exc))
        return None

    def _start_worker_locked(self) -> None:
        listener = socket.create_server(("127.0.0.1", 0), backlog=1)
        listener.settimeout(self.config.worker_start_timeout_seconds)
        host, port = listener.getsockname()[:2]
        token = new_request_id()
        self._startup_token = token
        emit_debug_event(
            self.config.debug_print_logs,
            "worker_start_launch",
            fields={
                "session_id": self.session_id,
                "host": host,
                "port": port,
                "python_executable": self.config.python_executable,
            },
            max_chars=self.config.debug_print_max_chars,
        )

        env = os.environ.copy()
        env["PYTHONUNBUFFERED"] = "1"
        package_root = str(Path(__file__).resolve().parents[1])
        existing_pythonpath = env.get("PYTHONPATH")
        env["PYTHONPATH"] = (
            f"{package_root}{os.pathsep}{existing_pythonpath}"
            if existing_pythonpath
            else package_root
        )
        command = [
            self.config.python_executable,
            "-u",
            "-m",
            "copilot_python_repl_mcp.worker_main",
            "--host",
            str(host),
            "--port",
            str(port),
            "--token",
            token,
            "--session-id",
            self.session_id,
            "--connect-timeout-seconds",
            str(self.config.worker_start_timeout_seconds),
            "--protocol-message-max-bytes",
            str(self.config.protocol_message_max_bytes),
            "--stdout-max-chars",
            str(self.config.stdout_max_chars),
            "--stderr-max-chars",
            str(self.config.stderr_max_chars),
            "--traceback-max-chars",
            str(self.config.traceback_max_chars),
            "--result-repr-max-chars",
            str(self.config.result_repr_max_chars),
            "--result-json-max-chars",
            str(self.config.result_json_max_chars),
        ]

        creationflags = 0
        popen_kwargs: dict[str, Any] = {}
        if os.name == "nt":
            creationflags = getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        else:
            popen_kwargs["start_new_session"] = True

        process = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=env,
            close_fds=True,
            creationflags=creationflags,
            **popen_kwargs,
        )
        self._process = process
        self._protocol = None
        self._worker_pid = None
        self._stderr_buffer.clear()
        self._start_stderr_drain_thread_locked()

        try:
            deadline = time.monotonic() + self.config.worker_start_timeout_seconds
            while True:
                if process.poll() is not None:
                    diagnostics = self._stderr_buffer.snapshot().strip()
                    raise WorkerStartError(
                        "Worker exited before it connected to the server"
                        + (f": {diagnostics}" if diagnostics else ".")
                    )

                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    diagnostics = self._stderr_buffer.snapshot().strip()
                    raise WorkerStartError(
                        "Timed out waiting for the worker to start"
                        + (f": {diagnostics}" if diagnostics else ".")
                    )

                listener.settimeout(remaining)
                try:
                    conn, _ = listener.accept()
                except socket.timeout as exc:
                    diagnostics = self._stderr_buffer.snapshot().strip()
                    raise WorkerStartError(
                        "Timed out waiting for the worker to connect"
                        + (f": {diagnostics}" if diagnostics else ".")
                    ) from exc

                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                protocol = JsonLineSocket(conn, max_message_bytes=self.config.protocol_message_max_bytes)
                try:
                    raw_hello = protocol.read_message(timeout_seconds=remaining)
                    hello = WorkerHello.model_validate(raw_hello)
                except Exception:
                    protocol.close()
                    continue

                if hello.token != token or hello.session_id != self.session_id:
                    protocol.close()
                    continue

                self._protocol = protocol
                self._worker_pid = hello.pid
                self.current_cwd = hello.cwd
                self.python_executable = hello.python_executable
                self.python_version = hello.python_version
                self.status = "ready"
                self._touch_locked()
                emit_debug_event(
                    self.config.debug_print_logs,
                    "worker_start_ready",
                    fields={
                        "session_id": self.session_id,
                        "worker_pid": hello.pid,
                        "cwd": hello.cwd,
                        "python_executable": hello.python_executable,
                    },
                    max_chars=self.config.debug_print_max_chars,
                )
                return
        except BaseException:
            self._terminate_worker_locked(graceful=False, force=True)
            raise
        finally:
            listener.close()

    def _start_stderr_drain_thread_locked(self) -> None:
        assert self._process is not None
        assert self._process.stderr is not None
        stderr_stream = self._process.stderr

        def _drain() -> None:
            try:
                while True:
                    chunk = stderr_stream.read(4096)
                    if not chunk:
                        break
                    self._stderr_buffer.append(chunk)
            except BaseException as exc:  # pragma: no cover - highly platform dependent
                self._stderr_buffer.append(
                    f"\n[stderr-drain-error: {type(exc).__name__}: {exc}]\n"
                )

        thread = threading.Thread(
            target=_drain,
            name=f"repl-worker-stderr-{self.session_id}",
            daemon=True,
        )
        thread.start()
        self._stderr_thread = thread

    def _terminate_worker_locked(self, *, graceful: bool, force: bool) -> None:
        protocol = self._protocol
        process = self._process
        self._protocol = None

        if process is None:
            return

        emit_debug_event(
            self.config.debug_print_logs,
            "worker_terminate_start",
            fields={
                "session_id": self.session_id,
                "worker_pid": process.pid,
                "graceful": graceful,
                "force": force,
            },
            max_chars=self.config.debug_print_max_chars,
        )

        if graceful and protocol is not None and process.poll() is None:
            request = WorkerShutdownRequest(request_id=new_request_id())
            try:
                protocol.send_message(request.model_dump(mode="json"))
                raw = protocol.read_message(timeout_seconds=self.config.worker_shutdown_timeout_seconds)
                ack = WorkerAckResponse.model_validate(raw)
                if ack.request_id != request.request_id:
                    raise ProtocolError(
                        f"Shutdown ack request_id {ack.request_id!r} did not match {request.request_id!r}"
                    )
            except Exception:
                force = True

        try:
            if protocol is not None:
                protocol.close()
        except Exception:
            pass

        if process.poll() is None:
            self._terminate_process_tree(process=process, force=force)

        try:
            process.wait(timeout=self.config.worker_shutdown_timeout_seconds)
        except subprocess.TimeoutExpired:
            self._terminate_process_tree(process=process, force=True)
            try:
                process.wait(timeout=self.config.worker_shutdown_timeout_seconds)
            except subprocess.TimeoutExpired:
                pass

        try:
            if process.stderr is not None:
                process.stderr.close()
        except Exception:
            pass

        if self._stderr_thread is not None and self._stderr_thread.is_alive():
            self._stderr_thread.join(timeout=0.2)

        self._process = None
        self._stderr_thread = None
        self._worker_pid = None
        self._startup_token = None
        emit_debug_event(
            self.config.debug_print_logs,
            "worker_terminate_done",
            fields={
                "session_id": self.session_id,
                "worker_pid": process.pid,
            },
            max_chars=self.config.debug_print_max_chars,
        )

    def _terminate_process_tree(self, *, process: subprocess.Popen[str], force: bool) -> None:
        if os.name == "nt":
            try:
                subprocess.run(
                    ["taskkill", "/PID", str(process.pid), "/T", "/F"],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    check=False,
                )
            finally:
                if process.poll() is None:
                    try:
                        process.kill()
                    except OSError:
                        pass
            return

        signal_to_send = signal.SIGKILL if force else signal.SIGTERM
        try:
            os.killpg(os.getpgid(process.pid), signal_to_send)
        except ProcessLookupError:
            return
        except OSError:
            try:
                if force:
                    process.kill()
                else:
                    process.terminate()
                return
            except OSError:
                return

        if not force:
            try:
                process.wait(timeout=self.config.worker_shutdown_timeout_seconds)
                return
            except subprocess.TimeoutExpired:
                try:
                    os.killpg(os.getpgid(process.pid), signal.SIGKILL)
                except (ProcessLookupError, OSError):
                    try:
                        process.kill()
                    except OSError:
                        pass
