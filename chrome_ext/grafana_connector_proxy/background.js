// Zero-credential-exfiltration Chrome MV3 Service Worker for grafana-connector.
// Connects outbound to ws://127.0.0.1:7788/ws, enforces browser-owned multi-instance policy,
// read-only SQL guardrails, and out-of-band human approval dialogs, and executes vetted
// Grafana API calls in-tab (when open) or via same-profile service-worker fetch so zero
// cookies or tokens ever leave Chrome or touch disk.

importScripts("policy.js");

const HTTP_SERVER = "http://127.0.0.1:7788";
const WS_URL = "ws://127.0.0.1:7788/ws";
const EXT_VERSION = chrome.runtime.getManifest().version;
const HEARTBEAT_MS = 20_000;
const APPROVAL_TIMEOUT_MS = 120_000;
const RECONNECT_DELAYS_MS = [250, 500, 1000, 2000, 5000];

// Explicit allowlist of safe request headers from the local daemon.
// Sensitive/control headers (Authorization, Cookie, Host, Origin, Referer) are NEVER forwarded.
const SAFE_REQUEST_HEADERS = new Set([
  "accept",
  "content-type",
  "x-loki-response-encoding-flags",
  "x-disable-provenance",
  "x-grafana-org-id",
]);

let ws = null;
let wsConnecting = false;
let reconnectAttempt = 0;
let reconnectTimer = null;
let heartbeatTimer = null;
let leaseExpiryTimer = null;

// instanceName -> { domain_allowed, tab_open, execution_mode, user, status, last_error, checked_at }
let instanceStates = {};

// approvalId -> { id, createdAt, expiresAt, instance, grafanaUrl, decision, rawBody, daemonMeta, windowId, timer, finish }
const pendingApprovals = new Map();

// ---------------------------------------------------------------- Config & Storage

function normalizeInstanceEntry(entry) {
  if (!entry || typeof entry !== "object") return null;
  const name = String(entry.name || "").trim();
  const rawUrl = String(entry.url || "").trim().replace(/\/+$/, "");
  if (!name || !rawUrl) return null;
  try {
    const u = new URL(rawUrl);
    if (u.protocol !== "http:" && u.protocol !== "https:") return null;
    return {
      name,
      baseUrl: rawUrl,
      url: `${rawUrl}/`,
      host: u.hostname,
      expectedOrigin: u.origin,
      originPattern: `${u.origin}/*`,
    };
  } catch (_err) {
    return null;
  }
}

async function getStoredConfig() {
  const { instances, defaultInstance } = await chrome.storage.local.get([
    "instances",
    "defaultInstance",
  ]);
  const list = Array.isArray(instances) ? instances : [];
  const def =
    typeof defaultInstance === "string" && defaultInstance.trim()
      ? defaultInstance.trim()
      : list.length === 1
        ? list[0].name
        : null;
  return { instances: list, defaultInstance: def };
}

async function applyDaemonConfig(cfg) {
  if (!cfg || typeof cfg !== "object") return;

  if (Array.isArray(cfg.grafanas)) {
    const normalized = [];
    const seen = new Set();
    for (const item of cfg.grafanas) {
      const inst = normalizeInstanceEntry(item);
      if (inst && !seen.has(inst.name)) {
        seen.add(inst.name);
        normalized.push(inst);
      }
    }
    const defName =
      typeof cfg.default === "string" && seen.has(cfg.default.trim())
        ? cfg.default.trim()
        : normalized.length === 1
          ? normalized[0].name
          : null;

    await chrome.storage.local.set({
      instances: normalized,
      defaultInstance: defName,
    });

    // Prune stale runtime instance states
    const nextStates = {};
    for (const inst of normalized) {
      if (instanceStates[inst.name]) {
        nextStates[inst.name] = instanceStates[inst.name];
      }
    }
    instanceStates = nextStates;
  }

  if (Array.isArray(cfg.protected_instances) && cfg.protected_instances.length) {
    const { policy } = await chrome.storage.local.get("policy");
    const cur = policy && typeof policy === "object" ? policy : {};
    const merged = Array.from(
      new Set([
        ...GrafanaProxyPolicy.DEFAULT_PROTECTED_INSTANCES,
        ...cfg.protected_instances.map((x) => String(x || "").trim()).filter(Boolean),
      ])
    );
    await chrome.storage.local.set({ policy: { ...cur, protectedInstances: merged } });
  }
}

async function fetchDaemonConfigHttp() {
  try {
    const r = await fetch(`${HTTP_SERVER}/config`, { signal: AbortSignal.timeout(2500) });
    if (!r.ok) return null;
    const body = await r.json();
    if (body && typeof body === "object") {
      await applyDaemonConfig(body);
      return body;
    }
  } catch (_err) {
    // Daemon not running yet
  }
  return null;
}

// ---------------------------------------------------------------- Policy Persistence

function getInstanceSettingsFor(effPolicy, name) {
  const raw =
    effPolicy && effPolicy.instanceSettings && effPolicy.instanceSettings[name];
  if (!raw || typeof raw !== "object") {
    return { ...GrafanaProxyPolicy.DEFAULT_INSTANCE_SETTINGS };
  }
  return {
    enabled: raw.enabled !== false,
    allowSql: raw.allowSql !== false,
    tabOnly: Boolean(raw.tabOnly),
  };
}

async function getEffectivePolicy() {
  const { policy } = await chrome.storage.local.get("policy");
  const norm = GrafanaProxyPolicy.normalizePolicy(policy, Date.now());
  if (norm.leaseExpired && policy) {
    const updated = { ...policy, accessMode: "read_only", writeExpiresAt: null };
    await chrome.storage.local.set({ policy: updated });
  }
  scheduleLeaseExpiryTimer(norm);
  return norm;
}

