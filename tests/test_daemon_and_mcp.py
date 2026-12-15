"""Integration tests for GrafanaService, HTTP/WS security, L1/L2/L3 preview->commit, and MCP server."""

from __future__ import annotations

import json
import threading
import urllib.error
import urllib.request
from typing import Any

import pytest

from grafana_connector.config import Config, GrafanaInstanceConfig, save_config
from grafana_connector.daemon import GrafanaService, create_http_server
from grafana_connector.grafana_api import GrafanaClient
from grafana_connector.guardrails import AuditLogger
from grafana_connector.mcp_server import handle_rpc_message
from grafana_connector.ws_bridge import ProxyHttpResponse


class FakeGrafanaBackend:
    """In-memory mock Grafana server implementing Loki, PromQL, SQL, Dashboards, Alerting & Annotations."""

    def __init__(self):
        self.calls: list[tuple[str, str, str, Any]] = []
        self.dashboards: dict[str, dict[str, Any]] = {
            "dash-1": {
                "meta": {"folderUid": "ops", "folderTitle": "Operations"},
                "dashboard": {
                    "id": 10,
                    "uid": "dash-1",
                    "title": "API Latency",
                    "version": 3,
                    "panels": [
                        {
                            "id": 1,
                            "type": "timeseries",
                            "title": "P99 Latency",
                            "datasource": {"uid": "prom-1"},
                            "targets": [{"refId": "A", "expr": "histogram_quantile(0.99, rate(http_dur_bucket[5m]))"}],
                        }
                    ],
                },
            }
        }
        self.alert_rules: dict[str, dict[str, Any]] = {
            "rule-1": {
                "id": 1,
                "uid": "rule-1",
                "title": "High Error Rate",
                "ruleGroup": "api",
                "folderUID": "ops",
                "for": "5m",
                "isPaused": False,
            }
        }
        self.silences: list[dict[str, Any]] = [
            {
                "id": "sil-1",
                "status": {"state": "active"},
                "startsAt": "2026-12-15T00:00:00Z",
                "endsAt": "2026-12-15T02:00:00Z",
                "createdBy": "alice",
                "comment": "maintenance",
                "matchers": [{"name": "alertname", "value": "HighError", "isEqual": True, "isRegex": False}],
            }
        ]
        self.annotations: list[dict[str, Any]] = []

    def transport(
        self,
        method: str,
        path: str,
        *,
        instance: str,
        base_url: str,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        approval_meta: dict[str, Any] | None = None,
    ) -> ProxyHttpResponse:
        self.calls.append((instance, method, path, json_body))

        def ok(obj: Any, status: int = 200) -> ProxyHttpResponse:
            return ProxyHttpResponse(status_code=status, headers={"content-type": "application/json"}, text=json.dumps(obj))

        if (method, path) == ("GET", "/api/user"):
            return ok({"email": f"user@{instance}.example.com"})
        if (method, path) == ("GET", "/api/datasources"):
            return ok(
                [
                    {"name": "Staging Logs", "uid": "loki-1", "type": "loki", "isDefault": False},
                    {"name": "Metrics Prom", "uid": "prom-1", "type": "prometheus", "isDefault": True},
                    {"name": "Analytics DB", "uid": "pg-1", "type": "grafana-postgresql-datasource", "isDefault": False},
                ]
            )
        if method == "GET" and path == "/api/datasources/proxy/uid/loki-1/loki/api/v1/query_range":
            return ok(
                {
                    "status": "success",
                    "data": {
                        "resultType": "streams",
                        "result": [
                            {
                                "stream": {"app": "api", "pod": "api-1"},
                                "values": [["1700000000000000000", "level=error msg=timeout"]],
                            }
                        ],
                    },
                }
            )
        if (method, path) == ("POST", "/api/ds/query"):
            q0 = (json_body or {}).get("queries", [{}])[0]
            if q0.get("expr"):
                return ok(
                    {
                        "results": {
                            "A": {
                                "frames": [
                                    {
                                        "schema": {
                                            "fields": [
                                                {"name": "Time", "type": "time"},
                                                {"name": "Value", "type": "number", "labels": {"job": "api"}},
                                            ]
                                        },
                                        "data": {"values": [[1700000000000], [1.0]]},
                                    }
                                ]
                            }
                        }
                    }
                )
            if q0.get("rawSql"):
                return ok(
                    {
                        "results": {
                            "A": {
                                "frames": [
                                    {
                                        "schema": {
                                            "fields": [
                                                {"name": "service", "type": "string"},
                                                {"name": "cnt", "type": "number"},
                                            ]
                                        },
                                        "data": {"values": [["api"], [42]]},
                                    }
                                ]
                            }
                        }
                    }
                )
        if (method, path) == ("GET", "/api/search"):
            return ok(
                [
                    {
                        "uid": uid,
                        "title": d["dashboard"]["title"],
                        "folderTitle": d["meta"]["folderTitle"],
                        "folderUid": d["meta"]["folderUid"],
                        "tags": ["ops"],
                    }
                    for uid, d in self.dashboards.items()
                ]
            )
        if method == "GET" and path.startswith("/api/dashboards/uid/"):
            uid = path.rsplit("/", 1)[-1]
            if uid not in self.dashboards:
                return ok({"message": "not found"}, status=404)
            return ok(self.dashboards[uid])
        if (method, path) == ("POST", "/api/dashboards/db"):
            dash = (json_body or {}).get("dashboard") or {}
            uid = dash.get("uid") or "dash-new"
            dash["uid"] = uid
            self.dashboards[uid] = {
                "meta": {"folderUid": (json_body or {}).get("folderUid", ""), "folderTitle": "Ops"},
                "dashboard": dash,
            }
            return ok({"uid": uid, "status": "success", "version": 4})
        if method == "DELETE" and path.startswith("/api/dashboards/uid/"):
            uid = path.rsplit("/", 1)[-1]
            self.dashboards.pop(uid, None)
            return ok({"title": uid, "message": "Dashboard deleted"})
        if (method, path) == ("GET", "/api/folders"):
            return ok([{"uid": "ops", "title": "Operations"}])
        if (method, path) == ("POST", "/api/folders"):
            return ok({"uid": (json_body or {}).get("uid") or "f-1", "title": (json_body or {})["title"]})
        if (method, path) == ("GET", "/api/v1/provisioning/alert-rules"):
            return ok(list(self.alert_rules.values()))
        if method == "GET" and path.startswith("/api/v1/provisioning/alert-rules/"):
            uid = path.rsplit("/", 1)[-1]
            if uid not in self.alert_rules:
                return ok({"message": "not found"}, status=404)
            return ok(self.alert_rules[uid])
        if (method, path) == ("POST", "/api/v1/provisioning/alert-rules"):
            rule = dict(json_body or {})
            rule.setdefault("uid", "rule-new")
            self.alert_rules[rule["uid"]] = rule
            return ok(rule, status=201)
        if method == "PUT" and path.startswith("/api/v1/provisioning/alert-rules/"):
            uid = path.rsplit("/", 1)[-1]
            rule = dict(json_body or {})
            rule["uid"] = uid
            self.alert_rules[uid] = rule
            return ok(rule)
        if method == "DELETE" and path.startswith("/api/v1/provisioning/alert-rules/"):
            uid = path.rsplit("/", 1)[-1]
            self.alert_rules.pop(uid, None)
            return ProxyHttpResponse(status_code=204, headers={}, text="")
        if (method, path) == ("GET", "/api/alertmanager/grafana/api/v2/alerts"):
            return ok(
                [
                    {
                        "status": {"state": "active"},
                        "labels": {"alertname": "HighCPU", "severity": "warning"},
                        "annotations": {"summary": "CPU > 90%"},
                    }
                ]
            )
        if (method, path) == ("GET", "/api/alertmanager/grafana/api/v2/silences"):
            return ok(self.silences)
        if (method, path) == ("POST", "/api/alertmanager/grafana/api/v2/silences"):
            return ok({"silenceID": "sil-new"})
        if method == "DELETE" and path.startswith("/api/alertmanager/grafana/api/v2/silence/"):
            return ok({"message": "silence expired"})
        if (method, path) == ("GET", "/api/annotations"):
            return ok(self.annotations)
        if (method, path) == ("POST", "/api/annotations"):
            item = {"id": len(self.annotations) + 1, **(json_body or {})}
            self.annotations.append(item)
            return ok({"id": item["id"], "message": "Annotation added"})

        return ok({"error": f"unhandled {method} {path}"}, status=404)


