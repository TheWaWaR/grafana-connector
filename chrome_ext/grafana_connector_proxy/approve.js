const $ = (id) => document.getElementById(id);
const I18n = globalThis.GrafanaProxyI18n;
const params = new URLSearchParams(window.location.search);
const approvalId = params.get("id") || "";

let currentLang = I18n.DEFAULT_LANG;
let approvalData = null;
let loadErrorMsg = null;
let expiresAt = 0;
let unlockAt = 0;
let countdownTimer = null;

function tr(key, vars) {
  return I18n.t(currentLang, key, vars);
}

function renderColoredDiff(container, diffText) {
  container.textContent = "";
  for (const line of String(diffText).split("\n")) {
    const span = document.createElement("span");
    if (line.startsWith("+++") || line.startsWith("---") || line.startsWith("@@")) {
      span.className = "diff-hdr";
    } else if (line.startsWith("+")) {
      span.className = "diff-add";
    } else if (line.startsWith("-")) {
      span.className = "diff-del";
    } else {
      span.style.display = "block";
    }
    span.textContent = line || " ";
    container.append(span);
  }
}

function formatRawPayload(decision, rawBody) {
  const headerLine = `${decision.method} ${decision.canonicalUrlPath}`;
  if (rawBody === null || rawBody === undefined || rawBody === "") {
    return `${headerLine}\n\n${tr("approveEmptyBody")}`;
  }
  try {
    const parsed = JSON.parse(rawBody);
    return `${headerLine}\n\n${JSON.stringify(parsed, null, 2)}`;
  } catch (_err) {
    return `${headerLine}\n\n${String(rawBody)}`;
  }
}

function applyTranslations() {
  document.documentElement.lang = currentLang === "zh" ? "zh-CN" : "en";
  document.title = tr("approvePageTitle");

  $("txtHeaderTitle").textContent = tr("approveHeaderTitle");
  $("btnLang").textContent = tr("langToggle");
  $("btnLang").title = tr("langToggleTitle");

  $("lblFactInstance").textContent = tr("approveFactInstance");
  $("lblFactUrl").textContent = tr("approveFactUrl");
  $("lblFactRequest").textContent = tr("approveFactRequest");
  $("lblFactTarget").textContent = tr("approveFactTarget");
  $("lblFactSummary").textContent = tr("approveFactSummary");

  $("lblDiffTitle").textContent = tr("approveDiffTitle");
  $("lblDiffHint").textContent = tr("approveDiffHint");
  $("lblPayloadTitle").textContent = tr("approvePayloadTitle");
  $("lblPayloadHint").textContent = tr("approvePayloadHint");
  $("btnReject").textContent = tr("approveBtnReject");

  if (approvalData) {
    const { decision, rawBody } = approvalData;
    const protSuffix = decision.instanceProtected
      ? ` · [${tr("approveProtectedTag")}]`
      : "";
    $("tierBadge").textContent = `${decision.tier} · ${decision.action}${protSuffix}`;
    $("fProtectedTag").textContent = `[${tr("approveProtectedTag")}]`;
    $("preRaw").textContent = formatRawPayload(decision, rawBody);
    updateCountdownDisplay();
  } else if (loadErrorMsg !== null) {
    $("tierBadge").textContent = tr("approveExpiredBadge");
    $("preRaw").textContent = loadErrorMsg || tr("approveExpiredFallback");
    $("btnApprove").textContent = tr("approveBtnApprove");
  }
}

async function resolveDecision(approved) {
  $("btnApprove").disabled = true;
  $("btnReject").disabled = true;
  if (countdownTimer) clearInterval(countdownTimer);
  await chrome.runtime.sendMessage({
    type: "resolve_approval",
    id: approvalId,
    approved,
  });
  window.close();
}

function updateCountdownDisplay() {
  if (!approvalData) return;
  const now = Date.now();
  const safetyRem = unlockAt - now;
  if (safetyRem > 0) {
    $("btnApprove").disabled = true;
    $("btnApprove").textContent = tr("approveBtnApproveCountdown", {
      s: Math.ceil(safetyRem / 1000),
    });
  } else {
    $("btnApprove").disabled = false;
    $("btnApprove").textContent = tr("approveBtnApprove");
  }

  const expRem = Math.max(0, Math.ceil((expiresAt - now) / 1000));
  $("txtTimer").textContent = tr("approveAutoReject", { s: expRem });
  if (expRem <= 0) {
    window.close();
  }
}

function startSafetyAndExpiryTimers() {
  // 1.5s anti-focus-stealing guard so an in-flight keystroke cannot accidentally approve
  unlockAt = Date.now() + 1500;
  updateCountdownDisplay();
  countdownTimer = setInterval(updateCountdownDisplay, 250);
}

$("btnLang").addEventListener("click", async () => {
  const next = currentLang === "en" ? "zh" : "en";
  currentLang = await I18n.setLang(next);
  applyTranslations();
});

$("btnReject").addEventListener("click", () => resolveDecision(false));
$("btnApprove").addEventListener("click", () => resolveDecision(true));

window.addEventListener("keydown", (ev) => {
  if (ev.key === "Escape") {
    ev.preventDefault();
    resolveDecision(false);
  }
});

async function init() {
  currentLang = await I18n.getLang();
  applyTranslations();

  // Focus Reject button initially so accidental Enter/Space never approves
  $("btnReject").focus();

  const res = await chrome.runtime.sendMessage({
    type: "get_approval",
    id: approvalId,
  });
  if (!res || !res.ok || !res.approval) {
    loadErrorMsg = (res && res.error) || tr("approveExpiredFallback");
    $("btnApprove").disabled = true;
    applyTranslations();
    return;
  }

  approvalData = res.approval;
  const { instance, grafanaUrl, decision, daemonMeta, expiresAt: exp } = approvalData;
  expiresAt = exp;

  $("fInstance").textContent = instance || decision.instance || "";
  $("fProtectedTag").classList.toggle("hidden", !decision.instanceProtected);
  $("fOrigin").textContent = grafanaUrl || "";
  $("fReq").textContent = `${decision.method} ${decision.canonicalUrlPath}`;
  $("fTarget").textContent = decision.target || decision.canonicalUrlPath;

  if (daemonMeta && daemonMeta.summary) {
    $("rowSummary").classList.remove("hidden");
    $("fSummary").textContent = String(daemonMeta.summary);
  }

  if (daemonMeta && daemonMeta.diff) {
    $("diffPanel").classList.remove("hidden");
    renderColoredDiff($("preDiff"), daemonMeta.diff);
  }

  applyTranslations();
  startSafetyAndExpiryTimers();
}

init();