function scheduleLeaseExpiryTimer(effPolicy) {
  if (leaseExpiryTimer) {
    clearTimeout(leaseExpiryTimer);
    leaseExpiryTimer = null;
  }
  if (
    effPolicy.accessMode !== "read_only" &&
    typeof effPolicy.writeExpiresAt === "number"
  ) {
    const delay = Math.max(250, effPolicy.writeExpiresAt - Date.now() + 50);
    leaseExpiryTimer = setTimeout(async () => {
      await getEffectivePolicy();
      await refreshStatusAndBadge();
      sendWsTelemetry("status");
    }, Math.min(delay, 86_400_000));
  }
}

async function savePolicyUpdate(patch) {
  const { policy } = await chrome.storage.local.get("policy");
  const base = GrafanaProxyPolicy.normalizePolicy(policy, Date.now());
  const p = patch && typeof patch === "object" ? patch : {};

  const mergedInstanceSettings = { ...(base.instanceSettings || {}) };
  if (p.instanceSettings && typeof p.instanceSettings === "object") {
    for (const [instName, instPatch] of Object.entries(p.instanceSettings)) {
      const cleanName = String(instName || "").trim();
      if (!cleanName || !instPatch || typeof instPatch !== "object") continue;
      mergedInstanceSettings[cleanName] = {
        ...GrafanaProxyPolicy.DEFAULT_INSTANCE_SETTINGS,
        ...(mergedInstanceSettings[cleanName] || {}),
        ...instPatch,
      };
    }
  }

  const nextRaw = {
    ...base,
    ...p,
    instanceSettings: mergedInstanceSettings,
  };
  if (nextRaw.accessMode === "read_only") {
    nextRaw.writeExpiresAt = null;
  }
  const norm = GrafanaProxyPolicy.normalizePolicy(nextRaw, Date.now());
  await chrome.storage.local.set({ policy: norm });
  scheduleLeaseExpiryTimer(norm);
  await refreshStatusAndBadge();
  sendWsTelemetry("status");
  return norm;
}

// ---------------------------------------------------------------- Badge & Status Computation

const BADGE_STYLE = {
  ask: ["ASK", "#cf222e"],
  paused: ["PAUS", "#6e7781"],
  off: ["off", "#8c959f"],
  cfg: ["cfg", "#d97706"],
  auth: ["auth", "#d97706"],
  ok_wr: ["WR", "#d97706"],
  ok_ro: ["", "#1a7f37"],
};

async function refreshInstancePermissionsAndTabs(instances) {
  for (const inst of instances) {
    const domainAllowed = await chrome.permissions.contains({
      origins: [inst.originPattern],
    });
    const tabs = domainAllowed ? await findGrafanaTabs(inst) : [];
    const prev = instanceStates[inst.name] || {};
    const tabOpen = tabs.length > 0;
    let status = prev.status || (domainAllowed ? "ready" : "auth");
    if (!domainAllowed) {
      status = "auth";
    } else if (status === "auth" && prev.last_error === "not_authorized") {
      status = "ready";
    }
    instanceStates[inst.name] = {
      ...prev,
      domain_allowed: domainAllowed,
      tab_open: tabOpen,
      execution_mode: tabOpen
        ? "in_tab"
        : prev.execution_mode === "service_worker"
          ? "service_worker"
          : null,
      status,
      last_error: domainAllowed
        ? prev.last_error === "not_authorized"
          ? null
          : prev.last_error || null
        : "not_authorized",
    };
  }
}

async function computeStatusState() {
  const policy = await getEffectivePolicy();
  const { instances, defaultInstance } = await getStoredConfig();
  const wsConnected = Boolean(ws && ws.readyState === WebSocket.OPEN);

  await refreshInstancePermissionsAndTabs(instances);

  const missingAuthInstances = instances.filter((inst) => {
    const settings = getInstanceSettingsFor(policy, inst.name);
    if (!settings.enabled) return false;
    const st = instanceStates[inst.name];
    return !st || !st.domain_allowed;
  });

  if (pendingApprovals.size > 0) {
    return {
      badge: "ask",
      detail: `Waiting for human approval (${pendingApprovals.size} pending write)`,
      wsConnected,
      instances,
      defaultInstance,
      policy,
    };
  }

  if (!policy.enabled) {
    return {
      badge: "paused",
      detail: "Browser proxy is paused by user",
      wsConnected,
      instances,
      defaultInstance,
      policy,
    };
  }

  if (!wsConnected) {
    return {
      badge: "off",
      detail: "Local daemon not connected on 127.0.0.1:7788 (auto-starts on first CLI/MCP call)",
      wsConnected: false,
      instances,
      defaultInstance,
      policy,
    };
  }

  if (!instances.length) {
    return {
      badge: "cfg",
      detail: "No Grafana instances configured (run: grafana-connector config add <name> <url>)",
      wsConnected: true,
      instances,
      defaultInstance,
      policy,
    };
  }

  if (missingAuthInstances.length > 0) {
    const names = missingAuthInstances.map((i) => i.name).join(", ");
    return {
      badge: "auth",
      detail: `Domain permission required for: ${names} (click extension icon to authorize)`,
      wsConnected: true,
      instances,
      defaultInstance,
      policy,
    };
  }

  const isWriteMode = policy.accessMode !== "read_only";
  const modeDesc =
    policy.accessMode === "read_only"
      ? "Read-Only"
      : policy.accessMode === "selected_instances"
        ? `Writable: ${policy.writableInstances.join(", ") || "(none)"}`
        : "Writable: ALL enabled instances";

  return {
    badge: isWriteMode ? "ok_wr" : "ok_ro",
    detail: `Connected (${instances.length} instance${instances.length === 1 ? "" : "s"}) | ${modeDesc}`,
    wsConnected: true,
    instances,
    defaultInstance,
    policy,
  };
}

