"""CLI entry point for grafana-connector (config, server lifecycle, observability reads, L1/L2/L3 writes)."""

from __future__ import annotations

import argparse
import json
import sys
import urllib.parse
from dataclasses import replace
from pathlib import Path
from typing import Any

from grafana_connector.client import (
    call_daemon,
    daemon_logs,
    daemon_status,
    restart_daemon,
    stop_daemon,
)
from grafana_connector.config import (
    DEFAULT_PORT,
    DEFAULT_PROTECTED_INSTANCES,
    GrafanaInstanceConfig,
    config_file,
    default_server_url,
    env,
    load_config,
    normalize_url,
    purge_legacy_credentials,
    save_config,
    validate_instance_name,
)
from grafana_connector.daemon import run_daemon
from grafana_connector.errors import BadRequest, ClientError
from grafana_connector.grafana_api import DEFAULT_LIMIT
from grafana_connector.mcp_server import run_mcp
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


def _print_result(res: dict[str, Any], renderer, as_json: bool) -> None:
    if as_json:
        print(json.dumps(res, ensure_ascii=False, indent=2))
    else:
        print(renderer(res))


def _read_file_or_stdin(path_arg: str) -> str:
    if path_arg == "-":
        return sys.stdin.read()
    return Path(path_arg).read_text(encoding="utf-8")


def _parse_matcher_arg(spec: str) -> dict[str, Any]:
    for op, is_equal, is_regex in (("=~", True, True), ("!~", False, True), ("!=", False, False), ("=", True, False)):
        if op in spec:
            k, v = spec.split(op, 1)
            k = k.strip()
            if not k:
                break
            return {"name": k, "value": v, "isEqual": is_equal, "isRegex": is_regex}
    raise BadRequest(f"bad matcher {spec!r}; expected key=val, key!=val, key=~regex, or key!~regex")