@pytest.fixture
def live_daemon(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("GRAFANA_CONNECTOR_CONFIG", str(cfg_path))
    monkeypatch.setenv("GRAFANA_CONNECTOR_NO_AUTOSTART", "1")
    save_config(
        Config(
            instances=(
                GrafanaInstanceConfig("staging", "https://grafana-staging.example.com"),
                GrafanaInstanceConfig("prod", "https://grafana-prod.example.com"),
            ),
            default="staging",
        )
    )
    backend = FakeGrafanaBackend()
    service = GrafanaService(
        client_factory=lambda inst: GrafanaClient(inst, transport=backend.transport),
        audit_logger=AuditLogger(path=tmp_path / "audit.jsonl"),
    )
    srv = create_http_server(service, port=0)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield f"http://127.0.0.1:{port}", backend, service
    finally:
        srv.shutdown()
        srv.server_close()


def test_http_security_guards(live_daemon):
    base_url, _, _ = live_daemon
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    # Regular web page Origin blocked
    req = urllib.request.Request(f"{base_url}/health", headers={"Origin": "https://evil.example.com"})
    with pytest.raises(urllib.error.HTTPError) as exc:
        opener.open(req)
    assert exc.value.code == 403

    # Extension origin cannot invoke mutating endpoints
    req = urllib.request.Request(
        f"{base_url}/l1/annotation",
        data=b'{"grafana":"staging","text":"x"}',
        headers={"Origin": "chrome-extension://abc", "Content-Type": "application/json"},
        method="POST",
    )
    with pytest.raises(urllib.error.HTTPError) as exc:
        opener.open(req)
    assert exc.value.code == 403

    # Legacy POST /cookies rejected with clear message
    req = urllib.request.Request(f"{base_url}/cookies", data=b"{}", method="POST")
    with pytest.raises(urllib.error.HTTPError) as exc:
        opener.open(req)
    assert exc.value.code == 400
    assert "zero-disk" in exc.value.read().decode("utf-8").lower()


def test_mcp_reads_sql_guardrail_and_l1_l2_l3_workflows(live_daemon):
    base_url, backend, _ = live_daemon

    init = handle_rpc_message({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, server=base_url)
    assert init["result"]["serverInfo"]["name"] == "grafana-connector"

    tools = handle_rpc_message({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}, server=base_url)["result"]["tools"]
    tool_map = {t["name"]: t for t in tools}
    assert tool_map["loki_query"]["annotations"]["readOnlyHint"] is True
    assert tool_map["sql_query"]["annotations"]["readOnlyHint"] is True
    assert tool_map["grafana_dashboard_patch_preview"]["annotations"]["readOnlyHint"] is True
    assert tool_map["grafana_commit"]["annotations"]["destructiveHint"] is True

    # Health, Loki, PromQL, SQL reads
    res = handle_rpc_message(
        {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "grafana_health", "arguments": {}}},
        server=base_url,
    )["result"]
    assert not res.get("isError")
    assert "user@staging.example.com" in res["content"][0]["text"]
    assert "PROTECTED" in res["content"][0]["text"]

    loki = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "loki_query", "arguments": {"ds": "staging", "query": '{app="api"}'}},
        },
        server=base_url,
    )["result"]
    assert "level=error msg=timeout" in loki["content"][0]["text"]

    prom = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 5,
            "method": "tools/call",
            "params": {"name": "prom_query", "arguments": {"ds": "metrics", "query": "up", "instant": True}},
        },
        server=base_url,
    )["result"]
    assert '{job="api"}  1.0' in prom["content"][0]["text"]

    sql_ok = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 6,
            "method": "tools/call",
            "params": {"name": "sql_query", "arguments": {"ds": "analytics", "query": "SELECT service, cnt FROM metrics"}},
        },
        server=base_url,
    )["result"]
    assert "api\t42" in sql_ok["content"][0]["text"]

    # Mutating SQL blocked
    sql_bad = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 7,
            "method": "tools/call",
            "params": {"name": "sql_query", "arguments": {"ds": "analytics", "query": "DROP TABLE metrics"}},
        },
        server=base_url,
    )["result"]
    assert sql_bad["isError"] is True
    assert "forbidden" in sql_bad["content"][0]["text"].lower()

    # Dashboard summary read
    dash = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 8,
            "method": "tools/call",
            "params": {"name": "grafana_get_dashboard", "arguments": {"uid": "dash-1", "summary": True}},
        },
        server=base_url,
    )["result"]
    assert "histogram_quantile" in dash["content"][0]["text"]

    # Multi-instance write WITHOUT explicit --grafana MUST fail!
    no_inst = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 9,
            "method": "tools/call",
            "params": {"name": "grafana_create_annotation", "arguments": {"text": "deploy"}},
        },
        server=base_url,
    )["result"]
    assert no_inst["isError"] is True
    assert "explicit exact Grafana instance name" in no_inst["content"][0]["text"]

    # L1 on non-protected 'staging' executes directly
    l1_stg = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "grafana_create_annotation", "arguments": {"grafana": "staging", "text": "v1.0"}},
        },
        server=base_url,
    )["result"]
    assert not l1_stg.get("isError")
    assert "ok: [L1] create_annotation" in l1_stg["content"][0]["text"]

    # L1 on protected 'prod' returns preview + confirm_token first
    l1_prod = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {"name": "grafana_create_annotation", "arguments": {"grafana": "prod", "text": "prod-deploy"}},
        },
        server=base_url,
    )["result"]
    assert "CONFIRMATION REQUIRED" in l1_prod["content"][0]["text"]

    # L2 Dashboard Patch Preview -> Commit
    prev = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "grafana_dashboard_patch_preview",
                "arguments": {"grafana": "staging", "uid": "dash-1", "patch": {"title": "API Latency v2"}},
            },
        },
        server=base_url,
    )["result"]
    prev_text = prev["content"][0]["text"]
    assert "CONFIRMATION REQUIRED" in prev_text
    assert '+  "title": "API Latency v2"' in prev_text
    tok = next(line.split()[1] for line in prev_text.splitlines() if line.startswith("confirm_token:"))

    committed = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {"name": "grafana_commit", "arguments": {"confirm_token": tok}},
        },
        server=base_url,
    )["result"]
    assert not committed.get("isError")
    assert backend.dashboards["dash-1"]["dashboard"]["title"] == "API Latency v2"

    # L3 Alert Rule Patch Preview -> Commit
    ar_prev = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 14,
            "method": "tools/call",
            "params": {
                "name": "grafana_alert_rule_patch_preview",
                "arguments": {"grafana": "staging", "uid": "rule-1", "patch": {"isPaused": True}},
            },
        },
        server=base_url,
    )["result"]
    ar_text = ar_prev["content"][0]["text"]
    assert "CONFIRMATION REQUIRED" in ar_text
    ar_tok = next(line.split()[1] for line in ar_text.splitlines() if line.startswith("confirm_token:"))

    ar_commit = handle_rpc_message(
        {
            "jsonrpc": "2.0",
            "id": 15,
            "method": "tools/call",
            "params": {"name": "grafana_commit", "arguments": {"confirm_token": ar_tok}},
        },
        server=base_url,
    )["result"]
    assert not ar_commit.get("isError")
    assert backend.alert_rules["rule-1"]["isPaused"] is True

    # Audit log recorded all writes
    aud = handle_rpc_message(
        {"jsonrpc": "2.0", "id": 16, "method": "tools/call", "params": {"name": "grafana_audit_log", "arguments": {}}},
        server=base_url,
    )["result"]
    aud_text = aud["content"][0]["text"]
    assert "create_annotation" in aud_text
    assert "dashboard_patch" in aud_text
    assert "alert_rule_update" in aud_text