async function refreshStatusAndBadge() {
  const st = await computeStatusState();
  const [text, color] = BADGE_STYLE[st.badge] || ["", "#1a7f37"];
  await chrome.action.setBadgeText({ text });
  if (text) {
    await chrome.action.setBadgeBackgroundColor({ color });
  }
  await chrome.action.setTitle({
    title: `grafana-connector zero-trust proxy\n${st.detail}`,
  });
  return st;
}

// ---------------------------------------------------------------- Hybrid Execution Engine

function sanitizeRequestHeaders(rawHeaders) {
  const hdrs = { Accept: "application/json" };
  if (rawHeaders && typeof rawHeaders === "object") {
    for (const [k, v] of Object.entries(rawHeaders)) {
      const low = String(k || "").trim().toLowerCase();
      if (!SAFE_REQUEST_HEADERS.has(low)) continue;
      if (v === undefined || v === null) continue;
      hdrs[k] = String(v);
    }
  }
  return hdrs;
}

async function findGrafanaTabs(inst) {
  if (!inst) return [];
  try {
    const tabs = await chrome.tabs.query({ url: inst.originPattern });
    tabs.sort((a, b) => {
      const aUrl = String(a.url || "");
      const bUrl = String(b.url || "");
      const aExact = Number(aUrl.startsWith(inst.baseUrl));
      const bExact = Number(bUrl.startsWith(inst.baseUrl));
      if (aExact !== bExact) return bExact - aExact;

      const aPin = Number(Boolean(a.pinned));
      const bPin = Number(Boolean(b.pinned));
      if (aPin !== bPin) return bPin - aPin;

      const aAct = Number(Boolean(a.active));
      const bAct = Number(Boolean(b.active));
      if (aAct !== bAct) return bAct - aAct;

      const aLogin = aUrl.includes("/login") ? 1 : 0;
      const bLogin = bUrl.includes("/login") ? 1 : 0;
      return aLogin - bLogin;
    });
    for (const tab of tabs) {
      if (tab.id && tab.autoDiscardable !== false) {
        chrome.tabs.update(tab.id, { autoDiscardable: false }).catch(() => {});
      }
    }
    return tabs;
  } catch (_err) {
    return [];
  }
}

// Self-contained function executed inside the Grafana tab's Isolated World via chrome.scripting.executeScript.
// IMPORTANT: MUST NEVER return cookies, headers containing secrets, or tokens!
async function inPageGrafanaFetch(spec) {
  if (window.location.origin !== spec.expectedOrigin) {
    return {
      kind: "tab_on_sso",
      currentOrigin: window.location.origin,
    };
  }

  async function doFetch(urlPath, method, headers, body) {
    const init = {
      method,
      headers,
      credentials: "same-origin",
      redirect: "manual",
    };
    if (body !== null && body !== undefined && method !== "GET") {
      init.body = body;
    }
    return fetch(`${spec.baseUrl}${urlPath}`, init);
  }

  try {
    let resp = await doFetch(spec.urlPath, spec.method, spec.headers, spec.body);

    if (resp.type === "opaqueredirect") {
      return {
        kind: "sso_expired",
        detail: "SSO session expired (redirected to login). Refresh the Grafana tab in Chrome and sign in.",
      };
    }

    let ctype = resp.headers.get("content-type") || "";
    let text = await resp.text();

    // Auto-handle Grafana session token rotation once
    if (
      resp.status === 401 &&
      spec.urlPath !== "/api/user/auth-tokens/rotate" &&
      text.includes("session.token.rotate")
    ) {
      try {
        const rotResp = await doFetch(
          "/api/user/auth-tokens/rotate",
          "POST",
          { Accept: "application/json" },
          null
        );
        if (rotResp.type !== "opaqueredirect") {
          resp = await doFetch(spec.urlPath, spec.method, spec.headers, spec.body);
          if (resp.type === "opaqueredirect") {
            return {
              kind: "sso_expired",
              detail: "SSO session expired after token rotation. Refresh the Grafana tab in Chrome and sign in.",
            };
          }
          ctype = resp.headers.get("content-type") || "";
          text = await resp.text();
        }
      } catch (_rotErr) {
        // Fall through with original 401 response
      }
    }

    if (spec.urlPath.startsWith("/api/") && ctype.toLowerCase().includes("text/html")) {
      return {
        kind: "sso_expired",
        detail: "Grafana or outer SSO gateway returned an HTML login page. Refresh the Grafana tab in Chrome and sign in.",
      };
    }

    if (resp.status === 401) {
      return {
        kind: "unauthorized",
        status: 401,
        headers: { "content-type": ctype || "application/json" },
        body: text,
      };
    }

    let user = null;
    if ((spec.probeOnly || spec.urlPath === "/api/user") && resp.ok) {
      try {
        const parsed = JSON.parse(text);
        if (parsed && typeof parsed === "object") {
          const identity = parsed.email || parsed.login || null;
          if (identity) user = String(identity);
        }
      } catch (_err) {
        // Non-JSON /api/user body
      }
    }

    return {
      kind: "http_response",
      status: resp.status,
      headers: { "content-type": ctype || "application/json" },
      body: text,
      user,
    };
  } catch (err) {
    return {
      kind: "network_error",
      detail: `${err.name}: ${err.message}`,
    };
  }
}

function appendCsrfTabHint(bodyText, instName) {
  const hint = `Hint: Grafana or an upstream proxy returned HTTP 403 for a write via service-worker mode. Open & pin a tab for '${instName}' in Chrome via the grafana-connector popup so mutations run same-origin in-tab.`;
  try {
    const parsed = JSON.parse(bodyText);
    if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
      const msg = parsed.message ? `${parsed.message} (${hint})` : hint;
      return {
        body: JSON.stringify({ ...parsed, message: msg, hint }),
        hint,
      };
    }
  } catch (_err) {
    // Plain text body
  }
  return {
    body: bodyText ? `${bodyText}\n${hint}` : hint,
    hint,
  };
}

