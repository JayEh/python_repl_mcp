from __future__ import annotations

import __future__
import ast
import asyncio
import inspect
import io
import linecache
import os
import sys
import traceback
from contextlib import contextmanager, redirect_stderr, redirect_stdout
from dataclasses import dataclass
from time import perf_counter
from typing import Any

from .utils import ensure_json_serializable, safe_repr, truncate_middle

_FUTURE_FEATURES = {
    name: getattr(__future__, name)
    for name in dir(__future__)
    if isinstance(getattr(__future__, name), __future__._Feature)
}


@dataclass(frozen=True)
class EngineLimits:
    stdout_max_chars: int
    stderr_max_chars: int
    traceback_max_chars: int
    result_repr_max_chars: int
    result_json_max_chars: int


@dataclass(frozen=True)
class EngineResult:
    status: str
    execution_count: int
    elapsed_seconds: float
    cwd: str
    code_filename: str
    result_repr: str | None
    result_repr_truncated: bool
    result_repr_failed: bool
    result_json: Any | None
    result_json_available: bool
    result_json_omitted_reason: str | None
    result_type: str
    stdout: str
    stdout_truncated: bool
    stdout_length: int
    stderr: str
    stderr_truncated: bool
    stderr_length: int
    interrupt_reason: str | None
    state_preserved: bool | None
    exception_type: str | None
    exception_message: str | None
    traceback: str | None
    traceback_truncated: bool
    traceback_length: int


@dataclass(frozen=True)
class DisplayedResult:
    value: Any
    repr_text: str
    repr_truncated: bool
    repr_failed: bool
    output_length: int


@dataclass(frozen=True)
class DisplayStats:
    extra_stdout_chars: int = 0
    stdout_truncated: bool = False


class ExecutionTimeoutInterrupt(KeyboardInterrupt):
    pass


class ExecutionController:
    def __init__(self, *, timeout_seconds: float) -> None:
        self._timeout_seconds = timeout_seconds
        self._deadline = perf_counter() + timeout_seconds

    def remaining_seconds(self) -> float:
        return max(0.0, self._deadline - perf_counter())

    def raise_timeout(self) -> None:
        raise ExecutionTimeoutInterrupt(
            f"Execution exceeded {self._timeout_seconds:.3f} seconds and was interrupted. "
            "Session state was preserved."
        )

    def _trace(self, frame: Any, event: str, arg: Any) -> Any:
        if self.remaining_seconds() <= 0:
            self.raise_timeout()
        return self._trace

    @contextmanager
    def trace_execution(self) -> Any:
        previous = sys.gettrace()
        sys.settrace(self._trace)
        try:
            yield
        finally:
            sys.settrace(previous)


def _cache_source(filename: str, code: str) -> None:
    lines = code.splitlines(keepends=True)
    if code and not code.endswith(("\n", "\r")):
        lines.append("\n")
    linecache.cache[filename] = (len(code), None, lines, filename)


def _extract_future_flags(module: ast.Module) -> int:
    flags = 0
    for node in module.body:
        if isinstance(node, ast.Expr) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            continue
        if isinstance(node, ast.ImportFrom) and node.module == "__future__":
            for alias in node.names:
                feature = _FUTURE_FEATURES.get(alias.name)
                if feature is None:
                    continue
                flags |= feature.compiler_flag
            continue
        break
    return flags


def _compile_module(module: ast.Module, filename: str, flags: int) -> Any:
    ast.fix_missing_locations(module)
    return compile(module, filename, "exec", flags=flags, dont_inherit=True)


def _compile_expression(expression: ast.Expression, filename: str, flags: int) -> Any:
    ast.fix_missing_locations(expression)
    return compile(expression, filename, "eval", flags=flags, dont_inherit=True)


def _compile_statement(statement: ast.stmt, filename: str, flags: int) -> Any:
    module = ast.Module(body=[statement], type_ignores=[])
    return _compile_module(module, filename, flags)


def _run_coroutine_with_timeout(value: Any, controller: ExecutionController) -> Any:
    remaining = controller.remaining_seconds()
    if remaining <= 0:
        controller.raise_timeout()

    async def _await_value() -> Any:
        try:
            return await asyncio.wait_for(value, timeout=remaining)
        except asyncio.TimeoutError as exc:
            raise ExecutionTimeoutInterrupt(
                f"Execution exceeded {controller._timeout_seconds:.3f} seconds and was interrupted. "
                "Session state was preserved."
            ) from exc

    return asyncio.run(_await_value())


def _run_compiled(code_object: Any, namespace: dict[str, Any], controller: ExecutionController) -> Any:
    with controller.trace_execution():
        value = eval(code_object, namespace, namespace)
        if inspect.iscoroutine(value):
            return _run_coroutine_with_timeout(value, controller)
        return value


def _display_value(
    value: Any,
    *,
    namespace: dict[str, Any],
    stdout_buffer: io.StringIO,
    limits: EngineLimits,
) -> DisplayedResult | None:
    if value is None:
        return None
    raw_repr, repr_failed = safe_repr(value)
    truncated_repr = truncate_middle(raw_repr, limits.result_repr_max_chars)
    stdout_buffer.write(truncated_repr.text)
    stdout_buffer.write("\n")
    namespace["_"] = value
    return DisplayedResult(
        value=value,
        repr_text=truncated_repr.text,
        repr_truncated=truncated_repr.truncated,
        repr_failed=repr_failed,
        output_length=len(raw_repr) + 1,
    )


