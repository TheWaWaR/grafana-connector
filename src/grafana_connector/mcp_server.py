"""Stdio JSON-RPC 2.0 MCP server for grafana-connector with tiered read/write annotations."""

from __future__ import annotations

import json
import sys
from typing import Any

from grafana_connector import __version__
from grafana_connector.client import call_daemon
from grafana_connector.errors import ClientError
from grafana_connector.grafana_api import DEFAULT_LIMIT, MAX_LIMIT
from grafana_connector.render import (
    render_active_alerts,
    render_alert_rules,
    render_annotations,
    render_audit,
    render_by_kind,
    render_dashboard,
    render_dashboards,
    render_datasources,
    render_folders,
    render_health,
    render_mutation,
    render_preview,
    render_prom,
    render_query,
    render_silences,
    render_sql,
)

MCP_INSTRUCTIONS = """\
Query and safely manage one or more Grafana instances (Loki logs, PromQL metrics, read-only SQL, Dashboards, Folders, Unified Alerting, and Annotations) via the local grafana-connector daemon (auto-started on 127.0.0.1:7788) and zero-credential Chrome proxy extension.

Zero-disk security model:
- Zero browser cookies or tokens are ever written to disk. All Grafana API calls are proxied over a local reverse WebSocket through the user's Chrome extension (which does NOT request Chrome's `cookies` permission), using an open same-origin Grafana tab when available or Chrome's Service Worker fetch otherwise.
- Never ask the user to paste cookies or tokens into chat.
- If a tool reports extension disconnected, domain unauthorized, or login expired, stop and ask the user to open Chrome, authorize the Grafana domain in the grafana-connector proxy extension popup, and sign in to Grafana (or click "Open & Pin Tab" for strict CSRF environments), then retry `grafana_health`.
- If a write is blocked by the Chrome extension's Read-Only / instance-allowlist policy, ask the user to click the grafana-connector extension icon in Chrome to enable temporary write access for that specific instance.

Observability query guidelines:
- Multiple Grafana instances may be configured (`grafana_health` lists them). Pass `grafana` when targeting a specific instance; reads fall back to the configured default instance.
- `ds` (datasource / environment) is REQUIRED for Loki, PromQL, and SQL queries — there is NO default. Ask the user or list options with `grafana_datasources` instead of guessing, and always state which environment/instance you queried (explicitly highlight PROD).
- For Loki logs: scope to the target service (`app` / `namespace` / `service_name`), start with ~5 lines to learn the format, check volume with metric queries before pulling raw lines, and use `max_line_len` to stay concise.
- For SQL (`sql_query`): strictly read-only (`SELECT`/`WITH`/`SHOW`/`DESCRIBE`/`EXPLAIN`/`VALUES`); multi-statement and DML/DDL queries are permanently blocked on both daemon and browser extension.
- For dashboards: call `grafana_get_dashboard(uid=..., summary=true)` first to inspect panel queries compactly before fetching full JSON.

Write safety tiers:
- When multiple Grafana instances are configured, ALL writes require an EXPLICIT, exact `grafana` instance name (no default fallback, no prefix matching).
- L1 (`grafana_create_annotation`, `grafana_create_silence`, `grafana_expire_silence`): operational markers/silences. On protected instances (e.g. `prod`, `*-prod`, `prod-*`), these return a preview + single-use `confirm_token` first; show it to the user and call `grafana_commit` after confirmation.
- L2 (`grafana_create_folder`, `grafana_dashboard_apply_preview`, `grafana_dashboard_patch_preview`, `grafana_dashboard_delete_preview`): Dashboard mutations are ALWAYS two-phase (`*-preview` -> show unified diff -> explicit user confirmation -> `grafana_commit`, plus out-of-band Chrome approval popup).
- L3 (`grafana_alert_rule_apply_preview`, `grafana_alert_rule_patch_preview`, `grafana_alert_rule_delete_preview`): Alert Rule mutations are ALWAYS two-phase in every environment + Chrome out-of-band approval popup.
- Permanent denylist (both daemon & Chrome extension): Admin settings, Users/Orgs/Teams/RBAC, API Keys/Service Accounts, Datasource mutations, and Contact Point/Notification Policy mutations are permanently forbidden.
"""

