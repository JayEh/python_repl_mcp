from __future__ import annotations

import argparse
import builtins
import os
import socket
import sys
import traceback
from io import TextIOBase
from typing import Any

from .exec_engine import EngineLimits, execute_code
from .models import (
    WorkerAckResponse,
    WorkerErrorResponse,
    WorkerExecRequest,
    WorkerExecResponse,
    WorkerHello,
    WorkerPingRequest,
    WorkerShutdownRequest,
)
from .protocol import JsonLineSocket, ProtocolError, connect_to_parent


class InputBlockedStream(TextIOBase):
    def readable(self) -> bool:
        return False

    def writable(self) -> bool:
        return False

    def seekable(self) -> bool:
        return False

    def isatty(self) -> bool:
        return False

    def fileno(self) -> int:
        raise OSError("stdin is disabled in this REPL worker")

    def read(self, size: int = -1) -> str:
        raise RuntimeError("input() and stdin reads are disabled in this REPL worker")

    def readline(self, size: int = -1) -> str:
        raise RuntimeError("input() and stdin reads are disabled in this REPL worker")

    def readlines(self, hint: int = -1) -> list[str]:
        raise RuntimeError("input() and stdin reads are disabled in this REPL worker")


class WorkerRuntime:
    def __init__(
        self,
        *,
        session_id: str,
        protocol: JsonLineSocket,
        limits: EngineLimits,
    ) -> None:
        self.session_id = session_id
        self.protocol = protocol
        self.limits = limits
        self.execution_count = 0
        self.namespace: dict[str, Any] = {
            "__name__": "__main__",
            "__package__": None,
            "__builtins__": builtins,
            "__session_id__": session_id,
            "__repl_session_id__": session_id,
            "_": None,
        }

    def handle_exec(self, payload: dict[str, Any]) -> WorkerExecResponse | WorkerErrorResponse:
        try:
            request = WorkerExecRequest.model_validate(payload)
        except Exception as exc:
            return WorkerErrorResponse(
                kind="error",
                request_id=payload.get("request_id") if isinstance(payload, dict) else None,
                error_code="invalid_request",
                error_message=str(exc),
            )

        self.execution_count += 1
        result = execute_code(
            namespace=self.namespace,
            code=request.code,
            execution_count=self.execution_count,
            session_id=self.session_id,
            limits=self.limits,
            timeout_seconds=request.timeout_seconds,
        )
        return WorkerExecResponse(
            kind="exec_result",
            request_id=request.request_id,
            status=result.status,
            execution_count=result.execution_count,
            elapsed_seconds=result.elapsed_seconds,
            cwd=result.cwd,
            code_filename=result.code_filename,
            result_repr=result.result_repr,
            result_repr_truncated=result.result_repr_truncated,
            result_repr_failed=result.result_repr_failed,
            result_json=result.result_json,
            result_json_available=result.result_json_available,
            result_json_omitted_reason=result.result_json_omitted_reason,
            result_type=result.result_type,
            stdout=result.stdout,
            stdout_truncated=result.stdout_truncated,
            stdout_length=result.stdout_length,
            stderr=result.stderr,
            stderr_truncated=result.stderr_truncated,
            stderr_length=result.stderr_length,
            interrupt_reason=result.interrupt_reason,
            state_preserved=result.state_preserved,
            exception_type=result.exception_type,
            exception_message=result.exception_message,
            traceback=result.traceback,
            traceback_truncated=result.traceback_truncated,
            traceback_length=result.traceback_length,
        )


# Keep argparse separate so tests can reuse the worker module without side effects.
def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Worker process for the Copilot Python REPL MCP server")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", required=True, type=int)
    parser.add_argument("--token", required=True)
    parser.add_argument("--session-id", required=True)
    parser.add_argument("--connect-timeout-seconds", required=True, type=float)
    parser.add_argument("--protocol-message-max-bytes", required=True, type=int)
    parser.add_argument("--stdout-max-chars", required=True, type=int)
    parser.add_argument("--stderr-max-chars", required=True, type=int)
    parser.add_argument("--traceback-max-chars", required=True, type=int)
    parser.add_argument("--result-repr-max-chars", required=True, type=int)
    parser.add_argument("--result-json-max-chars", required=True, type=int)
    return parser.parse_args(argv)


def install_stream_guards() -> None:
    try:
        devnull_in = open(os.devnull, "r", encoding="utf-8")
        os.dup2(devnull_in.fileno(), 0)
    except OSError:
        pass
    sys.stdin = InputBlockedStream()


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    install_stream_guards()

    limits = EngineLimits(
        stdout_max_chars=args.stdout_max_chars,
        stderr_max_chars=args.stderr_max_chars,
        traceback_max_chars=args.traceback_max_chars,
        result_repr_max_chars=args.result_repr_max_chars,
        result_json_max_chars=args.result_json_max_chars,
    )

    try:
        raw_socket = connect_to_parent(
            args.host,
            args.port,
            timeout_seconds=args.connect_timeout_seconds,
        )
    except OSError:
        traceback.print_exc(file=sys.stderr)
        return 1

    protocol = JsonLineSocket(raw_socket, max_message_bytes=args.protocol_message_max_bytes)

    try:
        hello = WorkerHello(
            kind="hello",
            token=args.token,
            session_id=args.session_id,
            pid=os.getpid(),
            cwd=os.getcwd(),
            python_executable=sys.executable,
            python_version=sys.version,
        )
        protocol.send_message(hello.model_dump(mode="json"))
        runtime = WorkerRuntime(session_id=args.session_id, protocol=protocol, limits=limits)

        while True:
            payload = protocol.read_message(timeout_seconds=86_400.0)
            kind = payload.get("kind") if isinstance(payload, dict) else None
            if kind == "exec":
                response = runtime.handle_exec(payload)
                protocol.send_message(response.model_dump(mode="json"))
            elif kind == "ping":
                request = WorkerPingRequest.model_validate(payload)
                response = WorkerAckResponse(kind="pong", request_id=request.request_id)
                protocol.send_message(response.model_dump(mode="json"))
            elif kind == "shutdown":
                request = WorkerShutdownRequest.model_validate(payload)
                response = WorkerAckResponse(kind="ack", request_id=request.request_id)
                protocol.send_message(response.model_dump(mode="json"))
                return 0
            else:
                response = WorkerErrorResponse(
                    kind="error",
                    request_id=payload.get("request_id") if isinstance(payload, dict) else None,
                    error_code="unknown_command",
                    error_message=f"Unsupported command kind: {kind!r}",
                )
                protocol.send_message(response.model_dump(mode="json"))
    except (EOFError, TimeoutError, ProtocolError):
        return 1
    except BaseException:
        traceback.print_exc(file=sys.stderr)
        return 1
    finally:
        protocol.close()


if __name__ == "__main__":
    raise SystemExit(main())
