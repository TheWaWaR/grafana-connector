"""HTTP client for the local grafana-connector daemon with auto-start and code-update restart."""

from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from grafana_connector import code_fingerprint
from grafana_connector.config import (
    DEFAULT_PORT,
    default_server_url,
    env,
    server_log_file,
    server_pid_file,
)
from grafana_connector.errors import ClientError

_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))
_LOCAL_HOSTS = ("127.0.0.1", "localhost")


def _parse_port(server_url: str) -> int:
    return urllib.parse.urlparse(server_url).port or DEFAULT_PORT


def _is_local(server_url: str) -> bool:
    return urllib.parse.urlparse(server_url).hostname in _LOCAL_HOSTS


def _port_open(port: int, timeout: float = 0.3) -> bool:
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=timeout):
            return True
    except OSError:
        return False


def _wait_port_closed(port: int, timeout: float = 5.0) -> bool:
    deadline = time.time() + timeout
    while time.time() < deadline:
        if not _port_open(port, timeout=0.2):
            return True
        time.sleep(0.1)
    return not _port_open(port, timeout=0.2)


def _pythonpath_env() -> dict[str, str]:
    src_dir = str(Path(__file__).resolve().parent.parent)
    child_env = dict(os.environ)
    existing = child_env.get("PYTHONPATH", "")
    parts = [p for p in existing.split(os.pathsep) if p]
    if src_dir not in parts:
        parts.insert(0, src_dir)
    child_env["PYTHONPATH"] = os.pathsep.join(parts)
    return child_env


def start_daemon(server_url: str | None = None) -> None:
    """Start the local daemon in a detached background session and wait until listening."""
    server = (server_url or default_server_url()).rstrip("/")
    port = _parse_port(server)
    log_path = server_log_file()
    log_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)

    cmd = [sys.executable, "-m", "grafana_connector", "serve", "--port", str(port)]
    with log_path.open("ab") as logf:
        proc = subprocess.Popen(
            cmd,
            stdin=subprocess.DEVNULL,
            stdout=logf,
            stderr=logf,
            env=_pythonpath_env(),
            start_new_session=True,
        )

    deadline = time.time() + 10.0
    while time.time() < deadline:
        if _port_open(port, timeout=0.4):
            return
        if proc.poll() is not None:
            break
        time.sleep(0.15)

    try:
        tail = "".join(
            log_path.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)[-8:]
        ).strip()
    except OSError:
        tail = ""
    raise ClientError(
        f"failed to start grafana-connector daemon ({' '.join(cmd)}). Log {log_path}:\n{tail}"
    )


def stop_daemon(server_url: str | None = None) -> dict[str, Any]:
    server = (server_url or default_server_url()).rstrip("/")
    port = _parse_port(server)
    if not _port_open(port):
        return {"ok": True, "stopped": False, "detail": f"daemon not running on port {port}"}

    try:
        req = urllib.request.Request(f"{server}/shutdown", method="POST")
        with _OPENER.open(req, timeout=5) as resp:
            body = json.loads(resp.read())
        if _wait_port_closed(port, timeout=5.0):
            return {"ok": True, "stopped": True, "pid": body.get("pid")}
    except Exception:
        pass

    pid_path = server_pid_file()
    if pid_path.exists():
        try:
            pid = int(pid_path.read_text(encoding="utf-8").strip())
            os.kill(pid, signal.SIGTERM)
            if _wait_port_closed(port, timeout=5.0):
                return {"ok": True, "stopped": True, "pid": pid}
        except (ValueError, OSError):
            pass
    raise ClientError(f"could not stop daemon listening on 127.0.0.1:{port}")


def restart_daemon(server_url: str | None = None) -> dict[str, Any]:
    server = (server_url or default_server_url()).rstrip("/")
    stop_daemon(server)
    start_daemon(server)
    return daemon_status(server)


def daemon_status(server_url: str | None = None) -> dict[str, Any]:
    server = (server_url or default_server_url()).rstrip("/")
    local_fp = code_fingerprint()
    try:
        req = urllib.request.Request(f"{server}/version", method="GET")
        with _OPENER.open(req, timeout=3) as resp:
            info = json.loads(resp.read())
        return {
            "running": True,
            "server": server,
            "pid": info.get("pid"),
            "version": info.get("version"),
            "fingerprint": info.get("fingerprint"),
            "local_fingerprint": local_fp,
            "stale": info.get("fingerprint") != local_fp,
            "log_file": str(server_log_file()),
        }
    except Exception:
        return {
            "running": False,
            "server": server,
            "local_fingerprint": local_fp,
            "log_file": str(server_log_file()),
        }


def daemon_logs(lines: int = 50) -> str:
    p = server_log_file()
    if not p.exists():
        return f"(no log file yet at {p})"
    content = p.read_text(encoding="utf-8", errors="replace").splitlines()
    return "\n".join(content[-max(1, lines) :]) or "(empty log)"


def call_daemon(
    path: str,
    *,
    params: dict[str, Any] | None = None,
    body: dict[str, Any] | None = None,
    method: str = "GET",
    server: str | None = None,
    autostart: bool = True,
    auto_restart_stale: bool = True,
) -> dict[str, Any]:
    server_url = (server or default_server_url()).rstrip("/")
    clean_params = {k: v for k, v in (params or {}).items() if v is not None and v != ""}
    query = urllib.parse.urlencode(clean_params)
    full_url = f"{server_url}{path}{'?' + query if query else ''}"

    data = None
    headers: dict[str, str] = {}
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
        headers["Content-Type"] = "application/json"

    req = urllib.request.Request(full_url, data=data, headers=headers, method=method)
    local_fp = code_fingerprint()

    try:
        with _OPENER.open(req, timeout=180) as resp:
            remote_fp = resp.headers.get("X-Grafana-Connector-Fingerprint")
            payload = json.loads(resp.read())
        if (
            auto_restart_stale
            and _is_local(server_url)
            and remote_fp
            and remote_fp != local_fp
            and not env("NO_AUTOSTART")
            and method == "GET"
        ):
            restart_daemon(server_url)
            return call_daemon(
                path,
                params=params,
                body=body,
                method=method,
                server=server_url,
                autostart=False,
                auto_restart_stale=False,
            )
        return payload
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", "replace")
        try:
            msg = json.loads(raw)["error"]
        except (ValueError, KeyError, TypeError):
            msg = raw
        raise ClientError(f"HTTP {exc.code}: {msg}") from exc
    except urllib.error.URLError as exc:
        if (
            autostart
            and _is_local(server_url)
            and isinstance(exc.reason, ConnectionRefusedError)
            and not env("NO_AUTOSTART")
        ):
            start_daemon(server_url)
            return call_daemon(
                path,
                params=params,
                body=body,
                method=method,
                server=server_url,
                autostart=False,
                auto_restart_stale=False,
            )
        raise ClientError(
            f"cannot reach grafana-connector daemon at {server_url} ({exc.reason}). "
            "Start it with `grafana_connector.py server restart` or `grafana_connector.py serve`. "
            "If running inside a network-restricted sandbox (e.g. Codex), use the grafana MCP tools instead."
        ) from exc