def _cmd_config(args: argparse.Namespace) -> None:
    cfg = load_config()
    action = args.action or "show"
    imap = cfg.instance_map()
    changed: str | None = None

    if action == "add":
        if not args.arg1 or not args.arg2:
            sys.exit("usage: grafana-connector config add <name> <url> [--default]")
        name = validate_instance_name(args.arg1)
        url = normalize_url(args.arg2)
        imap[name] = GrafanaInstanceConfig(name=name, url=url)
        default = name if (args.default or len(imap) == 1) else cfg.default
        cfg = replace(cfg, instances=tuple(imap.values()), default=default)
        changed = f"added {name} = {url}"
    elif action == "remove":
        if not args.arg1:
            sys.exit("usage: grafana-connector config remove <name>")
        name = args.arg1
        if name not in imap:
            sys.exit(f"error: no instance {name!r}; configured: {', '.join(imap) or '(none)'}")
        del imap[name]
        default = None if cfg.default == name else cfg.default
        writable = (
            tuple(w for w in cfg.writable_instances if w != name)
            if cfg.writable_instances is not None
            else None
        )
        cfg = replace(cfg, instances=tuple(imap.values()), default=default, writable_instances=writable)
        changed = f"removed {name}"
    elif action == "default":
        if not args.arg1:
            sys.exit("usage: grafana-connector config default <name>")
        name = args.arg1
        if name not in imap:
            sys.exit(f"error: no instance {name!r}; configured: {', '.join(imap) or '(none)'}")
        cfg = replace(cfg, default=name)
        changed = f"default = {name}"
    elif action == "set-protected-instances":
        vals = [v.strip() for v in ([args.arg1, args.arg2] + list(args.extra or [])) if v and v.strip()]
        patterns = tuple(vals) if vals else DEFAULT_PROTECTED_INSTANCES
        cfg = replace(cfg, protected_instances=patterns)
        changed = f"protected_instances = {list(patterns)}"
    elif action == "add-writable-instance":
        vals = [v.strip() for v in ([args.arg1, args.arg2] + list(args.extra or [])) if v and v.strip()]
        if not vals:
            sys.exit("usage: grafana-connector config add-writable-instance <name> [<name> ...]")
        invalid = [v for v in vals if v not in imap]
        if invalid:
            sys.exit(
                f"error: instance(s) not configured: {', '.join(invalid)} "
                f"(configured: {', '.join(imap) or '(none)'})"
            )
        merged = tuple(dict.fromkeys(list(cfg.writable_instances or ()) + vals))
        cfg = replace(cfg, writable_instances=merged)
        changed = f"writable_instances = {list(merged)}"
    elif action == "remove-writable-instance":
        vals = [v.strip() for v in ([args.arg1, args.arg2] + list(args.extra or [])) if v and v.strip()]
        if not vals:
            sys.exit("usage: grafana-connector config remove-writable-instance <name> [<name> ...]")
        if cfg.writable_instances is None:
            sys.exit("error: writable_instances is not set (currently unrestricted locally)")
        rm_set = set(vals)
        remaining = tuple(x for x in cfg.writable_instances if x not in rm_set)
        cfg = replace(cfg, writable_instances=remaining)
        changed = f"writable_instances = {list(remaining)}"
    elif action == "clear-writable-instances":
        cfg = replace(cfg, writable_instances=None)
        changed = "cleared writable_instances local restriction"
    elif action == "set-read-only":
        if not args.arg1:
            sys.exit("usage: grafana-connector config set-read-only <true|false>")
        flag = args.arg1.strip().lower() in ("1", "true", "yes", "on")
        cfg = replace(cfg, read_only=flag)
        changed = f"read_only = {flag}"

    if changed:
        path = save_config(cfg)
        print(f"{changed} (wrote {path}; running daemon picks this up automatically)")
        cfg = load_config()

    removed = purge_legacy_credentials()
    if removed:
        print(f"purged legacy credential file(s): {', '.join(str(p) for p in removed)}")

    eff_default = cfg.effective_default()
    print(f"config file: {config_file()}")
    print("auth mode:   browser_proxy (zero local credentials)")
    print(f"read_only:   {cfg.read_only}")
    print(f"protected:   {list(cfg.protected_instances)}")
    print(
        f"writable:    {list(cfg.writable_instances) if cfg.writable_instances is not None else '(unrestricted locally; browser policy still defaults to read-only)'}"
    )
    if not cfg.instances:
        print("instances:   (none; add one with: config add main https://grafana.example.com --default)")
    else:
        print("instances:")
        for inst in cfg.instances:
            tags: list[str] = []
            if inst.name == eff_default:
                tags.append("default")
            if cfg.is_instance_protected(inst.name):
                tags.append("PROTECTED")
            mark = f" ({', '.join(tags)})" if tags else ""
            print(f"  - {inst.name}{mark}: {inst.url}")
    env_url = env("GRAFANA_URL")
    if env_url:
        print(f"GRAFANA_CONNECTOR_GRAFANA_URL override: {env_url}")


def _cmd_server(args: argparse.Namespace) -> None:
    if args.action == "status":
        st = daemon_status(args.server)
        if args.json:
            print(json.dumps(st, ensure_ascii=False, indent=2))
            return
        if st["running"]:
            stale_str = " [STALE - restart recommended]" if st["stale"] else " [up-to-date]"
            print(
                f"running: {st['server']} pid={st['pid']} v{st['version']} "
                f"fp={st['fingerprint']}{stale_str}\nlog: {st['log_file']}"
            )
        else:
            print(f"stopped: {st['server']} (local fp={st['local_fingerprint']})\nlog: {st['log_file']}")
    elif args.action == "stop":
        res = stop_daemon(args.server)
        print(json.dumps(res, ensure_ascii=False) if args.json else (
            f"stopped daemon (pid={res.get('pid')})" if res.get("stopped") else res.get("detail")
        ))
    elif args.action == "restart":
        st = restart_daemon(args.server)
        print(json.dumps(st, ensure_ascii=False, indent=2) if args.json else (
            f"restarted: {st['server']} pid={st.get('pid')} v{st.get('version')} fp={st.get('fingerprint')}"
        ))
    elif args.action == "logs":
        print(daemon_logs(lines=args.lines))