async function serviceWorkerGrafanaFetch(inst, reqSpec, safeHeaders) {
  const method = reqSpec.method || "GET";
  const urlPath = reqSpec.urlPath || "/api/user";
  const body = reqSpec.body ?? null;

  async function doFetch(pathStr, m, hdrs, b) {
    const init = {
      method: m,
      headers: hdrs,
      credentials: "include",
      redirect: "manual",
    };
    if (b !== null && b !== undefined && m !== "GET") {
      init.body = b;
    }
    return fetch(`${inst.baseUrl}${pathStr}`, init);
  }

  try {
    let resp = await doFetch(urlPath, method, safeHeaders, body);

    if (resp.type === "opaqueredirect") {
      instanceStates[inst.name] = {
        ...(instanceStates[inst.name] || {}),
        domain_allowed: true,
        tab_open: false,
        execution_mode: "service_worker",
        status: "login_required",
        last_error: "SSO session expired (redirected to login)",
        checked_at: Date.now(),
      };
      return {
        ok: false,
        error_kind: "auth",
        status: 401,
        execution_mode: "service_worker",
        error: `SSO session expired for '${inst.name}' (${inst.baseUrl}). Open & pin the Grafana tab via the extension popup and sign in.`,
      };
    }

    let ctype = resp.headers.get("content-type") || "";
    let text = await resp.text();

    // Auto-handle Grafana session token rotation once
    if (
      resp.status === 401 &&
      urlPath !== "/api/user/auth-tokens/rotate" &&
      text.includes("session.token.rotate")
    ) {
      try {
        const rotResp = await doFetch(
          "/api/user/auth-tokens/rotate",
          "POST",
          { Accept: "application/json" },
          null
        );
        if (rotResp.type !== "opaqueredirect") {
          resp = await doFetch(urlPath, method, safeHeaders, body);
          if (resp.type === "opaqueredirect") {
            instanceStates[inst.name] = {
              ...(instanceStates[inst.name] || {}),
              domain_allowed: true,
              tab_open: false,
              execution_mode: "service_worker",
              status: "login_required",
              last_error: "SSO session expired after token rotation",
              checked_at: Date.now(),
            };
            return {
              ok: false,
              error_kind: "auth",
              status: 401,
              execution_mode: "service_worker",
              error: `SSO session expired for '${inst.name}' (${inst.baseUrl}). Open & pin the Grafana tab and sign in.`,
            };
          }
          ctype = resp.headers.get("content-type") || "";
          text = await resp.text();
        }
      } catch (_rotErr) {
        // Keep original 401
      }
    }

    if (urlPath.startsWith("/api/") && ctype.toLowerCase().includes("text/html")) {
      instanceStates[inst.name] = {
        ...(instanceStates[inst.name] || {}),
        domain_allowed: true,
        tab_open: false,
        execution_mode: "service_worker",
        status: "login_required",
        last_error: "HTML login page returned by SSO gateway",
        checked_at: Date.now(),
      };
      return {
        ok: false,
        error_kind: "auth",
        status: 401,
        execution_mode: "service_worker",
        error: `Grafana or SSO gateway returned an HTML login challenge for '${inst.name}' (${inst.baseUrl}). Open & pin the Grafana tab and sign in.`,
      };
    }

    if (resp.status === 401) {
      instanceStates[inst.name] = {
        ...(instanceStates[inst.name] || {}),
        domain_allowed: true,
        tab_open: false,
        execution_mode: "service_worker",
        status: "login_required",
        last_error: "HTTP 401 Unauthorized",
        checked_at: Date.now(),
      };
      return {
        ok: false,
        error_kind: "auth",
        status: 401,
        execution_mode: "service_worker",
        error: `Grafana session is not authenticated for '${inst.name}' (${inst.baseUrl}). Open the Grafana tab in Chrome and complete SSO login.`,
      };
    }

    let user = (instanceStates[inst.name] && instanceStates[inst.name].user) || null;
    if ((reqSpec.probeOnly || urlPath === "/api/user") && resp.ok) {
      try {
        const parsed = JSON.parse(text);
        if (parsed && typeof parsed === "object") {
          const identity = parsed.email || parsed.login || null;
          if (identity) user = String(identity);
        }
      } catch (_err) {
        // Ignore
      }
    }

    instanceStates[inst.name] = {
      ...(instanceStates[inst.name] || {}),
      domain_allowed: true,
      tab_open: false,
      execution_mode: "service_worker",
      user,
      status: "ok",
      last_error: null,
      checked_at: Date.now(),
    };

    let finalBody = text;
    let hint = undefined;
    if (resp.status === 403 && method !== "GET") {
      const augmented = appendCsrfTabHint(text, inst.name);
      finalBody = augmented.body;
      hint = augmented.hint;
    }

    const resObj = {
      ok: true,
      status: resp.status,
      headers: { "content-type": ctype || "application/json" },
      body: finalBody,
      execution_mode: "service_worker",
    };
    if (hint) resObj.hint = hint;
    return resObj;
  } catch (err) {
    const detail = `${err.name}: ${err.message}`;
    instanceStates[inst.name] = {
      ...(instanceStates[inst.name] || {}),
      domain_allowed: true,
      tab_open: false,
      execution_mode: "service_worker",
      status: "error",
      last_error: detail,
      checked_at: Date.now(),
    };
    return {
      ok: false,
      error_kind: "upstream",
      status: 502,
      execution_mode: "service_worker",
      error: `Service-worker fetch to ${inst.baseUrl} failed: ${detail}`,
    };
  }
}

