"""CLI tests including zero-dependency wrapper execution and config management."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from grafana_connector.cli import main

REPO_ROOT = Path(__file__).resolve().parent.parent
WRAPPER = REPO_ROOT / "scripts" / "grafana_connector.py"


def test_cli_config_lifecycle(tmp_path, monkeypatch, capsys):
    cfg_path = tmp_path / "config.toml"
    monkeypatch.setenv("GRAFANA_CONNECTOR_CONFIG", str(cfg_path))

    main(["config", "add", "main", "https://grafana.example.com", "--default"])
    out = capsys.readouterr().out
    assert "added main = https://grafana.example.com" in out

    main(["config", "add", "staging", "https://example.com/grafana"])
    capsys.readouterr()

    main(["config", "add-writable-instance", "staging"])
    out = capsys.readouterr().out
    assert "writable_instances = ['staging']" in out

    main(["config", "set-read-only", "true"])
    out = capsys.readouterr().out
    assert "read_only = True" in out

    main(["config", "remove", "staging"])
    out = capsys.readouterr().out
    assert "removed staging" in out


def test_wrapper_script_runs_zero_dependency(tmp_path):
    cfg_path = tmp_path / "config.toml"
    env = {**os.environ, "GRAFANA_CONNECTOR_CONFIG": str(cfg_path)}
    proc = subprocess.run(
        [sys.executable, str(WRAPPER), "config", "show"],
        capture_output=True,
        text=True,
        env=env,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert "browser_proxy (zero local credentials)" in proc.stdout
