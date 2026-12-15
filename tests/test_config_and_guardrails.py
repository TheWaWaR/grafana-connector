"""Tests for configuration, zero-disk legacy cleanup, SQL guardrails, diff, confirm store, and audit log."""

from __future__ import annotations

import pytest

from grafana_connector.config import (
    Config,
    GrafanaInstanceConfig,
    load_config,
    normalize_url,
    purge_legacy_credentials,
    save_config,
)
from grafana_connector.errors import BadRequest, ForbiddenError
from grafana_connector.guardrails import (
    AuditLogger,
    ConfirmationStore,
    compute_json_diff,
    ensure_instance_writable,
    json_merge_patch,
    validate_read_only_sql,
)


def test_config_roundtrip_and_protected_matching(tmp_path, monkeypatch):
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("GRAFANA_CONNECTOR_CONFIG", str(cfg_path))

    cfg = Config(
        instances=(
            GrafanaInstanceConfig("main", "https://grafana.example.com"),
            GrafanaInstanceConfig("staging", "https://example.com/grafana"),
            GrafanaInstanceConfig("us-prod", "https://prod.example.com"),
        ),
        default="main",
        writable_instances=("staging",),
    )
    save_config(cfg)
    loaded = load_config()
    assert loaded.effective_default() == "main"
    assert [i.name for i in loaded.instances] == ["main", "staging", "us-prod"]
    assert loaded.instances[1].url == "https://example.com/grafana"
    assert loaded.is_instance_protected("us-prod") is True
    assert loaded.is_instance_protected("prod") is True
    assert loaded.is_instance_protected("staging") is False
    assert loaded.is_instance_writable("staging") is True
    assert loaded.is_instance_writable("main") is False

    with pytest.raises(ForbiddenError):
        ensure_instance_writable(loaded, "main")


def test_purge_legacy_credentials_removes_files_and_cookies_dir(tmp_path):
    (tmp_path / "cookie.txt").write_text("grafana_session=secret\n", encoding="utf-8")
    cookies_dir = tmp_path / "cookies"
    cookies_dir.mkdir()
    (cookies_dir / "main.txt").write_text("grafana_session=secret2\n", encoding="utf-8")
    (tmp_path / "config.toml").write_text('default = "main"\n', encoding="utf-8")

    removed = purge_legacy_credentials(tmp_path)
    assert len(removed) == 2
    assert not (tmp_path / "cookie.txt").exists()
    assert not cookies_dir.exists()
    assert (tmp_path / "config.toml").exists()


def test_normalize_url_rejects_bad_urls():
    assert normalize_url("https://grafana.example.com/sub/") == "https://grafana.example.com/sub"
    with pytest.raises(BadRequest):
        normalize_url("ftp://grafana.example.com")
    with pytest.raises(BadRequest):
        normalize_url("not-a-url")


@pytest.mark.parametrize(
    "sql",
    [
        "SELECT * FROM metrics WHERE $__timeFilter(ts) LIMIT 10",
        "  -- leading comment\nSELECT 'DROP TABLE users' AS note, count(*) FROM events;",
        "WITH recent AS (SELECT id, msg FROM logs WHERE msg != 'DELETE ME') SELECT * FROM recent LIMIT 5",
        "SHOW TABLES",
        "DESCRIBE metrics",
        "EXPLAIN SELECT 1",
        "SELECT $$INSERT INTO t VALUES (1)$$ AS lit",
    ],
)
def test_validate_read_only_sql_allows_safe_queries(sql):
    assert validate_read_only_sql(sql) == sql


@pytest.mark.parametrize(
    "sql,exc_type",
    [
        ("", BadRequest),
        ("DELETE FROM users WHERE id = 1", ForbiddenError),
        ("DROP TABLE metrics", ForbiddenError),
        ("UPDATE configs SET value = 'x'", ForbiddenError),
        ("INSERT INTO logs VALUES (1)", ForbiddenError),
        ("SELECT 1; DROP TABLE users", ForbiddenError),
        ("WITH d AS (DELETE FROM t RETURNING *) SELECT * FROM d", ForbiddenError),
        ("SELECT /*!50000 DROP TABLE t */ 1", ForbiddenError),
        ("SELECT * FROM users INTO OUTFILE '/tmp/x'", ForbiddenError),
        ("SELECT /* unclosed comment", BadRequest),
        ("SELECT 'unclosed string", BadRequest),
        ("SELECT $$unclosed dollar", BadRequest),
    ],
)
def test_validate_read_only_sql_blocks_mutations_and_malformed(sql, exc_type):
    with pytest.raises(exc_type):
        validate_read_only_sql(sql)


def test_json_merge_patch_diff_confirm_store_and_audit(tmp_path):
    base = {"title": "Old", "tags": ["a"], "nested": {"x": 1, "y": 2}}
    patched = json_merge_patch(base, {"title": "New", "nested": {"y": None, "z": 3}})
    assert patched == {"title": "New", "tags": ["a"], "nested": {"x": 1, "z": 3}}
    assert base["title"] == "Old"

    diff = compute_json_diff(base, patched, "dash.json")
    assert '-  "title": "Old"' in diff
    assert '+  "title": "New"' in diff

    store = ConfirmationStore(ttl_seconds=60.0)
    plan = store.create(
        tier="L2",
        action="dashboard_patch",
        instance="staging",
        target="Dashboard/abc",
        summary="Patch dash",
        diff=diff,
        payload={"uid": "abc"},
    )
    assert plan.token.startswith("grafana_confirm_")
    assert len(store.list_pending()) == 1
    consumed = store.consume(plan.token)
    assert consumed.sha256 == plan.sha256
    with pytest.raises(BadRequest):
        store.consume(plan.token)  # single-use

    audit = AuditLogger(path=tmp_path / "audit.jsonl")
    audit.record(tier="L2", action="dashboard_patch", instance="staging", target="Dashboard/abc", ok=True, summary="ok")
    rows = audit.tail(10)
    assert len(rows) == 1
    assert rows[0]["instance"] == "staging"