async function executeForInstance(inst, reqSpec, instSettings) {
  const allowed = await chrome.permissions.contains({ origins: [inst.originPattern] });
  if (!allowed) {
    instanceStates[inst.name] = {
      ...(instanceStates[inst.name] || {}),
      domain_allowed: false,
      tab_open: false,
      status: "auth",
      last_error: "not_authorized",
      checked_at: Date.now(),
    };
    return {
      ok: false,
      error_kind: "auth",
      error: `Chrome extension is not yet authorized for ${inst.host} (instance '${inst.name}'). Click the grafana-connector extension icon in Chrome to authorize.`,
    };
  }

  const safeHeaders = sanitizeRequestHeaders(reqSpec.headers);
  const tabs = await findGrafanaTabs(inst);

  // Branch 1: Execute in-tab when at least one matching tab is open
  if (tabs.length > 0) {
    let lastFailure = null;
    for (const tab of tabs) {
      if (!tab.id) continue;
      try {
        const injected = await chrome.scripting.executeScript({
          target: { tabId: tab.id },
          func: inPageGrafanaFetch,
          args: [
            {
              expectedOrigin: inst.expectedOrigin,
              baseUrl: inst.baseUrl,
              urlPath: reqSpec.urlPath || "/api/user",
              method: reqSpec.method || "GET",
              headers: safeHeaders,
              body: reqSpec.body ?? null,
              probeOnly: Boolean(reqSpec.probeOnly),
            },
          ],
        });

        const res = injected && injected[0] && injected[0].result;
        if (!res) continue;

        if (res.kind === "http_response") {
          const prevUser =
            (instanceStates[inst.name] && instanceStates[inst.name].user) || null;
          instanceStates[inst.name] = {
            ...(instanceStates[inst.name] || {}),
            domain_allowed: true,
            tab_open: true,
            execution_mode: "in_tab",
            user: res.user || prevUser,
            status: "ok",
            last_error: null,
            checked_at: Date.now(),
          };
          return {
            ok: true,
            status: res.status,
            headers: res.headers,
            body: res.body,
            execution_mode: "in_tab",
          };
        }

        if (res.kind === "unauthorized") {
          lastFailure = {
            ok: false,
            error_kind: "auth",
            status: 401,
            execution_mode: "in_tab",
            error: `Grafana tab (${inst.baseUrl}) returned HTTP 401 Unauthorized. Refresh the tab and sign in again.`,
          };
          continue;
        }

        if (res.kind === "sso_expired" || res.kind === "tab_on_sso") {
          lastFailure = {
            ok: false,
            error_kind: "auth",
            status: 401,
            execution_mode: "in_tab",
            error:
              res.detail ||
              `Grafana tab is redirected to SSO login (${res.currentOrigin}). Complete SSO login in Chrome.`,
          };
          continue;
        }

        if (res.kind === "network_error") {
          lastFailure = {
            ok: false,
            error_kind: "upstream",
            status: 502,
            execution_mode: "in_tab",
            error: `In-tab fetch to ${inst.baseUrl} failed: ${res.detail}`,
          };
        }
      } catch (err) {
        lastFailure = {
          ok: false,
          error_kind: "auth",
          execution_mode: "in_tab",
          error: `Could not access Grafana tab (${err.message}). Refresh the ${inst.baseUrl} tab in Chrome.`,
        };
      }
    }

    instanceStates[inst.name] = {
      ...(instanceStates[inst.name] || {}),
      domain_allowed: true,
      tab_open: true,
      execution_mode: "in_tab",
      status: lastFailure && lastFailure.error_kind === "auth" ? "login_required" : "error",
      last_error: (lastFailure && lastFailure.error) || "In-tab execution failed",
      checked_at: Date.now(),
    };
    return (
      lastFailure || {
        ok: false,
        error_kind: "auth",
        execution_mode: "in_tab",
        error: `Unable to execute request in Grafana tab (${inst.baseUrl}). Refresh the tab and verify SSO login.`,
      }
    );
  }

  // Branch 2: No open tab — enforce tabOnly if configured, else fallback to service-worker fetch
  if (instSettings && instSettings.tabOnly === true) {
    instanceStates[inst.name] = {
      ...(instanceStates[inst.name] || {}),
      domain_allowed: true,
      tab_open: false,
      execution_mode: null,
      status: "tab_required",
      last_error: "Tab-only mode requires an open Grafana tab",
      checked_at: Date.now(),
    };
    return {
      ok: false,
      error_kind: "auth",
      error: `Tab-only mode is enabled for instance '${inst.name}' (${inst.baseUrl}). Open & pin a tab via the extension popup.`,
    };
  }

  return serviceWorkerGrafanaFetch(inst, reqSpec, safeHeaders);
}

// ---------------------------------------------------------------- Out-of-Band Human Approval