_READ_ANNOTATIONS = {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": True}
_SAFE_WRITE_ANNOTATIONS = {"readOnlyHint": False, "destructiveHint": False, "openWorldHint": True}
_DESTRUCTIVE_ANNOTATIONS = {"readOnlyHint": False, "destructiveHint": True, "openWorldHint": True}

_GRAFANA_PROP = {
    "grafana": {
        "type": "string",
        "description": "Grafana instance name (see grafana_health), URL, or unique prefix. Optional for reads (uses default).",
    },
}

_WRITE_GRAFANA_PROP = {
    "grafana": {
        "type": "string",
        "description": "Exact Grafana instance name (REQUIRED when multiple instances are configured; optional only when a single instance exists).",
    },
}

_RANGE_PROPS = {
    **_GRAFANA_PROP,
    "ds": {
        "type": "string",
        "description": "Datasource name, uid, or unique prefix (REQUIRED, no default). List options with grafana_datasources.",
    },
    "since": {
        "type": "string",
        "description": "Look-back window ending at `end`, e.g. 15m, 1h, 2d. Default 1h. Ignored if `start` is set.",
    },
    "start": {
        "type": "string",
        "description": "Range start: relative (2h = now-2h), unix timestamp, or ISO time (e.g. 2026-01-02T15:00:00Z).",
    },
    "end": {
        "type": "string",
        "description": "Range end in the same formats as `start`. Default: now.",
    },
}

MCP_TOOLS: list[dict[str, Any]] = [
    # ---- Core Read / Observability (backward-compatible names) ----
    {
        "name": "grafana_health",
        "description": "List configured Grafana instances, local daemon & Chrome proxy status, and login health for each instance.",
        "inputSchema": {"type": "object", "properties": {**_GRAFANA_PROP}},
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "grafana_datasources",
        "description": "List datasources in a Grafana instance: Loki by default, type='prometheus' for PromQL, type='all' for every datasource type.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_GRAFANA_PROP,
                "type": {
                    "type": "string",
                    "description": "loki (default), prometheus, all, or comma-separated Grafana datasource plugin types.",
                },
            },
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "loki_labels",
        "description": "List Loki label names that have data in the time range.",
        "inputSchema": {"type": "object", "properties": {**_RANGE_PROPS}, "required": ["ds"]},
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "loki_label_values",
        "description": "List values of a Loki label (e.g. app, namespace, pod), optionally restricted by a stream selector.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "name": {"type": "string", "description": "Label name, e.g. app."},
                "query": {
                    "type": "string",
                    "description": 'Optional stream selector to restrict values, e.g. {namespace="my-namespace"}.',
                },
                **_RANGE_PROPS,
            },
            "required": ["name", "ds"],
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "loki_series",
        "description": "List distinct label sets (streams) matching a Loki stream selector.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "match": {"type": "string", "description": 'Stream selector, e.g. {app="my-service"}.'},
                **_RANGE_PROPS,
            },
            "required": ["match", "ds"],
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "loki_query",
        "description": (
            "Run a LogQL query against Loki via Grafana. Log queries return lines (newest first by default); "
            "metric queries (count_over_time, rate, sum by ...) return time series. Always scope to a service."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "LogQL expression."},
                "limit": {
                    "type": "integer",
                    "description": f"Max log lines (default {DEFAULT_LIMIT}, max {MAX_LIMIT}).",
                },
                "direction": {
                    "type": "string",
                    "enum": ["backward", "forward"],
                    "description": "backward = newest first (default).",
                },
                "step": {"type": "string", "description": "Step for metric queries, e.g. 1m."},
                "max_line_len": {
                    "type": "integer",
                    "description": "Truncate each log line to this many chars (default 1000, 0 = no limit).",
                },
                **_RANGE_PROPS,
            },
            "required": ["query", "ds"],
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "prom_query",
        "description": (
            "Run a PromQL query against a Prometheus-type datasource via Grafana's /api/ds/query. "
            "Use instant=true for current values; for range queries pick a step to keep point count reasonable."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "PromQL expression."},
                "instant": {"type": "boolean", "description": "Instant query at `end` (default false)."},
                "step": {"type": "string", "description": "Range query step, e.g. 1m (default: range/200, min 15s)."},
                **_RANGE_PROPS,
            },
            "required": ["query", "ds"],
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "sql_query",
        "description": (
            "Run a strictly READ-ONLY SQL query (SELECT/WITH/SHOW/DESCRIBE/EXPLAIN/VALUES) against a "
            "GreptimeDB / PostgreSQL / MySQL / MSSQL / ClickHouse datasource via Grafana's /api/ds/query. "
            "Supports Grafana macros such as $__timeFilter(ts)."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "description": "Read-only SQL query."},
                "format": {"type": "string", "description": "Result format: table (default) or time_series."},
                "max_line_len": {
                    "type": "integer",
                    "description": "Truncate each output row to this many chars (default 1000, 0 = no limit).",
                },
                **_RANGE_PROPS,
            },
            "required": ["query", "ds"],
        },
        "annotations": _READ_ANNOTATIONS,
    },
    # ---- New Read Tools: Dashboards, Folders, Alerting, Annotations, Audit ----
    {
        "name": "grafana_dashboards",
        "description": "Search dashboards in a Grafana instance by title query, tag, or folder UID.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_GRAFANA_PROP,
                "query": {"type": "string", "description": "Search string matching dashboard title."},
                "tag": {"type": "string", "description": "Optional tag filter."},
                "folder_uid": {"type": "string", "description": "Optional folder UID filter."},
                "limit": {"type": "integer", "description": "Max results (default 50)."},
            },
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "grafana_get_dashboard",
        "description": "Fetch a Grafana dashboard by UID. Pass summary=true for a compact panel & query overview before reading full JSON.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_GRAFANA_PROP,
                "uid": {"type": "string", "description": "Dashboard UID."},
                "summary": {
                    "type": "boolean",
                    "description": "If true, return a compact summary of panels and their PromQL/LogQL/SQL queries.",
                },
            },
            "required": ["uid"],
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "grafana_folders",
        "description": "List dashboard folders in a Grafana instance.",
        "inputSchema": {"type": "object", "properties": {**_GRAFANA_PROP}},
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "grafana_alert_rules",
        "description": "List Grafana Unified Alerting rules (optionally filtered by folder_uid, group, or title query).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_GRAFANA_PROP,
                "folder_uid": {"type": "string", "description": "Optional folder UID filter."},
                "group": {"type": "string", "description": "Optional ruleGroup filter."},
                "query": {"type": "string", "description": "Optional substring filter on rule title."},
            },
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "grafana_alerts",
        "description": "List active/firing Alertmanager alerts in Grafana.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_GRAFANA_PROP,
                "active": {"type": "boolean", "description": "Include active alerts."},
                "silenced": {"type": "boolean", "description": "Include silenced alerts."},
                "inhibited": {"type": "boolean", "description": "Include inhibited alerts."},
                "filter": {"type": "string", "description": "Comma-separated label matcher filters, e.g. severity=critical."},
            },
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "grafana_silences",
        "description": "List Alertmanager silences in Grafana (optionally filtered by state: active, pending, expired).",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_GRAFANA_PROP,
                "state": {"type": "string", "description": "Optional state filter: active, pending, expired."},
            },
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "grafana_annotations",
        "description": "List Grafana annotations (deployment markers / incident notes) in a time range.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_GRAFANA_PROP,
                "dashboard_uid": {"type": "string", "description": "Optional dashboard UID filter."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional tag filters."},
                "since": {"type": "string", "description": "Look-back window, e.g. 24h."},
                "start": {"type": "string", "description": "Range start."},
                "end": {"type": "string", "description": "Range end."},
                "limit": {"type": "integer", "description": "Max annotations (default 50)."},
            },
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "grafana_audit_log",
        "description": "Show recent local write-action audit entries recorded by grafana-connector.",
        "inputSchema": {
            "type": "object",
            "properties": {"limit": {"type": "integer", "description": "Max entries (default 30)."}},
        },
        "annotations": _READ_ANNOTATIONS,
    },
    # ---- L1 Operational Writes ----
    {
        "name": "grafana_create_annotation",
        "description": "[L1] Create a Grafana annotation (incident/deployment marker). On protected instances returns a preview + confirm_token first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_WRITE_GRAFANA_PROP,
                "text": {"type": "string", "description": "Annotation text."},
                "tags": {"type": "array", "items": {"type": "string"}, "description": "Optional tags."},
                "dashboard_uid": {"type": "string", "description": "Optional dashboard UID."},
                "panel_id": {"type": "integer", "description": "Optional panel ID."},
                "time": {"type": "string", "description": "Start timestamp (default now)."},
                "time_end": {"type": "string", "description": "Optional region end timestamp."},
            },
            "required": ["text"],
        },
        "annotations": _SAFE_WRITE_ANNOTATIONS,
    },
    {
        "name": "grafana_create_silence",
        "description": "[L1] Create an Alertmanager silence in Grafana. On protected instances returns a preview + confirm_token first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_WRITE_GRAFANA_PROP,
                "matchers": {
                    "type": "array",
                    "description": "Label matchers [{name, value, isRegex?, isEqual?}].",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "value": {"type": "string"},
                            "isRegex": {"type": "boolean"},
                            "isEqual": {"type": "boolean"},
                        },
                        "required": ["name", "value"],
                    },
                },
                "comment": {"type": "string", "description": "Reason for the silence."},
                "duration": {"type": "string", "description": "Duration from now, e.g. 30m, 2h (default 1h; ignored if ends_at set)."},
                "starts_at": {"type": "string", "description": "Optional RFC3339 start time (default now)."},
                "ends_at": {"type": "string", "description": "Optional RFC3339 end time."},
                "created_by": {"type": "string", "description": "Creator label (default grafana-connector)."},
            },
            "required": ["matchers", "comment"],
        },
        "annotations": _SAFE_WRITE_ANNOTATIONS,
    },
    {
        "name": "grafana_expire_silence",
        "description": "[L1] Expire (remove) an active Alertmanager silence by ID. On protected instances returns a preview + confirm_token first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_WRITE_GRAFANA_PROP,
                "silence_id": {"type": "string", "description": "Silence ID to expire."},
            },
            "required": ["silence_id"],
        },
        "annotations": _DESTRUCTIVE_ANNOTATIONS,
    },
    # ---- L2 Folders & Dashboards (Dashboards always 2-phase) ----
    {
        "name": "grafana_create_folder",
        "description": "[L2] Create a Grafana folder. On protected instances returns a preview + confirm_token first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_WRITE_GRAFANA_PROP,
                "title": {"type": "string", "description": "Folder title."},
                "uid": {"type": "string", "description": "Optional custom folder UID."},
            },
            "required": ["title"],
        },
        "annotations": _SAFE_WRITE_ANNOTATIONS,
    },
    {
        "name": "grafana_dashboard_apply_preview",
        "description": "[L2 Phase 1 — READ-ONLY] Preview creating or replacing a Grafana dashboard. Returns unified diff + single-use confirm_token. NEVER mutates Grafana.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_WRITE_GRAFANA_PROP,
                "dashboard": {"description": "Full Grafana dashboard JSON object (or JSON string)."},
                "folder_uid": {"type": "string", "description": "Optional destination folder UID."},
                "message": {"type": "string", "description": "Optional revision commit message."},
                "overwrite": {"type": "boolean", "description": "Overwrite existing dashboard (default true)."},
            },
            "required": ["dashboard"],
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "grafana_dashboard_patch_preview",
        "description": "[L2 Phase 1 — READ-ONLY] Preview an RFC 7396 JSON Merge Patch against an existing Grafana dashboard. Returns unified diff + confirm_token. NEVER mutates Grafana.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_WRITE_GRAFANA_PROP,
                "uid": {"type": "string", "description": "Existing dashboard UID."},
                "patch": {"description": "Partial JSON Merge Patch object (or JSON string). Use null to delete a key."},
                "folder_uid": {"type": "string", "description": "Optional folder UID override."},
                "message": {"type": "string", "description": "Optional revision commit message."},
            },
            "required": ["uid", "patch"],
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "grafana_dashboard_delete_preview",
        "description": "[L2 Phase 1 — READ-ONLY] Preview deleting a Grafana dashboard by UID. Returns unified diff + confirm_token. NEVER mutates Grafana.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_WRITE_GRAFANA_PROP,
                "uid": {"type": "string", "description": "Dashboard UID to delete."},
            },
            "required": ["uid"],
        },
        "annotations": _READ_ANNOTATIONS,
    },
    # ---- L3 Alert Rules (Always 2-phase) ----
    {
        "name": "grafana_alert_rule_apply_preview",
        "description": "[L3 Phase 1 — READ-ONLY] Preview creating or updating a Grafana Unified Alerting rule. Returns unified diff + confirm_token. NEVER mutates Grafana.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_WRITE_GRAFANA_PROP,
                "rule": {"description": "Grafana alert rule JSON object (or JSON string)."},
                "uid": {"type": "string", "description": "Optional existing rule UID (if updating)."},
                "disable_provenance": {
                    "type": "boolean",
                    "description": "Send X-Disable-Provenance: true so the rule stays editable in Grafana UI (default true).",
                },
            },
            "required": ["rule"],
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "grafana_alert_rule_patch_preview",
        "description": "[L3 Phase 1 — READ-ONLY] Preview an RFC 7396 JSON Merge Patch against an existing Grafana alert rule. Returns unified diff + confirm_token. NEVER mutates Grafana.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_WRITE_GRAFANA_PROP,
                "uid": {"type": "string", "description": "Existing alert rule UID."},
                "patch": {"description": "Partial JSON Merge Patch object (or JSON string)."},
                "disable_provenance": {"type": "boolean", "description": "Keep rule editable in UI (default true)."},
            },
            "required": ["uid", "patch"],
        },
        "annotations": _READ_ANNOTATIONS,
    },
    {
        "name": "grafana_alert_rule_delete_preview",
        "description": "[L3 Phase 1 — READ-ONLY] Preview deleting a Grafana alert rule by UID. Returns unified diff + confirm_token. NEVER mutates Grafana.",
        "inputSchema": {
            "type": "object",
            "properties": {
                **_WRITE_GRAFANA_PROP,
                "uid": {"type": "string", "description": "Alert rule UID to delete."},
            },
            "required": ["uid"],
        },
        "annotations": _READ_ANNOTATIONS,
    },
    # ---- Shared Commit ----
    {
        "name": "grafana_commit",
        "description": "[L1-Protected / L2 / L3 Phase 2 — MUTATING] Execute a previously previewed change using its single-use confirm_token (valid 5 min). ONLY call AFTER showing the diff to the user and obtaining explicit confirmation (Chrome will also display an out-of-band approval popup).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "confirm_token": {"type": "string", "description": "Single-use confirm_token from a preview response."},
            },
            "required": ["confirm_token"],
        },
        "annotations": _DESTRUCTIVE_ANNOTATIONS,
    },
]


