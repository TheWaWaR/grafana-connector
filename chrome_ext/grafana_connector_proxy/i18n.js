// Bilingual (English default + Chinese) localization dictionary for grafana-connector zero-trust proxy.

(function (root) {
  "use strict";

  const DEFAULT_LANG = "en";
  const SUPPORTED_LANGS = Object.freeze(["en", "zh"]);
  const STORAGE_KEY = "uiLang";

  let memoryLang = DEFAULT_LANG;

  const MESSAGES = Object.freeze({
    en: Object.freeze({
      // Shared / Header
      langToggle: "中文",
      langToggleTitle: "Switch to Chinese",
      appTitle: "grafana-connector Proxy",
      zeroDiskTag: "Zero-Disk",
      loading: "Loading…",

      // Pending approval banner
      pendingBannerText: "Pending approval ({tier} {action}): {target}",
      btnFocusApproval: "Switch to Approval Window",

      // Connection & Global Switch card
      enableProxy: "Enable Local Proxy Access",
      labelDaemon: "Local Daemon",
      daemonConnected: "Connected (127.0.0.1:7788)",
      daemonDisconnected: "Not running (auto-starts on first CLI/MCP call)",
      daemonReconnecting: "Reconnecting…",
      btnReconnect: "Reconnect",
      btnAuthorizeAll: "Authorize All Domains",
      btnProbeInstances: "Check Sessions",
      probing: "Checking…",

      // Instances card
      instancesTitle: "Configured Grafana Instances",
      instancesCount: "{count} configured",
      noInstances: "No Grafana instances configured yet. Run `grafana-connector config add <name> <url>` (e.g. https://grafana.example.com).",
      badgeDefault: "default",
      badgeProtected: "PROTECTED",
      badgeDisabled: "disabled",
      statusNotAuthorized: "Not authorized for {host}",
      statusReadyInTabUser: "Ready (in-tab) as {user}",
      statusReadyInTab: "Ready (in-tab)",
      statusReadySwUser: "Ready (service worker) as {user}",
      statusReadySw: "Ready (service worker)",
      statusTabOnlyRequired: "Tab required (tab-only mode)",
      statusLoginRequired: "SSO login required ({mode})",
      statusError: "Error: {error}",
      statusChecking: "Checking…",
      btnAuthorize: "Authorize",
      btnOpenPinTab: "Open & Pin Tab",
      toggleEnabled: "Enabled",
      toggleSql: "SQL",
      toggleTabOnly: "Tab-only",
      toggleEnabledTitle: "Allow proxy requests to this instance",
      toggleSqlTitle: "Allow read-only SQL queries via /api/ds/query",
      toggleTabOnlyTitle: "Require an open browser tab (disable background service-worker fallback)",

      // Write Access Scope card
      writeScopeTitle: "Write Access Scope (Browser-Enforced)",
      modeReadOnlyTitle: "Read-Only (Default)",
      modeReadOnlyDesc: "Allows all read queries, log/metric/SQL lookups, and previews; blocks all mutations.",
      modeSelectedTitle: "Selected Instances Only",
      modeSelectedDesc: "Only checked instances below allow writes; all other instances are read-only.",
      modeAllTitle: "All Enabled Instances",
      modeAllDesc: "Still protected by permanent hard denylist and out-of-band approval below.",
      noWritableInstances: "No configured instances yet.",
      noInstancesSelectedHint: "No instances checked (all write requests are currently blocked).",
      leaseLabel: "Write lease:",
      lease30m: "30 minutes",
      lease2h: "2 hours",
      leaseForever: "Until manually locked",
      leasePermanent: "Until manually locked",
      leaseExpired: "Expired (read-only)",
      leaseRemainingHours: "{h}h {m}m left",
      leaseRemainingMins: "{m}m left",

      // Approval Mode card
      approvalCardTitle: "Out-of-Band Approval",
      approvalHighRiskTitle: "High-risk writes (Default)",
      approvalHighRiskDesc: "Requires browser approval for L2 dashboards, L3 alert rules, and ANY write to protected instances (e.g. prod).",
      approvalAllWritesTitle: "All writes",
      approvalAllWritesDesc: "Requires browser approval for every write, including L1 annotations/silences and folders.",

      // Approval Dialog (approve.html / approve.js)
      approvePageTitle: "Grafana Write Approval",
      approveHeaderTitle: "Grafana Write Operation Approval",
      approveExpiredBadge: "Expired",
      approveProtectedTag: "PROTECTED INSTANCE",
      approveFactInstance: "Instance",
      approveFactUrl: "Grafana URL",
      approveFactRequest: "Verified HTTP",
      approveFactTarget: "Target",
      approveFactSummary: "Summary",
      approveDiffTitle: "Change Preview / Diff",
      approveDiffHint: "Verify against the wire payload below",
      approvePayloadTitle: "Verified Wire Payload",
      approvePayloadHint: "Enforced inside Chrome",
      approveEmptyBody: "(empty request body)",
      approveBtnReject: "Reject (Esc)",
      approveBtnApprove: "Approve & Execute",
      approveBtnApproveCountdown: "Approve & Execute ({s}s)",
      approveAutoReject: "Auto-rejecting in {s}s",
      approveExpiredFallback: "This approval request has expired or was already handled.",
      approveLoadError: "Failed to load approval details.",

      // Execution modes (for interpolation)
      modeInTab: "in-tab",
      modeServiceWorker: "service worker",
    }),

    zh: Object.freeze({
      // Shared / Header
      langToggle: "EN",
      langToggleTitle: "切换到英文",
      appTitle: "grafana-connector 零信任代理",
      zeroDiskTag: "零落盘",
      loading: "读取中…",

      // Pending approval banner
      pendingBannerText: "待确认写操作 ({tier} {action}): {target}",
      btnFocusApproval: "切换到审批窗口",

      // Connection & Global Switch card
      enableProxy: "启用本地代理访问",
      labelDaemon: "本地 Daemon",
      daemonConnected: "已连接 (127.0.0.1:7788)",
      daemonDisconnected: "未启动（调用 CLI / MCP 时自动拉起）",
      daemonReconnecting: "重连中…",
      btnReconnect: "重连",
      btnAuthorizeAll: "一键授权全部域名",
      btnProbeInstances: "检查登录态",
      probing: "检查中…",

      // Instances card
      instancesTitle: "已配置的 Grafana 实例",
      instancesCount: "共 {count} 个实例",
      noInstances: "尚未配置 Grafana 实例。请运行 `grafana-connector config add <name> <url>`（如 https://grafana.example.com）。",
      badgeDefault: "默认",
      badgeProtected: "受保护",
      badgeDisabled: "已禁用",
      statusNotAuthorized: "尚未授权访问 {host}",
      statusReadyInTabUser: "已就绪（标签页模式）{user}",
      statusReadyInTab: "已就绪（标签页模式）",
      statusReadySwUser: "已就绪（后台直连）{user}",
      statusReadySw: "已就绪（后台直连）",
      statusTabOnlyRequired: "需打开标签页（仅标签页模式）",
      statusLoginRequired: "需要完成 SSO 登录（{mode}）",
      statusError: "异常：{error}",
      statusChecking: "检查中…",
      btnAuthorize: "授权域名",
      btnOpenPinTab: "打开并固定标签页",
      toggleEnabled: "启用",
      toggleSql: "SQL",
      toggleTabOnly: "仅标签页",
      toggleEnabledTitle: "允许通过代理访问该 Grafana 实例",
      toggleSqlTitle: "允许通过 /api/ds/query 执行只读 SQL 查询",
      toggleTabOnlyTitle: "仅在已打开标签页内执行（禁用 Service Worker 后台直连回退）",

      // Write Access Scope card
      writeScopeTitle: "写权限范围（浏览器侧强隔离）",
      modeReadOnlyTitle: "纯只读（默认）",
      modeReadOnlyDesc: "放行所有只读查询、日志/指标/SQL 检索与预览，拦截全部写操作。",
      modeSelectedTitle: "仅勾选实例可写",
      modeSelectedDesc: "仅下方勾选的实例允许写入，其余实例一律保持只读。",
      modeAllTitle: "全部已启用实例可写",
      modeAllDesc: "仍受永久安全黑名单与下方浏览器弹窗审批保护。",
      noWritableInstances: "暂无已配置的实例。",
      noInstancesSelectedHint: "尚未勾选任何实例（当前所有写请求均会被拦截）。",
      leaseLabel: "写权限有效期：",
      lease30m: "30 分钟",
      lease2h: "2 小时",
      leaseForever: "直到手动锁回只读",
      leasePermanent: "直到手动锁回",
      leaseExpired: "已到期（只读）",
      leaseRemainingHours: "剩余 {h}小时{m}分 自动锁回",
      leaseRemainingMins: "剩余 {m} 分钟自动锁回",

      // Approval Mode card
      approvalCardTitle: "带外浏览器弹窗审批",
      approvalHighRiskTitle: "高危操作必弹窗（默认）",
      approvalHighRiskDesc: "L2 仪表盘修改/删除、L3 告警规则变更，以及对受保护实例（如 prod）的一切写操作均需人工批准。",
      approvalAllWritesTitle: "全部写操作均弹窗",
      approvalAllWritesDesc: "包括 L1 标注/静默与文件夹创建在内的全部写操作均需弹窗确认。",

      // Approval Dialog (approve.html / approve.js)
      approvePageTitle: "Grafana 写操作带外确认",
      approveHeaderTitle: "Grafana 写操作人工确认",
      approveExpiredBadge: "已失效",
      approveProtectedTag: "受保护实例",
      approveFactInstance: "目标实例",
      approveFactUrl: "Grafana 地址",
      approveFactRequest: "实测请求",
      approveFactTarget: "目标对象",
      approveFactSummary: "操作摘要",
      approveDiffTitle: "变更预览 / Diff",
      approveDiffHint: "请与下方扩展实测网络载荷核对",
      approvePayloadTitle: "扩展实测网络载荷（Verified Wire Payload）",
      approvePayloadHint: "浏览器侧强校验",
      approveEmptyBody: "（空请求体）",
      approveBtnReject: "拒绝 (Esc)",
      approveBtnApprove: "批准并执行",
      approveBtnApproveCountdown: "批准并执行 ({s}s)",
      approveAutoReject: "将在 {s} 秒后自动拒绝",
      approveExpiredFallback: "该审批请求已过期或已处理。",
      approveLoadError: "无法加载审批详情。",

      // Execution modes
      modeInTab: "标签页",
      modeServiceWorker: "后台直连",
    }),
  });

  function normalizeLang(lang) {
    const clean = String(lang || "").trim().toLowerCase();
    if (clean === "zh" || clean.startsWith("zh-")) return "zh";
    if (clean === "en" || clean.startsWith("en-")) return "en";
    return DEFAULT_LANG;
  }

  function t(lang, key, vars) {
    const code = normalizeLang(lang);
    const dict = MESSAGES[code] || MESSAGES[DEFAULT_LANG];
    let template =
      Object.prototype.hasOwnProperty.call(dict, key)
        ? dict[key]
        : Object.prototype.hasOwnProperty.call(MESSAGES[DEFAULT_LANG], key)
          ? MESSAGES[DEFAULT_LANG][key]
          : String(key);

    if (vars && typeof vars === "object") {
      template = template.replace(/\{([A-Za-z0-9_]+)\}/g, (match, name) => {
        if (Object.prototype.hasOwnProperty.call(vars, name) && vars[name] !== undefined && vars[name] !== null) {
          return String(vars[name]);
        }
        return match;
      });
    }
    return template;
  }

  async function getLang() {
    try {
      if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
        const res = await chrome.storage.local.get(STORAGE_KEY);
        if (res && res[STORAGE_KEY]) {
          memoryLang = normalizeLang(res[STORAGE_KEY]);
          return memoryLang;
        }
      }
    } catch (_err) {
      // Fallback to in-memory default
    }
    return memoryLang;
  }

  async function setLang(lang) {
    const norm = normalizeLang(lang);
    memoryLang = norm;
    try {
      if (typeof chrome !== "undefined" && chrome.storage && chrome.storage.local) {
        await chrome.storage.local.set({ [STORAGE_KEY]: norm });
      }
    } catch (_err) {
      // Ignore storage error outside extension context
    }
    return norm;
  }

  const exported = {
    DEFAULT_LANG,
    SUPPORTED_LANGS,
    MESSAGES,
    normalizeLang,
    t,
    getLang,
    setLang,
  };

  if (typeof module !== "undefined" && module.exports) {
    module.exports = exported;
  }
  root.GrafanaProxyI18n = exported;
})(typeof globalThis !== "undefined" ? globalThis : this);