function requestHumanApproval({ inst, decision, rawBody, daemonMeta }) {
  const id = `appr_${Date.now()}_${Math.random().toString(36).slice(2, 10)}`;
  const now = Date.now();
  const expiresAt = now + APPROVAL_TIMEOUT_MS;

  return new Promise((resolve) => {
    let settled = false;
    const entry = {
      id,
      createdAt: now,
      expiresAt,
      instance: inst.name,
      grafanaUrl: inst.baseUrl,
      decision: {
        tier: decision.tier,
        action: decision.action,
        method: decision.method,
        canonicalUrlPath: decision.canonicalUrlPath,
        instance: decision.instance,
        instanceProtected: Boolean(decision.instanceProtected),
        target: decision.target || decision.canonicalUrlPath,
      },
      rawBody: rawBody ?? null,
      daemonMeta: daemonMeta && typeof daemonMeta === "object" ? daemonMeta : null,
      windowId: null,
      timer: null,
      finish: (approved, reason = "") => {
        if (settled) return;
        settled = true;
        if (entry.timer) clearTimeout(entry.timer);
        pendingApprovals.delete(id);
        if (entry.windowId !== null) {
          const wid = entry.windowId;
          entry.windowId = null;
          chrome.windows.remove(wid).catch(() => {});
        }
        refreshStatusAndBadge();
        resolve({ approved, reason });
      },
    };

    entry.timer = setTimeout(() => {
      entry.finish(false, "Timed out after 120s waiting for human approval in Chrome");
    }, APPROVAL_TIMEOUT_MS);

    pendingApprovals.set(id, entry);
    refreshStatusAndBadge();

    chrome.windows
      .create({
        url: chrome.runtime.getURL(`approve.html?id=${encodeURIComponent(id)}`),
        type: "popup",
        focused: true,
        width: 680,
        height: 660,
      })
      .then((win) => {
        if (settled) {
          if (win && win.id) chrome.windows.remove(win.id).catch(() => {});
          return;
        }
        entry.windowId = win && win.id ? win.id : null;
      })
      .catch((err) => {
        entry.finish(false, `Could not open Chrome approval dialog: ${err.message}`);
      });
  });
}

chrome.windows.onRemoved.addListener((closedWindowId) => {
  for (const entry of pendingApprovals.values()) {
    if (entry.windowId === closedWindowId) {
      entry.windowId = null;
      entry.finish(false, "Approval dialog was closed by user");
    }
  }
});

// ---------------------------------------------------------------- RPC Request Handler

async function handleRpcRequest(msg) {
  const policy = await getEffectivePolicy();
  let { instances } = await getStoredConfig();
  if (!instances.length) {
    await fetchDaemonConfigHttp();
    ({ instances } = await getStoredConfig());
  }

  const requestedInstance = String(msg.instance || "").trim();
  if (!requestedInstance) {
    return {
      ok: false,
      error_kind: "bad_request",
      error: "RPC request must specify a configured Grafana instance name.",
    };
  }

  const inst = instances.find((i) => i.name === requestedInstance);
  if (!inst) {
    return {
      ok: false,
      error_kind: "bad_request",
      error: `Grafana instance '${requestedInstance}' is not in the browser proxy's synced configuration. Refusing unconfigured target.`,
    };
  }

  const decision = GrafanaProxyPolicy.evaluateRequest({
    instance: inst.name,
    method: msg.method,
    path: msg.path,
    params: msg.params,
    body: msg.body,
    policy,
    nowMs: Date.now(),
  });

  if (!decision.allowed) {
    return {
      ok: false,
      error_kind: decision.errorKind || "forbidden",
      error: decision.error,
    };
  }

  if (decision.isWrite && decision.requiresApproval) {
    const approval = await requestHumanApproval({
      inst,
      decision,
      rawBody: msg.body,
      daemonMeta: msg.meta,
    });
    if (!approval.approved) {
      return {
        ok: false,
        error_kind: "forbidden",
        error: `Rejected in Chrome out-of-band approval: ${approval.reason || "User declined"}`,
      };
    }

    // TOCTOU recheck: ensure policy/lease/config did not change while dialog was open
    const freshPolicy = await getEffectivePolicy();
    const { instances: freshInstances } = await getStoredConfig();
    const freshInst = freshInstances.find((i) => i.name === inst.name);
    if (!freshInst || freshInst.baseUrl !== inst.baseUrl) {
      return {
        ok: false,
        error_kind: "forbidden",
        error: `Grafana instance '${inst.name}' configuration changed during approval; request aborted.`,
      };
    }
    const recheck = GrafanaProxyPolicy.evaluateRequest({
      instance: freshInst.name,
      method: msg.method,
      path: msg.path,
      params: msg.params,
      body: msg.body,
      policy: freshPolicy,
      nowMs: Date.now(),
    });
    if (!recheck.allowed) {
      return {
        ok: false,
        error_kind: recheck.errorKind || "forbidden",
        error: recheck.error,
      };
    }
  }

  const latestPolicy = await getEffectivePolicy();
  const instSettings = getInstanceSettingsFor(latestPolicy, inst.name);

  return executeForInstance(
    inst,
    {
      method: decision.method,
      urlPath: decision.canonicalUrlPath,
      headers: msg.headers || {},
      body: msg.body ?? null,
    },
    instSettings
  );
}

// ---------------------------------------------------------------- Reverse WebSocket Client

function publicPolicySummary(eff) {
  return {
    enabled: eff.enabled,
    accessMode: eff.accessMode,
    writableInstances: eff.writableInstances,
    writeExpiresAt: eff.writeExpiresAt,
    approvalMode: eff.approvalMode,
    protectedInstances: eff.protectedInstances,
    instanceSettings: eff.instanceSettings,
  };
}

function buildInstancesTelemetry(instances, eff) {
  const out = {};
  for (const inst of instances) {
    const st = instanceStates[inst.name] || {};
    const settings = getInstanceSettingsFor(eff, inst.name);
    out[inst.name] = {
      url: inst.baseUrl,
      host: inst.host,
      domain_allowed: Boolean(st.domain_allowed),
      tab_open: Boolean(st.tab_open),
      execution_mode: st.execution_mode || null,
      user: st.user || null,
      status: st.status || (st.domain_allowed ? "ready" : "auth"),
      last_error: st.last_error || null,
      enabled: settings.enabled,
      allow_sql: settings.allowSql,
      tab_only: settings.tabOnly,
      protected: GrafanaProxyPolicy.isInstanceProtected(
        inst.name,
        eff.protectedInstances
      ),
    };
  }
  return out;
}

