"""Security guardrails: read-only SQL enforcement, two-phase confirm tokens, diffs, and audit log."""

from __future__ import annotations

import copy
import dataclasses
import difflib
import hashlib
import json
import os
import re
import secrets
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from grafana_connector.config import Config, audit_log_file
from grafana_connector.errors import BadRequest, ForbiddenError

CONFIRM_TTL_SECONDS = 300.0

ALLOWED_SQL_STARTS = frozenset({"SELECT", "WITH", "SHOW", "DESCRIBE", "DESC", "EXPLAIN", "VALUES"})
FORBIDDEN_SQL_KEYWORDS = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "CREATE",
        "TRUNCATE",
        "REPLACE",
        "MERGE",
        "UPSERT",
        "GRANT",
        "REVOKE",
        "COPY",
        "CALL",
        "EXEC",
        "EXECUTE",
        "ATTACH",
        "DETACH",
        "VACUUM",
        "ANALYZE",
        "SET",
        "DO",
        "LOAD",
        "IMPORT",
        "LOCK",
        "UNLOCK",
        "KILL",
        "FLUSH",
        "RESET",
        "PURGE",
        "RENAME",
        "COMMENT",
    }
)

_TOKEN_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_INTO_OUTFILE_RE = re.compile(r"\bINTO\s+(?:OUTFILE|DUMPFILE)\b", re.IGNORECASE)


