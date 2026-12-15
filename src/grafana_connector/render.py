"""Compact, AI-friendly text renderers for CLI and MCP responses."""

from __future__ import annotations

import json
from typing import Any

from grafana_connector.grafana_api import fmt_ts


def fmt_labels(d: dict[str, Any]) -> str:
    return "{" + ", ".join(f'{k}="{v}"' for k, v in sorted(d.items())) + "}"


def render_health(res: dict[str, Any]) -> str:
    out: list[str] = []
    proxy = res.get("proxy") or {}
    if proxy.get("connected"):
        pol = proxy.get("browser_policy") or {}
        mode = pol.get("accessMode") or "read_only"
        enabled = pol.get("enabled", True)
        state = "paused" if not enabled else mode
        extra = ""
        if enabled and mode == "selected_instances":
            wi = pol.get("writableInstances") or []
            extra = f" writable=[{', '.join(wi)}]"
        out.append(
            f"# daemon pid={res.get('daemon_pid')} v{res.get('version')} | "
            f"browser_proxy: connected mode={state}{extra}"
        )
    else:
        out.append(
            f"# daemon pid={res.get('daemon_pid')} v{res.get('version')} | "
            f"browser_proxy: DISCONNECTED (open Chrome with grafana-connector proxy extension)"
        )

    instances = res.get("instances") or []
    if not instances:
        if res.get("error"):
            out.append(f"FAIL: {res['error']}")
        else:
            out.append("FAIL: no Grafana instances configured")
        return "\n".join(out)

    default_name = res.get("default")
    for h in instances:
        tags: list[str] = []
        if h.get("name") == default_name:
            tags.append("default")
        if h.get("protected"):
            tags.append("PROTECTED")
        tag_str = f" ({', '.join(tags)})" if tags else ""
        mode_str = f" via {h['execution_mode']}" if h.get("execution_mode") else ""
        if h.get("ok"):
            out.append(f"ok: [{h['name']}{tag_str}] {h['grafana']} as {h.get('user')}{mode_str}")
        else:
            out.append(f"FAIL: [{h['name']}{tag_str}] {h['grafana']}: {h.get('error')}")
    return "\n".join(out)


def render_datasources(res: dict[str, Any]) -> str:
    dss = res.get("datasources") or []
    head = f"# grafana={res['grafana']}"
    if not dss:
        return f"{head}\n(no datasources of this type; try type=all)"
    lines = [head]
    for d in dss:
        dflt = " [default]" if d.get("isDefault") else ""
        lines.append(f"{d['name']}  type={d['type']}  uid={d['uid']}{dflt}")
    return "\n".join(lines)


def render_query(res: dict[str, Any], max_line_len: int = 0) -> str:
    out = [
        f"# grafana={res['grafana']} datasource={res['datasource']} "
        f"range=[{fmt_ts(res['start'])}, {fmt_ts(res['end'])}] direction={res['direction']}"
    ]
    if res["resultType"] == "streams":
        n = len(res["entries"])
        note = (
            f" (hit limit {res['limit']}, there may be more: narrow time range/filter or raise limit)"
            if n >= res["limit"]
            else ""
        )
        out.append(f"# {n} lines{note}")
        if res.get("common_labels"):
            out.append(f"# common labels: {fmt_labels(res['common_labels'])}")
        for e in res["entries"]:
            line = str(e["line"]).rstrip("\n")
            if max_line_len and len(line) > max_line_len:
                line = f"{line[:max_line_len]}...[+{len(line) - max_line_len} chars]"
            lab = f"{fmt_labels(e['labels'])} " if e.get("labels") else ""
            out.append(f"{fmt_ts(e['ts'])} {lab}{line}")
    else:
        out.append(f"# {res['resultType']}: {len(res['series'])} series")
        for s in res["series"]:
            out.append(fmt_labels(s["labels"]))
            for ts, v in s["values"]:
                out.append(f"  {fmt_ts(int(float(ts) * 1e9))}  {v}")
    return "\n".join(out)


def render_prom(res: dict[str, Any]) -> str:
    head = f"# grafana={res['grafana']} datasource={res['datasource']} "
    if res.get("instant"):
        out = [head + f"instant at {fmt_ts(res['end'])}", f"# {len(res['series'])} series"]
        for s in res["series"]:
            v = s["values"][-1][1] if s.get("values") else None
            out.append(f"{fmt_labels(s['labels'])}  {v}")
        return "\n".join(out)
    out = [
        head + f"range=[{fmt_ts(res['start'])}, {fmt_ts(res['end'])}] step={res['step']}s",
        f"# {len(res['series'])} series",
    ]
    for s in res["series"]:
        out.append(fmt_labels(s["labels"]))
        for ts, v in s["values"]:
            out.append(f"  {fmt_ts(int(ts * 1e9))}  {v}")
    return "\n".join(out)