async function sendWsTelemetry(type = "status") {
  if (!ws || ws.readyState !== WebSocket.OPEN) return;
  const eff = await getEffectivePolicy();
  const { instances } = await getStoredConfig();
  try {
    ws.send(
      JSON.stringify({
        type,
        extension_version: EXT_VERSION,
        policy: publicPolicySummary(eff),
        instances: buildInstancesTelemetry(instances, eff),
      })
    );
  } catch (_err) {
    // Socket closing
  }
}

function clearWsTimers() {
  if (heartbeatTimer) {
    clearInterval(heartbeatTimer);
    heartbeatTimer = null;
  }
  if (reconnectTimer) {
    clearTimeout(reconnectTimer);
    reconnectTimer = null;
  }
}

function scheduleReconnect(immediate = false) {
  if (reconnectTimer) clearTimeout(reconnectTimer);
  const delay = immediate
    ? 50
    : RECONNECT_DELAYS_MS[Math.min(reconnectAttempt, RECONNECT_DELAYS_MS.length - 1)];
  reconnectAttempt++;
  reconnectTimer = setTimeout(() => {
    reconnectTimer = null;
    connectWebSocket();
  }, delay);
}

function connectWebSocket() {
  if (
    wsConnecting ||
    (ws && (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING))
  ) {
    return;
  }
  wsConnecting = true;
  let sock;
  try {
    sock = new WebSocket(WS_URL);
  } catch (_err) {
    wsConnecting = false;
    scheduleReconnect(false);
    return;
  }

  ws = sock;

  sock.onopen = async () => {
    wsConnecting = false;
    reconnectAttempt = 0;
    clearWsTimers();
    heartbeatTimer = setInterval(() => {
      sendWsTelemetry("ping");
    }, HEARTBEAT_MS);
    await refreshStatusAndBadge();
    await sendWsTelemetry("hello");
  };

  sock.onmessage = async (ev) => {
    let msg;
    try {
      msg = JSON.parse(String(ev.data || ""));
    } catch (_err) {
      return;
    }
    if (!msg || typeof msg !== "object") return;

    if (msg.type === "welcome" || msg.type === "pong" || msg.type === "config_update") {
      if (msg.config) {
        await applyDaemonConfig(msg.config);
      }
      await refreshStatusAndBadge();
      if (msg.type === "welcome" || msg.type === "config_update") {
        sendWsTelemetry("status");
      }
      return;
    }

    if (msg.type === "rpc_request" && msg.id) {
      const result = await handleRpcRequest(msg);
      const eff = await getEffectivePolicy();
      const { instances } = await getStoredConfig();
      await refreshStatusAndBadge();
      if (sock.readyState === WebSocket.OPEN) {
        sock.send(
          JSON.stringify({
            type: "rpc_response",
            id: msg.id,
            ...result,
            policy: publicPolicySummary(eff),
            instances: buildInstancesTelemetry(instances, eff),
          })
        );
      }
    }
  };

  sock.onerror = () => {
    // onclose handles cleanup and retry
  };

  sock.onclose = async () => {
    wsConnecting = false;
    if (ws === sock) {
      ws = null;
    }
    if (heartbeatTimer) {
      clearInterval(heartbeatTimer);
      heartbeatTimer = null;
    }
    await refreshStatusAndBadge();
    scheduleReconnect(false);
  };
}

// ---------------------------------------------------------------- Popup & Approval IPC

async function probeAllInstances() {
  const policy = await getEffectivePolicy();
  const { instances } = await getStoredConfig();
  await refreshInstancePermissionsAndTabs(instances);

  await Promise.all(
    instances.map(async (inst) => {
      const st = instanceStates[inst.name];
      if (!st || !st.domain_allowed) return;
      const instSettings = getInstanceSettingsFor(policy, inst.name);
      if (!st.tab_open && instSettings.tabOnly) {
        instanceStates[inst.name] = {
          ...st,
          status: "tab_required",
          execution_mode: null,
          last_error: "Tab-only mode requires an open Grafana tab",
          checked_at: Date.now(),
        };
        return;
      }
      await executeForInstance(
        inst,
        { method: "GET", urlPath: "/api/user", probeOnly: true },
        instSettings
      );
    })
  );

  await refreshStatusAndBadge();
  sendWsTelemetry("status");
  return instanceStates;
}

