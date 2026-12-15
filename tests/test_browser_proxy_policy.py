"""Unit tests for the Chrome extension manifest, symlink, L7 policy.js + i18n.js (via Node.js), and RFC 6455 WS framing."""

from __future__ import annotations

import io
import json
import secrets
import shutil
import subprocess
from pathlib import Path

import pytest

from grafana_connector.ws_bridge import WebSocketConnection, encode_ws_frame, unmask_bytes

REPO_ROOT = Path(__file__).resolve().parent.parent
EXT_DIR = REPO_ROOT / "chrome_ext" / "grafana_connector_proxy"
LEGACY_SYMLINK = REPO_ROOT / "chrome_ext" / "grafana_connector_cookie_sync"
POLICY_JS = EXT_DIR / "policy.js"
I18N_JS = EXT_DIR / "i18n.js"
MANIFEST_JSON = EXT_DIR / "manifest.json"


def test_manifest_zero_cookies_and_legacy_symlink_and_icons():
    manifest = json.loads(MANIFEST_JSON.read_text(encoding="utf-8"))
    assert manifest["manifest_version"] == 3
    perms = set(manifest["permissions"])
    assert "cookies" not in perms, "Zero-trust proxy extension must NOT request 'cookies' permission"
    assert perms == {"scripting", "alarms", "storage"}
    assert manifest["host_permissions"] == ["http://127.0.0.1:7788/*"]

    assert LEGACY_SYMLINK.is_symlink()
    assert LEGACY_SYMLINK.resolve() == EXT_DIR.resolve()
    for size in (16, 32, 48, 128):
        assert (EXT_DIR / "icons" / f"icon{size}.png").is_file()


def test_ws_framing_masking_fragmentation_and_large_payloads():
    class _DummySock:
        def __init__(self):
            self.sent = bytearray()

        def settimeout(self, _t):
            pass

        def sendall(self, data: bytes):
            self.sent.extend(data)

        def shutdown(self, _how):
            pass

    for size in (0, 1, 3, 4, 7, 125, 1024, 90_000):
        raw = secrets.token_bytes(size)
        mask = secrets.token_bytes(4)
        assert unmask_bytes(unmask_bytes(raw, mask), mask) == raw

    big_text = "grafana-log-" * 12_000
    f_big = encode_ws_frame(0x1, big_text.encode("utf-8"), mask_key=b"\x11\x22\x33\x44")

    part1 = bytearray(encode_ws_frame(0x1, b"hello ", mask_key=b"\xaa\xbb\xcc\xdd"))
    part1[0] &= 0x7F
    ping_frame = encode_ws_frame(0x9, b"hb", mask_key=b"\x01\x02\x03\x04")
    part2 = encode_ws_frame(0x0, b"grafana", mask_key=b"\x55\x66\x77\x88")
    close_frame = encode_ws_frame(0x8, b"\x03\xe8", mask_key=b"\x09\x09\x09\x09")

    stream = io.BytesIO(f_big + bytes(part1) + ping_frame + part2 + close_frame)
    dummy_sock = _DummySock()
    ws = WebSocketConnection(dummy_sock, stream, origin="chrome-extension://test")  # type: ignore[arg-type]

    assert ws.recv_text() == big_text
    assert ws.recv_text() == "hello grafana"
    assert ws.recv_text() is None
    assert b"\x8a\x02hb" in bytes(dummy_sock.sent)


