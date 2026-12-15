"""grafana-connector: AI-assisted Grafana observability & guarded management connector."""

from __future__ import annotations

import hashlib
from pathlib import Path

__version__ = "2.0.0"


def code_fingerprint() -> str:
    """Compute a deterministic SHA-256 fingerprint of the grafana_connector package sources.

    Used by the CLI/MCP client to detect when the code on disk is newer than
    the running local daemon so the daemon can be transparently restarted.
    """
    pkg_dir = Path(__file__).resolve().parent
    h = hashlib.sha256()
    for p in sorted(pkg_dir.rglob("*.py")):
        rel = p.relative_to(pkg_dir).as_posix().encode("utf-8")
        h.update(rel)
        h.update(b"\0")
        h.update(p.read_bytes())
        h.update(b"\0")
    return h.hexdigest()[:16]
