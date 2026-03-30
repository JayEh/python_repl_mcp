from __future__ import annotations

from typing import Any, Literal

from pydantic import BaseModel, Field

SessionState = Literal["ready", "busy", "timed_out", "dead", "closed"]
SessionLookupStatus = Literal["none", "live", "missing", "expired", "dead", "closed"]
ExecutionStatus = Literal[
    "ok",
    "exception",
    "timeout",
    "busy",
    "invalid_request",
    "worker_error",
]
ResetStatus = Literal["ok", "busy", "worker_error"]
ResultType = Literal["value", "none", "absent", "exception", "timeout", "busy", "invalid_request", "worker_error"]
InterruptReason = Literal["timeout"]
ErrorType = Literal["exception", "timeout", "busy", "invalid_request", "worker_error"]
SessionEvent = Literal["created", "expired", "replaced"]


class ToolError(BaseModel):
    code: str
    message: str


class SessionSummary(BaseModel):
    session_id: str
    status: SessionState
    execution_count: int
    created_at: str
    last_used_at: str
    expires_at: str
    cwd: str
    python_executable: str
    python_version: str


class TruncationInfo(BaseModel):
    stdout: int | None = None
    stderr: int | None = None


class ExecuteResponse(BaseModel):
    stdout: str = ""
    stderr: str = ""
    session_id: str | None = None
    error_type: ErrorType | None = None
    state_preserved: bool | None = None
    session_event: SessionEvent | None = None
    truncation: TruncationInfo | None = None

    def to_structured_content(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "stdout": self.stdout,
            "stderr": self.stderr,
            "session_id": self.session_id,
        }
        if self.error_type is not None:
            payload["error_type"] = self.error_type
        if self.state_preserved is not None:
            payload["state_preserved"] = self.state_preserved
        if self.session_event is not None:
            payload["session_event"] = self.session_event
        if self.truncation is not None:
            truncation = self.truncation.model_dump(mode="json", exclude_none=True)
            if truncation:
                payload["truncation"] = truncation
        return payload


class ResetSessionResponse(BaseModel):
    ok: bool
    status: ResetStatus
    session_id: str | None = None
    commentary: str | None = None


class WorkerHello(BaseModel):
    kind: Literal["hello"]
    token: str
    session_id: str
    pid: int
    cwd: str
    python_executable: str
    python_version: str


class WorkerExecRequest(BaseModel):
    kind: Literal["exec"] = "exec"
    request_id: str
    code: str
    timeout_seconds: float


class WorkerShutdownRequest(BaseModel):
    kind: Literal["shutdown"] = "shutdown"
    request_id: str


class WorkerPingRequest(BaseModel):
    kind: Literal["ping"] = "ping"
    request_id: str


class WorkerExecResponse(BaseModel):
    kind: Literal["exec_result"]
    request_id: str
    status: Literal["ok", "exception", "timeout"]
    execution_count: int
    elapsed_seconds: float
    cwd: str
    code_filename: str
    result_repr: str | None = None
    result_repr_truncated: bool = False
    result_repr_failed: bool = False
    result_json: Any | None = None
    result_json_available: bool = False
    result_json_omitted_reason: str | None = None
    result_type: ResultType = "absent"
    stdout: str = ""
    stdout_truncated: bool = False
    stdout_length: int = 0
    stderr: str = ""
    stderr_truncated: bool = False
    stderr_length: int = 0
    interrupt_reason: InterruptReason | None = None
    state_preserved: bool | None = None
    exception_type: str | None = None
    exception_message: str | None = None
    traceback: str | None = None
    traceback_truncated: bool = False
    traceback_length: int = 0


class WorkerAckResponse(BaseModel):
    kind: Literal["ack", "pong"]
    request_id: str


class WorkerErrorResponse(BaseModel):
    kind: Literal["error"]
    request_id: str | None = None
    error_code: str
    error_message: str


class InternalExecuteResult(BaseModel):
    ok: bool
    status: ExecutionStatus
    requested_session_status: SessionLookupStatus
    session: SessionSummary | None = None
    execution_count: int | None = None
    elapsed_seconds: float | None = None
    timeout_seconds: float | None = None
    cwd: str | None = None
    code_filename: str | None = None
    result_repr: str | None = None
    result_repr_truncated: bool = False
    result_repr_failed: bool = False
    result_json: Any | None = None
    result_json_available: bool = False
    result_json_omitted_reason: str | None = None
    result_type: ResultType = "absent"
    stdout: str = ""
    stdout_truncated: bool = False
    stdout_length: int = 0
    stderr: str = ""
    stderr_truncated: bool = False
    stderr_length: int = 0
    interrupt_reason: InterruptReason | None = None
    state_preserved: bool | None = None
    worker_diagnostics: str | None = None
    worker_diagnostics_truncated: bool = False
    worker_diagnostics_length: int = 0
    exception_type: str | None = None
    exception_message: str | None = None
    traceback: str | None = None
    traceback_truncated: bool = False
    traceback_length: int = 0
    error: ToolError | None = None


class Tombstone(BaseModel):
    reason: Literal["expired", "dead", "closed"]
    timestamp: str = Field(description="UTC ISO-8601 timestamp")