def _range_params(a: dict[str, Any]) -> dict[str, Any]:
    return {
        "grafana": a.get("grafana"),
        "ds": a.get("ds"),
        "since": a.get("since"),
        "start": a.get("start"),
        "end": a.get("end"),
    }


def dispatch_tool(name: str, args: dict[str, Any], *, server: str | None = None) -> dict[str, Any]:
    try:
        text = _call_and_render(name, args, server=server)
        return {"content": [{"type": "text", "text": text}]}
    except ClientError as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}


def _call_and_render(name: str, a: dict[str, Any], *, server: str | None = None) -> str:
    max_len = int(a.get("max_line_len", 1000) or 0)

    if name == "grafana_health":
        return render_health(call_daemon("/health", params={"grafana": a.get("grafana")}, server=server))
    if name == "grafana_datasources":
        return render_datasources(
            call_daemon(
                "/datasources",
                params={"grafana": a.get("grafana"), "type": a.get("type")},
                server=server,
            )
        )
    if name == "loki_labels":
        return render_by_kind("labels", call_daemon("/labels", params=_range_params(a), server=server))
    if name == "loki_label_values":
        return render_by_kind(
            "values",
            call_daemon(
                "/label_values",
                params={**_range_params(a), "name": a.get("name"), "query": a.get("query")},
                server=server,
            ),
        )
    if name == "loki_series":
        return render_by_kind(
            "series",
            call_daemon("/series", params={**_range_params(a), "match": a.get("match")}, server=server),
        )
    if name == "loki_query":
        return render_query(
            call_daemon(
                "/query",
                params={
                    **_range_params(a),
                    "q": a.get("query"),
                    "limit": a.get("limit"),
                    "direction": a.get("direction"),
                    "step": a.get("step"),
                },
                server=server,
            ),
            max_len,
        )
    if name == "prom_query":
        return render_prom(
            call_daemon(
                "/prom",
                params={
                    **_range_params(a),
                    "q": a.get("query"),
                    "step": a.get("step"),
                    "instant": "1" if a.get("instant") else None,
                },
                server=server,
            )
        )
    if name == "sql_query":
        return render_sql(
            call_daemon(
                "/sql",
                params={**_range_params(a), "q": a.get("query"), "format": a.get("format")},
                server=server,
            ),
            max_len,
        )
    if name == "grafana_dashboards":
        return render_dashboards(
            call_daemon(
                "/dashboards",
                params={
                    "grafana": a.get("grafana"),
                    "query": a.get("query"),
                    "tag": a.get("tag"),
                    "folder_uid": a.get("folder_uid"),
                    "limit": a.get("limit"),
                },
                server=server,
            )
        )
    if name == "grafana_get_dashboard":
        return render_dashboard(
            call_daemon(
                "/dashboard",
                params={
                    "grafana": a.get("grafana"),
                    "uid": a.get("uid"),
                    "summary": "1" if a.get("summary") else None,
                },
                server=server,
            )
        )
    if name == "grafana_folders":
        return render_folders(
            call_daemon("/folders", params={"grafana": a.get("grafana")}, server=server)
        )
    if name == "grafana_alert_rules":
        return render_alert_rules(
            call_daemon(
                "/alert-rules",
                params={
                    "grafana": a.get("grafana"),
                    "folder_uid": a.get("folder_uid"),
                    "group": a.get("group"),
                    "query": a.get("query"),
                },
                server=server,
            )
        )
    if name == "grafana_alerts":
        return render_active_alerts(
            call_daemon(
                "/alerts",
                params={
                    "grafana": a.get("grafana"),
                    "active": "true" if a.get("active") is True else ("false" if a.get("active") is False else None),
                    "silenced": "true" if a.get("silenced") is True else ("false" if a.get("silenced") is False else None),
                    "inhibited": "true" if a.get("inhibited") is True else ("false" if a.get("inhibited") is False else None),
                    "filter": a.get("filter"),
                },
                server=server,
            )
        )
    if name == "grafana_silences":
        return render_silences(
            call_daemon(
                "/silences",
                params={"grafana": a.get("grafana"), "state": a.get("state")},
                server=server,
            )
        )
    if name == "grafana_annotations":
        tags = a.get("tags")
        tags_str = ",".join(tags) if isinstance(tags, list) else tags
        return render_annotations(
            call_daemon(
                "/annotations",
                params={
                    "grafana": a.get("grafana"),
                    "dashboard_uid": a.get("dashboard_uid"),
                    "tags": tags_str,
                    "since": a.get("since"),
                    "start": a.get("start"),
                    "end": a.get("end"),
                    "limit": a.get("limit"),
                },
                server=server,
            )
        )
    if name == "grafana_audit_log":
        return render_audit(
            call_daemon("/audit", params={"limit": a.get("limit")}, server=server)
        )

    # Writes & Previews
    if name == "grafana_create_annotation":
        return render_mutation(call_daemon("/l1/annotation", method="POST", body=a, server=server))
    if name == "grafana_create_silence":
        return render_mutation(call_daemon("/l1/silence", method="POST", body=a, server=server))
    if name == "grafana_expire_silence":
        return render_mutation(call_daemon("/l1/silence/expire", method="POST", body=a, server=server))
    if name == "grafana_create_folder":
        return render_mutation(call_daemon("/l2/folder", method="POST", body=a, server=server))
    if name == "grafana_dashboard_apply_preview":
        return render_preview(
            call_daemon("/l2/dashboard/apply/preview", method="POST", body=a, server=server)
        )
    if name == "grafana_dashboard_patch_preview":
        return render_preview(
            call_daemon("/l2/dashboard/patch/preview", method="POST", body=a, server=server)
        )
    if name == "grafana_dashboard_delete_preview":
        return render_preview(
            call_daemon("/l2/dashboard/delete/preview", method="POST", body=a, server=server)
        )
    if name == "grafana_alert_rule_apply_preview":
        return render_preview(
            call_daemon("/l3/alert-rule/apply/preview", method="POST", body=a, server=server)
        )
    if name == "grafana_alert_rule_patch_preview":
        return render_preview(
            call_daemon("/l3/alert-rule/patch/preview", method="POST", body=a, server=server)
        )
    if name == "grafana_alert_rule_delete_preview":
        return render_preview(
            call_daemon("/l3/alert-rule/delete/preview", method="POST", body=a, server=server)
        )
    if name == "grafana_commit":
        return render_mutation(call_daemon("/commit", method="POST", body=a, server=server))

    raise ClientError(f"unknown tool {name!r}")