def _strip_sql_comments_and_strings(sql: str) -> str:
    """Replace SQL comments and string literals with spaces so keyword scanning is accurate."""
    out: list[str] = []
    n = len(sql)
    i = 0
    while i < n:
        ch = sql[i]
        nxt = sql[i + 1] if i + 1 < n else ""

        # Line comments: -- ... or # ...
        if (ch == "-" and nxt == "-") or ch == "#":
            out.append(" ")
            i += 2 if ch == "-" else 1
            while i < n and sql[i] != "\n":
                i += 1
            continue

        # Block comments: /* ... */ (reject MySQL executable comments /*! ... */ and unclosed comments)
        if ch == "/" and nxt == "*":
            if i + 2 < n and sql[i + 2] == "!":
                raise ForbiddenError(
                    "MySQL conditional executable comments (/*! ... */) are forbidden in read-only SQL."
                )
            out.append(" ")
            i += 2
            depth = 1
            while i < n and depth > 0:
                if sql[i] == "/" and i + 1 < n and sql[i + 1] == "*":
                    depth += 1
                    i += 2
                elif sql[i] == "*" and i + 1 < n and sql[i + 1] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            if depth > 0:
                raise BadRequest("Unclosed block comment in SQL query.")
            continue

        # Single-quoted string literal
        if ch == "'":
            out.append(" ")
            i += 1
            closed = False
            while i < n:
                if sql[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if sql[i] == "'":
                    if i + 1 < n and sql[i + 1] == "'":
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise BadRequest("Unclosed single-quoted string literal in SQL query.")
            continue

        # Double-quoted identifier/string literal
        if ch == '"':
            out.append(" ")
            i += 1
            closed = False
            while i < n:
                if sql[i] == "\\" and i + 1 < n:
                    i += 2
                    continue
                if sql[i] == '"':
                    if i + 1 < n and sql[i + 1] == '"':
                        i += 2
                        continue
                    i += 1
                    closed = True
                    break
                i += 1
            if not closed:
                raise BadRequest("Unclosed double-quoted literal in SQL query.")
            continue

        # PostgreSQL dollar-quoted string literal: $tag$...$tag$
        if ch == "$":
            m = re.match(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$", sql[i:])
            if m:
                tag = m.group(0)
                end_idx = sql.find(tag, i + len(tag))
                if end_idx == -1:
                    raise BadRequest("Unclosed dollar-quoted string in SQL query.")
                out.append(" ")
                i = end_idx + len(tag)
                continue

        out.append(ch)
        i += 1
    return "".join(out)


def validate_read_only_sql(sql: str) -> str:
    """Validate that a SQL query is a single strictly read-only statement.

    Raises ForbiddenError or BadRequest if multi-statement or mutating SQL is detected.
    """
    if not isinstance(sql, str) or not sql.strip():
        raise BadRequest("missing SQL query")

    stripped = _strip_sql_comments_and_strings(sql).strip()
    if not stripped:
        raise BadRequest("SQL query is empty after stripping comments")

    # Strip trailing semicolon(s) only; reject any embedded semicolon (multi-statement injection)
    no_trailing = stripped.rstrip("; \t\r\n")
    if ";" in no_trailing:
        raise ForbiddenError("Multiple SQL statements separated by ';' are forbidden (read-only SQL guardrail).")

    tokens = [tok.upper() for tok in _TOKEN_RE.findall(no_trailing)]
    if not tokens:
        raise BadRequest("SQL query contains no recognizable statement keyword")

    first = tokens[0]
    if first not in ALLOWED_SQL_STARTS:
        raise ForbiddenError(
            f"SQL statement starting with '{first}' is forbidden. "
            f"Only read-only queries ({', '.join(sorted(ALLOWED_SQL_STARTS))}) are allowed."
        )

    if _INTO_OUTFILE_RE.search(no_trailing):
        raise ForbiddenError("SQL 'INTO OUTFILE / INTO DUMPFILE' is forbidden by read-only SQL guardrail.")

    for tok in tokens:
        if tok in FORBIDDEN_SQL_KEYWORDS:
            raise ForbiddenError(
                f"SQL keyword '{tok}' is forbidden by read-only SQL guardrail (only read-only queries are permitted)."
            )

    return sql


def ensure_writes_allowed(cfg: Config) -> None:
    if cfg.read_only:
        raise ForbiddenError(
            "grafana-connector is configured in local read-only mode (read_only = true in config.toml). "
            "Run `grafana_connector.py config set-read-only false` to enable writes."
        )


def ensure_instance_writable(cfg: Config, instance: str) -> None:
    ensure_writes_allowed(cfg)
    if not cfg.is_instance_writable(instance):
        allowed = ", ".join(cfg.writable_instances or ()) or "(none)"
        raise ForbiddenError(
            f"write operations are not allowed for Grafana instance {instance!r} by local config.toml "
            f"(writable_instances: {allowed})."
        )


def json_merge_patch(target: Any, patch: Any) -> Any:
    """RFC 7396 JSON Merge Patch (returns a deep copy without mutating inputs)."""
    if not isinstance(patch, dict):
        return copy.deepcopy(patch)
    result = copy.deepcopy(target) if isinstance(target, dict) else {}
    for k, v in patch.items():
        if v is None:
            result.pop(k, None)
        else:
            result[k] = json_merge_patch(result.get(k), v)
    return result


def parse_json_object_input(raw: Any, label: str = "payload") -> dict[str, Any]:
    if isinstance(raw, dict):
        return copy.deepcopy(raw)
    if isinstance(raw, str):
        text = raw.strip()
        if not text:
            raise BadRequest(f"{label} is empty")
        try:
            parsed = json.loads(text)
        except ValueError as exc:
            raise BadRequest(f"invalid JSON for {label}: {exc}") from exc
        if not isinstance(parsed, dict):
            raise BadRequest(f"{label} must be a JSON object")
        return parsed
    raise BadRequest(f"{label} must be a JSON object or JSON string")


def strip_dashboard_noise(dash: dict[str, Any] | None) -> dict[str, Any] | None:
    if dash is None:
        return None
    cleaned = copy.deepcopy(dash)
    for k in ("id", "version", "iteration"):
        cleaned.pop(k, None)
    return cleaned


def strip_alert_rule_noise(rule: dict[str, Any] | None) -> dict[str, Any] | None:
    if rule is None:
        return None
    cleaned = copy.deepcopy(rule)
    for k in ("id", "updated", "provenance"):
        cleaned.pop(k, None)
    return cleaned


def compute_json_diff(
    before: dict[str, Any] | None,
    after: dict[str, Any] | None,
    label: str,
) -> str:
    before_text = (
        json.dumps(before, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        if before is not None
        else ""
    )
    after_text = (
        json.dumps(after, indent=2, sort_keys=True, ensure_ascii=False) + "\n"
        if after is not None
        else ""
    )
    lines = list(
        difflib.unified_diff(
            before_text.splitlines(keepends=True),
            after_text.splitlines(keepends=True),
            fromfile=f"a/{label}",
            tofile=f"b/{label}",
            n=3,
        )
    )
    return "".join(lines) if lines else "(no changes)"


@dataclasses.dataclass
class ConfirmationPlan:
    token: str
    tier: str
    action: str
    instance: str
    target: str
    summary: str
    diff: str
    sha256: str
    payload: dict[str, Any]
    created_at: float
    expires_at: float

    def to_preview_dict(self) -> dict[str, Any]:
        return {
            "requires_confirmation": True,
            "confirm_token": self.token,
            "tier": self.tier,
            "action": self.action,
            "instance": self.instance,
            "target": self.target,
            "summary": self.summary,
            "diff": self.diff,
            "sha256": self.sha256,
            "expires_in_seconds": max(0, int(self.expires_at - time.time())),
        }


class ConfirmationStore:
    """In-memory store of single-use preview confirmation tokens (5-minute TTL)."""

    def __init__(self, ttl_seconds: float = CONFIRM_TTL_SECONDS):
        self._ttl = ttl_seconds
        self._lock = threading.Lock()
        self._plans: dict[str, ConfirmationPlan] = {}

    def _prune_locked(self) -> None:
        now = time.time()
        expired = [tok for tok, p in self._plans.items() if now >= p.expires_at]
        for tok in expired:
            self._plans.pop(tok, None)

    def create(
        self,
        *,
        tier: str,
        action: str,
        instance: str,
        target: str,
        summary: str,
        diff: str,
        payload: dict[str, Any],
    ) -> ConfirmationPlan:
        now = time.time()
        token = f"grafana_confirm_{secrets.token_urlsafe(18)}"
        digest = hashlib.sha256(
            json.dumps(
                {
                    "tier": tier,
                    "action": action,
                    "instance": instance,
                    "target": target,
                    "diff": diff,
                    "payload": payload,
                },
                sort_keys=True,
                ensure_ascii=False,
            ).encode("utf-8")
        ).hexdigest()
        plan = ConfirmationPlan(
            token=token,
            tier=tier,
            action=action,
            instance=instance,
            target=target,
            summary=summary,
            diff=diff,
            sha256=digest,
            payload=copy.deepcopy(payload),
            created_at=now,
            expires_at=now + self._ttl,
        )
        with self._lock:
            self._prune_locked()
            self._plans[token] = plan
        return plan

    def consume(self, token: str) -> ConfirmationPlan:
        tok = (token or "").strip()
        if not tok:
            raise BadRequest("confirm_token is required")
        with self._lock:
            self._prune_locked()
            plan = self._plans.pop(tok, None)
        if plan is None:
            raise BadRequest(
                f"invalid or expired confirm_token {tok!r} (tokens are single-use and valid for 5 minutes). "
                "Re-run the preview command to generate a fresh confirm_token."
            )
        return plan

    def list_pending(self) -> list[dict[str, Any]]:
        with self._lock:
            self._prune_locked()
            now = time.time()
            return [
                {
                    "confirm_token": p.token,
                    "tier": p.tier,
                    "action": p.action,
                    "instance": p.instance,
                    "target": p.target,
                    "summary": p.summary,
                    "expires_in_seconds": max(0, int(p.expires_at - now)),
                }
                for p in self._plans.values()
            ]


class AuditLogger:
    """Append-only JSONL local audit log for all Grafana write operations."""

    def __init__(self, path: Path | None = None):
        self._path = path
        self._lock = threading.Lock()

    def _resolve_path(self) -> Path:
        return self._path or audit_log_file()

    def record(
        self,
        *,
        tier: str,
        action: str,
        instance: str,
        target: str,
        ok: bool,
        params: dict[str, Any] | None = None,
        summary: str | None = None,
        error: str | None = None,
        confirm_sha256: str | None = None,
    ) -> dict[str, Any]:
        entry: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            "tier": tier,
            "action": action,
            "instance": instance,
            "target": target,
            "ok": ok,
        }
        if summary:
            entry["summary"] = summary
        if params:
            entry["params"] = params
        if error:
            entry["error"] = error
        if confirm_sha256:
            entry["confirm_sha256"] = confirm_sha256

        line = json.dumps(entry, ensure_ascii=False) + "\n"
        path = self._resolve_path()
        with self._lock:
            path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
            fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
            with os.fdopen(fd, "a", encoding="utf-8") as f:
                f.write(line)
        return entry

    def tail(self, limit: int = 30) -> list[dict[str, Any]]:
        path = self._resolve_path()
        if not path.exists():
            return []
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            return []
        out: list[dict[str, Any]] = []
        for raw in lines[-max(1, limit) :]:
            raw = raw.strip()
            if not raw:
                continue
            try:
                out.append(json.loads(raw))
            except ValueError:
                continue
        return out
