#!/usr/bin/env python3
"""Thin executable wrapper for grafana-connector.

Zero third-party runtime dependencies (Python >= 3.11 stdlib only).
Automatically uses the repo's `.venv/bin/python` if present so Claude Code / Codex /
Antigravity / omp can invoke this script directly even inside offline sandboxes.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
ROOT = SCRIPT_DIR.parent
VENV_PYTHON = ROOT / ".venv" / "bin" / "python"

# Avoid shadowing the `grafana_connector` package with this script file (`scripts/grafana_connector.py`)
sys.path = [p for p in sys.path if Path(p or ".").resolve() != SCRIPT_DIR]

if VENV_PYTHON.exists() and os.path.abspath(sys.executable) != os.path.abspath(str(VENV_PYTHON)):
    os.execv(str(VENV_PYTHON), [str(VENV_PYTHON), str(Path(__file__).resolve()), *sys.argv[1:]])

SRC = ROOT / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from grafana_connector.cli import main

if __name__ == "__main__":
    main()