def render_sql(res: dict[str, Any], max_line_len: int = 0) -> str:
    out = [
        f"# grafana={res['grafana']} datasource={res['datasource']} "
        f"range=[{fmt_ts(res['start'])}, {fmt_ts(res['end'])}]"
    ]
    tables = res.get("tables") or []
    if not tables:
        out.append("# 0 tables")
        return "\n".join(out)
    for ti, t in enumerate(tables):
        cols = t.get("columns") or []
        rows = t.get("rows") or []
        col_names = [c["name"] for c in cols]
        col_types = [c.get("type") or "" for c in cols]
        prefix = f"table[{ti}] " if len(tables) > 1 else ""
        out.append(f"# {prefix}{len(rows)} rows")
        if col_names:
            out.append("\t".join(col_names))
        for row in rows:
            cells = []
            for v, ct in zip(row, col_types):
                if v is None:
                    s = ""
                elif ct == "time" and isinstance(v, (int, float)):
                    s = fmt_ts(int(v * 1e6))
                else:
                    s = str(v).replace("\n", "\\n").replace("\t", " ")
                cells.append(s)
            line = "\t".join(cells)
            if max_line_len and len(line) > max_line_len:
                line = f"{line[:max_line_len]}...[+{len(line) - max_line_len} chars]"
            out.append(line)
    return "\n".join(out)


def render_dashboards(res: dict[str, Any]) -> str:
    items = res.get("dashboards") or []
    out = [f"# grafana={res['grafana']} ({len(items)} dashboards)"]
    if not items:
        out.append("(no dashboards found)")
        return "\n".join(out)
    for d in items:
        folder = f"  folder={d['folderTitle']}({d['folderUid']})" if d.get("folderTitle") else ""
        tags = f"  tags={','.join(d['tags'])}" if d.get("tags") else ""
        out.append(f"{d['uid']}  {d['title']}{folder}{tags}")
    return "\n".join(out)


def render_dashboard(res: dict[str, Any]) -> str:
    meta = res.get("meta") or {}
    dash = res.get("dashboard") or {}
    header = (
        f"# grafana={res['grafana']} uid={dash.get('uid') or res.get('uid')} "
        f"title={dash.get('title')!r} folder={meta.get('folderTitle') or '(general)'} "
        f"(folderUid={meta.get('folderUid') or ''})"
    )
    if res.get("summary_only"):
        panels = res.get("panels") or []
        out = [header, f"# {len(panels)} panels"]
        for p in panels:
            out.append(
                f"  - id={p.get('id')} type={p.get('type')} title={p.get('title')!r} "
                f"ds={p.get('datasource') or ''}"
            )
            for t in p.get("targets") or []:
                expr = t.get("expr") or t.get("rawSql") or t.get("query") or ""
                if expr:
                    out.append(f"      [{t.get('refId', '?')}] {str(expr).strip()[:300]}")
        return "\n".join(out)
    return f"{header}\n{json.dumps(dash, indent=2, ensure_ascii=False)}"


def render_folders(res: dict[str, Any]) -> str:
    items = res.get("folders") or []
    out = [f"# grafana={res['grafana']} ({len(items)} folders)"]
    if not items:
        out.append("(no folders)")
        return "\n".join(out)
    for f in items:
        out.append(f"{f.get('uid')}  {f.get('title')}")
    return "\n".join(out)


def render_alert_rules(res: dict[str, Any]) -> str:
    rules = res.get("alert_rules") or []
    out = [f"# grafana={res['grafana']} ({len(rules)} alert rules)"]
    if not rules:
        out.append("(no alert rules)")
        return "\n".join(out)
    for r in rules:
        paused = " [PAUSED]" if r.get("isPaused") else ""
        out.append(
            f"{r.get('uid')}  {r.get('title')}{paused}  "
            f"group={r.get('ruleGroup')}  folderUid={r.get('folderUID')}  for={r.get('for') or '0s'}"
        )
    return "\n".join(out)


def render_active_alerts(res: dict[str, Any]) -> str:
    alerts = res.get("alerts") or []
    out = [f"# grafana={res['grafana']} ({len(alerts)} alerts)"]
    if not alerts:
        out.append("(no active alerts)")
        return "\n".join(out)
    for a in alerts:
        st = (a.get("status") or {}).get("state") or "unknown"
        labels = a.get("labels") or {}
        name = labels.get("alertname") or "(unnamed)"
        summary = (a.get("annotations") or {}).get("summary") or ""
        out.append(f"[{st}] {name} {fmt_labels(labels)}" + (f" — {summary}" if summary else ""))
    return "\n".join(out)


