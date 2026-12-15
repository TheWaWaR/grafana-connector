const $ = (id) => document.getElementById(id);
const I18n = globalThis.GrafanaProxyI18n;
const Policy = globalThis.GrafanaProxyPolicy;

let currentLang = I18n.DEFAULT_LANG;
let currentState = null;
let leaseInterval = null;
let probing = false;

function tr(key, vars) {
  return I18n.t(currentLang, key, vars);
}

function applyStaticTranslations() {
  document.documentElement.lang = currentLang === "zh" ? "zh-CN" : "en";
  document.title = tr("appTitle");

  $("txtAppTitle").textContent = tr("appTitle");
  $("txtZeroDiskTag").textContent = tr("zeroDiskTag");
  $("btnLang").textContent = tr("langToggle");
  $("btnLang").title = tr("langToggleTitle");

  $("btnFocusApproval").textContent = tr("btnFocusApproval");
  $("lblEnableProxy").textContent = tr("enableProxy");
  $("lblDaemon").textContent = tr("labelDaemon");
  $("btnAuthorizeAll").textContent = tr("btnAuthorizeAll");
  $("btnProbe").textContent = probing ? tr("probing") : tr("btnProbeInstances");
  $("btnReconnect").textContent = tr("btnReconnect");

  $("lblInstancesTitle").textContent = tr("instancesTitle");
  $("lblWriteScopeTitle").textContent = tr("writeScopeTitle");

  $("lblModeReadOnlyTitle").textContent = tr("modeReadOnlyTitle");
  $("lblModeReadOnlyDesc").textContent = tr("modeReadOnlyDesc");
  $("lblModeSelectedTitle").textContent = tr("modeSelectedTitle");
  $("lblModeSelectedDesc").textContent = tr("modeSelectedDesc");
  $("lblModeAllTitle").textContent = tr("modeAllTitle");
  $("lblModeAllDesc").textContent = tr("modeAllDesc");

  $("lblLease").textContent = tr("leaseLabel");
  $("optLease30m").textContent = tr("lease30m");
  $("optLease2h").textContent = tr("lease2h");
  $("optLeaseForever").textContent = tr("leaseForever");

  $("lblApprovalTitle").textContent = tr("approvalCardTitle");
  $("lblApprovalHighRiskTitle").textContent = tr("approvalHighRiskTitle");
  $("lblApprovalHighRiskDesc").textContent = tr("approvalHighRiskDesc");
  $("lblApprovalAllWritesTitle").textContent = tr("approvalAllWritesTitle");
  $("lblApprovalAllWritesDesc").textContent = tr("approvalAllWritesDesc");
}

function getInstanceSettings(pol, name) {
  const raw = pol && pol.instanceSettings && pol.instanceSettings[name];
  if (!raw || typeof raw !== "object") {
    return { ...Policy.DEFAULT_INSTANCE_SETTINGS };
  }
  return {
    enabled: raw.enabled !== false,
    allowSql: raw.allowSql !== false,
    tabOnly: Boolean(raw.tabOnly),
  };
}

function formatRemainingLease(expiresAt) {
  if (!expiresAt) return tr("leasePermanent");
  const remSec = Math.max(0, Math.ceil((expiresAt - Date.now()) / 1000));
  if (remSec <= 0) return tr("leaseExpired");
  const mins = Math.ceil(remSec / 60);
  if (mins >= 60) {
    return tr("leaseRemainingHours", {
      h: Math.floor(mins / 60),
      m: mins % 60,
    });
  }
  return tr("leaseRemainingMins", { m: mins });
}

function updateLeaseLabel() {
  const el = $("txtLease");
  const pol = currentState && currentState.policy;
  if (!pol || pol.accessMode === "read_only") {
    el.textContent = "";
    return;
  }
  el.textContent = formatRemainingLease(pol.writeExpiresAt);
}

function computeExpiresAtFromSelect() {
  const mins = Number($("selDuration").value || "30");
  if (!mins || mins <= 0) return null;
  return Date.now() + mins * 60_000;
}