@pytest.mark.skipif(shutil.which("node") is None, reason="node runtime not available")
def test_chrome_extension_policy_and_i18n_via_node():
    node_script = r"""
const assert = require("node:assert/strict");
const P = require(process.argv[1]);
const I = require(process.argv[2]);

// 1. Default policy is strictly Read-Only: allows reads, blocks writes
{
  const r = P.evaluateRequest({
    instance: "main",
    method: "GET",
    path: "/api/datasources/proxy/uid/loki-1/loki/api/v1/query_range",
    params: { query: '{app="api"}', limit: 10 },
    policy: P.DEFAULT_POLICY,
  });
  assert.equal(r.allowed, true);
  assert.equal(r.isWrite, false);
  assert.equal(r.requiresApproval, false);

  const w = P.evaluateRequest({
    instance: "main",
    method: "POST",
    path: "/api/annotations",
    body: JSON.stringify({ text: "deploy" }),
    policy: P.DEFAULT_POLICY,
  });
  assert.equal(w.allowed, false);
  assert.equal(w.errorKind, "forbidden");
}

// 2. Permanent Hard Denylist (even when accessMode === "all_instances")
const allOpen = {
  enabled: true,
  accessMode: "all_instances",
  approvalMode: "high_risk",
};
for (const bad of [
  { method: "GET", path: "/api/admin/settings" },
  { method: "GET", path: "/api/users" },
  { method: "GET", path: "/api/org/users" },
  { method: "GET", path: "/api/teams/search" },
  { method: "GET", path: "/api/auth/keys" },
  { method: "GET", path: "/api/serviceaccounts/search" },
  { method: "POST", path: "/api/datasources", body: "{}" },
  { method: "DELETE", path: "/api/datasources/uid/loki-1" },
  { method: "POST", path: "/api/v1/provisioning/contact-points", body: "{}" },
  { method: "PUT", path: "/api/v1/provisioning/policies", body: "{}" },
  { method: "GET", path: "/api/datasources/proxy/uid/x/../../admin/settings" },
  { method: "GET", path: "/api/datasources/proxy/uid/x%2f..%2fadmin" },
]) {
  const res = P.evaluateRequest({ instance: "staging", ...bad, policy: allOpen });
  assert.equal(res.allowed, false, `Expected denial for ${bad.method} ${bad.path}`);
}

// 3. SQL read-only guardrail & per-instance allowSql toggle
{
  const okSql = P.evaluateRequest({
    instance: "staging",
    method: "POST",
    path: "/api/ds/query",
    body: JSON.stringify({
      queries: [{ refId: "A", datasource: { type: "postgres", uid: "pg1" }, rawSql: "SELECT count(*) FROM metrics WHERE $__timeFilter(ts)", rawQuery: true }],
    }),
    policy: P.DEFAULT_POLICY,
  });
  assert.equal(okSql.allowed, true);
  assert.equal(okSql.isWrite, false);

  // Even when all_instances writes are enabled, mutating SQL is ALWAYS blocked!
  for (const badSql of [
    "DELETE FROM users",
    "SELECT 1; DROP TABLE x",
    "WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d",
    "SELECT /*!50000 DROP TABLE t */ 1",
    "INSERT INTO t VALUES (1)",
  ]) {
    const blocked = P.evaluateRequest({
      instance: "staging",
      method: "POST",
      path: "/api/ds/query",
      body: JSON.stringify({ queries: [{ refId: "A", rawSql: badSql }] }),
      policy: allOpen,
    });
    assert.equal(blocked.allowed, false, `Expected SQL block for: ${badSql}`);
  }

  // Per-instance SQL toggle OFF blocks even SELECT
  const noSql = P.evaluateRequest({
    instance: "staging",
    method: "POST",
    path: "/api/ds/query",
    body: JSON.stringify({ queries: [{ refId: "A", rawSql: "SELECT 1" }] }),
    policy: { ...P.DEFAULT_POLICY, instanceSettings: { staging: { enabled: true, allowSql: false, tabOnly: false } } },
  });
  assert.equal(noSql.allowed, false);
}

// 4. Per-instance read toggle OFF blocks reads too
{
  const disabled = P.evaluateRequest({
    instance: "prod",
    method: "GET",
    path: "/api/user",
    policy: { ...P.DEFAULT_POLICY, instanceSettings: { prod: { enabled: false, allowSql: true, tabOnly: false } } },
  });
  assert.equal(disabled.allowed, false);
}

// 5. Write lease expiry & selected_instances + approval requirements
{
  const now = 1_700_000_000_000;
  const expiredPolicy = {
    enabled: true,
    accessMode: "selected_instances",
    writableInstances: ["staging"],
    writeExpiresAt: now - 1000,
  };
  const expRes = P.evaluateRequest({
    instance: "staging",
    method: "POST",
    path: "/api/annotations",
    body: JSON.stringify({ text: "hi" }),
    policy: expiredPolicy,
    nowMs: now,
  });
  assert.equal(expRes.allowed, false);
  assert.match(expRes.error, /expired/i);

  const activePolicy = {
    enabled: true,
    accessMode: "selected_instances",
    writableInstances: ["staging", "us-prod"],
    writeExpiresAt: now + 60_000,
    approvalMode: "high_risk",
  };
  // Non-protected L1 -> allowed without popup in high_risk mode
  const l1Staging = P.evaluateRequest({
    instance: "staging",
    method: "POST",
    path: "/api/annotations",
    body: JSON.stringify({ text: "hi" }),
    policy: activePolicy,
    nowMs: now,
  });
  assert.equal(l1Staging.allowed, true);
  assert.equal(l1Staging.requiresApproval, false);

  // Protected instance L1 -> REQUIRES popup approval!
  const l1Prod = P.evaluateRequest({
    instance: "us-prod",
    method: "POST",
    path: "/api/annotations",
    body: JSON.stringify({ text: "hi" }),
    policy: activePolicy,
    nowMs: now,
  });
  assert.equal(l1Prod.allowed, true);
  assert.equal(l1Prod.instanceProtected, true);
  assert.equal(l1Prod.requiresApproval, true);

  // L2 Dashboard apply on staging -> ALWAYS requires popup approval
  const l2Dash = P.evaluateRequest({
    instance: "staging",
    method: "POST",
    path: "/api/dashboards/db",
    body: JSON.stringify({ dashboard: { title: "Demo" } }),
    policy: activePolicy,
    nowMs: now,
  });
  assert.equal(l2Dash.allowed, true);
  assert.equal(l2Dash.tier, "L2");
  assert.equal(l2Dash.requiresApproval, true);

  // L3 Alert rule update on staging -> ALWAYS requires popup approval
  const l3Rule = P.evaluateRequest({
    instance: "staging",
    method: "PUT",
    path: "/api/v1/provisioning/alert-rules/rule-1",
    body: JSON.stringify({ title: "High CPU" }),
    policy: activePolicy,
    nowMs: now,
  });
  assert.equal(l3Rule.allowed, true);
  assert.equal(l3Rule.tier, "L3");
  assert.equal(l3Rule.requiresApproval, true);

  // Unselected instance blocked
  const blockedInst = P.evaluateRequest({
    instance: "other",
    method: "POST",
    path: "/api/annotations",
    body: JSON.stringify({ text: "hi" }),
    policy: activePolicy,
    nowMs: now,
  });
  assert.equal(blockedInst.allowed, false);
}

// 6. i18n EN default + ZH parity
assert.equal(I.DEFAULT_LANG, "en");
assert.deepEqual(I.SUPPORTED_LANGS, ["en", "zh"]);
assert.ok(I.t("en", "popup_title").length > 0);
assert.ok(I.t("zh", "popup_title").length > 0);
console.log("NODE_POLICY_AND_I18N_OK");
"""
    proc = subprocess.run(
        ["node", "-e", node_script, str(POLICY_JS), str(I18N_JS)],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"Node test failed:\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    assert "NODE_POLICY_AND_I18N_OK" in proc.stdout
