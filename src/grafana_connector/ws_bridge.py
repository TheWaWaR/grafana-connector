"""Zero-dependency RFC 6455 WebSocket server & multi-instance RPC bridge to Chrome proxy extension.

No browser cookies or session tokens ever traverse this bridge or touch local disk.
The local daemon sends structured Grafana API requests over the reverse WebSocket connection
initiated by the Chrome extension (`Origin: chrome-extension://...`), and the extension enforces
its own browser-side multi-instance policy, read-only SQL guardrails, and out-of-band human
approval before executing `fetch` inside Chrome's authenticated context.
"""

from __future__ import annotations

import base64
import dataclasses
import hashlib
import json
import secrets
import socket
import struct
import sys
import threading
import time
from datetime import datetime
from typing import Any, BinaryIO, Callable

from grafana_connector.errors import AuthError, BadRequest, ForbiddenError, UpstreamError

WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
MAX_WS_PAYLOAD_BYTES = 32 * 1024 * 1024  # 32 MiB ceiling for large log/dashboard responses

_OP_CONTINUATION = 0x0
_OP_TEXT = 0x1
_OP_BINARY = 0x2
_OP_CLOSE = 0x8
_OP_PING = 0x9
_OP_PONG = 0xA


def _log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def compute_ws_accept(sec_websocket_key: str) -> str:
    raw = (sec_websocket_key.strip() + WS_GUID).encode("ascii")
    return base64.b64encode(hashlib.sha1(raw).digest()).decode("ascii")


