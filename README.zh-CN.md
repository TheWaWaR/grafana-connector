# grafana-connector

[English](README.md) | 简体中文

让 **Claude Code**、**Codex**、**Antigravity**、**omp（oh-my-pi）** 能直接查询、排查并安全管理一个或多个 **Grafana** 实例（Loki 日志、PromQL 指标、只读 SQL、Dashboard、Folder、统一告警与 Annotation）的本地连接器。

仓库本身即是一个 [Agent Skill](https://agentskills.io)（`SKILL.md`），同时提供零第三方运行时依赖的 Python 3.11+ CLI、stdio MCP server、本地 HTTP/WebSocket daemon 以及**零凭证落盘（Zero-Disk）Chrome MV3 零信任代理扩展**（支持英文/中文切换）。

```text
MCP / CLI（Claude Code、Codex、Antigravity、omp 共用）
  │
  ▼
grafana-connector serve（127.0.0.1:7788 — 只读 SQL 护栏 + Diff 预览 + 本地护栏 + 审计）
  ▲
  ║ 反向长连接 ws://127.0.0.1:7788/ws（仅接受 chrome-extension://，零凭证传输）
  ▼
Chrome 零信任代理扩展（无 cookies 权限 | 多实例独立开关 + 限时写租约 + 高危独立弹窗审批）
  │
  ▼ 混合执行：优先同源已打开 Grafana 标签页，无标签页自动回退 Service Worker fetch(credentials: "include")
Grafana 实例（支持多实例及子路径）──▶ Loki / Prometheus / 只读 SQL / Dashboards / Unified Alerting
```

## 核心特性

- **凭证绝对不出浏览器（零落盘隔离）**：
  - 不向本地文件系统写入任何 `cookie.txt` 或 `cookies/*.txt`（升级后启动会自动清理旧版残留凭证文件）；扩展**不申请 Chrome `cookies` 权限**。
  - 所有请求通过本地反向 WebSocket 交由 Chrome 扩展在浏览器登录态中代发：
    - **混合自动执行**：若 Chrome 中已打开目标 Grafana 标签页，优先在标签页内执行同源 `fetch(credentials: "same-origin")`（自动设置 `autoDiscardable: false` 防休眠）；若未打开标签页，则直接由 Service Worker 执行 `fetch(credentials: "include")`（遇到开启严格 CSRF/SameSite 的实例，可一键打开并固定标签页，或对该实例勾选「仅页内执行」）。
    - 自动在浏览器内处理 Grafana `session.token.rotate` 401 续期。
- **浏览器侧独立 L7 权限网关（`policy.js`）与带外弹窗审批（`approve.html`）**：
  - 扩展默认锁定为**全局纯只读模式**；支持按每个 Grafana 实例独立控制「启用访问 / 允许 SQL / 仅页内执行」，写权限按实例勾选放行并配备 **30 分钟 / 2 小时自动锁回只读**的限时写租约（策略存于扩展私有 `chrome.storage.local`，本地脚本无法篡改）。
  - 所有 L2 Dashboard 增删改、所有 L3 Alert Rule 增删改，以及触及受保护实例（`prod` / `*-prod` / `prod-*`）的**任意**写操作，均会在 **Chrome 弹出独立确认窗口**展示 Unified Diff 与扩展实测网络载荷（含 1.5s 防抢焦点误触倒计时），必须由人工点击批准才会发出。
  - 扩展面板与审批弹窗默认英文，右上角提供一键 **`EN / 中文`** 切换。
- **多实例可观测排障 + 双端强制只读 SQL 护栏**：
  - 支持同时配置多个 Grafana 实例（含子路径部署，如 `https://example.com/grafana`）。
  - 完整支持 Loki LogQL、Prometheus PromQL 与 SQL（GreptimeDB / PostgreSQL / MySQL / MSSQL / ClickHouse）。
  - **Daemon + 浏览器 `policy.js` 双端强制只读 SQL**：剥离注释与字符串字面量后，仅放行单条 `SELECT`/`WITH`/`SHOW`/`DESCRIBE`/`DESC`/`EXPLAIN`/`VALUES`，拦截分号多语句、可写 CTE 及一切 DDL/DML 关键字（即使开启写租约也不放行写 SQL）。
- **L1 / L2 / L3 分级写操作与双层硬护栏**：
  - **L1（运维打点与告警静默）**：`create-annotation`、`create-silence`、`expire-silence`；受保护实例强制两阶段 `preview → confirm_token → commit` + Chrome 弹窗审批。
  - **L2（目录与看板变更）**：`create-folder`；Dashboard 的 `apply-preview` / `patch-preview`（RFC 7396 JSON Merge Patch）/ `delete-preview` → `commit` + Chrome 弹窗审批。
  - **L3（高危告警规则变更）**：Alert Rule 的 `apply-preview` / `patch-preview` / `delete-preview` → `commit` + Chrome 弹窗审批。
  - **永久禁区**（Daemon 与 Chrome 扩展双端硬拦截）：禁止访问或修改 `/api/admin/*`、用户/组织/团队/RBAC、API Keys / Service Accounts、数据源增删改以及 Contact Points / Notification Policies 写入。
  - 配置多个实例时，所有写操作强制要求显式传入精确 `--grafana <name>`（单实例时自动选用唯一实例）；全部写操作记入 `~/.config/grafana-connector/audit.jsonl`。
- **运行时零第三方依赖 + Daemon 生命周期自治**：
  - 仅依赖 Python ≥ 3.11 标准库，clone 后无需 `pip install` 即可直接运行 CLI / MCP / daemon。
  - 首次调用自动后台拉起；代码更新后通过源码指纹自动平滑重启（扩展 WebSocket 毫秒级重连）。

## 依赖

- macOS / Linux / Windows + Chrome（或其它 Chromium 系浏览器）
- Python ≥ 3.11（运行时零第三方依赖；开发跑单测可选 [uv](https://docs.astral.sh/uv/)）

## 安装

### 1. 克隆仓库

克隆到 `~/.agents/skills`（Codex、Antigravity、omp 自动发现），再给 Claude Code 建软链接：

```bash
git clone <repo-url> ~/.agents/skills/grafana-connector
ln -s ~/.agents/skills/grafana-connector ~/.claude/skills/grafana-connector
```

### 2. 配置 Grafana 实例

配置保存在 `~/.config/grafana-connector/config.toml`（仅存非敏感配置，可用 `GRAFANA_CONNECTOR_CONFIG` 覆盖）：

```bash
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config add main https://grafana.example.com --default
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config add staging https://example.com/grafana
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config add prod https://grafana-prod.example.com
```

可选本地侧辅助护栏（与 Chrome 扩展策略取**最严交集**）：

```bash
# 自定义受保护实例匹配规则（默认: prod, *-prod, prod-*）
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config set-protected-instances prod '*-prod' 'prod-*'

# 本地额外限制允许写操作的实例白名单
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config add-writable-instance staging
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config clear-writable-instances

# 本地全局锁定纯只读
~/.agents/skills/grafana-connector/scripts/grafana_connector.py config set-read-only true
```

修改配置后 daemon 与扩展会自动热同步，无需重启。

### 3. 注册 MCP server

- **Codex（无网络沙箱必选）**：
  ```bash
  codex mcp add grafana -- ~/.agents/skills/grafana-connector/scripts/grafana_connector.py mcp
  ```
  在 `~/.codex/config.toml` 中为 `[mcp_servers.grafana]` 加上 `default_tools_approval_mode = "writes"`（只读工具全部带 `readOnlyHint: true`）：
  ```toml
  [mcp_servers.grafana]
  default_tools_approval_mode = "writes"
  ```
- **Claude Code（可选，也可直接通过 skill 调 CLI）**：
  ```bash
  claude mcp add -s user grafana -- ~/.agents/skills/grafana-connector/scripts/grafana_connector.py mcp
  ```
- **Antigravity**：在 MCP 配置中加入 stdio server：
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
- **omp（oh-my-pi）**：自动发现 `~/.agents/skills/grafana-connector/SKILL.md`。

### 4. 安装 Chrome 零信任代理扩展

1. 打开 `chrome://extensions` → 开启右上角「开发者模式」→ 点击「加载已解压的扩展程序」→ 选择 `~/.agents/skills/grafana-connector/chrome_ext/grafana_connector_proxy`。
   *（如果之前装过旧版 `grafana_connector_cookie_sync`，仓库保留了软链接，直接在扩展卡片上点刷新即可原位升级！）*
2. 执行一次 `health` 自动拉起本地 daemon：
   ```bash
   ~/.agents/skills/grafana-connector/scripts/grafana_connector.py health
   ```
3. 点击浏览器工具栏上的扩展图标（可在右上角切到 `中文`）：
   - 点击 **「授权全部域名」**（或逐个实例点击「授权」），仅授予已配置 Grafana 域名的访问权限。
   - 在 Chrome 中登录对应 Grafana；如果某实例开启了严格 CSRF/SameSite 校验，点击「打开并固定标签页」（可选勾选该实例的「仅页内」开关）。
4. 再次验证：
   ```bash
   ~/.agents/skills/grafana-connector/scripts/grafana_connector.py health
   ```
   看到 `browser_proxy: connected mode=read_only` 以及 `ok: [main (default)] https://grafana.example.com as you@example.com` 即安装成功。

#### 扩展图标角标说明

| 角标 | 含义 |
|---|---|
| *无角标* | 已连接且处于安全的**纯只读**模式 |
| `WR`（橙色） | 当前已临时开放写权限租约 |
| `ASK`（红色） | 有高危写操作等待你在 Chrome 弹窗中点击批准 |
| `PAUS`（灰色） | 代理已被手动暂停 |
| `off`（灰色） | 本地 daemon 尚未启动（首次调用 CLI/MCP 自动拉起） |
| `cfg`（橙色） | 尚未配置 Grafana 实例 |
| `auth`（橙色） | 仍有已启用实例未授权域名权限 |

## 常用 CLI 命令

可在 `~/.zshrc` 添加别名：

```bash
alias grafana=~/.agents/skills/grafana-connector/scripts/grafana_connector.py
```

```bash
# 健康检查 & Daemon 生命周期
grafana health
grafana server status
grafana server restart
grafana server stop
grafana server logs --lines 50

# 数据源与 Loki 日志（--ds 必填，不设默认值）
grafana ds
grafana ds --type all
grafana values app --ds staging --since 1h
grafana query '{app="api"}' --ds staging --since 15m --limit 5
grafana query '{app="api"} | detected_level=~"warn|error"' --ds staging --since 1h
grafana query 'sum by (detected_level) (count_over_time({app="api"} [5m]))' --ds staging --since 2h --step 5m

# PromQL 与只读 SQL
grafana --grafana main prom 'sum by (job) (up)' --ds prometheus --instant
grafana --grafana main prom 'rate(http_requests_total[5m])' --ds prometheus --since 6h --step 10m
grafana --grafana main sql 'SELECT * FROM metrics LIMIT 20' --ds postgres --since 1h

# 看板、目录、告警与标注（只读）
grafana dashboards --query "API"
grafana dashboard my-dash-uid --summary
grafana folders
grafana alert-rules --query "Latency"
grafana alerts
grafana silences --state active
grafana annotations --since 24h
grafana audit --limit 20

# L1 运维打点/静默（需先在 Chrome 扩展面板为目标实例开启写租约）
grafana --grafana staging create-annotation "Deployed v1.4.2" --tags deploy,api
grafana --grafana staging create-silence --matcher alertname=HighLatency --duration 30m --comment "Planned maintenance"
grafana --grafana staging expire-silence <silence-id>

# L2 看板变更（始终两阶段 preview -> commit + Chrome 独立弹窗审批）
grafana --grafana staging create-folder "Service Dashboards"
grafana --grafana staging dashboard-patch-preview my-dash-uid --patch '{"title":"API Overview v2"}'
grafana --grafana staging dashboard-apply-preview -f dashboard.json --folder-uid ops
grafana --grafana staging dashboard-delete-preview my-dash-uid
grafana commit grafana_confirm_xxxx

# L3 告警规则变更（始终两阶段 preview -> commit + Chrome 独立弹窗审批）
grafana --grafana staging alert-rule-patch-preview rule-uid --patch '{"isPaused":true}'
grafana --grafana staging alert-rule-apply-preview -f alert_rule.json
grafana --grafana staging alert-rule-delete-preview rule-uid
grafana commit grafana_confirm_xxxx
```

## 安全模型

- **零本地凭证**：本地磁盘不存任何 Cookie 或 Token；启动时自动清除旧版 `cookie.txt` 与 `cookies/`。
- **最小浏览器扩展权限**：仅申请 `scripting`、`alarms`、`storage` 与 `http://127.0.0.1:7788/*`（不申请 `cookies`），且仅在用户显式授权的 Grafana 域名下生效。
- **本机端口与跨站防护**：daemon 仅监听 `127.0.0.1:7788`，校验 `Host` 防 DNS rebinding，拒绝一切普通网页 `Origin`，`/ws` 仅接受 `chrome-extension://`，所有本地写接口拒绝任何浏览器 `Origin`。
- **浏览器侧独立策略网关**：即使本机其它进程绕过 daemon 直接向扩展发请求，`chrome_ext/grafana_connector_proxy/policy.js` 仍独立执行路由白名单、永久禁区黑名单、只读 SQL 校验、实例级写租约和带外弹窗人工审批。

## 开发与测试

```bash
uv run --project ~/.agents/skills/grafana-connector pytest
```
