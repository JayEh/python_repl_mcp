from __future__ import annotations

import json
import socket
import threading
from typing import Any


class ProtocolError(RuntimeError):
    pass


class JsonLineSocket:
    def __init__(self, sock: socket.socket, *, max_message_bytes: int) -> None:
        self._sock = sock
        self._max_message_bytes = max_message_bytes
        self._recv_buffer = bytearray()
        self._send_lock = threading.Lock()
        self._recv_lock = threading.Lock()

    def close(self) -> None:
        try:
            self._sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            self._sock.close()
        except OSError:
            pass

    def send_message(self, payload: Any) -> None:
        raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8") + b"\n"
        if len(raw) > self._max_message_bytes:
            raise ProtocolError(
                f"Outgoing protocol message is too large ({len(raw)} bytes > {self._max_message_bytes})"
            )
        with self._send_lock:
            self._sock.sendall(raw)

    def read_message(self, timeout_seconds: float) -> Any:
        with self._recv_lock:
            while True:
                newline_index = self._recv_buffer.find(b"\n")
                if newline_index >= 0:
                    line = bytes(self._recv_buffer[:newline_index])
                    del self._recv_buffer[: newline_index + 1]
                    if not line:
                        continue
                    try:
                        return json.loads(line.decode("utf-8"))
                    except json.JSONDecodeError as exc:
                        raise ProtocolError(f"Invalid JSON from worker: {exc}") from exc

                if len(self._recv_buffer) > self._max_message_bytes:
                    raise ProtocolError(
                        f"Incoming protocol message exceeded {self._max_message_bytes} bytes without a newline"
                    )
                self._sock.settimeout(timeout_seconds)
                try:
                    chunk = self._sock.recv(65_536)
                except socket.timeout as exc:
                    raise TimeoutError("Timed out waiting for protocol message") from exc
                if not chunk:
                    raise EOFError("Worker connection closed")
                self._recv_buffer.extend(chunk)


def connect_to_parent(host: str, port: int, *, timeout_seconds: float) -> socket.socket:
    sock = socket.create_connection((host, port), timeout=timeout_seconds)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    return sock