def unmask_bytes(payload: bytes, mask_key: bytes) -> bytes:
    if not payload:
        return b""
    n = len(payload)
    mask_rep = (mask_key * ((n // 4) + 1))[:n]
    xored = int.from_bytes(payload, "big") ^ int.from_bytes(mask_rep, "big")
    return xored.to_bytes(n, "big")


def encode_ws_frame(opcode: int, payload: bytes = b"", *, mask_key: bytes | None = None) -> bytes:
    fin_op = 0x80 | (opcode & 0x0F)
    mask_bit = 0x80 if mask_key is not None else 0x00
    n = len(payload)
    if n < 126:
        header = struct.pack("!BB", fin_op, mask_bit | n)
    elif n < 65536:
        header = struct.pack("!BBH", fin_op, mask_bit | 126, n)
    else:
        header = struct.pack("!BBQ", fin_op, mask_bit | 127, n)
    if mask_key is not None:
        return header + mask_key + unmask_bytes(payload, mask_key)
    return header + payload


def _read_exact(rfile: BinaryIO, n: int) -> bytes:
    buf = bytearray()
    while len(buf) < n:
        chunk = rfile.read(n - len(buf))
        if not chunk:
            raise EOFError("unexpected EOF on WebSocket stream")
        buf.extend(chunk)
    return bytes(buf)


class WebSocketProtocolError(Exception):
    """Malformed RFC 6455 WebSocket frame."""


class WebSocketConnection:
    """Thread-safe RFC 6455 server-side WebSocket connection over a hijacked HTTP socket."""

    def __init__(self, sock: socket.socket, rfile: BinaryIO, *, origin: str = ""):
        self._sock = sock
        self._rfile = rfile
        self.origin = origin
        self._send_lock = threading.Lock()
        self._closed = False
        self._sock.settimeout(75.0)

    @property
    def closed(self) -> bool:
        return self._closed

    def send_frame(self, opcode: int, payload: bytes = b"") -> None:
        frame = encode_ws_frame(opcode, payload)
        with self._send_lock:
            if self._closed:
                raise EOFError("WebSocket is closed")
            self._sock.sendall(frame)

    def send_text(self, text: str) -> None:
        self.send_frame(_OP_TEXT, text.encode("utf-8"))

    def send_json(self, obj: dict[str, Any]) -> None:
        self.send_text(json.dumps(obj, ensure_ascii=False))

    def close(self, code: int = 1000) -> None:
        with self._send_lock:
            if self._closed:
                return
            self._closed = True
            try:
                self._sock.sendall(encode_ws_frame(_OP_CLOSE, struct.pack("!H", code)))
            except OSError:
                pass
            try:
                self._sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def _read_frame(self) -> tuple[bool, int, bytes]:
        b0, b1 = _read_exact(self._rfile, 2)
        fin = bool(b0 & 0x80)
        rsv = b0 & 0x70
        opcode = b0 & 0x0F
        if rsv != 0:
            raise WebSocketProtocolError(f"unsupported RSV bits: {rsv:#x}")

        masked = bool(b1 & 0x80)
        length = b1 & 0x7F
        if length == 126:
            (length,) = struct.unpack("!H", _read_exact(self._rfile, 2))
        elif length == 127:
            (length,) = struct.unpack("!Q", _read_exact(self._rfile, 8))

        if length > MAX_WS_PAYLOAD_BYTES:
            raise WebSocketProtocolError(f"WebSocket frame exceeds {MAX_WS_PAYLOAD_BYTES} bytes")
        if opcode >= 0x8 and (not fin or length > 125):
            raise WebSocketProtocolError("invalid control frame")

        mask_key = _read_exact(self._rfile, 4) if masked else None
        payload = _read_exact(self._rfile, length) if length else b""
        if mask_key is not None:
            payload = unmask_bytes(payload, mask_key)
        return fin, opcode, payload

    def recv_text(self) -> str | None:
        """Read the next complete text message, transparently handling pings and fragmentation."""
        fragments: list[bytes] = []
        expecting_continuation = False
        total_len = 0
        ping_sent_on_timeout = False

        while not self._closed:
            try:
                fin, opcode, payload = self._read_frame()
                ping_sent_on_timeout = False
            except socket.timeout:
                if ping_sent_on_timeout:
                    self.close(1001)
                    return None
                try:
                    self.send_frame(_OP_PING, b"keepalive")
                    ping_sent_on_timeout = True
                    continue
                except OSError:
                    self.close(1001)
                    return None
            except (EOFError, OSError):
                self._closed = True
                return None

            if opcode == _OP_PING:
                try:
                    self.send_frame(_OP_PONG, payload)
                except OSError:
                    return None
                continue
            if opcode == _OP_PONG:
                continue
            if opcode == _OP_CLOSE:
                self.close(1000)
                return None

            if opcode in (_OP_TEXT, _OP_BINARY):
                if expecting_continuation:
                    raise WebSocketProtocolError("unexpected new data frame during fragmentation")
                if fin:
                    return payload.decode("utf-8")
                expecting_continuation = True
                fragments = [payload]
                total_len = len(payload)
                continue

            if opcode == _OP_CONTINUATION:
                if not expecting_continuation:
                    raise WebSocketProtocolError("unexpected continuation frame")
                total_len += len(payload)
                if total_len > MAX_WS_PAYLOAD_BYTES:
                    raise WebSocketProtocolError("fragmented message exceeds max payload size")
                fragments.append(payload)
                if fin:
                    raw = b"".join(fragments)
                    fragments.clear()
                    expecting_continuation = False
                    return raw.decode("utf-8")
                continue

            raise WebSocketProtocolError(f"unsupported WebSocket opcode {opcode:#x}")

        return None


@dataclasses.dataclass
class ProxyHttpResponse:
    """Minimal HTTP response object returned by BrowserProxyBridge."""

    status_code: int
    headers: dict[str, str]
    text: str
    execution_mode: str | None = None

    @property
    def content(self) -> bytes:
        return self.text.encode("utf-8")

    def json(self) -> Any:
        return json.loads(self.text)


@dataclasses.dataclass
class _PendingCall:
    conn: WebSocketConnection
    event: threading.Event = dataclasses.field(default_factory=threading.Event)
    response: dict[str, Any] | None = None
    error: Exception | None = None


class BrowserProxyBridge:
    """Multiplexed RPC bridge between the local Python daemon and the Chrome proxy extension."""

    def __init__(
        self,
        *,
        connect_wait_seconds: float = 3.0,
        read_timeout_seconds: float = 120.0,
        write_timeout_seconds: float = 140.0,
    ):
        self._connect_wait = connect_wait_seconds
        self._read_timeout = read_timeout_seconds
        self._write_timeout = write_timeout_seconds

        self._cond = threading.Condition()
        self._conn: WebSocketConnection | None = None
        self._pending: dict[str, _PendingCall] = {}

        self._extension_origin: str | None = None
        self._extension_version: str | None = None
        self._connected_at: float | None = None
        self._last_seen_at: float | None = None
        self._browser_policy: dict[str, Any] = {}
        self._instance_states: dict[str, Any] = {}

    def status_snapshot(self) -> dict[str, Any]:
        with self._cond:
            connected = self._conn is not None and not self._conn.closed
            return {
                "connected": connected,
                "extension_origin": self._extension_origin if connected else None,
                "extension_version": self._extension_version if connected else None,
                "connected_at": self._connected_at if connected else None,
                "last_seen_at": self._last_seen_at if connected else None,
                "browser_policy": dict(self._browser_policy) if connected else None,
                "instances": dict(self._instance_states) if connected else None,
            }

    def instance_telemetry(self, instance: str) -> dict[str, Any]:
        with self._cond:
            info = self._instance_states.get(instance)
            return dict(info) if isinstance(info, dict) else {}

    def _update_telemetry_locked(self, msg: dict[str, Any]) -> None:
        self._last_seen_at = time.time()
        if isinstance(msg.get("extension_version"), str):
            self._extension_version = msg["extension_version"]
        if isinstance(msg.get("policy"), dict):
            self._browser_policy = dict(msg["policy"])
        if isinstance(msg.get("instances"), dict):
            self._instance_states = dict(msg["instances"])

    def notify_config_changed(self, public_cfg: dict[str, Any]) -> None:
        with self._cond:
            conn = self._conn
        if conn is not None and not conn.closed:
            try:
                conn.send_json({"type": "config_update", "config": public_cfg})
            except Exception:
                pass

    def serve_connection(
        self,
        ws: WebSocketConnection,
        get_public_config: Callable[[], dict[str, Any]],
    ) -> None:
        """Own a connected extension WebSocket until it disconnects."""
        old_conn: WebSocketConnection | None = None
        with self._cond:
            if self._conn is not None and self._conn is not ws:
                old_conn = self._conn
            self._conn = ws
            self._extension_origin = ws.origin
            self._connected_at = time.time()
            self._last_seen_at = self._connected_at
            self._cond.notify_all()

        if old_conn is not None:
            old_conn.close(1000)

        _log(f"Chrome proxy extension connected ({ws.origin})")
        try:
            ws.send_json({"type": "welcome", "config": get_public_config()})
            while not ws.closed:
                raw = ws.recv_text()
                if raw is None:
                    break
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                if not isinstance(msg, dict):
                    continue

                mtype = msg.get("type")
                if mtype in ("hello", "status"):
                    with self._cond:
                        self._update_telemetry_locked(msg)
                elif mtype == "ping":
                    with self._cond:
                        self._update_telemetry_locked(msg)
                    ws.send_json({"type": "pong", "config": get_public_config()})
                elif mtype == "rpc_response":
                    req_id = str(msg.get("id") or "")
                    with self._cond:
                        self._update_telemetry_locked(msg)
                        call = self._pending.get(req_id)
                    if call is not None:
                        call.response = msg
                        call.event.set()
        except WebSocketProtocolError as exc:
            _log(f"WebSocket protocol error from {ws.origin}: {exc}")
        finally:
            ws.close(1000)
            orphaned: list[_PendingCall] = []
            with self._cond:
                if self._conn is ws:
                    self._conn = None
                    self._browser_policy = {}
                    self._instance_states = {}
                for req_id, call in list(self._pending.items()):
                    if call.conn is ws:
                        orphaned.append(call)
                        self._pending.pop(req_id, None)
            for call in orphaned:
                call.error = AuthError(
                    "Chrome proxy extension disconnected while handling Grafana request. "
                    "Ensure Chrome remains open with the grafana-connector proxy extension enabled."
                )
                call.event.set()
            _log(f"Chrome proxy extension disconnected ({ws.origin})")

    def _acquire_connection(self, instance: str, base_url: str) -> WebSocketConnection:
        deadline = time.time() + self._connect_wait
        with self._cond:
            while self._conn is None or self._conn.closed:
                remaining = deadline - time.time()
                if remaining <= 0:
                    raise AuthError(
                        "Chrome proxy extension is not connected to local grafana-connector daemon. "
                        f"Open Chrome with the grafana-connector zero-trust proxy extension enabled, "
                        f"authorize {base_url} (instance {instance!r}), and sign in to Grafana."
                    )
                self._cond.wait(timeout=remaining)
            return self._conn

    def request(
        self,
        method: str,
        path: str,
        *,
        instance: str,
        base_url: str,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        content: bytes | str | None = None,
        headers: dict[str, str] | None = None,
        approval_meta: dict[str, Any] | None = None,
    ) -> ProxyHttpResponse:
        conn = self._acquire_connection(instance, base_url)
        req_id = f"req_{secrets.token_hex(8)}"

        body_str: str | None = None
        req_headers = dict(headers or {})
        if json_body is not None:
            body_str = json.dumps(json_body, ensure_ascii=False)
            req_headers.setdefault("Content-Type", "application/json")
        elif content is not None:
            body_str = content.decode("utf-8") if isinstance(content, bytes) else str(content)

        payload: dict[str, Any] = {
            "type": "rpc_request",
            "id": req_id,
            "instance": instance,
            "base_url": base_url,
            "method": method.upper(),
            "path": path,
            "params": params or {},
            "headers": req_headers,
            "body": body_str,
        }
        if approval_meta:
            payload["meta"] = approval_meta

        call = _PendingCall(conn=conn)
        with self._cond:
            self._pending[req_id] = call

        is_write = bool(approval_meta) or (
            method.upper() != "GET" and path not in ("/api/ds/query", "/api/user/auth-tokens/rotate")
        )
        timeout = self._write_timeout if is_write else self._read_timeout
        try:
            try:
                conn.send_json(payload)
            except Exception as exc:
                raise AuthError(
                    f"failed to send request to Chrome proxy extension ({exc}). "
                    "Verify Chrome is open and the extension is active."
                ) from exc

            if not call.event.wait(timeout=timeout):
                raise UpstreamError(
                    504,
                    f"timed out after {int(timeout)}s waiting for Chrome proxy extension on {method} {path} "
                    "(if a browser approval dialog popped up in Chrome, approve or reject it within 120s).",
                )
        finally:
            with self._cond:
                self._pending.pop(req_id, None)

        if call.error is not None:
            raise call.error

        resp = call.response or {}
        if not resp.get("ok", False):
            err_kind = resp.get("error_kind") or "upstream"
            err_msg = str(resp.get("error") or "Chrome proxy extension rejected request")
            if err_kind == "auth":
                raise AuthError(err_msg)
            if err_kind == "forbidden":
                raise ForbiddenError(err_msg)
            if err_kind == "bad_request":
                raise BadRequest(err_msg)
            status = int(resp.get("status") or 502)
            raise UpstreamError(status, err_msg)

        raw_headers = resp.get("headers") or {}
        norm_headers = {str(k): str(v) for k, v in raw_headers.items()} if isinstance(raw_headers, dict) else {}
        return ProxyHttpResponse(
            status_code=int(resp.get("status") or 200),
            headers=norm_headers,
            text=str(resp.get("body") or ""),
            execution_mode=str(resp.get("execution_mode")) if resp.get("execution_mode") else None,
        )