def render_silences(res: dict[str, Any]) -> str:
    silences = res.get("silences") or []
    out = [f"# grafana={res['grafana']} ({len(silences)} silences)"]
    if not silences:
        out.append("(no silences)")
        return "\n".join(out)
    for s in silences:
        st = (s.get("status") or {}).get("state") or "unknown"
        matchers = ", ".join(
            f"{m.get('name')}{'!=' if not m.get('isEqual', True) else ('=~' if m.get('isRegex') else '=')}{m.get('value')}"
            for m in (s.get("matchers") or [])
        )
        out.append(
            f"{s.get('id')}  [{st}]  {s.get('startsAt')} -> {s.get('endsAt')}  "
            f"matchers=[{matchers}]  by={s.get('createdBy') or '?'}  comment={s.get('comment')!r}"
        )
    return "\n".join(out)


def render_annotations(res: dict[str, Any]) -> str:
    items = res.get("annotations") or []
    out = [f"# grafana={res['grafana']} ({len(items)} annotations)"]
    if not items:
        out.append("(no annotations)")
        return "\n".join(out)
    for a in items:
        ts_ms = a.get("time")
        ts_str = fmt_ts(int(ts_ms * 1e6)) if isinstance(ts_ms, (int, float)) else ""
        tags = f" tags={','.join(a['tags'])}" if a.get("tags") else ""
        dash = f" dashboardId={a['dashboardId']}" if a.get("dashboardId") else ""
        out.append(f"#{a.get('id')} {ts_str}{dash}{tags}  {a.get('text') or ''}")
    return "\n".join(out)


def render_audit(res: dict[str, Any]) -> str:
    entries = res.get("entries") or []
    if not entries:
        return "(no audit entries yet)"
    out = [f"# {len(entries)} recent audit entries"]
    for e in entries:
        st = "OK" if e.get("ok") else "ERR"
        detail = e.get("summary") or e.get("error") or ""
        out.append(
            f"{e.get('ts')} [{st}] [{e.get('tier')}] {e.get('action')} "
            f"instance={e.get('instance')} target={e.get('target')} — {detail}"
        )
    return "\n".join(out)


def render_preview(res: dict[str, Any]) -> str:
    out = [
        f"CONFIRMATION REQUIRED [{res.get('tier')}] {res.get('action')}",
        f"instance:      {res.get('instance')}",
        f"target:        {res.get('target')}",
        f"summary:       {res.get('summary')}",
        f"confirm_token: {res.get('confirm_token')}  (valid {res.get('expires_in_seconds')}s, single-use)",
        f"sha256:        {res.get('sha256')}",
        "",
        "--- DIFF / PREVIEW ---",
        str(res.get("diff") or "(no diff)"),
        "",
        "Show this preview to the user and get explicit confirmation before calling commit.",
    ]
    return "\n".join(out)


def render_mutation(res: dict[str, Any]) -> str:
    if res.get("requires_confirmation"):
        return render_preview(res)
    out = [
        f"ok: [{res.get('tier')}] {res.get('action')} on grafana={res.get('instance')} "
        f"target={res.get('target')}",
        f"summary: {res.get('summary')}",
    ]
    if res.get("result"):
        out.append(json.dumps(res["result"], ensure_ascii=False, indent=2))
    return "\n".join(out)


def render_by_kind(kind: str, res: dict[str, Any], max_line_len: int = 0) -> str:
    if kind in ("health", "reload"):
        return render_health(res)
    if kind == "ds":
        return render_datasources(res)
    if kind == "labels":
        return "\n".join(res.get("labels") or []) or "(no labels)"
    if kind == "values":
        return "\n".join(res.get("values") or []) or "(no values)"
    if kind == "series":
        return "\n".join(fmt_labels(s) for s in (res.get("series") or [])) or "(no series)"
    if kind == "query":
        return render_query(res, max_line_len)
    if kind == "prom":
        return render_prom(res)
    if kind == "sql":
        return render_sql(res, max_line_len)
    if kind == "dashboards":
        return render_dashboards(res)
    if kind == "dashboard":
        return render_dashboard(res)
    if kind == "folders":
        return render_folders(res)
    if kind == "alert_rules":
        return render_alert_rules(res)
    if kind == "alerts":
        return render_active_alerts(res)
    if kind == "silences":
        return render_silences(res)
    if kind == "annotations":
        return render_annotations(res)
    if kind == "audit":
        return render_audit(res)
    if kind == "preview":
        return render_preview(res)
    if kind == "mutation":
        return render_mutation(res)
    return json.dumps(res, ensure_ascii=False, indent=2)