def test_single_instance_allows_write_without_explicit_grafana(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("GRAFANA_CONNECTOR_CONFIG", str(cfg_path))
    save_config(Config(instances=(GrafanaInstanceConfig("main", "https://grafana.example.com"),), default="main"))
    backend = FakeGrafanaBackend()
    svc = GrafanaService(
        client_factory=lambda inst: GrafanaClient(inst, transport=backend.transport),
        audit_logger=AuditLogger(path=tmp_path / "audit.jsonl"),
    )
    res = svc.l1_create_annotation({"text": "single instance ok"})
    assert res["ok"] is True
    assert res["instance"] == "main"


def test_real_websocket_bridge_roundtrip(tmp_path, monkeypatch):
    import base64
    import secrets
    import socket

    from grafana_connector.ws_bridge import WebSocketConnection, compute_ws_accept, encode_ws_frame

    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("GRAFANA_CONNECTOR_CONFIG", str(cfg_path))
    save_config(Config(instances=(GrafanaInstanceConfig("main", "https://grafana.example.com"),), default="main"))

    service = GrafanaService(audit_logger=AuditLogger(path=tmp_path / "audit.jsonl"))
    srv = create_http_server(service, port=0)
    port = srv.server_address[1]
    srv_thread = threading.Thread(target=srv.serve_forever, daemon=True)
    srv_thread.start()

    ext_ready = threading.Event()
    ext_done = threading.Event()
    ext_errors: list[Exception] = []

    def fake_extension():
        try:
            sock = socket.create_connection(("127.0.0.1", port), timeout=5.0)
            ws_key = base64.b64encode(secrets.token_bytes(16)).decode("ascii")
            handshake = (
                f"GET /ws HTTP/1.1\r\n"
                f"Host: 127.0.0.1:{port}\r\n"
                f"Origin: chrome-extension://fake-ext-id\r\n"
                f"Upgrade: websocket\r\n"
                f"Connection: Upgrade\r\n"
                f"Sec-WebSocket-Key: {ws_key}\r\n"
                f"Sec-WebSocket-Version: 13\r\n\r\n"
            ).encode("ascii")
            sock.sendall(handshake)
            rfile = sock.makefile("rb")
            headers_raw = b""
            while b"\r\n\r\n" not in headers_raw:
                chunk = rfile.read(1)
                if not chunk:
                    raise RuntimeError("EOF during WS handshake")
                headers_raw += chunk
            assert f"Sec-WebSocket-Accept: {compute_ws_accept(ws_key)}".encode("ascii") in headers_raw

            # Reuse WebSocketConnection reader (server sends unmasked frames)
            ws_client = WebSocketConnection(sock, rfile, origin="chrome-extension://fake-ext-id")
            welcome = json.loads(ws_client.recv_text() or "{}")
            assert welcome["type"] == "welcome"
            assert welcome["config"]["grafanas"][0]["name"] == "main"

            # Send masked hello
            hello = json.dumps(
                {
                    "type": "hello",
                    "extension_version": "2.0.0",
                    "policy": {"enabled": True, "accessMode": "read_only"},
                    "instances": {"main": {"execution_mode": "service_worker", "tab_open": False}},
                }
            ).encode("utf-8")
            sock.sendall(encode_ws_frame(0x1, hello, mask_key=b"\x01\x02\x03\x04"))
            ext_ready.set()

            # Wait for rpc_request (/api/user)
            req = json.loads(ws_client.recv_text() or "{}")
            assert req["type"] == "rpc_request"
            assert req["instance"] == "main"
            assert req["path"] == "/api/user"

            reply = json.dumps(
                {
                    "type": "rpc_response",
                    "id": req["id"],
                    "ok": True,
                    "status": 200,
                    "headers": {"content-type": "application/json"},
                    "body": json.dumps({"email": "alice@example.com"}),
                    "execution_mode": "service_worker",
                    "instances": {"main": {"execution_mode": "service_worker", "tab_open": False}},
                }
            ).encode("utf-8")
            sock.sendall(encode_ws_frame(0x1, reply, mask_key=b"\x05\x06\x07\x08"))
            ext_done.wait(timeout=5.0)
            sock.close()
        except Exception as exc:
            ext_errors.append(exc)
            ext_ready.set()

    t = threading.Thread(target=fake_extension, daemon=True)
    t.start()
    try:
        assert ext_ready.wait(timeout=5.0)
        assert not ext_errors, f"Fake extension failed: {ext_errors}"
        h = service.health()
        assert h["proxy"]["connected"] is True
        assert h["instances"][0]["ok"] is True
        assert h["instances"][0]["user"] == "alice@example.com"
        assert h["instances"][0]["execution_mode"] == "service_worker"
    finally:
        ext_done.set()
        t.join(timeout=3.0)
        srv.shutdown()
        srv.server_close()
