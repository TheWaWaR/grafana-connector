# grafana-connector

English | [简体中文](README.zh-CN.md)

A local connector that lets **Claude Code**, **Codex**, **Antigravity**, and **omp (oh-my-pi)** query, troubleshoot, and safely manage one or more **Grafana** instances (Loki logs, PromQL metrics, strictly read-only SQL, Dashboards, Folders, Unified Alerting, and Annotations).

The repository is itself an [Agent Skill](https://agentskills.io) (`SKILL.md`), bundled with a zero-dependency Python 3.11+ CLI, stdio MCP server, local HTTP/WebSocket daemon, and a **zero-credential-exfiltration (Zero-Disk) Chrome MV3 proxy extension** (with English / 中文 UI switcher).

```text
MCP / CLI (shared across Claude Code, Codex, Antigravity, omp)
  │
  ▼
grafana-connector serve (127.0.0.1:7788 — SQL guardrail + Diff preview + local guardrails + audit)
  ▲
  ║ Reverse WebSocket ws://127.0.0.1:7788/ws (chrome-extension:// only, zero credentials transmitted)
  ▼
Chrome Zero-Trust Proxy Extension (NO `cookies` permission | per-instance toggles + timed write lease + out-of-band popup approval)
  │
  ▼ Hybrid execution: open same-origin Grafana tab (preferred) OR Service Worker fetch(credentials: "include")
Grafana Instance(s) ──▶ Loki / Prometheus / Read-Only SQL / Dashboards / Unified Alerting
```

## Key Features

- **Zero Credentials on Disk (Zero-Disk Isolation)**:
  - Never saves `cookie.txt`, `cookies/*.txt`, or tokens to local disk (startup automatically purges legacy v1 cookie files).
  - The Chrome extension **does not request Chrome's `cookies` permission** at all.
  - All API calls travel over a local reverse WebSocket to the extension, which executes them inside Chrome's authenticated context:
    - **Hybrid execution**: prefers an open same-origin Grafana tab (`chrome.scripting.executeScript`, `credentials: "same-origin"`, `autoDiscardable: false`) to avoid CSRF/SameSite issues; falls back automatically to Service Worker `fetch(..., { credentials: "include" })` when no tab is open (with an optional per-instance **Tab-Only** toggle for strict CSRF proxies).
    - Automatically handles Grafana `session.token.rotate` 401 rotation inside Chrome.
- **Browser-Enforced Multi-Instance L7 Policy Gateway (`policy.js`) & Out-of-Band Approval (`approve.html`)**:
  - Defaults to **strict Read-Only mode** globally. Even if a local script bypasses the CLI/daemon, the extension independently enforces route allowlists, permanent security denylists, read-only SQL parsing, per-instance access toggles, and timed write leases (**30 min / 2 hours** auto-reverting to Read-Only).
  - High-risk writes (all L2 Dashboard changes/deletes, all L3 Alert Rule changes/deletes, and **any** write to protected instances such as `prod` / `*-prod` / `prod-*`) open an **independent Chrome approval window** showing the unified diff and verified wire payload (with a 1.5s anti-focus-stealing countdown).
  - Extension UI defaults to **English** with a built-in **`EN / 中文`** toggle.
- **Multi-Instance Observability + Dual-Side Read-Only SQL Guardrail**:
  - Supports multiple Grafana instances (including subpath deployments such as `https://example.com/grafana`).
  - Full Loki LogQL (`labels`, `values`, `series`, `query`), Prometheus PromQL (`/api/ds/query`), and read-only SQL (GreptimeDB, PostgreSQL, MySQL, MSSQL, ClickHouse).
  - **Dual-side read-only SQL enforcement** (both daemon and Chrome `policy.js`): only single `SELECT` / `WITH` / `SHOW` / `DESCRIBE` / `DESC` / `EXPLAIN` / `VALUES` statements are permitted; multi-statement `;`, writable CTEs, and all DDL/DML keywords are permanently blocked even when write mode is enabled.
- **Tiered L1 / L2 / L3 Guarded Writes & Local Audit Trail**:
  - **L1 (Operational markers & silences)**: `create-annotation`, `create-silence`, `expire-silence`. On protected instances, requires two-phase `preview → confirm_token → commit` + Chrome approval popup.
  - **L2 (Folders & Dashboards)**: `create-folder`; Dashboard `apply-preview` / `patch-preview` (RFC 7396 JSON Merge Patch) / `delete-preview` → `commit` + Chrome approval popup.
  - **L3 (Unified Alerting Rules)**: Alert Rule `apply-preview` / `patch-preview` / `delete-preview` → `commit` + Chrome approval popup.
  - **Permanent Denylist** (daemon + extension): Admin settings (`/api/admin/*`), Users/Orgs/Teams/RBAC, API Keys / Service Accounts, Datasource mutations, and Contact Point / Notification Policy mutations are permanently blocked.
  - When multiple Grafana instances are configured, all writes require an **explicit, exact** `--grafana <name>` (no default fallback or prefix matching). Every write is logged to `~/.config/grafana-connector/audit.jsonl`.
- **Zero Runtime Dependencies & Self-Managing Daemon**:
  - Runs purely on **Python ≥ 3.11 standard library** (no `pip install` needed to use CLI/MCP/daemon).
  - Auto-starts on first CLI/MCP call and transparently restarts itself whenever source files change (via deterministic source fingerprinting).

## Requirements

- macOS / Linux / Windows with Chrome (or Chromium-based browser)
- Python ≥ 3.11 (zero third-party runtime dependencies; optional [uv](https://docs.astral.sh/uv/) for running `pytest` during development)

## Installation

### 1. Clone the repository

Clone into `~/.agents/skills` (discovered automatically by Codex, Antigravity, and omp) and symlink for Claude Code:

```bash
git clone <repo-url> ~/.agents/skills/grafana-connector
ln -s ~/.agents/skills/grafana-connector ~/.claude/skills/grafana-connector
```

### 2. Configure Grafana instance(s)

Non-sensitive configuration is stored in `~/.config/grafana-connector/config.toml` (override path with `GRAFANA_CONNECTOR_CONFIG`):

```bash
# Add one or more Grafana instances (subpath URLs are supported)
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config add main https://grafana.example.com --default
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config add staging https://example.com/grafana
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config add prod https://grafana-prod.example.com
```

Optional local guardrails (combined as the **strictest intersection** with the Chrome extension policy):

```bash
# Customize protected instance patterns (default: prod, *-prod, prod-*)
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config set-protected-instances prod '*-prod' 'prod-*'

# Optionally restrict writable instances locally
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config add-writable-instance staging
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config clear-writable-instances

# Lock local daemon strictly to read-only
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config set-read-only true
```

Config changes hot-reload automatically without restarting the daemon.

### 3. Register MCP Server

- **Codex (required for network-sandboxed shell)**:
  ```bash
  codex mcp add grafana -- ~/.agents/skills/grafana-connector/scripts/grafana_connector.py mcp
  ```
  All read-only tools carry `readOnlyHint: true`. To skip prompts on read-only tools in `~/.codex/config.toml`:
  ```toml
  [mcp_servers.grafana]
  default_tools_approval_mode = "writes"
  ```
- **Claude Code (optional — can also invoke CLI via skill)**:
  ```bash
  claude mcp add -s user grafana -- ~/.agents/skills/grafana-connector/scripts/grafana_connector.py mcp
  ```
- **Antigravity**: add to your MCP config:
  ```json
  {
    "mcpServers": {
      "grafana": {
        "command": "/path/to/.agents/skills/grafana-connector/scripts/grafana_connector.py",
        "args": ["mcp"]
      }
    }
  }
  ```
- **omp (oh-my-pi)**: discovers `~/.agents/skills/grafana-connector/SKILL.md` automatically.

### 4. Load the Chrome Zero-Trust Proxy Extension

1. Open `chrome://extensions` → enable **Developer mode** → click **Load unpacked** → select `~/.agents/skills/grafana-connector/chrome_ext/grafana_connector_proxy`.
   *(Upgrading from v1 `grafana_connector_cookie_sync`? A symlink is kept in place — just click the reload button on the extension card!)*
2. Trigger `health` once to auto-start the local daemon:
   ```bash
   ~/.agents/skills/grafana-connector/scripts/grafana_connector.py health
   ```
3. Click the extension icon in Chrome's toolbar:
   - Click **Authorize All Domains** (or per-instance **Authorize**) to grant host access only to your configured Grafana origins.
   - Sign in to your Grafana instance(s) in Chrome. If an instance uses strict CSRF/SameSite settings, click **Open & Pin Tab** (and optionally toggle **Tab-only** for that instance).
4. Verify:
   ```bash
   ~/.agents/skills/grafana-connector/scripts/grafana_connector.py health
   ```
   You should see `browser_proxy: connected mode=read_only` and `ok: [main (default)] https://grafana.example.com as you@example.com`.

#### Extension Badge Legend

| Badge | Meaning |
|---|---|
| *(none)* | Connected in safe **Read-Only** mode |
| `WR` (amber) | Temporary write lease is active |
| `ASK` (red) | Out-of-band human approval popup is waiting |
| `PAUS` (gray) | Proxy manually paused by user |
| `off` (gray) | Local daemon not running yet (auto-starts on first CLI/MCP call) |
| `cfg` (amber) | No Grafana instances configured yet |
| `auth` (amber) | One or more enabled instances still need domain authorization |

## CLI Usage

Optional shell alias (`~/.zshrc`):

```bash
alias grafana=~/.agents/skills/grafana-connector/scripts/grafana_connector.py
```

```bash
# Health & Daemon lifecycle
grafana health
grafana server status
grafana server restart
grafana server stop
grafana server logs --lines 50

# Datasources & Loki logs (--ds is always required; no default)
grafana ds                                                    # List Loki datasources
grafana ds --type all                                         # List all datasources
grafana values app --ds staging --since 1h                    # Discover services
grafana query '{app="api"}' --ds staging --since 15m --limit 5
grafana query '{app="api"} | detected_level=~"warn|error"' --ds staging --since 1h
grafana query 'sum by (detected_level) (count_over_time({app="api"} [5m]))' --ds staging --since 2h --step 5m

# PromQL & Read-Only SQL
grafana --grafana main prom 'sum by (job) (up)' --ds prometheus --instant
grafana --grafana main prom 'rate(http_requests_total[5m])' --ds prometheus --since 6h --step 10m
grafana --grafana main sql 'SELECT * FROM metrics LIMIT 20' --ds postgres --since 1h

# Dashboards, Folders, Alerting & Annotations (Read)
grafana dashboards --query "API"
grafana dashboard my-dash-uid --summary
grafana folders
grafana alert-rules --query "Latency"
grafana alerts
grafana silences --state active
grafana annotations --since 24h
grafana audit --limit 20

# L1 Operational Writes (enable write lease in Chrome extension popup first)
grafana --grafana staging create-annotation "Deployed v1.4.2" --tags deploy,api
grafana --grafana staging create-silence --matcher alertname=HighLatency --duration 30m --comment "Planned maintenance"
grafana --grafana staging expire-silence <silence-id>

# L2 Dashboards (always two-phase preview -> commit + Chrome approval popup)
grafana --grafana staging create-folder "Service Dashboards"
grafana --grafana staging dashboard-patch-preview my-dash-uid --patch '{"title":"API Overview v2"}'
grafana --grafana staging dashboard-apply-preview -f dashboard.json --folder-uid ops
grafana --grafana staging dashboard-delete-preview my-dash-uid
grafana commit grafana_confirm_xxxx

# L3 Alert Rules (always two-phase preview -> commit + Chrome approval popup)
grafana --grafana staging alert-rule-patch-preview rule-uid --patch '{"isPaused":true}'
grafana --grafana staging alert-rule-apply-preview -f alert_rule.json
grafana --grafana staging alert-rule-delete-preview rule-uid
grafana commit grafana_confirm_xxxx
```

## Security Model

- **Zero Local Credentials**: No cookies, session tokens, or API keys are ever written to disk. Legacy `cookie.txt` and `cookies/` files are automatically deleted on daemon startup.
- **Minimal Browser Extension Permissions**: Requests only `scripting`, `alarms`, `storage`, and `http://127.0.0.1:7788/*` (no `cookies` permission), plus user-granted `optional_host_permissions` limited strictly to configured Grafana origins.
- **Localhost & Origin Protection**: Daemon binds only to `127.0.0.1:7788`, validates `Host` against DNS rebinding, blocks all regular web page `Origin` headers, accepts `/ws` exclusively from `Origin: chrome-extension://...`, and forbids any browser `Origin` on mutating endpoints.
- **Independent Browser L7 Policy**: Even a rogue local process cannot bypass `chrome_ext/grafana_connector_proxy/policy.js`, which independently validates `/api/*` allowlists, permanent admin/RBAC/secret/datasource-write denylists, read-only SQL AST/token rules, instance-scoped write leases, and out-of-band human approval dialogs.

## Development & Testing

```bash
uv run --project ~/.agents/skills/grafana-connector pytest
```

The test suite covers configuration & legacy credential purging, read-only SQL guardrails, RFC 6455 WebSocket framing, daemon HTTP/WS & MCP integration, CLI commands, and Node.js unit tests against the real `chrome_ext/grafana_connector_proxy/policy.js` and `i18n.js`.
