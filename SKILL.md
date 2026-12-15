---
name: grafana-connector
description: Query, troubleshoot, and safely manage one or more Grafana instances (Loki logs, PromQL metrics, strictly read-only SQL, Dashboards, Folders, Unified Alerting, Annotations, and guarded L1/L2/L3 writes) via the local grafana-connector daemon and zero-credential Chrome proxy extension using MCP tools or CLI. Use whenever the user asks to check or debug service logs/metrics/SQL in Grafana, inspect dashboards or alerts, create annotations/silences, or safely update Grafana dashboards or alert rules.
---

# Grafana Observability & Guarded Management

All Grafana calls go through the local `grafana-connector` daemon (`127.0.0.1:7788`) over a reverse WebSocket to the **Chrome zero-trust proxy extension**. **Zero browser cookies or tokens are ever stored on local disk**, and you must never ask the user to paste cookies or tokens into chat. The daemon auto-starts on demand and transparently restarts when source code changes.

## Invocation (Equivalent Capabilities)

- **MCP tools (preferred)**: If `grafana` MCP tools are available (`grafana_health`, `grafana_datasources`, `loki_*`, `prom_query`, `sql_query`, `grafana_dashboards`, `grafana_get_dashboard`, `grafana_folders`, `grafana_alert_rules`, `grafana_alerts`, `grafana_silences`, `grafana_annotations`, `grafana_create_*`, `grafana_dashboard_*_preview`, `grafana_alert_rule_*_preview`, `grafana_commit`), use them directly. Inside network-sandboxed shells (e.g. Codex), MCP is required.
- **CLI**: `<skill-dir>/scripts/grafana_connector.py` (use the full absolute path; do not wrap in a shell variable).

```bash
<skill-dir>/scripts/grafana_connector.py health   # or MCP grafana_health
```

## 1. Handle Health, Auth & Browser Policy Errors First

- `ok: [<name>] <url> as <email>`: ready to query. Notice `browser_proxy: connected mode=...` in the header to see whether Chrome is currently in `read_only` or temporary write mode.
- `cannot reach grafana-connector daemon ... sandbox`: current shell has no local network access — switch to MCP tools.
- `Grafana URL is not configured`: ask the user for their Grafana URL, then run `<skill-dir>/scripts/grafana_connector.py config add <name> <url> --default` (the daemon & extension hot-sync automatically).
- `Chrome proxy extension is not connected` / `not yet authorized` / `HTTP 401` / `login expired`: **stop and ask the user** to keep Chrome open with `<skill-dir>/chrome_ext/grafana_connector_proxy` loaded, authorize the Grafana domain in the extension popup, and sign in to Grafana (for strict CSRF/SameSite setups, click **Open & Pin Tab** in the popup). Retry `health` after they confirm.
- `Blocked by Chrome extension policy (Read-Only mode / instance blocked / SQL disabled)`: ask the user to click the `grafana-connector` extension icon in Chrome to enable access or grant a temporary write lease (30m / 2h) for that specific instance.
- `Rejected in Chrome out-of-band approval`: respect the user's decision and ask how to proceed; do not retry automatically.

## 2. Confirm Scope Before Querying

Never guess when the user hasn't specified:
- **Grafana instance (`grafana`)**: If multiple instances are configured (`health` lists them), confirm which instance if ambiguous.
- **Datasource / Environment (`ds`)**: **Required — there is NO default.** Use `grafana_datasources` (`ds --type prometheus|all`) to list choices and ask if unclear. Always state which instance and environment you queried; explicitly call out PROD.
- **Service**: Usually `app` (or `namespace` / `service_name` / `container`). If vague, discover candidates via `loki_label_values(name="app", ds=...)`. Never scan an entire namespace without a service filter.
- **Time range**: Default to last `1h` if unspecified, and mention it in your response.

## 3. Recommended Troubleshooting Workflows

### Loki Logs
1. **Check log format first** (~5 lines):
   `loki_query(query='{app="<app>"}', ds="<ds>", since="15m", limit=5)`
2. **Check volume before raw lines**:
   `loki_query(query='sum by (detected_level) (count_over_time({app="<app>"} [5m]))', ds="<ds>", since="2h", step="5m")`
3. **Filter tightly** (small `limit`, narrow range, set `max_line_len`):
   - `detected_level` is structured metadata → filter in the pipeline: `{app="<app>"} | detected_level=~"warn|error"` (if all `unknown`, parse with `| logfmt` or `| json` or line filter `|~ "(?i)error"`).
   - Trace a request id across a wider window: `{app="<app>"} |= "<trace_id>"`.
4. **Pull context** around a key timestamp using `start` / `end` with `direction="forward"` (`--asc`).
5. Summarize key lines (timestamp + key fields) and counts; never dump walls of raw logs.

### PromQL & Dashboards
- Find existing panel queries first with `grafana_dashboards(query=...)` → `grafana_get_dashboard(uid=..., summary=true)` so you reuse the exact datasource and query expression the team's dashboard uses.
- Use `prom_query(..., instant=true)` for current values; for range queries choose a `step` that keeps data points compact (e.g. `6h` with `step="10m"`).

### Read-Only SQL (`sql_query`)
- Works with GreptimeDB, PostgreSQL, MySQL, MSSQL, and ClickHouse datasources (`ds --type all` to find the datasource name).
- Strictly **read-only** on both daemon and browser extension (`SELECT` / `WITH` / `SHOW` / `DESCRIBE` / `DESC` / `EXPLAIN` / `VALUES` only; multi-statement `;` and all DML/DDL are permanently rejected). Always include `LIMIT` and time filters (e.g. `$__timeFilter(ts)`).

### Alerting & Annotations
- Inspect firing alerts (`grafana_alerts`), configured alert rules (`grafana_alert_rules`), active silences (`grafana_silences`), and recent deployment/incident annotations (`grafana_annotations`).

## 4. Guarded Write Tiers & Safety Rules

- When multiple Grafana instances are configured, **every write requires an explicit, exact `grafana` instance name** (no default fallback, no prefix match). All writes are recorded in `~/.config/grafana-connector/audit.jsonl`.
- **L1 (Operational)**: `grafana_create_annotation`, `grafana_create_silence`, `grafana_expire_silence`. On protected instances (`prod`, `*-prod`, `prod-*`), returns a preview + single-use `confirm_token` first.
- **L2 (Folders & Dashboards)**: `grafana_create_folder`; Dashboard `grafana_dashboard_apply_preview` / `grafana_dashboard_patch_preview` (preferred RFC 7396 JSON Merge Patch) / `grafana_dashboard_delete_preview` → `grafana_commit`. **All dashboard changes are always two-phase + Chrome out-of-band approval popup.**
- **L3 (Unified Alerting Rules)**: `grafana_alert_rule_apply_preview` / `grafana_alert_rule_patch_preview` / `grafana_alert_rule_delete_preview` → `grafana_commit`. **Always two-phase in every environment + Chrome out-of-band approval popup.**
- Whenever any tool returns `CONFIRMATION REQUIRED` with a `confirm_token`: **present the unified diff / preview in full to the user, wait for explicit approval, and ONLY THEN call `grafana_commit(confirm_token=...)`** (and remind the user to click **Approve & Execute** in Chrome's popup window).
- **Permanent Denylist (daemon + Chrome extension)**: Admin settings, Users/Orgs/Teams/RBAC, API Keys/Service Accounts, Datasource mutations, and Contact Point/Notification Policy mutations are permanently blocked.