chrome.runtime.onMessage.addListener((msg, sender, sendResponse) => {
  if (!msg || typeof msg !== "object" || sender.id !== chrome.runtime.id) {
    return false;
  }

  if (msg.type === "get_state") {
    (async () => {
      if (!ws || ws.readyState !== WebSocket.OPEN) {
        await fetchDaemonConfigHttp();
        connectWebSocket();
      }
      const fresh = await refreshStatusAndBadge();
      const pendingList = Array.from(pendingApprovals.values()).map((e) => ({
        id: e.id,
        instance: e.instance,
        target: e.decision.target,
        tier: e.decision.tier,
        action: e.decision.action,
        windowId: e.windowId,
      }));
      sendResponse({
        ok: true,
        wsConnected: fresh.wsConnected,
        instances: fresh.instances,
        defaultInstance: fresh.defaultInstance,
        policy: fresh.policy,
        instanceStates,
        detail: fresh.detail,
        badge: fresh.badge,
        pendingApprovals: pendingList,
      });
    })();
    return true;
  }

  if (msg.type === "update_policy") {
    (async () => {
      const norm = await savePolicyUpdate(msg.patch || {});
      sendResponse({ ok: true, policy: norm });
    })();
    return true;
  }

  if (msg.type === "reconnect_ws") {
    (async () => {
      await fetchDaemonConfigHttp();
      reconnectAttempt = 0;
      connectWebSocket();
      await new Promise((r) => setTimeout(r, 250));
      const st = await refreshStatusAndBadge();
      sendResponse({ ok: true, wsConnected: st.wsConnected, detail: st.detail });
    })();
    return true;
  }

  if (msg.type === "open_grafana_tab") {
    (async () => {
      let { instances, defaultInstance } = await getStoredConfig();
      if (!instances.length) {
        await fetchDaemonConfigHttp();
        ({ instances, defaultInstance } = await getStoredConfig());
      }
      const targetName = String(msg.instance || defaultInstance || "").trim();
      const inst =
        instances.find((i) => i.name === targetName) || instances[0] || null;
      if (!inst) {
        sendResponse({ ok: false, error: "No Grafana instance configured yet." });
        return;
      }
      const existing = await findGrafanaTabs(inst);
      if (existing.length > 0 && existing[0].id) {
        const tab = existing[0];
        await chrome.tabs.update(tab.id, {
          active: true,
          pinned: true,
          autoDiscardable: false,
        });
        if (tab.windowId) {
          await chrome.windows.update(tab.windowId, { focused: true }).catch(() => {});
        }
        await refreshStatusAndBadge();
        sendResponse({ ok: true, tabId: tab.id, reused: true, instance: inst.name });
        return;
      }
      const created = await chrome.tabs.create({
        url: inst.url,
        pinned: true,
        active: true,
      });
      if (created.id) {
        await chrome.tabs
          .update(created.id, { autoDiscardable: false })
          .catch(() => {});
      }
      await refreshStatusAndBadge();
      sendResponse({ ok: true, tabId: created.id, reused: false, instance: inst.name });
    })();
    return true;
  }

  if (msg.type === "probe_instances") {
    (async () => {
      const states = await probeAllInstances();
      sendResponse({ ok: true, instanceStates: states });
    })();
    return true;
  }

  if (msg.type === "focus_approval") {
    const entry = pendingApprovals.get(String(msg.id || ""));
    if (entry && entry.windowId !== null) {
      chrome.windows.update(entry.windowId, { focused: true }).catch(() => {});
      sendResponse({ ok: true });
    } else {
      sendResponse({ ok: false });
    }
    return false;
  }

  if (msg.type === "get_approval") {
    const approvePrefix = chrome.runtime.getURL("approve.html");
    if (!sender.url || !sender.url.startsWith(approvePrefix)) {
      sendResponse({ ok: false, error: "Unauthorized sender" });
      return false;
    }
    const entry = pendingApprovals.get(String(msg.id || ""));
    if (!entry) {
      sendResponse({
        ok: false,
        error: "Approval request expired or already handled.",
      });
      return false;
    }
    sendResponse({
      ok: true,
      approval: {
        id: entry.id,
        createdAt: entry.createdAt,
        expiresAt: entry.expiresAt,
        instance: entry.instance,
        grafanaUrl: entry.grafanaUrl,
        decision: entry.decision,
        rawBody: entry.rawBody,
        daemonMeta: entry.daemonMeta,
      },
    });
    return false;
  }

  if (msg.type === "resolve_approval") {
    const approvePrefix = chrome.runtime.getURL("approve.html");
    if (!sender.url || !sender.url.startsWith(approvePrefix)) {
      sendResponse({ ok: false, error: "Unauthorized sender" });
      return false;
    }
    const entry = pendingApprovals.get(String(msg.id || ""));
    if (!entry) {
      sendResponse({ ok: false, error: "Approval request already closed." });
      return false;
    }
    entry.finish(Boolean(msg.approved), msg.approved ? "" : "Rejected by user");
    sendResponse({ ok: true });
    return false;
  }

  return false;
});

// ---------------------------------------------------------------- Lifecycle Hooks

chrome.tabs.onUpdated.addListener(async (_tabId, changeInfo, tab) => {
  if (changeInfo.status !== "complete") return;
  const { instances } = await getStoredConfig();
  const matched = instances.find(
    (inst) => tab.url && tab.url.startsWith(inst.expectedOrigin)
  );
  if (matched) {
    if (tab.id) {
      chrome.tabs.update(tab.id, { autoDiscardable: false }).catch(() => {});
    }
    const policy = await getEffectivePolicy();
    const instSettings = getInstanceSettingsFor(policy, matched.name);
    await executeForInstance(
      matched,
      { method: "GET", urlPath: "/api/user", probeOnly: true },
      instSettings
    );
    await refreshStatusAndBadge();
    sendWsTelemetry("status");
  }
  connectWebSocket();
});

chrome.tabs.onRemoved.addListener(() => {
  setTimeout(async () => {
    await refreshStatusAndBadge();
    sendWsTelemetry("status");
  }, 200);
});

chrome.runtime.onInstalled.addListener(async () => {
  chrome.alarms.create("proxy-watchdog", { periodInMinutes: 0.5 });
  await getEffectivePolicy();
  await fetchDaemonConfigHttp();
  connectWebSocket();
  await refreshStatusAndBadge();
});

chrome.runtime.onStartup.addListener(async () => {
  chrome.alarms.create("proxy-watchdog", { periodInMinutes: 0.5 });
  await fetchDaemonConfigHttp();
  connectWebSocket();
  await refreshStatusAndBadge();
});

chrome.alarms.onAlarm.addListener(async (alarm) => {
  if (alarm.name === "proxy-watchdog") {
    await getEffectivePolicy();
    if (!ws || ws.readyState !== WebSocket.OPEN) {
      await fetchDaemonConfigHttp();
      connectWebSocket();
    } else {
      sendWsTelemetry("ping");
    }
    await refreshStatusAndBadge();
  }
});

// Initial boot when Service Worker wakes up
(async () => {
  await getEffectivePolicy();
  await fetchDaemonConfigHttp();
  connectWebSocket();
  await refreshStatusAndBadge();
})();