def build_parser() -> argparse.ArgumentParser:
    dflt_server = default_server_url()
    ap = argparse.ArgumentParser(
        prog="grafana-connector",
        description="Query and safely manage Grafana instances (Loki, PromQL, read-only SQL, Dashboards, Alerts) via zero-credential Chrome proxy.",
    )
    ap.add_argument("--server", default=dflt_server, help=f"local daemon address (default {dflt_server})")
    ap.add_argument("--grafana", help="Grafana instance name / URL (reads default to configured default)")
    ap.add_argument("--json", action="store_true", help="print raw JSON output")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add_sp(name: str, **kw: Any) -> argparse.ArgumentParser:
        p = sub.add_parser(name, **kw)
        p.add_argument("--grafana", default=argparse.SUPPRESS, help="Grafana instance name / URL")
        p.add_argument("--json", action="store_true", default=argparse.SUPPRESS, help="print raw JSON output")
        return p

    def add_range(p: argparse.ArgumentParser) -> None:
        p.add_argument("--ds", help="datasource name, uid, or unique prefix (required)")
        p.add_argument("--since", help="look-back window, e.g. 30m / 2h / 1d (default 1h)")
        p.add_argument("--start", help="range start (relative, ISO time, or unix ts)")
        p.add_argument("--end", help="range end (default now)")

    # Daemon & MCP & Config
    sp_serve = sub.add_parser("serve", help="run the local HTTP + WebSocket daemon")
    sp_serve.add_argument("--port", type=int, default=urllib.parse.urlparse(dflt_server).port or DEFAULT_PORT)
    sp_serve.add_argument("--grafana-url", help="override/add instance 'default' URL")

    sub.add_parser("mcp", help="run as a stdio MCP server")

    sp_srv = sub.add_parser("server", help="manage local daemon lifecycle (status / restart / stop / logs)")
    sp_srv.add_argument("action", choices=["status", "restart", "stop", "logs"])
    sp_srv.add_argument("--lines", type=int, default=50, help="number of log lines (for logs)")

    sp_cfg = sub.add_parser("config", help="show or edit Grafana instances and local guardrails")
    sp_cfg.add_argument(
        "action",
        nargs="?",
        choices=[
            "show",
            "add",
            "remove",
            "default",
            "set-protected-instances",
            "add-writable-instance",
            "remove-writable-instance",
            "clear-writable-instances",
            "set-read-only",
        ],
        default="show",
    )
    sp_cfg.add_argument("arg1", nargs="?")
    sp_cfg.add_argument("arg2", nargs="?")
    sp_cfg.add_argument("extra", nargs="*")
    sp_cfg.add_argument("--default", action="store_true", help="with add: make it the default instance")

    # Core Read commands
    add_sp("health", help="check local daemon, browser proxy, and Grafana instance login status")
    add_sp("reload", help="reload config, clear datasource cache, and re-check health")

    p_ds = add_sp("ds", help="list datasources (Loki by default)")
    p_ds.add_argument("--type", help="loki (default), prometheus, all, or comma-separated plugin types")

    add_range(add_sp("labels", help="list Loki label names"))

    p_val = add_sp("values", help="list values of a Loki label")
    p_val.add_argument("name")
    p_val.add_argument("--query", help="optional stream selector")
    add_range(p_val)

    p_ser = add_sp("series", help="list Loki streams matching a selector")
    p_ser.add_argument("match")
    add_range(p_ser)

    p_q = add_sp("query", help="run a LogQL query")
    p_q.add_argument("query")
    p_q.add_argument("--limit", type=int, default=DEFAULT_LIMIT)
    p_q.add_argument("--asc", action="store_true", help="oldest first (direction=forward)")
    p_q.add_argument("--step", help="step for metric queries, e.g. 1m")
    p_q.add_argument("--max-line-len", type=int, default=0, help="truncate long lines (0 = no limit)")
    add_range(p_q)

    p_prom = add_sp("prom", help="run a PromQL query on a Prometheus-type datasource")
    p_prom.add_argument("query")
    p_prom.add_argument("--instant", action="store_true", help="instant query at --end")
    p_prom.add_argument("--step", help="range query step, e.g. 1m")
    add_range(p_prom)

    p_sql = add_sp("sql", help="run a strictly read-only SQL query")
    p_sql.add_argument("query")
    p_sql.add_argument("--format", default="table", help="table (default) or time_series")
    p_sql.add_argument("--max-line-len", type=int, default=0, help="truncate long rows (0 = no limit)")
    add_range(p_sql)

    # New Read commands
    p_dbs = add_sp("dashboards", help="search dashboards")
    p_dbs.add_argument("--query", help="title search query")
    p_dbs.add_argument("--tag", help="tag filter")
    p_dbs.add_argument("--folder-uid", help="folder UID filter")
    p_dbs.add_argument("--limit", type=int, default=50)

    p_db = add_sp("dashboard", help="get a dashboard by UID")
    p_db.add_argument("uid")
    p_db.add_argument("--summary", action="store_true", help="show compact panel & query summary")

    add_sp("folders", help="list folders")

    p_ar = add_sp("alert-rules", help="list Unified Alerting rules")
    p_ar.add_argument("--folder-uid")
    p_ar.add_argument("--group")
    p_ar.add_argument("--query")

    p_al = add_sp("alerts", help="list active Alertmanager alerts")
    p_al.add_argument("--filter", help="comma-separated label matcher filters")
    p_al.add_argument("--silenced", action="store_true", default=None)

    p_sil = add_sp("silences", help="list Alertmanager silences")
    p_sil.add_argument("--state", help="filter by state: active, pending, expired")

    p_ann = add_sp("annotations", help="list annotations")
    p_ann.add_argument("--dashboard-uid")
    p_ann.add_argument("--tags", help="comma-separated tags")
    p_ann.add_argument("--since")
    p_ann.add_argument("--start")
    p_ann.add_argument("--end")
    p_ann.add_argument("--limit", type=int, default=50)

    p_aud = add_sp("audit", help="show recent local write audit log entries")
    p_aud.add_argument("--limit", type=int, default=30)

    # L1 Writes
    p_ca = add_sp("create-annotation", help="[L1] create an annotation")
    p_ca.add_argument("text")
    p_ca.add_argument("--tags", help="comma-separated tags")
    p_ca.add_argument("--dashboard-uid")
    p_ca.add_argument("--panel-id", type=int)
    p_ca.add_argument("--time")
    p_ca.add_argument("--time-end")

    p_cs = add_sp("create-silence", help="[L1] create an Alertmanager silence")
    p_cs.add_argument("--matcher", action="append", required=True, help="matcher e.g. alertname=HighCPU (repeatable)")
    p_cs.add_argument("--comment", required=True)
    p_cs.add_argument("--duration", default="1h", help="e.g. 30m, 2h (default 1h)")
    p_cs.add_argument("--starts-at")
    p_cs.add_argument("--ends-at")
    p_cs.add_argument("--created-by")

    p_es = add_sp("expire-silence", help="[L1] expire a silence by ID")
    p_es.add_argument("silence_id")

    # L2 Writes
    p_cf = add_sp("create-folder", help="[L2] create a folder")
    p_cf.add_argument("title")
    p_cf.add_argument("--uid")

    p_dap = add_sp("dashboard-apply-preview", help="[L2 Phase 1] preview creating/replacing a dashboard")
    p_dap.add_argument("-f", "--file", required=True, help="JSON file path or '-' for stdin")
    p_dap.add_argument("--folder-uid")
    p_dap.add_argument("--message")

    p_dpp = add_sp("dashboard-patch-preview", help="[L2 Phase 1] preview RFC 7396 JSON Merge Patch on a dashboard")
    p_dpp.add_argument("uid")
    p_dpp.add_argument("--patch", help="inline JSON patch")
    p_dpp.add_argument("-f", "--file", help="JSON patch file or '-' for stdin")
    p_dpp.add_argument("--folder-uid")
    p_dpp.add_argument("--message")

    p_ddp = add_sp("dashboard-delete-preview", help="[L2 Phase 1] preview deleting a dashboard")
    p_ddp.add_argument("uid")

    # L3 Writes
    p_aap = add_sp("alert-rule-apply-preview", help="[L3 Phase 1] preview creating/updating an alert rule")
    p_aap.add_argument("-f", "--file", required=True, help="JSON file path or '-' for stdin")
    p_aap.add_argument("--uid")

    p_app = add_sp("alert-rule-patch-preview", help="[L3 Phase 1] preview RFC 7396 JSON Merge Patch on an alert rule")
    p_app.add_argument("uid")
    p_app.add_argument("--patch", help="inline JSON patch")
    p_app.add_argument("-f", "--file", help="JSON patch file or '-' for stdin")

    p_adp = add_sp("alert-rule-delete-preview", help="[L3 Phase 1] preview deleting an alert rule")
    p_adp.add_argument("uid")

    # Shared Commit
    p_com = add_sp("commit", help="[Phase 2] commit a previewed change using its confirm_token")
    p_com.add_argument("confirm_token")

    return ap


