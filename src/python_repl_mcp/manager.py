from __future__ import annotations

import datetime as dt
import threading
from dataclasses import dataclass

from .config import ServerConfig
from .debug import emit_debug_event
from .models import (
    ExecuteResponse,
    InternalExecuteResult,
    ResetSessionResponse,
    SessionLookupStatus,
    TruncationInfo,
    ToolError,
    Tombstone,
)
from .session import SessionHandle, WorkerStartError
from .utils import format_datetime, new_session_id, truncate_middle, utc_now

MAX_SESSION_ID_ATTEMPTS = 1024


@dataclass(frozen=True)
class PreparedSession:
    session: SessionHandle
    change_reason: str | None = None


@dataclass(frozen=True)
class RenderedText:
    text: str
    truncated: bool
    length: int


@dataclass(frozen=True)
class RenderedPiece:
    text: str
    length: int
    truncated: bool


class SessionManager:
    def __init__(self, config: ServerConfig) -> None:
        self.config = config
        self._lock = threading.RLock()
        self._sessions: dict[str, SessionHandle] = {}
        self._tombstones: dict[str, Tombstone] = {}
        self._owner_sessions: dict[object, str] = {}
        self._owner_last_returned_session_ids: dict[object, str | None] = {}
        self._stop_event = threading.Event()
        self._cleanup_thread = threading.Thread(
            target=self._cleanup_loop,
            name="python-repl-mcp-cleanup",
            daemon=True,
        )
        self._cleanup_thread.start()

    def execute(self, *, owner_key: object, code: str, timeout_seconds: float | None) -> ExecuteResponse:
        emit_debug_event(
            self.config.debug_print_logs,
            "manager_execute_request",
            fields={"timeout_seconds": timeout_seconds},
            text_fields={"code": code},
            max_chars=self.config.debug_print_max_chars,
        )
        self._cleanup_once()
        timeout_value, timeout_error = self._resolve_timeout(timeout_seconds)
        if timeout_error is not None:
            rendered_stderr = self._render_public_text(timeout_error.message, self.config.stderr_max_chars)
            return self._finalize_execute_response(
                owner_key=owner_key,
                stdout="",
                stdout_truncated=False,
                stdout_length=0,
                stderr=rendered_stderr.text,
                stderr_truncated=rendered_stderr.truncated,
                stderr_length=rendered_stderr.length,
                error_type="invalid_request",
                state_preserved=None,
                session_id=self._current_live_session_id(owner_key),
                session_event_reason=None,
            )

        prepared, selection_error = self._prepare_session_for_execute(owner_key)
        if selection_error is not None or prepared is None:
            rendered_stderr = self._render_public_text(
                selection_error.message if selection_error is not None else "",
                self.config.stderr_max_chars,
            )
            return self._finalize_execute_response(
                owner_key=owner_key,
                stdout="",
                stdout_truncated=False,
                stdout_length=0,
                stderr=rendered_stderr.text,
                stderr_truncated=rendered_stderr.truncated,
                stderr_length=rendered_stderr.length,
                error_type="worker_error",
                state_preserved=None,
                session_id=self._current_live_session_id(owner_key),
                session_event_reason=None,
            )

        emit_debug_event(
            self.config.debug_print_logs,
            "manager_execute_session_selected",
            fields={
                "session_id": prepared.session.session_id,
                "change_reason": prepared.change_reason,
                "timeout_seconds": timeout_value,
            },
            max_chars=self.config.debug_print_max_chars,
        )
        internal = prepared.session.execute(code=code, timeout_seconds=timeout_value)
        self._post_execute_cleanup(prepared.session)
        public_stderr = self._build_public_stderr(internal)

        final_session_id = prepared.session.session_id
        final_reason = prepared.change_reason

        if internal.status == "timeout" and prepared.session.status in {"dead", "closed"}:
            replacement, replacement_error = self._replace_retired_session(
                owner_key=owner_key,
                retired_session_id=prepared.session.session_id,
            )
            if replacement_error is not None or replacement is None:
                replacement_stderr = self._build_public_stderr(
                    internal,
                    extra_message=replacement_error.message if replacement_error is not None else None,
                )
                self._clear_dead_owner_session(owner_key, prepared.session.session_id)
                return self._finalize_execute_response(
                    owner_key=owner_key,
                    stdout=internal.stdout,
                    stdout_truncated=internal.stdout_truncated,
                    stdout_length=internal.stdout_length,
                    stderr=replacement_stderr.text,
                    stderr_truncated=replacement_stderr.truncated,
                    stderr_length=replacement_stderr.length,
                    error_type="worker_error",
                    state_preserved=internal.state_preserved,
                    session_id=None,
                    session_event_reason=None,
                )
            final_session_id = replacement.session_id
            final_reason = "timeout"
        elif prepared.session.status in {"dead", "closed"}:
            replacement, replacement_error = self._replace_retired_session(
                owner_key=owner_key,
                retired_session_id=prepared.session.session_id,
            )
            if replacement_error is not None or replacement is None:
                replacement_stderr = self._build_public_stderr(
                    internal,
                    extra_message=replacement_error.message if replacement_error is not None else None,
                )
                self._clear_dead_owner_session(owner_key, prepared.session.session_id)
                return self._finalize_execute_response(
                    owner_key=owner_key,
                    stdout=internal.stdout,
                    stdout_truncated=internal.stdout_truncated,
                    stdout_length=internal.stdout_length,
                    stderr=replacement_stderr.text,
                    stderr_truncated=replacement_stderr.truncated,
                    stderr_length=replacement_stderr.length,
                    error_type="worker_error",
                    state_preserved=internal.state_preserved,
                    session_id=None,
                    session_event_reason=None,
                )
            final_session_id = replacement.session_id
            final_reason = "worker_error"

        return self._finalize_execute_response(
            owner_key=owner_key,
            stdout=internal.stdout,
            stdout_truncated=internal.stdout_truncated,
            stdout_length=internal.stdout_length,
            stderr=public_stderr.text,
            stderr_truncated=public_stderr.truncated,
            stderr_length=public_stderr.length,
            error_type=self._public_error_type(internal),
            state_preserved=internal.state_preserved,
            session_id=final_session_id,
            session_event_reason=final_reason,
        )

    def reset_session(self, *, owner_key: object) -> ResetSessionResponse:
        emit_debug_event(
            self.config.debug_print_logs,
            "manager_reset_session",
            max_chars=self.config.debug_print_max_chars,
        )
        self._cleanup_once()
        old_session_to_close: SessionHandle | None = None
        with self._lock:
            current_session_id = self._owner_sessions.get(owner_key)
            current_session = self._sessions.get(current_session_id) if current_session_id is not None else None
            if current_session is not None and current_session.is_busy():
                return self._finalize_reset_response(
                    owner_key=owner_key,
                    ok=False,
                    status="busy",
                    session_id=current_session.session_id,
                    commentary_reason=None,
                )

            replacement, replacement_error = self._create_session_locked(replacing_session_id=current_session_id)
            if replacement_error is not None or replacement is None:
                return self._finalize_reset_response(
                    owner_key=owner_key,
                    ok=False,
                    status="worker_error",
                    session_id=current_session.session_id if current_session is not None else None,
                    commentary_reason=None,
                )

            self._owner_sessions[owner_key] = replacement.session_id
            if current_session is not None:
                old_session_to_close = self._retire_session_locked(current_session.session_id, reason="closed")

            commentary_reason = "reset" if current_session_id is not None else "created"
            response = self._finalize_reset_response(
                owner_key=owner_key,
                ok=True,
                status="ok",
                session_id=replacement.session_id,
                commentary_reason=commentary_reason,
            )

        if old_session_to_close is not None:
            close_error = old_session_to_close.close(force=False)
            if close_error is not None:
                old_session_to_close.close(force=True)
        return response

    def shutdown(self) -> None:
        self._stop_event.set()
        if self._cleanup_thread.is_alive():
            self._cleanup_thread.join(timeout=1.0)
        with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()
            self._tombstones.clear()
            self._owner_sessions.clear()
            self._owner_last_returned_session_ids.clear()
        for session in sessions:
            session.close(force=True)

    def _finalize_execute_response(
        self,
        *,
        owner_key: object,
        stdout: str,
        stdout_truncated: bool,
        stdout_length: int,
        stderr: str,
        stderr_truncated: bool,
        stderr_length: int,
        error_type: str | None,
        state_preserved: bool | None,
        session_id: str | None,
        session_event_reason: str | None,
    ) -> ExecuteResponse:
        session_event = self._session_event_for_execute_response(
            owner_key=owner_key,
            session_id=session_id,
            reason=session_event_reason,
        )
        if session_id is not None:
            self._owner_last_returned_session_ids[owner_key] = session_id
        return ExecuteResponse(
            stdout=stdout,
            stderr=stderr,
            session_id=session_id,
            error_type=error_type,
            state_preserved=state_preserved,
            session_event=session_event,
            truncation=self._build_truncation(
                stdout_truncated=stdout_truncated,
                stdout_length=stdout_length,
                stderr_truncated=stderr_truncated,
                stderr_length=stderr_length,
            ),
        )

    def _finalize_reset_response(
        self,
        *,
        owner_key: object,
        ok: bool,
        status: str,
        session_id: str | None,
        commentary_reason: str | None,
    ) -> ResetSessionResponse:
        commentary = self._commentary_for_response(
            owner_key=owner_key,
            session_id=session_id,
            reason=commentary_reason,
        )
        if session_id is not None:
            self._owner_last_returned_session_ids[owner_key] = session_id
        return ResetSessionResponse(
            ok=ok,
            status=status,
            session_id=session_id,
            commentary=commentary,
        )

    def _session_event_for_execute_response(
        self,
        *,
        owner_key: object,
        session_id: str | None,
        reason: str | None,
    ) -> str | None:
        if session_id is None or reason is None:
            return None
        previous_session_id = self._owner_last_returned_session_ids.get(owner_key)
        if previous_session_id == session_id:
            return None
        if reason == "created":
            return "created"
        if reason == "expired":
            return "expired"
        if reason in {"dead", "closed", "timeout", "worker_error"}:
            return "replaced"
        return None

    def _build_truncation(
        self,
        *,
        stdout_truncated: bool,
        stdout_length: int,
        stderr_truncated: bool,
        stderr_length: int,
    ) -> TruncationInfo | None:
        if not stdout_truncated and not stderr_truncated:
            return None
        return TruncationInfo(
            stdout=stdout_length if stdout_truncated else None,
            stderr=stderr_length if stderr_truncated else None,
        )

    def _commentary_for_response(self, *, owner_key: object, session_id: str | None, reason: str | None) -> str | None:
        if session_id is None or reason is None:
            return None
        previous_session_id = self._owner_last_returned_session_ids.get(owner_key)
        if previous_session_id == session_id:
            return None
        if reason == "created":
            return f"Started session {session_id}."
        if reason == "expired":
            return f"Session expired; now {session_id}."
        if reason == "dead":
            return f"Previous session died; now {session_id}."
        if reason == "closed":
            return f"Previous session closed; now {session_id}."
        if reason == "timeout":
            return f"Session timed out; now {session_id}."
        if reason == "reset":
            return f"Reset session; now {session_id}."
        if reason == "worker_error":
            return f"Session restarted; now {session_id}."
        return None

    def _build_public_stderr(
        self,
        internal: InternalExecuteResult,
        extra_message: str | None = None,
    ) -> RenderedText:
        pieces: list[RenderedPiece] = []
        if internal.stderr:
            pieces.append(
                RenderedPiece(
                    text=internal.stderr.rstrip("\n"),
                    length=internal.stderr_length,
                    truncated=internal.stderr_truncated,
                )
            )
        if internal.traceback:
            pieces.append(
                RenderedPiece(
                    text=internal.traceback.rstrip("\n"),
                    length=internal.traceback_length,
                    truncated=internal.traceback_truncated,
                )
            )
        if internal.error is not None and internal.error.message:
            error_text = internal.error.message.rstrip("\n")
            pieces.append(
                RenderedPiece(
                    text=error_text,
                    length=len(error_text),
                    truncated=False,
                )
            )
        if internal.worker_diagnostics:
            pieces.append(
                RenderedPiece(
                    text=internal.worker_diagnostics.rstrip("\n"),
                    length=internal.worker_diagnostics_length,
                    truncated=internal.worker_diagnostics_truncated,
                )
            )
        if extra_message:
            extra_text = extra_message.rstrip("\n")
            pieces.append(
                RenderedPiece(
                    text=extra_text,
                    length=len(extra_text),
                    truncated=False,
                )
            )

        text = "\n".join(piece.text for piece in pieces)
        length = 0
        if pieces:
            length = sum(piece.length for piece in pieces) + (len(pieces) - 1)
        already_truncated = any(piece.truncated for piece in pieces)
        return self._render_public_text(
            text,
            self.config.stderr_max_chars,
            raw_length=length,
            already_truncated=already_truncated,
        )

    def _render_public_text(
        self,
        text: str,
        max_chars: int,
        *,
        raw_length: int | None = None,
        already_truncated: bool = False,
    ) -> RenderedText:
        truncated = truncate_middle(text, max_chars)
        return RenderedText(
            text=truncated.text,
            truncated=already_truncated or truncated.truncated,
            length=len(text) if raw_length is None else raw_length,
        )

    def _public_error_type(self, internal: InternalExecuteResult) -> str | None:
        if internal.status == "ok":
            return None
        if internal.status == "exception":
            return "exception"
        if internal.status == "timeout":
            return "timeout"
        if internal.status == "busy":
            return "busy"
        if internal.status == "invalid_request":
            return "invalid_request"
        return "worker_error"

    def _resolve_timeout(self, timeout_seconds: float | None) -> tuple[float | None, ToolError | None]:
        if timeout_seconds is None:
            return self.config.default_timeout_seconds, None
        if timeout_seconds <= 0:
            return None, ToolError(
                code="invalid_timeout",
                message="timeout_seconds must be greater than 0.",
            )
        return timeout_seconds, None

    def _current_live_session_id(self, owner_key: object) -> str | None:
        with self._lock:
            session_id = self._owner_sessions.get(owner_key)
            if session_id is None or session_id not in self._sessions:
                return None
            return session_id

    def _prepare_session_for_execute(self, owner_key: object) -> tuple[PreparedSession | None, ToolError | None]:
        self._cleanup_once()
        with self._lock:
            self._cleanup_once_locked()
            current_session_id = self._owner_sessions.get(owner_key)
            if current_session_id is None:
                session, error = self._create_session_locked()
                if error is not None or session is None:
                    return None, error
                self._owner_sessions[owner_key] = session.session_id
                return PreparedSession(session=session, change_reason="created"), None

            current_session = self._sessions.get(current_session_id)
            if current_session is not None:
                return PreparedSession(session=current_session, change_reason=None), None

            status = self._lookup_status_locked(current_session_id)
            session, error = self._create_session_locked()
            if error is not None or session is None:
                return None, error
            self._owner_sessions[owner_key] = session.session_id
            return PreparedSession(session=session, change_reason=self._reason_for_lookup_status(status)), None

    def _replace_retired_session(
        self,
        *,
        owner_key: object,
        retired_session_id: str,
    ) -> tuple[SessionHandle | None, ToolError | None]:
        self._cleanup_once()
        with self._lock:
            current_session_id = self._owner_sessions.get(owner_key)
            if current_session_id is not None and current_session_id != retired_session_id:
                current_session = self._sessions.get(current_session_id)
                if current_session is not None:
                    return current_session, None

            session, error = self._create_session_locked()
            if error is not None or session is None:
                return None, error
            self._owner_sessions[owner_key] = session.session_id
            return session, None

    def _clear_dead_owner_session(self, owner_key: object, retired_session_id: str) -> None:
        with self._lock:
            if self._owner_sessions.get(owner_key) == retired_session_id:
                self._owner_sessions.pop(owner_key, None)

    def _lookup_status_locked(self, session_id: str) -> SessionLookupStatus:
        if session_id in self._sessions:
            return "live"
        tombstone = self._tombstones.get(session_id)
        if tombstone is None:
            return "missing"
        return tombstone.reason

    def _reason_for_lookup_status(self, status: SessionLookupStatus) -> str:
        if status == "expired":
            return "expired"
        if status == "dead":
            return "dead"
        if status == "closed":
            return "closed"
        return "created"

    def _create_session_locked(self, replacing_session_id: str | None = None) -> tuple[SessionHandle | None, ToolError | None]:
        self._cleanup_once_locked()
        reserved_slot = 1 if replacing_session_id is not None and replacing_session_id in self._sessions else 0
        if len(self._sessions) - reserved_slot >= self.config.max_sessions:
            return None, ToolError(
                code="capacity_exhausted",
                message=(
                    f"The server already has {len(self._sessions)} live sessions, which matches the "
                    f"configured maximum of {self.config.max_sessions}."
                ),
            )

        session_id: str | None = None
        for _ in range(MAX_SESSION_ID_ATTEMPTS):
            candidate = new_session_id()
            if candidate in self._sessions or candidate in self._tombstones:
                continue
            session_id = candidate
            break
        if session_id is None:
            return None, ToolError(
                code="session_id_generation_failed",
                message="Unable to allocate a unique session ID.",
            )

        try:
            session = SessionHandle(session_id=session_id, config=self.config)
        except WorkerStartError as exc:
            return None, ToolError(code="worker_start_failed", message=str(exc))
        self._sessions[session_id] = session
        return session, None

    def _retire_session_locked(self, session_id: str, *, reason: str) -> SessionHandle | None:
        session = self._sessions.pop(session_id, None)
        self._tombstones[session_id] = Tombstone(
            reason=reason,
            timestamp=format_datetime(utc_now()) or "",
        )
        self._prune_tombstones_locked()
        return session

    def _post_execute_cleanup(self, session: SessionHandle) -> None:
        with self._lock:
            if session.status == "dead":
                self._retire_session_locked(session.session_id, reason="dead")
            elif session.status == "closed":
                self._retire_session_locked(session.session_id, reason="closed")

    def _cleanup_loop(self) -> None:
        while not self._stop_event.wait(self.config.cleanup_interval_seconds):
            self._cleanup_once()

    def _cleanup_once(self) -> None:
        to_close: list[SessionHandle] = []
        with self._lock:
            to_close = self._cleanup_once_locked()
        for session in to_close:
            session.close(force=False)

    def _cleanup_once_locked(self) -> list[SessionHandle]:
        now_iso = format_datetime(utc_now()) or ""
        to_close: list[SessionHandle] = []
        for session_id, session in list(self._sessions.items()):
            if session.status == "dead":
                self._tombstones[session_id] = Tombstone(reason="dead", timestamp=now_iso)
                self._sessions.pop(session_id, None)
                continue
            if session.status == "closed":
                self._tombstones[session_id] = Tombstone(reason="closed", timestamp=now_iso)
                self._sessions.pop(session_id, None)
                continue
            if session.is_expired():
                self._tombstones[session_id] = Tombstone(reason="expired", timestamp=now_iso)
                self._sessions.pop(session_id, None)
                to_close.append(session)
        self._prune_tombstones_locked()
        return to_close

    def _prune_tombstones_locked(self) -> None:
        cutoff = utc_now().timestamp() - self.config.tombstone_ttl_seconds
        for session_id, tombstone in list(self._tombstones.items()):
            try:
                ts = tombstone.timestamp.replace("Z", "+00:00")
                created = dt.datetime.fromisoformat(ts).timestamp()
            except Exception:
                self._tombstones.pop(session_id, None)
                continue
            if created < cutoff:
                self._tombstones.pop(session_id, None)