function describeInstanceStatus(inst, instState, settings) {
  const st = instState || {};
  if (!st.domain_allowed) {
    return {
      cls: "warn",
      text: tr("statusNotAuthorized", { host: inst.host }),
    };
  }
  if (!st.tab_open && settings.tabOnly) {
    return {
      cls: "warn",
      text: tr("statusTabOnlyRequired"),
    };
  }
  if (st.status === "login_required") {
    const modeText =
      st.execution_mode === "in_tab" ? tr("modeInTab") : tr("modeServiceWorker");
    return {
      cls: "warn",
      text: tr("statusLoginRequired", { mode: modeText }),
    };
  }
  if (st.status === "error" && st.last_error) {
    return {
      cls: "err",
      text: tr("statusError", { error: st.last_error }),
    };
  }
  if (st.tab_open) {
    return {
      cls: "ok",
      text: st.user
        ? tr("statusReadyInTabUser", { user: st.user })
        : tr("statusReadyInTab"),
    };
  }
  return {
    cls: "ok",
    text: st.user
      ? tr("statusReadySwUser", { user: st.user })
      : tr("statusReadySw"),
  };
}

function getUnauthorizedOriginPatterns(st) {
  const instances = (st && st.instances) || [];
  const states = (st && st.instanceStates) || {};
  const patterns = [];
  for (const inst of instances) {
    const ist = states[inst.name];
    if (!ist || !ist.domain_allowed) {
      patterns.push(inst.originPattern);
    }
  }
  return Array.from(new Set(patterns));
}

function renderInstances(st) {
  const listEl = $("instancesList");
  listEl.textContent = "";

  const instances = st.instances || [];
  const states = st.instanceStates || {};
  const pol = st.policy || Policy.DEFAULT_POLICY;

  $("txtInstancesCount").textContent = instances.length
    ? tr("instancesCount", { count: instances.length })
    : "";

  if (!instances.length) {
    const empty = document.createElement("div");
    empty.className = "muted";
    empty.textContent = tr("noInstances");
    listEl.append(empty);
    return;
  }

  for (const inst of instances) {
    const ist = states[inst.name] || {};
    const settings = getInstanceSettings(pol, inst.name);
    const isDefault = inst.name === st.defaultInstance;
    const isProtected = Policy.isInstanceProtected(
      inst.name,
      pol.protectedInstances
    );

    const card = document.createElement("div");
    card.className = settings.enabled ? "inst-item" : "inst-item disabled";

    // Top row: instance name + badges
    const top = document.createElement("div");
    top.className = "inst-top";

    const nameRow = document.createElement("div");
    nameRow.className = "inst-name-row";

    const nameSpan = document.createElement("span");
    nameSpan.className = "inst-name";
    nameSpan.textContent = inst.name;
    nameRow.append(nameSpan);

    if (isDefault) {
      const b = document.createElement("span");
      b.className = "pill pill-default";
      b.textContent = tr("badgeDefault");
      nameRow.append(b);
    }
    if (isProtected) {
      const b = document.createElement("span");
      b.className = "pill pill-protected";
      b.textContent = tr("badgeProtected");
      nameRow.append(b);
    }
    if (!settings.enabled) {
      const b = document.createElement("span");
      b.className = "pill pill-disabled";
      b.textContent = tr("badgeDisabled");
      nameRow.append(b);
    }

    top.append(nameRow);
    card.append(top);

    // URL line
    const urlDiv = document.createElement("div");
    urlDiv.className = "inst-url mono";
    urlDiv.textContent = inst.baseUrl;
    card.append(urlDiv);

    // Status line
    const statusInfo = describeInstanceStatus(inst, ist, settings);
    const statusDiv = document.createElement("div");
    statusDiv.className = `inst-status ${statusInfo.cls}`;
    statusDiv.textContent = statusInfo.text;
    card.append(statusDiv);

    // Footer: inline toggles + action buttons
    const footer = document.createElement("div");
    footer.className = "inst-footer";

    const toggles = document.createElement("div");
    toggles.className = "inst-toggles";

    const makeToggle = (labelText, titleText, checked, field) => {
      const lbl = document.createElement("label");
      lbl.className = "mini-toggle";
      lbl.title = titleText;
      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.checked = checked;
      cb.addEventListener("change", () => {
        pushPolicyPatch({
          instanceSettings: {
            [inst.name]: { [field]: cb.checked },
          },
        });
      });
      const txt = document.createElement("span");
      txt.textContent = labelText;
      lbl.append(cb, txt);
      return lbl;
    };

    toggles.append(
      makeToggle(
        tr("toggleEnabled"),
        tr("toggleEnabledTitle"),
        settings.enabled,
        "enabled"
      ),
      makeToggle(
        tr("toggleSql"),
        tr("toggleSqlTitle"),
        settings.allowSql,
        "allowSql"
      ),
      makeToggle(
        tr("toggleTabOnly"),
        tr("toggleTabOnlyTitle"),
        settings.tabOnly,
        "tabOnly"
      )
    );

    const actions = document.createElement("div");
    actions.className = "inst-actions";

    if (!ist.domain_allowed) {
      const authBtn = document.createElement("button");
      authBtn.type = "button";
      authBtn.className = "primary sm";
      authBtn.textContent = tr("btnAuthorize");
      authBtn.addEventListener("click", async () => {
        const granted = await chrome.permissions.request({
          origins: [inst.originPattern],
        });
        if (granted) {
          await init(true);
        }
      });
      actions.append(authBtn);
    }

    const tabBtn = document.createElement("button");
    tabBtn.type = "button";
    tabBtn.className = "sm";
    tabBtn.textContent = tr("btnOpenPinTab");
    tabBtn.addEventListener("click", async () => {
      if (!ist.domain_allowed) {
        const granted = await chrome.permissions.request({
          origins: [inst.originPattern],
        });
        if (!granted) return;
      }
      await chrome.runtime.sendMessage({
        type: "open_grafana_tab",
        instance: inst.name,
      });
      setTimeout(() => init(false), 350);
    });
    actions.append(tabBtn);

    footer.append(toggles, actions);
    card.append(footer);
    listEl.append(card);
  }
}