def _execute_parsed(
    module: ast.Module,
    filename: str,
    namespace: dict[str, Any],
    future_flags: int,
    limits: EngineLimits,
    stdout_buffer: io.StringIO,
    controller: ExecutionController,
) -> tuple[DisplayedResult | None, str, DisplayStats]:
    flags = future_flags | ast.PyCF_ALLOW_TOP_LEVEL_AWAIT
    # Validate the full snippet first so syntax and __future__ placement rules
    # still follow whole-snippet compilation, even though execution is per statement.
    _compile_module(module, filename, flags)

    last_displayed: DisplayedResult | None = None
    result_type = "absent"
    display_stats = DisplayStats()
    for statement in module.body:
        if isinstance(statement, ast.Expr):
            expr = ast.Expression(body=statement.value)
            expr_code = _compile_expression(expr, filename, flags)
            value = _run_compiled(expr_code, namespace, controller)
            displayed = _display_value(
                value,
                namespace=namespace,
                stdout_buffer=stdout_buffer,
                limits=limits,
            )
            if displayed is not None:
                last_displayed = displayed
                result_type = "value"
                display_stats = DisplayStats(
                    extra_stdout_chars=display_stats.extra_stdout_chars
                    + (displayed.output_length - len(displayed.repr_text) - 1),
                    stdout_truncated=display_stats.stdout_truncated or displayed.repr_truncated,
                )
            else:
                result_type = "none"
            continue

        code_object = _compile_statement(statement, filename, flags)
        _run_compiled(code_object, namespace, controller)

    return last_displayed, result_type, display_stats


def execute_code(
    *,
    namespace: dict[str, Any],
    code: str,
    execution_count: int,
    session_id: str,
    limits: EngineLimits,
    timeout_seconds: float,
) -> EngineResult:
    code_filename = f"<mcp-repl:{session_id}:{execution_count}>"
    _cache_source(code_filename, code)

    stdout_buffer = io.StringIO()
    stderr_buffer = io.StringIO()
    start = perf_counter()
    controller = ExecutionController(timeout_seconds=timeout_seconds)

    try:
        module = ast.parse(code, filename=code_filename, mode="exec")
        future_flags = _extract_future_flags(module)
        with redirect_stdout(stdout_buffer), redirect_stderr(stderr_buffer):
            displayed, result_type, display_stats = _execute_parsed(
                module,
                code_filename,
                namespace,
                future_flags,
                limits,
                stdout_buffer,
                controller,
            )
        status = "ok"
        exception_type = None
        exception_message = None
        traceback_text = None
        interrupt_reason = None
        state_preserved = None
    except ExecutionTimeoutInterrupt as exc:
        displayed = None
        display_stats = DisplayStats()
        status = "timeout"
        result_type = "timeout"
        exception_type = None
        exception_message = str(exc)
        traceback_text = None
        interrupt_reason = "timeout"
        state_preserved = True
    except BaseException as exc:
        displayed = None
        display_stats = DisplayStats()
        status = "exception"
        result_type = "exception"
        exception_type = type(exc).__name__
        exception_message = str(exc)
        traceback_text = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        interrupt_reason = None
        state_preserved = None

    elapsed_seconds = perf_counter() - start

    stdout_text = stdout_buffer.getvalue()
    stderr_text = stderr_buffer.getvalue()
    stdout_length = len(stdout_text) + display_stats.extra_stdout_chars
    stderr_length = len(stderr_text)
    truncated_stdout = truncate_middle(stdout_text, limits.stdout_max_chars)
    truncated_stderr = truncate_middle(stderr_text, limits.stderr_max_chars)
    stdout_truncated = truncated_stdout.truncated or display_stats.stdout_truncated

    if status == "ok":
        if result_type != "value" or displayed is None:
            repr_text = None
            repr_truncated = False
            repr_failed = False
            result_json = None
            result_json_available = False
            result_json_omitted_reason = "none"
        else:
            repr_text = displayed.repr_text
            repr_truncated = displayed.repr_truncated
            repr_failed = displayed.repr_failed
            json_result = ensure_json_serializable(displayed.value, limits.result_json_max_chars)
            result_json = json_result.value
            result_json_available = json_result.available
            result_json_omitted_reason = json_result.omitted_reason or "none"
        traceback_rendered = None
        traceback_truncated = False
        traceback_length = 0
    elif status == "timeout":
        repr_text = None
        repr_truncated = False
        repr_failed = False
        result_json = None
        result_json_available = False
        result_json_omitted_reason = "timeout"
        traceback_rendered = None
        traceback_truncated = False
        traceback_length = 0
    else:
        repr_text = None
        repr_truncated = False
        repr_failed = False
        result_json = None
        result_json_available = False
        result_json_omitted_reason = "exception"
        truncated_traceback = truncate_middle(traceback_text or "", limits.traceback_max_chars)
        traceback_rendered = truncated_traceback.text
        traceback_truncated = truncated_traceback.truncated
        traceback_length = len(traceback_text or "")

    return EngineResult(
        status=status,
        execution_count=execution_count,
        elapsed_seconds=elapsed_seconds,
        cwd=os.getcwd(),
        code_filename=code_filename,
        result_repr=repr_text,
        result_repr_truncated=repr_truncated,
        result_repr_failed=repr_failed,
        result_json=result_json,
        result_json_available=result_json_available,
        result_json_omitted_reason=result_json_omitted_reason,
        result_type=result_type,
        stdout=truncated_stdout.text,
        stdout_truncated=stdout_truncated,
        stdout_length=stdout_length,
        stderr=truncated_stderr.text,
        stderr_truncated=truncated_stderr.truncated,
        stderr_length=stderr_length,
        interrupt_reason=interrupt_reason,
        state_preserved=state_preserved,
        exception_type=exception_type,
        exception_message=exception_message,
        traceback=traceback_rendered,
        traceback_truncated=traceback_truncated,
        traceback_length=traceback_length,
    )