def handle_rpc_message(msg: dict[str, Any], *, server: str | None = None) -> dict[str, Any] | None:
    mid = msg.get("id")
    method = msg.get("method")
    if mid is None or method is None:
        return None
    params = msg.get("params") or {}
    try:
        if method == "initialize":
            result: Any = {
                "protocolVersion": params.get("protocolVersion", "2025-06-18"),
                "capabilities": {"tools": {}},
                "serverInfo": {"name": "grafana-connector", "version": __version__},
                "instructions": MCP_INSTRUCTIONS,
            }
        elif method == "ping":
            result = {}
        elif method == "tools/list":
            result = {"tools": MCP_TOOLS}
        elif method == "tools/call":
            result = dispatch_tool(
                str(params.get("name") or ""),
                params.get("arguments") or {},
                server=server,
            )
        else:
            return {
                "jsonrpc": "2.0",
                "id": mid,
                "error": {"code": -32601, "message": f"method not found: {method}"},
            }
        return {"jsonrpc": "2.0", "id": mid, "result": result}
    except Exception as exc:
        return {
            "jsonrpc": "2.0",
            "id": mid,
            "error": {"code": -32603, "message": f"{type(exc).__name__}: {exc}"},
        }


def run_mcp(server: str | None = None) -> None:
    for raw in sys.stdin:
        raw = raw.strip()
        if not raw:
            continue
        try:
            msg = json.loads(raw)
        except ValueError:
            continue
        reply = handle_rpc_message(msg, server=server)
        if reply is not None:
            sys.stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            sys.stdout.flush()