function renderSelectedInstances(st) {
  const box = $("selectedInstancesBox");
  const pol = st.policy || Policy.DEFAULT_POLICY;
  const isSelectedMode = pol.accessMode === "selected_instances";
  box.classList.toggle("hidden", !isSelectedMode);
  if (!isSelectedMode) return;

  box.textContent = "";
  const instances = st.instances || [];
  const writableSet = new Set(pol.writableInstances || []);

  if (!instances.length) {
    const empty = document.createElement("div");
    empty.className = "muted";
    empty.textContent = tr("noWritableInstances");
    box.append(empty);
    return;
  }

  for (const inst of instances) {
    const row = document.createElement("div");
    row.className = "selected-item";

    const lbl = document.createElement("label");
    const cb = document.createElement("input");
    cb.type = "checkbox";
    cb.checked = writableSet.has(inst.name);
    cb.addEventListener("change", () => {
      const next = new Set(
        (currentState && currentState.policy && currentState.policy.writableInstances) || []
      );
      if (cb.checked) {
        next.add(inst.name);
      } else {
        next.delete(inst.name);
      }
      pushPolicyPatch({ writableInstances: Array.from(next).sort() });
    });

    const nameSpan = document.createElement("span");
    nameSpan.textContent = inst.name;
    lbl.append(cb, nameSpan);

    if (Policy.isInstanceProtected(inst.name, pol.protectedInstances)) {
      const b = document.createElement("span");
      b.className = "pill pill-protected";
      b.textContent = tr("badgeProtected");
      lbl.append(b);
    }

    row.append(lbl);
    box.append(row);
  }

  if (writableSet.size === 0) {
    const hint = document.createElement("div");
    hint.className = "muted";
    hint.style.marginTop = "4px";
    hint.style.fontSize = "11px";
    hint.textContent = tr("noInstancesSelectedHint");
    box.append(hint);
  }
}

function renderState(st) {
  currentState = st;
  const pol = st.policy || Policy.DEFAULT_POLICY;

  // Pending approvals banner
  const pending = st.pendingApprovals || [];
  if (pending.length > 0) {
    $("pendingBanner").classList.remove("hidden");
    $("pendingText").textContent = tr("pendingBannerText", {
      tier: pending[0].tier,
      action: pending[0].action,
      target: pending[0].target,
    });
    $("btnFocusApproval").onclick = () => {
      chrome.runtime.sendMessage({ type: "focus_approval", id: pending[0].id });
    };
  } else {
    $("pendingBanner").classList.add("hidden");
  }

  // Global switch & WS status
  $("chkEnabled").checked = pol.enabled !== false;

  if (st.wsConnected) {
    $("txtWs").textContent = tr("daemonConnected");
    $("txtWs").className = "ok";
  } else {
    $("txtWs").textContent = tr("daemonDisconnected");
    $("txtWs").className = "muted";
  }

  const missingOrigins = getUnauthorizedOriginPatterns(st);
  $("btnAuthorizeAll").classList.toggle("hidden", missingOrigins.length === 0);
  $("btnProbe").disabled = probing || !(st.instances && st.instances.length);

  // Instances list
  renderInstances(st);

  // Access mode radios
  for (const r of document.querySelectorAll('input[name="accessMode"]')) {
    r.checked = r.value === pol.accessMode;
  }
  renderSelectedInstances(st);
  $("leaseArea").classList.toggle("hidden", pol.accessMode === "read_only");
  if (pol.accessMode !== "read_only" && pol.writeExpiresAt === null) {
    $("selDuration").value = "0";
  }

  // Approval mode radios
  for (const r of document.querySelectorAll('input[name="approvalMode"]')) {
    r.checked = r.value === pol.approvalMode;
  }

  updateLeaseLabel();
}

