"""Local HTTP + WebSocket daemon (127.0.0.1:7788) holding guardrails, routes, and Chrome proxy bridge."""

from __future__ import annotations

import copy
import json
import os
import threading
import time
import urllib.parse
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Callable

from grafana_connector import __version__, code_fingerprint
from grafana_connector.config import (
    DEFAULT_PORT,
    Config,
    GrafanaInstanceConfig,
    config_file,
    load_config,
    purge_legacy_credentials,
    server_pid_file,
    try_normalize_url,
)
from grafana_connector.errors import (
    AuthError,
    BadRequest,
    ForbiddenError,
    NotFoundError,
    UpstreamError,
)
from grafana_connector.grafana_api import (
    DEFAULT_LIMIT,
    MAX_LIMIT,
    PROM_TYPES,
    SQL_TYPES,
    GrafanaClient,
    log,
    normalize_streams,
    parse_duration_ns,
    parse_time_ns,
    prom_frames_to_series,
    resolve_range,
    sql_frames_to_tables,
)
from grafana_connector.guardrails import (
    AuditLogger,
    ConfirmationStore,
    compute_json_diff,
    ensure_instance_writable,
    ensure_writes_allowed,
    json_merge_patch,
    parse_json_object_input,
    strip_alert_rule_noise,
    strip_dashboard_noise,
    validate_read_only_sql,
)
from grafana_connector.ws_bridge import (
    BrowserProxyBridge,
    WebSocketConnection,
    compute_ws_accept,
)


def _summarize_panels(panels: list[dict[str, Any]]) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for p in panels or []:
        if not isinstance(p, dict):
            continue
        ds = p.get("datasource")
        ds_label = ds.get("uid") or ds.get("type") if isinstance(ds, dict) else ds
        targets = []
        for t in p.get("targets") or []:
            if isinstance(t, dict):
                targets.append(
                    {
                        k: t[k]
                        for k in ("refId", "expr", "rawSql", "query", "legendFormat")
                        if t.get(k) is not None
                    }
                )
        out.append(
            {
                "id": p.get("id"),
                "type": p.get("type"),
                "title": p.get("title"),
                "datasource": ds_label,
                "targets": targets,
            }
        )
        if isinstance(p.get("panels"), list):
            out.extend(_summarize_panels(p["panels"]))
    return out