def main(argv: list[str] | None = None) -> None:
    ap = build_parser()
    args = ap.parse_args(argv)

    if args.cmd == "serve":
        run_daemon(port=args.port, url_override=args.grafana_url)
        return
    if args.cmd == "mcp":
        run_mcp(server=args.server)
        return
    if args.cmd == "config":
        try:
            _cmd_config(args)
        except BadRequest as exc:
            sys.exit(f"error: {exc}")
        return
    if args.cmd == "server":
        try:
            _cmd_server(args)
        except ClientError as exc:
            sys.exit(f"error: {exc}")
        return

    as_json = bool(getattr(args, "json", False))
    grafana = getattr(args, "grafana", None)
    server = args.server

    try:
        if args.cmd == "health":
            _print_result(call_daemon("/health", params={"grafana": grafana}, server=server), render_health, as_json)
        elif args.cmd == "reload":
            _print_result(
                call_daemon("/reload", params={"grafana": grafana}, method="POST", server=server),
                render_health,
                as_json,
            )
        elif args.cmd == "ds":
            _print_result(
                call_daemon("/datasources", params={"grafana": grafana, "type": args.type}, server=server),
                render_datasources,
                as_json,
            )
        elif args.cmd == "labels":
            _print_result(
                call_daemon(
                    "/labels",
                    params={"grafana": grafana, "ds": args.ds, "since": args.since, "start": args.start, "end": args.end},
                    server=server,
                ),
                lambda r: render_by_kind("labels", r),
                as_json,
            )
        elif args.cmd == "values":
            _print_result(
                call_daemon(
                    "/label_values",
                    params={
                        "grafana": grafana,
                        "ds": args.ds,
                        "since": args.since,
                        "start": args.start,
                        "end": args.end,
                        "name": args.name,
                        "query": args.query,
                    },
                    server=server,
                ),
                lambda r: render_by_kind("values", r),
                as_json,
            )
        elif args.cmd == "series":
            _print_result(
                call_daemon(
                    "/series",
                    params={
                        "grafana": grafana,
                        "ds": args.ds,
                        "since": args.since,
                        "start": args.start,
                        "end": args.end,
                        "match": args.match,
                    },
                    server=server,
                ),
                lambda r: render_by_kind("series", r),
                as_json,
            )
        elif args.cmd == "query":
            _print_result(
                call_daemon(
                    "/query",
                    params={
                        "grafana": grafana,
                        "ds": args.ds,
                        "since": args.since,
                        "start": args.start,
                        "end": args.end,
                        "q": args.query,
                        "limit": args.limit,
                        "direction": "forward" if args.asc else "backward",
                        "step": args.step,
                    },
                    server=server,
                ),
                lambda r: render_query(r, args.max_line_len),
                as_json,
            )
        elif args.cmd == "prom":
            _print_result(
                call_daemon(
                    "/prom",
                    params={
                        "grafana": grafana,
                        "ds": args.ds,
                        "since": args.since,
                        "start": args.start,
                        "end": args.end,
                        "q": args.query,
                        "instant": "1" if args.instant else None,
                        "step": args.step,
                    },
                    server=server,
                ),
                render_prom,
                as_json,
            )
        elif args.cmd == "sql":
            _print_result(
                call_daemon(
                    "/sql",
                    params={
                        "grafana": grafana,
                        "ds": args.ds,
                        "since": args.since,
                        "start": args.start,
                        "end": args.end,
                        "q": args.query,
                        "format": args.format,
                    },
                    server=server,
                ),
                lambda r: render_sql(r, args.max_line_len),
                as_json,
            )
        elif args.cmd == "dashboards":
            _print_result(
                call_daemon(
                    "/dashboards",
                    params={
                        "grafana": grafana,
                        "query": args.query,
                        "tag": args.tag,
                        "folder_uid": args.folder_uid,
                        "limit": args.limit,
                    },
                    server=server,
                ),
                render_dashboards,
                as_json,
            )
        elif args.cmd == "dashboard":
            _print_result(
                call_daemon(
                    "/dashboard",
                    params={"grafana": grafana, "uid": args.uid, "summary": "1" if args.summary else None},
                    server=server,
                ),
                render_dashboard,
                as_json,
            )
        elif args.cmd == "folders":
            _print_result(
                call_daemon("/folders", params={"grafana": grafana}, server=server),
                render_folders,
                as_json,
            )
        elif args.cmd == "alert-rules":
            _print_result(
                call_daemon(
                    "/alert-rules",
                    params={"grafana": grafana, "folder_uid": args.folder_uid, "group": args.group, "query": args.query},
                    server=server,
                ),
                render_alert_rules,
                as_json,
            )
        elif args.cmd == "alerts":
            _print_result(
                call_daemon(
                    "/alerts",
                    params={
                        "grafana": grafana,
                        "filter": args.filter,
                        "silenced": "true" if args.silenced else None,
                    },
                    server=server,
                ),
                render_active_alerts,
                as_json,
            )
        elif args.cmd == "silences":
            _print_result(
                call_daemon("/silences", params={"grafana": grafana, "state": args.state}, server=server),
                render_silences,
                as_json,
            )
        elif args.cmd == "annotations":
            _print_result(
                call_daemon(
                    "/annotations",
                    params={
                        "grafana": grafana,
                        "dashboard_uid": args.dashboard_uid,
                        "tags": args.tags,
                        "since": args.since,
                        "start": args.start,
                        "end": args.end,
                        "limit": args.limit,
                    },
                    server=server,
                ),
                render_annotations,
                as_json,
            )
        elif args.cmd == "audit":
            _print_result(
                call_daemon("/audit", params={"limit": args.limit}, server=server),
                render_audit,
                as_json,
            )
        elif args.cmd == "create-annotation":
            body: dict[str, Any] = {"grafana": grafana, "text": args.text}
            if args.tags:
                body["tags"] = [t.strip() for t in args.tags.split(",") if t.strip()]
            if args.dashboard_uid:
                body["dashboard_uid"] = args.dashboard_uid
            if args.panel_id is not None:
                body["panel_id"] = args.panel_id
            if args.time:
                body["time"] = args.time
            if args.time_end:
                body["time_end"] = args.time_end
            _print_result(
                call_daemon("/l1/annotation", method="POST", body=body, server=server),
                render_mutation,
                as_json,
            )
        elif args.cmd == "create-silence":
            matchers = [_parse_matcher_arg(m) for m in args.matcher]
            body = {
                "grafana": grafana,
                "matchers": matchers,
                "comment": args.comment,
                "duration": args.duration,
                "starts_at": args.starts_at,
                "ends_at": args.ends_at,
                "created_by": args.created_by,
            }
            _print_result(
                call_daemon("/l1/silence", method="POST", body=body, server=server),
                render_mutation,
                as_json,
            )
        elif args.cmd == "expire-silence":
            _print_result(
                call_daemon(
                    "/l1/silence/expire",
                    method="POST",
                    body={"grafana": grafana, "silence_id": args.silence_id},
                    server=server,
                ),
                render_mutation,
                as_json,
            )
        elif args.cmd == "create-folder":
            _print_result(
                call_daemon(
                    "/l2/folder",
                    method="POST",
                    body={"grafana": grafana, "title": args.title, "uid": args.uid},
                    server=server,
                ),
                render_mutation,
                as_json,
            )
        elif args.cmd == "dashboard-apply-preview":
            raw = _read_file_or_stdin(args.file)
            _print_result(
                call_daemon(
                    "/l2/dashboard/apply/preview",
                    method="POST",
                    body={
                        "grafana": grafana,
                        "dashboard": raw,
                        "folder_uid": args.folder_uid,
                        "message": args.message,
                    },
                    server=server,
                ),
                render_preview,
                as_json,
            )
        elif args.cmd == "dashboard-patch-preview":
            patch_raw = _read_file_or_stdin(args.file) if args.file else args.patch
            if not patch_raw:
                raise BadRequest("either --patch or --file is required")
            _print_result(
                call_daemon(
                    "/l2/dashboard/patch/preview",
                    method="POST",
                    body={
                        "grafana": grafana,
                        "uid": args.uid,
                        "patch": patch_raw,
                        "folder_uid": args.folder_uid,
                        "message": args.message,
                    },
                    server=server,
                ),
                render_preview,
                as_json,
            )
        elif args.cmd == "dashboard-delete-preview":
            _print_result(
                call_daemon(
                    "/l2/dashboard/delete/preview",
                    method="POST",
                    body={"grafana": grafana, "uid": args.uid},
                    server=server,
                ),
                render_preview,
                as_json,
            )
        elif args.cmd == "alert-rule-apply-preview":
            raw = _read_file_or_stdin(args.file)
            _print_result(
                call_daemon(
                    "/l3/alert-rule/apply/preview",
                    method="POST",
                    body={"grafana": grafana, "rule": raw, "uid": args.uid},
                    server=server,
                ),
                render_preview,
                as_json,
            )
        elif args.cmd == "alert-rule-patch-preview":
            patch_raw = _read_file_or_stdin(args.file) if args.file else args.patch
            if not patch_raw:
                raise BadRequest("either --patch or --file is required")
            _print_result(
                call_daemon(
                    "/l3/alert-rule/patch/preview",
                    method="POST",
                    body={"grafana": grafana, "uid": args.uid, "patch": patch_raw},
                    server=server,
                ),
                render_preview,
                as_json,
            )
        elif args.cmd == "alert-rule-delete-preview":
            _print_result(
                call_daemon(
                    "/l3/alert-rule/delete/preview",
                    method="POST",
                    body={"grafana": grafana, "uid": args.uid},
                    server=server,
                ),
                render_preview,
                as_json,
            )
        elif args.cmd == "commit":
            _print_result(
                call_daemon(
                    "/commit",
                    method="POST",
                    body={"confirm_token": args.confirm_token},
                    server=server,
                ),
                render_mutation,
                as_json,
            )
    except (ClientError, BadRequest, OSError) as exc:
        sys.exit(f"error: {exc}")