async function pushPolicyPatch(patch) {
  const res = await chrome.runtime.sendMessage({ type: "update_policy", patch });
  if (res && res.ok && currentState) {
    currentState.policy = res.policy;
    renderState(currentState);
  }
}

async function runProbe() {
  if (probing) return;
  probing = true;
  $("btnProbe").disabled = true;
  $("btnProbe").textContent = tr("probing");
  try {
    const res = await chrome.runtime.sendMessage({ type: "probe_instances" });
    if (res && res.ok && currentState) {
      currentState.instanceStates = res.instanceStates;
      renderState(currentState);
    }
  } finally {
    probing = false;
    applyStaticTranslations();
    if (currentState) {
      $("btnProbe").disabled = !(currentState.instances && currentState.instances.length);
    }
  }
}

// Event bindings
$("btnLang").addEventListener("click", async () => {
  const next = currentLang === "en" ? "zh" : "en";
  currentLang = await I18n.setLang(next);
  applyStaticTranslations();
  if (currentState) {
    renderState(currentState);
  }
});

$("chkEnabled").addEventListener("change", () => {
  pushPolicyPatch({ enabled: $("chkEnabled").checked });
});

for (const r of document.querySelectorAll('input[name="accessMode"]')) {
  r.addEventListener("change", async () => {
    if (!r.checked) return;
    const mode = r.value;
    const patch = { accessMode: mode };
    if (mode === "read_only") {
      patch.writeExpiresAt = null;
    } else {
      patch.writeExpiresAt = computeExpiresAtFromSelect();
    }
    await pushPolicyPatch(patch);
  });
}

$("selDuration").addEventListener("change", () => {
  if (!currentState || currentState.policy.accessMode === "read_only") return;
  pushPolicyPatch({ writeExpiresAt: computeExpiresAtFromSelect() });
});

for (const r of document.querySelectorAll('input[name="approvalMode"]')) {
  r.addEventListener("change", () => {
    if (r.checked) {
      pushPolicyPatch({ approvalMode: r.value });
    }
  });
}

$("btnAuthorizeAll").addEventListener("click", async () => {
  const missing = getUnauthorizedOriginPatterns(currentState);
  if (!missing.length) return;
  const granted = await chrome.permissions.request({ origins: missing });
  if (granted) {
    await init(true);
  }
});

$("btnProbe").addEventListener("click", () => {
  runProbe();
});

$("btnReconnect").addEventListener("click", async () => {
  $("txtWs").textContent = tr("daemonReconnecting");
  $("txtWs").className = "muted";
  await chrome.runtime.sendMessage({ type: "reconnect_ws" });
  await init(false);
});

async function init(shouldProbe = false) {
  currentLang = await I18n.getLang();
  applyStaticTranslations();

  const st = await chrome.runtime.sendMessage({ type: "get_state" });
  if (st && st.ok) {
    renderState(st);
    const hasAuthorized = (st.instances || []).some(
      (i) => st.instanceStates && st.instanceStates[i.name] && st.instanceStates[i.name].domain_allowed
    );
    const needsAutoProbe =
      shouldProbe ||
      (st.instances || []).some((i) => {
        const ist = st.instanceStates && st.instanceStates[i.name];
        return ist && ist.domain_allowed && !ist.checked_at;
      });
    if (hasAuthorized && needsAutoProbe) {
      runProbe();
    }
  }
  if (!leaseInterval) {
    leaseInterval = setInterval(updateLeaseLabel, 5000);
  }
}

init(false);