class GrafanaService:
    """Stateful multi-instance service layer shared by daemon HTTP/WS routes and tests."""

    def __init__(
        self,
        *,
        url_override: str | None = None,
        bridge: BrowserProxyBridge | None = None,
        client_factory: Callable[[GrafanaInstanceConfig], GrafanaClient] | None = None,
        confirm_store: ConfirmationStore | None = None,
        audit_logger: AuditLogger | None = None,
    ):
        removed = purge_legacy_credentials()
        if removed:
            log(
                "purged legacy local credential file(s) for zero-disk security: "
                + ", ".join(str(p) for p in removed)
            )
        self._url_override = url_override
        self.bridge = bridge or BrowserProxyBridge()
        self._client_factory = client_factory or (
            lambda inst: GrafanaClient(inst, bridge=self.bridge)
        )
        self._lock = threading.Lock()
        self._cfg_mtime: int = -1
        self.cfg: Config = Config()
        self._clients: dict[str, GrafanaClient] = {}
        self.confirm_store = confirm_store or ConfirmationStore()
        self.audit = audit_logger or AuditLogger()
        self.started_at = time.time()
        self.fingerprint = code_fingerprint()
        self._refresh_config(force=True)

    def _file_mtime(self) -> int:
        p = config_file()
        try:
            return p.stat().st_mtime_ns
        except OSError:
            return 0

    def _refresh_config(self, force: bool = False) -> None:
        m = self._file_mtime()
        if not force and m == self._cfg_mtime:
            return
        notify = False
        with self._lock:
            self._cfg_mtime = m
            new_cfg = load_config(self._url_override)
            old_clients = self._clients
            new_clients: dict[str, GrafanaClient] = {}
            for inst in new_cfg.instances:
                prev = old_clients.get(inst.name)
                if prev is not None and prev.url == inst.url.rstrip("/"):
                    new_clients[inst.name] = prev
                else:
                    new_clients[inst.name] = self._client_factory(inst)
            self.cfg = new_cfg
            self._clients = new_clients
            if not force:
                notify = True
                log(
                    "config reloaded: "
                    + (", ".join(f"{i.name}={i.url}" for i in new_cfg.instances) or "(none)")
                    + f", default={new_cfg.effective_default()}, read_only={new_cfg.read_only}"
                )
        if notify:
            self.bridge.notify_config_changed(self.cfg.to_public_dict())

    # ------------------------------------------------------------------ Instance Selection

    def select_read_instance(self, key: str | None = None) -> GrafanaClient:
        """Select a Grafana instance for read operations (supports default, exact name, URL, host, unique prefix)."""
        self._refresh_config()
        if not self._clients:
            raise BadRequest(
                "Grafana URL is not configured. Add one with:\n"
                "  grafana_connector.py config add main https://grafana.example.com --default"
            )
        names = ", ".join(self._clients)
        if not key:
            dflt = self.cfg.effective_default()
            if dflt and dflt in self._clients:
                return self._clients[dflt]
            raise BadRequest(
                f"multiple Grafana instances configured and no default; pass --grafana / grafana (one of: {names})"
            )
        k = key.strip()
        if k in self._clients:
            return self._clients[k]
        norm_url = try_normalize_url(k)
        for c in self._clients.values():
            if norm_url == c.url or k.lower() == c.host.lower():
                return c
        hits = [c for n, c in self._clients.items() if n.lower().startswith(k.lower())]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise BadRequest(
                f"ambiguous Grafana instance {key!r}: matches {', '.join(c.name for c in hits)}"
            )
        raise BadRequest(
            f"unknown Grafana instance {key!r}; configured: {names} "
            "(add one with `grafana_connector.py config add <name> <url>`)"
        )

    def select_write_instance(self, key: str | None = None) -> GrafanaClient:
        """Select a Grafana instance for write operations.

        When multiple instances are configured, an EXPLICIT exact instance name is required
        (no default fallback, no prefix guessing). When only a single instance is configured,
        it is selected automatically if omitted, or validated by exact name if provided.
        """
        self._refresh_config()
        ensure_writes_allowed(self.cfg)
        if not self._clients:
            raise BadRequest(
                "Grafana URL is not configured. Add one with:\n"
                "  grafana_connector.py config add main https://grafana.example.com --default"
            )
        names = ", ".join(self._clients)
        k = (key or "").strip()
        if not k:
            if len(self._clients) == 1:
                client = next(iter(self._clients.values()))
                ensure_instance_writable(self.cfg, client.name)
                return client
            raise BadRequest(
                "explicit exact Grafana instance name (--grafana / grafana) is required for write operations "
                f"when multiple instances are configured (available: {names})"
            )
        if k not in self._clients:
            raise NotFoundError(
                f"exact Grafana instance {k!r} not found (writes require exact instance name; available: {names})"
            )
        ensure_instance_writable(self.cfg, k)
        return self._clients[k]

    # ------------------------------------------------------------------ Health & Config

    def _health_of(self, c: GrafanaClient) -> dict[str, Any]:
        u = c.get_user()
        tel = self.bridge.instance_telemetry(c.name)
        return {
            "ok": True,
            "name": c.name,
            "grafana": c.url,
            "protected": self.cfg.is_instance_protected(c.name),
            "user": u.get("email") or u.get("login") or "(authenticated)",
            "execution_mode": tel.get("execution_mode"),
            "tab_open": tel.get("tab_open"),
        }

    def health(self, grafana: str | None = None) -> dict[str, Any]:
        self._refresh_config()
        base: dict[str, Any] = {
            "auth_mode": "browser_proxy",
            "stores_local_credentials": False,
            "default": self.cfg.effective_default(),
            "protected_instances": list(self.cfg.protected_instances),
            "writable_instances": (
                list(self.cfg.writable_instances) if self.cfg.writable_instances is not None else None
            ),
            "read_only": self.cfg.read_only,
            "daemon_pid": os.getpid(),
            "version": __version__,
            "fingerprint": self.fingerprint,
            "proxy": self.bridge.status_snapshot(),
        }
        if not self._clients:
            return {
                **base,
                "instances": [],
                "error": (
                    "Grafana URL is not configured. Run: "
                    "grafana_connector.py config add main https://grafana.example.com --default"
                ),
            }
        targets = [self.select_read_instance(grafana)] if grafana else list(self._clients.values())
        out: list[dict[str, Any]] = []
        for c in targets:
            try:
                out.append(self._health_of(c))
            except (AuthError, ForbiddenError, UpstreamError, NotFoundError, BadRequest) as exc:
                out.append(
                    {
                        "ok": False,
                        "name": c.name,
                        "grafana": c.url,
                        "protected": self.cfg.is_instance_protected(c.name),
                        "error": str(exc),
                    }
                )
            except Exception as exc:
                out.append(
                    {
                        "ok": False,
                        "name": c.name,
                        "grafana": c.url,
                        "protected": self.cfg.is_instance_protected(c.name),
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                )
        return {**base, "proxy": self.bridge.status_snapshot(), "instances": out}

    def public_config(self) -> dict[str, Any]:
        self._refresh_config()
        return {
            **self.cfg.to_public_dict(),
            "proxy": self.bridge.status_snapshot(),
        }

    def reload_state(self, grafana: str | None = None) -> dict[str, Any]:
        purge_legacy_credentials()
        self._refresh_config(force=True)
        for c in self._clients.values():
            c.clear_cache()
        self.bridge.notify_config_changed(self.cfg.to_public_dict())
        return self.health(grafana=grafana)

    # ------------------------------------------------------------------ Read: Datasources, Loki, PromQL, SQL

    def list_datasources(self, grafana: str | None = None, ds_type: str | None = None) -> dict[str, Any]:
        c = self.select_read_instance(grafana)
        t = (ds_type or "loki").strip().lower()
        types = None if t == "all" else tuple(x.strip() for x in t.split(",") if x.strip())
        return {"grafana": c.name, "datasources": c.datasources(types)}

    def loki_labels(self, p: dict[str, Any]) -> dict[str, Any]:
        c = self.select_read_instance(p.get("grafana"))
        ds = c.resolve_ds(p.get("ds"))
        start, end = resolve_range(p)
        data = c.loki(ds, "labels", {"start": start, "end": end}) or []
        return {"grafana": c.name, "datasource": ds["name"], "labels": data}

    def loki_label_values(self, p: dict[str, Any]) -> dict[str, Any]:
        name = (p.get("name") or "").strip()
        if not name:
            raise BadRequest("missing 'name'")
        c = self.select_read_instance(p.get("grafana"))
        ds = c.resolve_ds(p.get("ds"))
        start, end = resolve_range(p)
        params: dict[str, Any] = {"start": start, "end": end}
        if p.get("query"):
            params["query"] = p["query"]
        sub = f"label/{urllib.parse.quote(name, safe='')}/values"
        data = c.loki(ds, sub, params) or []
        return {"grafana": c.name, "datasource": ds["name"], "name": name, "values": data}

    def loki_series(self, p: dict[str, Any]) -> dict[str, Any]:
        match = (p.get("match") or "").strip()
        if not match:
            raise BadRequest("missing 'match'")
        c = self.select_read_instance(p.get("grafana"))
        ds = c.resolve_ds(p.get("ds"))
        start, end = resolve_range(p)
        data = c.loki(ds, "series", {"match[]": match, "start": start, "end": end}) or []
        return {"grafana": c.name, "datasource": ds["name"], "series": data}

    def loki_query(self, p: dict[str, Any]) -> dict[str, Any]:
        q = (p.get("q") or "").strip()
        if not q:
            raise BadRequest("missing 'q' (LogQL)")
        c = self.select_read_instance(p.get("grafana"))
        ds = c.resolve_ds(p.get("ds"))
        start, end = resolve_range(p)
        try:
            limit = max(1, min(int(p.get("limit") or DEFAULT_LIMIT), MAX_LIMIT))
        except ValueError as exc:
            raise BadRequest("bad limit") from exc
        direction = "forward" if p.get("direction") == "forward" else "backward"
        params: dict[str, Any] = {
            "query": q,
            "start": start,
            "end": end,
            "limit": limit,
            "direction": direction,
        }
        if p.get("step"):
            params["step"] = p["step"]
        data = c.loki(
            ds,
            "query_range",
            params,
            headers={"X-Loki-Response-Encoding-Flags": "categorize-labels"},
        )
        out: dict[str, Any] = {
            "grafana": c.name,
            "datasource": ds["name"],
            "start": start,
            "end": end,
            "limit": limit,
            "direction": direction,
            "resultType": data["resultType"],
        }
        if data["resultType"] == "streams":
            out.update(normalize_streams(data["result"], direction))
        else:
            out["series"] = [
                {"labels": r.get("metric", {}), "values": r.get("values") or [r["value"]]}
                for r in data["result"]
            ]
        summary = (data.get("stats") or {}).get("summary") or {}
        out["stats"] = {k: summary[k] for k in ("totalBytesProcessed", "execTime") if k in summary}
        return out

    def prom_query(self, p: dict[str, Any]) -> dict[str, Any]:
        q = (p.get("q") or "").strip()
        if not q:
            raise BadRequest("missing 'q' (PromQL)")
        c = self.select_read_instance(p.get("grafana"))
        ds = c.resolve_ds(p.get("ds"), PROM_TYPES, "Prometheus")
        start, end = resolve_range(p)
        instant = str(p.get("instant") or "").lower() in ("1", "true", "yes")
        span = (end - start) / 1e9
        step = parse_duration_ns(p["step"]) / 1e9 if p.get("step") else max(15.0, span / 200)
        step = max(step, 1.0, span / 11000)
        query = {
            "expr": q,
            "range": not instant,
            "instant": instant,
            "format": "time_series",
            "interval": f"{int(step)}s",
            "intervalMs": int(step * 1000),
            "maxDataPoints": int(span / step) + 1,
        }
        series = prom_frames_to_series(c.ds_query(ds, query, start, end))
        if instant:
            for s in series:
                s["values"] = s["values"][-1:]
        return {
            "grafana": c.name,
            "datasource": ds["name"],
            "start": start,
            "end": end,
            "step": None if instant else int(step),
            "instant": instant,
            "series": series,
        }

    def sql_query(self, p: dict[str, Any]) -> dict[str, Any]:
        q = validate_read_only_sql(str(p.get("q") or ""))
        c = self.select_read_instance(p.get("grafana"))
        ds = c.resolve_ds(p.get("ds"), SQL_TYPES, "SQL")
        start, end = resolve_range(p)
        fmt = p.get("format") or "table"
        if ds["type"] == "info8fcc-greptimedb-datasource":
            query = {"rawSql": q, "format": fmt, "type": "sql"}
        else:
            query = {"rawSql": q, "format": fmt, "rawQuery": True}
        tables = sql_frames_to_tables(c.ds_query(ds, query, start, end))
        return {
            "grafana": c.name,
            "datasource": ds["name"],
            "start": start,
            "end": end,
            "tables": tables,
        }

    # ------------------------------------------------------------------ Read: Dashboards, Folders, Alerts, Annotations

    def search_dashboards(self, p: dict[str, Any]) -> dict[str, Any]:
        c = self.select_read_instance(p.get("grafana"))
        limit = int(p.get("limit") or 50)
        items = c.search_dashboards(
            query=p.get("query"),
            tag=p.get("tag"),
            folder_uids=p.get("folder_uid"),
            limit=limit,
        )
        return {"grafana": c.name, "dashboards": items}

    def get_dashboard(self, p: dict[str, Any]) -> dict[str, Any]:
        uid = (p.get("uid") or "").strip()
        if not uid:
            raise BadRequest("missing 'uid'")
        c = self.select_read_instance(p.get("grafana"))
        res = c.get_dashboard(uid)
        dash = res.get("dashboard") or {}
        meta = res.get("meta") or {}
        summary_only = str(p.get("summary") or "").lower() in ("1", "true", "yes")
        out: dict[str, Any] = {
            "grafana": c.name,
            "uid": uid,
            "meta": meta,
            "dashboard": dash,
            "summary_only": summary_only,
        }
        if summary_only:
            out["panels"] = _summarize_panels(dash.get("panels") or [])
        return out

    def list_folders(self, grafana: str | None = None) -> dict[str, Any]:
        c = self.select_read_instance(grafana)
        return {"grafana": c.name, "folders": c.list_folders()}

    def list_alert_rules(self, p: dict[str, Any]) -> dict[str, Any]:
        c = self.select_read_instance(p.get("grafana"))
        rules = c.list_alert_rules()
        folder_uid = (p.get("folder_uid") or "").strip()
        group = (p.get("group") or "").strip()
        q = (p.get("query") or "").strip().lower()
        if folder_uid:
            rules = [r for r in rules if r.get("folderUID") == folder_uid]
        if group:
            rules = [r for r in rules if r.get("ruleGroup") == group]
        if q:
            rules = [r for r in rules if q in str(r.get("title") or "").lower()]
        return {"grafana": c.name, "alert_rules": rules}

    def list_active_alerts(self, p: dict[str, Any]) -> dict[str, Any]:
        c = self.select_read_instance(p.get("grafana"))
        def _opt_bool(v: Any) -> bool | None:
            if v is None or v == "":
                return None
            return str(v).lower() in ("1", "true", "yes")
        filters = [f.strip() for f in str(p.get("filter") or "").split(",") if f.strip()] or None
        items = c.list_active_alerts(
            active=_opt_bool(p.get("active")),
            silenced=_opt_bool(p.get("silenced")),
            inhibited=_opt_bool(p.get("inhibited")),
            filters=filters,
        )
        return {"grafana": c.name, "alerts": items}

    def list_silences(self, p: dict[str, Any]) -> dict[str, Any]:
        c = self.select_read_instance(p.get("grafana"))
        items = c.list_silences()
        state = (p.get("state") or "").strip().lower()
        if state:
            items = [s for s in items if ((s.get("status") or {}).get("state") or "").lower() == state]
        return {"grafana": c.name, "silences": items}

    def list_annotations(self, p: dict[str, Any]) -> dict[str, Any]:
        c = self.select_read_instance(p.get("grafana"))
        params: dict[str, Any] = {"limit": max(1, min(int(p.get("limit") or 50), 500))}
        if p.get("since") or p.get("start") or p.get("end"):
            start, end = resolve_range(p)
            params["from"] = start // 10**6
            params["to"] = end // 10**6
        if p.get("dashboard_uid"):
            params["dashboardUID"] = p["dashboard_uid"]
        if p.get("tags"):
            tags = p["tags"] if isinstance(p["tags"], list) else [x.strip() for x in str(p["tags"]).split(",") if x.strip()]
            params["tags"] = tags
        items = c.list_annotations(params)
        return {"grafana": c.name, "annotations": items}

    def audit_tail(self, limit: int = 30) -> dict[str, Any]:
        return {"entries": self.audit.tail(limit=max(1, min(limit, 200)))}

    # ------------------------------------------------------------------ L1 Writes (Annotations & Silences)

    def l1_create_annotation(self, body: dict[str, Any]) -> dict[str, Any]:
        c = self.select_write_instance(body.get("grafana"))
        text = str(body.get("text") or "").strip()
        if not text:
            raise BadRequest("'text' is required for creating an annotation")
        now_ns = time.time_ns()
        payload: dict[str, Any] = {"text": text}
        if body.get("time"):
            payload["time"] = parse_time_ns(str(body["time"]), now_ns) // 10**6
        else:
            payload["time"] = now_ns // 10**6
        if body.get("time_end"):
            payload["timeEnd"] = parse_time_ns(str(body["time_end"]), now_ns) // 10**6
        if body.get("dashboard_uid"):
            payload["dashboardUID"] = str(body["dashboard_uid"]).strip()
        if body.get("panel_id") is not None:
            payload["panelId"] = int(body["panel_id"])
        if body.get("tags"):
            tags = body["tags"] if isinstance(body["tags"], list) else [x.strip() for x in str(body["tags"]).split(",") if x.strip()]
            payload["tags"] = [str(t) for t in tags if str(t).strip()]

        target = f"annotation/{payload.get('dashboardUID') or 'global'}"
        summary = f"Create annotation on {c.name!r}: {text[:120]}"
        if self.cfg.is_instance_protected(c.name):
            diff = compute_json_diff(None, payload, f"{c.name}/annotation.json")
            plan = self.confirm_store.create(
                tier="L1",
                action="create_annotation",
                instance=c.name,
                target=target,
                summary=f"[PROTECTED] {summary}",
                diff=diff,
                payload={"instance": c.name, "body": payload},
            )
            return plan.to_preview_dict()
        return self._execute_create_annotation(c, payload, target, summary)

    def _execute_create_annotation(
        self,
        c: GrafanaClient,
        payload: dict[str, Any],
        target: str,
        summary: str,
        *,
        confirm_sha256: str | None = None,
        diff: str = "",
    ) -> dict[str, Any]:
        try:
            with c.approval_context(
                tier="L1", action="create_annotation", target=target, summary=summary, diff=diff
            ):
                res = c.create_annotation(payload)
        except Exception as exc:
            self.audit.record(
                tier="L1",
                action="create_annotation",
                instance=c.name,
                target=target,
                ok=False,
                params=payload,
                error=str(exc),
                confirm_sha256=confirm_sha256,
            )
            raise
        self.audit.record(
            tier="L1",
            action="create_annotation",
            instance=c.name,
            target=target,
            ok=True,
            params=payload,
            summary=summary,
            confirm_sha256=confirm_sha256,
        )
        return {
            "ok": True,
            "tier": "L1",
            "action": "create_annotation",
            "instance": c.name,
            "target": target,
            "summary": summary,
            "result": res,
        }

    def l1_create_silence(self, body: dict[str, Any]) -> dict[str, Any]:
        c = self.select_write_instance(body.get("grafana"))
        matchers = body.get("matchers")
        if not isinstance(matchers, list) or not matchers:
            raise BadRequest("'matchers' must be a non-empty list of {name, value, isRegex?, isEqual?}")
        norm_matchers = []
        for m in matchers:
            if not isinstance(m, dict) or not m.get("name") or m.get("value") is None:
                raise BadRequest("each matcher must be an object with 'name' and 'value'")
            norm_matchers.append(
                {
                    "name": str(m["name"]),
                    "value": str(m["value"]),
                    "isRegex": bool(m.get("isRegex", False)),
                    "isEqual": bool(m.get("isEqual", True)),
                }
            )
        comment = str(body.get("comment") or "").strip()
        if not comment:
            raise BadRequest("'comment' is required when creating a silence")

        now = datetime.now(timezone.utc)
        starts_at = str(body.get("starts_at") or "").strip() or now.isoformat().replace("+00:00", "Z")
        ends_at = str(body.get("ends_at") or "").strip()
        if not ends_at:
            dur_ns = parse_duration_ns(str(body.get("duration") or "1h"))
            ends_at = (now + timedelta(seconds=dur_ns / 1e9)).isoformat().replace("+00:00", "Z")
        created_by = str(body.get("created_by") or "grafana-connector").strip()
        payload = {
            "matchers": norm_matchers,
            "startsAt": starts_at,
            "endsAt": ends_at,
            "createdBy": created_by,
            "comment": comment,
        }
        target = "silence/" + ",".join(f"{m['name']}={m['value']}" for m in norm_matchers)
        summary = f"Create alert silence on {c.name!r} until {ends_at}: {comment[:100]}"
        if self.cfg.is_instance_protected(c.name):
            diff = compute_json_diff(None, payload, f"{c.name}/silence.json")
            plan = self.confirm_store.create(
                tier="L1",
                action="create_silence",
                instance=c.name,
                target=target,
                summary=f"[PROTECTED] {summary}",
                diff=diff,
                payload={"instance": c.name, "body": payload},
            )
            return plan.to_preview_dict()
        return self._execute_create_silence(c, payload, target, summary)

    def _execute_create_silence(
        self,
        c: GrafanaClient,
        payload: dict[str, Any],
        target: str,
        summary: str,
        *,
        confirm_sha256: str | None = None,
        diff: str = "",
    ) -> dict[str, Any]:
        try:
            with c.approval_context(
                tier="L1", action="create_silence", target=target, summary=summary, diff=diff
            ):
                res = c.create_silence(payload)
        except Exception as exc:
            self.audit.record(
                tier="L1",
                action="create_silence",
                instance=c.name,
                target=target,
                ok=False,
                params=payload,
                error=str(exc),
                confirm_sha256=confirm_sha256,
            )
            raise
        self.audit.record(
            tier="L1",
            action="create_silence",
            instance=c.name,
            target=target,
            ok=True,
            params=payload,
            summary=summary,
            confirm_sha256=confirm_sha256,
        )
        return {
            "ok": True,
            "tier": "L1",
            "action": "create_silence",
            "instance": c.name,
            "target": target,
            "summary": summary,
            "result": res,
        }

    def l1_expire_silence(self, body: dict[str, Any]) -> dict[str, Any]:
        c = self.select_write_instance(body.get("grafana"))
        sid = str(body.get("silence_id") or body.get("id") or "").strip()
        if not sid:
            raise BadRequest("'silence_id' is required")
        target = f"silence/{sid}"
        summary = f"Expire alert silence {sid!r} on {c.name!r}"
        if self.cfg.is_instance_protected(c.name):
            diff = f"- silence_id: {sid}\n+ state: expired\n"
            plan = self.confirm_store.create(
                tier="L1",
                action="expire_silence",
                instance=c.name,
                target=target,
                summary=f"[PROTECTED] {summary}",
                diff=diff,
                payload={"instance": c.name, "silence_id": sid},
            )
            return plan.to_preview_dict()
        return self._execute_expire_silence(c, sid, target, summary)

    def _execute_expire_silence(
        self,
        c: GrafanaClient,
        silence_id: str,
        target: str,
        summary: str,
        *,
        confirm_sha256: str | None = None,
        diff: str = "",
    ) -> dict[str, Any]:
        try:
            with c.approval_context(
                tier="L1", action="expire_silence", target=target, summary=summary, diff=diff
            ):
                res = c.expire_silence(silence_id)
        except Exception as exc:
            self.audit.record(
                tier="L1",
                action="expire_silence",
                instance=c.name,
                target=target,
                ok=False,
                error=str(exc),
                confirm_sha256=confirm_sha256,
            )
            raise
        self.audit.record(
            tier="L1",
            action="expire_silence",
            instance=c.name,
            target=target,
            ok=True,
            summary=summary,
            confirm_sha256=confirm_sha256,
        )
        return {
            "ok": True,
            "tier": "L1",
            "action": "expire_silence",
            "instance": c.name,
            "target": target,
            "summary": summary,
            "result": res,
        }

    # ------------------------------------------------------------------ L2 Writes (Folders & Dashboards)

    def l2_create_folder(self, body: dict[str, Any]) -> dict[str, Any]:
        c = self.select_write_instance(body.get("grafana"))
        title = str(body.get("title") or "").strip()
        if not title:
            raise BadRequest("'title' is required to create a folder")
        uid = str(body.get("uid") or "").strip() or None
        payload: dict[str, Any] = {"title": title}
        if uid:
            payload["uid"] = uid
        target = f"folder/{uid or title}"
        summary = f"Create folder {title!r} on {c.name!r}"
        if self.cfg.is_instance_protected(c.name):
            diff = compute_json_diff(None, payload, f"{c.name}/folder.json")
            plan = self.confirm_store.create(
                tier="L2",
                action="create_folder",
                instance=c.name,
                target=target,
                summary=f"[PROTECTED] {summary}",
                diff=diff,
                payload={"instance": c.name, "title": title, "uid": uid},
            )
            return plan.to_preview_dict()
        return self._execute_create_folder(c, title, uid, target, summary)

    def _execute_create_folder(
        self,
        c: GrafanaClient,
        title: str,
        uid: str | None,
        target: str,
        summary: str,
        *,
        confirm_sha256: str | None = None,
        diff: str = "",
    ) -> dict[str, Any]:
        try:
            with c.approval_context(
                tier="L2", action="create_folder", target=target, summary=summary, diff=diff
            ):
                res = c.create_folder(title, uid=uid)
        except Exception as exc:
            self.audit.record(
                tier="L2",
                action="create_folder",
                instance=c.name,
                target=target,
                ok=False,
                params={"title": title, "uid": uid},
                error=str(exc),
                confirm_sha256=confirm_sha256,
            )
            raise
        self.audit.record(
            tier="L2",
            action="create_folder",
            instance=c.name,
            target=target,
            ok=True,
            params={"title": title, "uid": uid},
            summary=summary,
            confirm_sha256=confirm_sha256,
        )
        return {
            "ok": True,
            "tier": "L2",
            "action": "create_folder",
            "instance": c.name,
            "target": target,
            "summary": summary,
            "result": res,
        }

    def l2_dashboard_apply_preview(self, body: dict[str, Any]) -> dict[str, Any]:
        c = self.select_write_instance(body.get("grafana"))
        dash = parse_json_object_input(body.get("dashboard"), "dashboard")
        if not str(dash.get("title") or "").strip():
            raise BadRequest("dashboard JSON must include a non-empty 'title'")
        uid = str(dash.get("uid") or "").strip() or None
        folder_uid = str(body.get("folder_uid") or "").strip() or None
        message = str(body.get("message") or "").strip() or "Updated via grafana-connector"
        overwrite = bool(body.get("overwrite", True))

        before: dict[str, Any] | None = None
        if uid:
            try:
                existing = c.get_dashboard(uid)
                before = existing.get("dashboard")
                if folder_uid is None:
                    folder_uid = (existing.get("meta") or {}).get("folderUid") or None
            except NotFoundError:
                before = None

        save_payload: dict[str, Any] = {
            "dashboard": dash,
            "overwrite": overwrite,
            "message": message,
        }
        if folder_uid:
            save_payload["folderUid"] = folder_uid

        label = f"{c.name}/dashboard/{uid or dash['title']}.json"
        diff = compute_json_diff(strip_dashboard_noise(before), strip_dashboard_noise(dash), label)
        verb = "Update" if before is not None else "Create"
        target = f"Dashboard/{uid or dash['title']}"
        summary = f"{verb} dashboard {dash['title']!r} (uid={uid or 'auto'}) on {c.name!r}"
        plan = self.confirm_store.create(
            tier="L2",
            action="dashboard_apply",
            instance=c.name,
            target=target,
            summary=summary,
            diff=diff,
            payload={"instance": c.name, "save_payload": save_payload},
        )
        return plan.to_preview_dict()

    def l2_dashboard_patch_preview(self, body: dict[str, Any]) -> dict[str, Any]:
        c = self.select_write_instance(body.get("grafana"))
        uid = str(body.get("uid") or "").strip()
        if not uid:
            raise BadRequest("'uid' is required for dashboard patch preview")
        patch = parse_json_object_input(body.get("patch"), "patch")
        existing = c.get_dashboard(uid)
        before = existing.get("dashboard")
        if not isinstance(before, dict):
            raise NotFoundError(f"dashboard {uid!r} not found")
        merged = json_merge_patch(before, patch)
        merged["uid"] = uid

        folder_uid = str(body.get("folder_uid") or "").strip() or (existing.get("meta") or {}).get("folderUid") or None
        message = str(body.get("message") or "").strip() or "Patched via grafana-connector"
        save_payload: dict[str, Any] = {
            "dashboard": merged,
            "overwrite": True,
            "message": message,
        }
        if folder_uid:
            save_payload["folderUid"] = folder_uid

        diff = compute_json_diff(
            strip_dashboard_noise(before),
            strip_dashboard_noise(merged),
            f"{c.name}/dashboard/{uid}.json",
        )
        target = f"Dashboard/{uid}"
        summary = f"Patch dashboard {merged.get('title')!r} (uid={uid}) on {c.name!r}"
        plan = self.confirm_store.create(
            tier="L2",
            action="dashboard_patch",
            instance=c.name,
            target=target,
            summary=summary,
            diff=diff,
            payload={"instance": c.name, "save_payload": save_payload},
        )
        return plan.to_preview_dict()

    def l2_dashboard_delete_preview(self, body: dict[str, Any]) -> dict[str, Any]:
        c = self.select_write_instance(body.get("grafana"))
        uid = str(body.get("uid") or "").strip()
        if not uid:
            raise BadRequest("'uid' is required for dashboard delete preview")
        existing = c.get_dashboard(uid)
        before = existing.get("dashboard") or {"uid": uid}
        diff = compute_json_diff(strip_dashboard_noise(before), None, f"{c.name}/dashboard/{uid}.json")
        target = f"Dashboard/{uid}"
        summary = f"DELETE dashboard {before.get('title')!r} (uid={uid}) on {c.name!r}"
        plan = self.confirm_store.create(
            tier="L2",
            action="dashboard_delete",
            instance=c.name,
            target=target,
            summary=summary,
            diff=diff,
            payload={"instance": c.name, "uid": uid},
        )
        return plan.to_preview_dict()

    # ------------------------------------------------------------------ L3 Writes (Alert Rules)

    def l3_alert_rule_apply_preview(self, body: dict[str, Any]) -> dict[str, Any]:
        c = self.select_write_instance(body.get("grafana"))
        rule = parse_json_object_input(body.get("rule"), "rule")
        if not str(rule.get("title") or "").strip():
            raise BadRequest("alert rule JSON must include a non-empty 'title'")
        uid = str(rule.get("uid") or body.get("uid") or "").strip() or None
        disable_provenance = bool(body.get("disable_provenance", True))

        before: dict[str, Any] | None = None
        if uid:
            try:
                before = c.get_alert_rule(uid)
            except NotFoundError:
                before = None

        is_update = before is not None and uid is not None
        if is_update:
            rule = copy.deepcopy(rule)
            rule["uid"] = uid

        diff = compute_json_diff(
            strip_alert_rule_noise(before),
            strip_alert_rule_noise(rule),
            f"{c.name}/alert-rule/{uid or rule['title']}.json",
        )
        verb = "Update" if is_update else "Create"
        target = f"AlertRule/{uid or rule['title']}"
        summary = f"{verb} alert rule {rule['title']!r} (uid={uid or 'auto'}) on {c.name!r}"
        plan = self.confirm_store.create(
            tier="L3",
            action="alert_rule_update" if is_update else "alert_rule_create",
            instance=c.name,
            target=target,
            summary=summary,
            diff=diff,
            payload={
                "instance": c.name,
                "uid": uid,
                "rule": rule,
                "disable_provenance": disable_provenance,
            },
        )
        return plan.to_preview_dict()

    def l3_alert_rule_patch_preview(self, body: dict[str, Any]) -> dict[str, Any]:
        c = self.select_write_instance(body.get("grafana"))
        uid = str(body.get("uid") or "").strip()
        if not uid:
            raise BadRequest("'uid' is required for alert rule patch preview")
        patch = parse_json_object_input(body.get("patch"), "patch")
        before = c.get_alert_rule(uid)
        merged = json_merge_patch(before, patch)
        merged["uid"] = uid
        disable_provenance = bool(body.get("disable_provenance", True))

        diff = compute_json_diff(
            strip_alert_rule_noise(before),
            strip_alert_rule_noise(merged),
            f"{c.name}/alert-rule/{uid}.json",
        )
        target = f"AlertRule/{uid}"
        summary = f"Patch alert rule {merged.get('title')!r} (uid={uid}) on {c.name!r}"
        plan = self.confirm_store.create(
            tier="L3",
            action="alert_rule_update",
            instance=c.name,
            target=target,
            summary=summary,
            diff=diff,
            payload={
                "instance": c.name,
                "uid": uid,
                "rule": merged,
                "disable_provenance": disable_provenance,
            },
        )
        return plan.to_preview_dict()

    def l3_alert_rule_delete_preview(self, body: dict[str, Any]) -> dict[str, Any]:
        c = self.select_write_instance(body.get("grafana"))
        uid = str(body.get("uid") or "").strip()
        if not uid:
            raise BadRequest("'uid' is required for alert rule delete preview")
        before = c.get_alert_rule(uid)
        diff = compute_json_diff(strip_alert_rule_noise(before), None, f"{c.name}/alert-rule/{uid}.json")
        target = f"AlertRule/{uid}"
        summary = f"DELETE alert rule {before.get('title')!r} (uid={uid}) on {c.name!r}"
        plan = self.confirm_store.create(
            tier="L3",
            action="alert_rule_delete",
            instance=c.name,
            target=target,
            summary=summary,
            diff=diff,
            payload={"instance": c.name, "uid": uid},
        )
        return plan.to_preview_dict()

    # ------------------------------------------------------------------ Shared Commit

    def commit(self, confirm_token: str) -> dict[str, Any]:
        plan = self.confirm_store.consume(confirm_token)
        c = self.select_write_instance(plan.instance)
        p = plan.payload

        if plan.action == "create_annotation":
            return self._execute_create_annotation(
                c, p["body"], plan.target, plan.summary, confirm_sha256=plan.sha256, diff=plan.diff
            )
        if plan.action == "create_silence":
            return self._execute_create_silence(
                c, p["body"], plan.target, plan.summary, confirm_sha256=plan.sha256, diff=plan.diff
            )
        if plan.action == "expire_silence":
            return self._execute_expire_silence(
                c, p["silence_id"], plan.target, plan.summary, confirm_sha256=plan.sha256, diff=plan.diff
            )
        if plan.action == "create_folder":
            return self._execute_create_folder(
                c,
                p["title"],
                p.get("uid"),
                plan.target,
                plan.summary,
                confirm_sha256=plan.sha256,
                diff=plan.diff,
            )

        if plan.action in ("dashboard_apply", "dashboard_patch"):
            try:
                with c.approval_context(
                    tier="L2",
                    action="dashboard_apply",
                    target=plan.target,
                    summary=plan.summary,
                    diff=plan.diff,
                ):
                    res = c.save_dashboard(p["save_payload"])
            except Exception as exc:
                self.audit.record(
                    tier="L2",
                    action=plan.action,
                    instance=plan.instance,
                    target=plan.target,
                    ok=False,
                    error=str(exc),
                    confirm_sha256=plan.sha256,
                )
                raise
            self.audit.record(
                tier="L2",
                action=plan.action,
                instance=plan.instance,
                target=plan.target,
                ok=True,
                summary=plan.summary,
                confirm_sha256=plan.sha256,
            )
            return {
                "ok": True,
                "tier": "L2",
                "action": plan.action,
                "instance": plan.instance,
                "target": plan.target,
                "summary": plan.summary,
                "result": res,
            }

        if plan.action == "dashboard_delete":
            try:
                with c.approval_context(
                    tier="L2",
                    action="dashboard_delete",
                    target=plan.target,
                    summary=plan.summary,
                    diff=plan.diff,
                ):
                    res = c.delete_dashboard(p["uid"])
            except Exception as exc:
                self.audit.record(
                    tier="L2",
                    action="dashboard_delete",
                    instance=plan.instance,
                    target=plan.target,
                    ok=False,
                    error=str(exc),
                    confirm_sha256=plan.sha256,
                )
                raise
            self.audit.record(
                tier="L2",
                action="dashboard_delete",
                instance=plan.instance,
                target=plan.target,
                ok=True,
                summary=plan.summary,
                confirm_sha256=plan.sha256,
            )
            return {
                "ok": True,
                "tier": "L2",
                "action": "dashboard_delete",
                "instance": plan.instance,
                "target": plan.target,
                "summary": plan.summary,
                "result": res,
            }

        if plan.action == "alert_rule_create":
            try:
                with c.approval_context(
                    tier="L3",
                    action="alert_rule_create",
                    target=plan.target,
                    summary=plan.summary,
                    diff=plan.diff,
                ):
                    res = c.create_alert_rule(
                        p["rule"], disable_provenance=bool(p.get("disable_provenance", True))
                    )
            except Exception as exc:
                self.audit.record(
                    tier="L3",
                    action="alert_rule_create",
                    instance=plan.instance,
                    target=plan.target,
                    ok=False,
                    error=str(exc),
                    confirm_sha256=plan.sha256,
                )
                raise
            self.audit.record(
                tier="L3",
                action="alert_rule_create",
                instance=plan.instance,
                target=plan.target,
                ok=True,
                summary=plan.summary,
                confirm_sha256=plan.sha256,
            )
            return {
                "ok": True,
                "tier": "L3",
                "action": "alert_rule_create",
                "instance": plan.instance,
                "target": plan.target,
                "summary": plan.summary,
                "result": res,
            }

        if plan.action == "alert_rule_update":
            try:
                with c.approval_context(
                    tier="L3",
                    action="alert_rule_update",
                    target=plan.target,
                    summary=plan.summary,
                    diff=plan.diff,
                ):
                    res = c.update_alert_rule(
                        p["uid"],
                        p["rule"],
                        disable_provenance=bool(p.get("disable_provenance", True)),
                    )
            except Exception as exc:
                self.audit.record(
                    tier="L3",
                    action="alert_rule_update",
                    instance=plan.instance,
                    target=plan.target,
                    ok=False,
                    error=str(exc),
                    confirm_sha256=plan.sha256,
                )
                raise
            self.audit.record(
                tier="L3",
                action="alert_rule_update",
                instance=plan.instance,
                target=plan.target,
                ok=True,
                summary=plan.summary,
                confirm_sha256=plan.sha256,
            )
            return {
                "ok": True,
                "tier": "L3",
                "action": "alert_rule_update",
                "instance": plan.instance,
                "target": plan.target,
                "summary": plan.summary,
                "result": res,
            }

        if plan.action == "alert_rule_delete":
            try:
                with c.approval_context(
                    tier="L3",
                    action="alert_rule_delete",
                    target=plan.target,
                    summary=plan.summary,
                    diff=plan.diff,
                ):
                    res = c.delete_alert_rule(p["uid"])
            except Exception as exc:
                self.audit.record(
                    tier="L3",
                    action="alert_rule_delete",
                    instance=plan.instance,
                    target=plan.target,
                    ok=False,
                    error=str(exc),
                    confirm_sha256=plan.sha256,
                )
                raise
            self.audit.record(
                tier="L3",
                action="alert_rule_delete",
                instance=plan.instance,
                target=plan.target,
                ok=True,
                summary=plan.summary,
                confirm_sha256=plan.sha256,
            )
            return {
                "ok": True,
                "tier": "L3",
                "action": "alert_rule_delete",
                "instance": plan.instance,
                "target": plan.target,
                "summary": plan.summary,
                "result": res,
            }

        raise BadRequest(f"unknown planned action {plan.action!r}")


# ------------------------------------------------------------------ HTTP + WebSocket Server


def _parse_json_body(raw: str) -> dict[str, Any]:
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except ValueError as exc:
        raise BadRequest(f"invalid JSON body: {exc}") from exc
    if not isinstance(parsed, dict):
        raise BadRequest("request body must be a JSON object")
    return parsed


def _make_handler(service: GrafanaService, allowed_hosts: set[str], shutdown_cb: Callable[[], None]):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def _handle_ws_upgrade(self, origin: str) -> None:
            if not origin.startswith("chrome-extension://"):
                return self._reply(
                    403,
                    {"error": "WebSocket bridge only accepts chrome-extension:// origins"},
                )
            ws_key = (self.headers.get("Sec-WebSocket-Key") or "").strip()
            if not ws_key:
                return self._reply(400, {"error": "missing Sec-WebSocket-Key"})

            accept = compute_ws_accept(ws_key)
            handshake = (
                "HTTP/1.1 101 Switching Protocols\r\n"
                "Upgrade: websocket\r\n"
                "Connection: Upgrade\r\n"
                f"Sec-WebSocket-Accept: {accept}\r\n"
                "\r\n"
            ).encode("ascii")
            self.connection.sendall(handshake)
            ws = WebSocketConnection(self.connection, self.rfile, origin=origin)
            service.bridge.serve_connection(ws, service.public_config)
            self.close_connection = True

        def _handle(self, method: str) -> None:
            host = self.headers.get("Host", "")
            if host not in allowed_hosts:
                return self._reply(403, {"error": "forbidden host"})

            parsed = urllib.parse.urlparse(self.path)
            path = parsed.path
            origin = self.headers.get("Origin", "")

            if (
                method == "GET"
                and path == "/ws"
                and (self.headers.get("Upgrade") or "").lower() == "websocket"
            ):
                return self._handle_ws_upgrade(origin)

            if origin and not origin.startswith("chrome-extension://"):
                return self._reply(403, {"error": "browser web origins are forbidden"})

            q = {
                k: v[-1]
                for k, v in urllib.parse.parse_qs(parsed.query).items()
                if not k.startswith("_")
            }
            length = int(self.headers.get("Content-Length") or 0)
            body_raw = self.rfile.read(min(length, 8 << 20)).decode("utf-8", "replace") if length else ""

            try:
                res = self._dispatch(method, path, q, body_raw, origin)
                self._reply(200, res)
            except BadRequest as exc:
                self._reply(400, {"error": str(exc)})
            except AuthError as exc:
                self._reply(401, {"error": str(exc)})
            except ForbiddenError as exc:
                self._reply(403, {"error": str(exc)})
            except NotFoundError as exc:
                self._reply(404, {"error": str(exc)})
            except UpstreamError as exc:
                self._reply(502, {"error": str(exc)})
            except Exception as exc:
                log(f"internal error on {method} {path}: {exc!r}")
                self._reply(500, {"error": f"{type(exc).__name__}: {exc}"})

        def _dispatch(
            self,
            method: str,
            path: str,
            q: dict[str, str],
            body_raw: str,
            origin: str,
        ) -> dict[str, Any]:
            # System & lifecycle
            if (method, path) == ("GET", "/version"):
                return {
                    "version": __version__,
                    "fingerprint": service.fingerprint,
                    "pid": os.getpid(),
                    "started_at": service.started_at,
                    "auth_mode": "browser_proxy",
                }
            if (method, path) == ("POST", "/shutdown"):
                if origin:
                    raise ForbiddenError("shutdown cannot be called from a browser origin")
                threading.Thread(target=shutdown_cb, daemon=True).start()
                return {"ok": True, "stopping": True, "pid": os.getpid()}
            if (method, path) == ("GET", "/config"):
                return service.public_config()
            if (method, path) == ("GET", "/health"):
                return service.health(grafana=q.get("grafana"))
            if (method, path) == ("POST", "/reload"):
                if origin:
                    raise ForbiddenError("reload cannot be called from a browser origin")
                return service.reload_state(grafana=q.get("grafana"))
            if (method, path) == ("POST", "/cookies"):
                raise BadRequest(
                    "local cookie sync has been removed for zero-disk security. "
                    "Reload or load chrome_ext/grafana_connector_proxy in chrome://extensions."
                )

            # Read endpoints
            if (method, path) == ("GET", "/datasources"):
                return service.list_datasources(grafana=q.get("grafana"), ds_type=q.get("type"))
            if (method, path) == ("GET", "/labels"):
                return service.loki_labels(q)
            if (method, path) == ("GET", "/label_values"):
                return service.loki_label_values(q)
            if (method, path) == ("GET", "/series"):
                return service.loki_series(q)
            if (method, path) == ("GET", "/query"):
                return service.loki_query(q)
            if (method, path) == ("GET", "/prom"):
                return service.prom_query(q)
            if (method, path) == ("GET", "/sql"):
                return service.sql_query(q)
            if (method, path) == ("GET", "/dashboards"):
                return service.search_dashboards(q)
            if (method, path) == ("GET", "/dashboard"):
                return service.get_dashboard(q)
            if (method, path) == ("GET", "/folders"):
                return service.list_folders(grafana=q.get("grafana"))
            if (method, path) == ("GET", "/alert-rules"):
                return service.list_alert_rules(q)
            if (method, path) == ("GET", "/alerts"):
                return service.list_active_alerts(q)
            if (method, path) == ("GET", "/silences"):
                return service.list_silences(q)
            if (method, path) == ("GET", "/annotations"):
                return service.list_annotations(q)
            if (method, path) == ("GET", "/audit"):
                return service.audit_tail(limit=int(q.get("limit") or 30))
            if (method, path) == ("GET", "/pending"):
                return {"pending": service.confirm_store.list_pending()}

            # All mutating/preview routes below must NEVER come from any browser origin
            if origin:
                raise ForbiddenError("mutating endpoints cannot be invoked from browser origins")
            body = _parse_json_body(body_raw)

            # L1
            if (method, path) == ("POST", "/l1/annotation"):
                return service.l1_create_annotation(body)
            if (method, path) == ("POST", "/l1/silence"):
                return service.l1_create_silence(body)
            if (method, path) == ("POST", "/l1/silence/expire"):
                return service.l1_expire_silence(body)

            # L2
            if (method, path) == ("POST", "/l2/folder"):
                return service.l2_create_folder(body)
            if (method, path) == ("POST", "/l2/dashboard/apply/preview"):
                return service.l2_dashboard_apply_preview(body)
            if (method, path) == ("POST", "/l2/dashboard/patch/preview"):
                return service.l2_dashboard_patch_preview(body)
            if (method, path) == ("POST", "/l2/dashboard/delete/preview"):
                return service.l2_dashboard_delete_preview(body)

            # L3
            if (method, path) == ("POST", "/l3/alert-rule/apply/preview"):
                return service.l3_alert_rule_apply_preview(body)
            if (method, path) == ("POST", "/l3/alert-rule/patch/preview"):
                return service.l3_alert_rule_patch_preview(body)
            if (method, path) == ("POST", "/l3/alert-rule/delete/preview"):
                return service.l3_alert_rule_delete_preview(body)

            # Shared Commit
            if (method, path) == ("POST", "/commit"):
                return service.commit(str(body.get("confirm_token") or ""))

            raise NotFoundError(f"no route {method} {path}")

        def do_GET(self) -> None:
            self._handle("GET")

        def do_POST(self) -> None:
            self._handle("POST")

        def _reply(self, code: int, body: dict[str, Any]) -> None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            self.send_response(code)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Connection", "close")
            self.send_header("X-Grafana-Connector-Version", __version__)
            self.send_header("X-Grafana-Connector-Fingerprint", service.fingerprint)
            self.end_headers()
            self.wfile.write(data)
            self.close_connection = True

        def log_message(self, fmt: str, *args: Any) -> None:
            status = args[1] if len(args) > 1 else ""
            log(f"{self.command} {urllib.parse.unquote(self.path)[:300]} -> {status}")

    return Handler


def create_http_server(
    service: GrafanaService, port: int = DEFAULT_PORT
) -> ThreadingHTTPServer:
    allowed_hosts: set[str] = set()
    srv_box: list[ThreadingHTTPServer] = []

    def _shutdown() -> None:
        time.sleep(0.05)
        if srv_box:
            srv_box[0].shutdown()

    handler_cls = _make_handler(service, allowed_hosts, _shutdown)
    srv = ThreadingHTTPServer(("127.0.0.1", port), handler_cls)
    actual_port = srv.server_address[1]
    allowed_hosts.update({f"127.0.0.1:{actual_port}", f"localhost:{actual_port}"})
    srv_box.append(srv)
    return srv


def run_daemon(port: int = DEFAULT_PORT, url_override: str | None = None) -> None:
    service = GrafanaService(url_override=url_override)
    srv = create_http_server(service, port=port)
    pid_path = server_pid_file()
    pid_path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    pid_path.write_text(f"{os.getpid()}\n", encoding="utf-8")

    log(
        f"listening on http://127.0.0.1:{port} + ws://127.0.0.1:{port}/ws "
        f"(pid={os.getpid()}, fingerprint={service.fingerprint}, auth_mode=browser_proxy)"
    )
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        srv.server_close()
        try:
            if pid_path.exists() and pid_path.read_text(encoding="utf-8").strip() == str(os.getpid()):
                pid_path.unlink()
        except OSError:
            pass
