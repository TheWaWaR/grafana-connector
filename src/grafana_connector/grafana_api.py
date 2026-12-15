"""Grafana REST API client (Loki, PromQL, SQL, Dashboards, Alerting, Annotations) over Chrome proxy."""

from __future__ import annotations

import json
import re
import sys
import threading
import time
import urllib.parse
from contextlib import contextmanager
from datetime import datetime
from typing import Any, Callable, Iterator

from grafana_connector.config import GrafanaInstanceConfig
from grafana_connector.errors import AuthError, BadRequest, ForbiddenError, NotFoundError, UpstreamError
from grafana_connector.ws_bridge import BrowserProxyBridge, ProxyHttpResponse

PROM_TYPES: tuple[str, ...] = ("prometheus",)
SQL_TYPES: tuple[str, ...] = (
    "info8fcc-greptimedb-datasource",
    "grafana-postgresql-datasource",
    "postgres",
    "mysql",
    "mssql",
    "grafana-clickhouse-datasource",
)
DEFAULT_LIMIT = 100
MAX_LIMIT = 5000

_REL = re.compile(r"^(\d+(?:\.\d+)?)(ms|s|m|h|d|w)$")
_UNIT = {"ms": 0.001, "s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", file=sys.stderr, flush=True)


def parse_duration_ns(s: str) -> int:
    m = _REL.match((s or "").strip())
    if not m:
        raise BadRequest(f"bad duration {s!r}, expected e.g. 30m / 2h / 7d")
    return int(float(m.group(1)) * _UNIT[m.group(2)] * 1e9)


def parse_time_ns(s: str | None, now_ns: int) -> int:
    s = (s or "").strip()
    if not s or s == "now":
        return now_ns
    if _REL.match(s):
        return now_ns - parse_duration_ns(s)
    if re.fullmatch(r"\d+(\.\d+)?", s):
        digits = len(s.split(".")[0])
        v = float(s)
        if digits >= 18:
            return int(s.split(".")[0])
        if digits >= 15:
            return int(v * 1e3)
        if digits >= 12:
            return int(v * 1e6)
        return int(v * 1e9)
    try:
        dt = datetime.fromisoformat(s)
    except ValueError as exc:
        raise BadRequest(f"bad time {s!r}") from exc
    if dt.tzinfo is None:
        dt = dt.astimezone()
    return int(dt.timestamp() * 1e9)


def resolve_range(p: dict[str, Any]) -> tuple[int, int]:
    now = time.time_ns()
    end = parse_time_ns(p.get("end"), now)
    if p.get("start"):
        start = parse_time_ns(p["start"], now)
    else:
        start = end - parse_duration_ns(p.get("since") or "1h")
    if start >= end:
        raise BadRequest("start must be before end")
    return start, end


def fmt_ts(ns: int) -> str:
    return datetime.fromtimestamp(ns / 1e9).astimezone().isoformat(timespec="milliseconds")


def normalize_streams(result: list[dict[str, Any]], direction: str) -> dict[str, Any]:
    """Merge Loki streams, extract common labels, and sort by timestamp."""
    entries: list[dict[str, Any]] = []
    for s in result:
        stream_labels = s.get("stream") or {}
        for v in s.get("values") or []:
            labels = dict(stream_labels)
            if len(v) > 2 and isinstance(v[2], dict):
                labels.update(v[2].get("structuredMetadata") or {})
            entries.append({"ts": int(v[0]), "labels": labels, "line": v[1]})
    if not entries:
        return {"common_labels": {}, "entries": []}
    common = dict(entries[0]["labels"])
    for e in entries[1:]:
        common = {k: v for k, v in common.items() if e["labels"].get(k) == v}
    for e in entries:
        e["labels"] = {k: v for k, v in e["labels"].items() if k not in common}
    entries.sort(key=lambda e: e["ts"], reverse=(direction == "backward"))
    return {"common_labels": common, "entries": entries}


def prom_frames_to_series(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    series: list[dict[str, Any]] = []
    for f in frames:
        fields = (f.get("schema") or {}).get("fields") or []
        values = (f.get("data") or {}).get("values") or []
        ti = next((i for i, fd in enumerate(fields) if fd.get("type") == "time"), None)
        if ti is None or ti >= len(values):
            continue
        for i, fd in enumerate(fields):
            if i == ti or fd.get("type") != "number" or i >= len(values):
                continue
            pts = [[t / 1000, v] for t, v in zip(values[ti], values[i]) if v is not None]
            series.append({"labels": fd.get("labels") or {}, "values": pts})
    return series


def sql_frames_to_tables(frames: list[dict[str, Any]]) -> list[dict[str, Any]]:
    tables: list[dict[str, Any]] = []
    for f in frames:
        fields = (f.get("schema") or {}).get("fields") or []
        values = (f.get("data") or {}).get("values") or []
        cols = [
            {"name": fd.get("name") or f"col{i}", "type": fd.get("type") or ""}
            for i, fd in enumerate(fields)
        ]
        nrows = max((len(col) for col in values), default=0) if values else 0
        rows = []
        for r in range(nrows):
            row = []
            for i in range(len(cols)):
                col = values[i] if i < len(values) else []
                row.append(col[r] if r < len(col) else None)
            rows.append(row)
        tables.append({"columns": cols, "rows": rows})
    return tables


TransportFunc = Callable[..., ProxyHttpResponse]


class GrafanaClient:
    """Thread-safe Grafana API client delegating all network requests to the Chrome proxy bridge.

    Zero browser cookies or tokens are stored on disk or held in this process.
    An optional `transport` callable may be injected strictly for unit testing.
    """

    def __init__(
        self,
        instance: GrafanaInstanceConfig,
        *,
        bridge: BrowserProxyBridge | None = None,
        transport: TransportFunc | None = None,
    ):
        self.instance = instance
        self.name = instance.name
        self.url = instance.url.rstrip("/")
        self.host = instance.host
        self._bridge = bridge
        self._transport = transport
        self._local = threading.local()
        self._ds_cache: tuple[float, list[dict[str, Any]] | None] = (0.0, None)
        self._cache_lock = threading.Lock()

    def clear_cache(self) -> None:
        with self._cache_lock:
            self._ds_cache = (0.0, None)

    @contextmanager
    def approval_context(
        self,
        *,
        tier: str,
        action: str,
        target: str,
        summary: str,
        diff: str = "",
    ) -> Iterator[None]:
        """Attach human-readable context to outgoing write requests for Chrome's approval popup.

        Note: The Chrome extension NEVER trusts this metadata for authorization decisions;
        it independently parses and validates method, URL path, instance, and request body.
        """
        prev = getattr(self._local, "approval_meta", None)
        self._local.approval_meta = {
            "tier": tier,
            "action": action,
            "instance": self.name,
            "target": target,
            "summary": summary,
            "diff": diff,
        }
        try:
            yield
        finally:
            self._local.approval_meta = prev

    def _raw_request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> ProxyHttpResponse:
        meta = getattr(self._local, "approval_meta", None)
        if self._transport is not None:
            return self._transport(
                method,
                path,
                instance=self.name,
                base_url=self.url,
                params=params,
                json_body=json_body,
                headers=headers,
                approval_meta=meta,
            )
        assert self._bridge is not None
        return self._bridge.request(
            method,
            path,
            instance=self.name,
            base_url=self.url,
            params=params,
            json_body=json_body,
            headers=headers,
            approval_meta=meta,
        )

    @staticmethod
    def _auth_failed(r: ProxyHttpResponse) -> bool:
        if r.status_code == 401:
            return True
        if r.status_code in (301, 302, 303, 307, 308):
            loc = r.headers.get("location") or r.headers.get("Location") or ""
            return any(k in loc for k in ("accounts.google.com", "/oauth2/", "/login"))
        return False

    def request(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
    ) -> ProxyHttpResponse:
        r = self._raw_request(method, path, params=params, json_body=json_body, headers=headers)
        if r.status_code == 401 and "session.token.rotate" in r.text:
            rr = self._raw_request("POST", "/api/user/auth-tokens/rotate")
            log(f"[{self.name}] grafana session token rotated: HTTP {rr.status_code}")
            r = self._raw_request(method, path, params=params, json_body=json_body, headers=headers)
        if self._auth_failed(r):
            raise AuthError(
                f"Grafana {self.name!r} login expired (HTTP {r.status_code}). "
                f"Open {self.url} in Chrome and sign in again, then retry."
            )
        return r

    def request_json(
        self,
        method: str,
        path: str,
        *,
        params: dict[str, Any] | None = None,
        json_body: Any = None,
        headers: dict[str, str] | None = None,
        allow_empty: bool = False,
    ) -> Any:
        r = self.request(method, path, params=params, json_body=json_body, headers=headers)
        if r.status_code == 403:
            raise ForbiddenError(f"Grafana returned HTTP 403: {r.text.strip()[:500]}")
        if r.status_code == 404:
            raise NotFoundError(f"Grafana resource not found ({method} {path}): {r.text.strip()[:300]}")
        if r.status_code >= 300:
            raise UpstreamError(r.status_code, r.text.strip()[:1000])
        if allow_empty and not r.text.strip():
            return {}
        try:
            return r.json()
        except ValueError as exc:
            raise UpstreamError(r.status_code, f"non-JSON response: {r.text[:200]}") from exc

    # ------------------------------------------------------------------ Identity & Datasources

    def get_user(self) -> dict[str, Any]:
        res = self.request_json("GET", "/api/user")
        return res if isinstance(res, dict) else {}

    def datasources(self, types: tuple[str, ...] | None = ("loki",)) -> list[dict[str, Any]]:
        with self._cache_lock:
            ts, cached = self._ds_cache
        if cached is None or time.time() - ts >= 300:
            try:
                items = self.request_json("GET", "/api/datasources")
            except ForbiddenError:
                fe = self.request_json("GET", "/api/frontend/settings")
                items = list((fe.get("datasources") or {}).values()) if isinstance(fe, dict) else []
            cached = sorted(
                (
                    {
                        "name": d["name"],
                        "uid": d["uid"],
                        "type": d.get("type", ""),
                        "isDefault": bool(d.get("isDefault")),
                    }
                    for d in (items or [])
                    if isinstance(d, dict) and d.get("uid")
                ),
                key=lambda d: d["name"],
            )
            with self._cache_lock:
                self._ds_cache = (time.time(), cached)
        return [d for d in cached if types is None or d["type"] in types]

    def resolve_ds(
        self,
        key: str | None,
        types: tuple[str, ...] = ("loki",),
        kind: str = "Loki",
    ) -> dict[str, Any]:
        dss = self.datasources(types)
        if not dss:
            raise NotFoundError(f"no {kind} datasource visible in Grafana {self.name!r}")
        names = ", ".join(d["name"] for d in dss)
        if not key:
            raise BadRequest(f"no datasource specified; pass --ds / ds (one of: {names})")
        k = key.strip().lower()
        for d in dss:
            if d["uid"].lower() == k or d["name"].lower() == k:
                return d
        hits = [
            d
            for d in dss
            if d["name"].lower().startswith(k) or d["uid"].lower().startswith(k)
        ]
        if len(hits) == 1:
            return hits[0]
        if hits:
            raise BadRequest(
                f"ambiguous datasource {key!r}: matches {', '.join(d['name'] for d in hits)}"
            )
        raise BadRequest(f"unknown datasource {key!r}; available: {names}")

    # ------------------------------------------------------------------ Loki / PromQL / SQL

    def loki(
        self,
        ds: dict[str, Any],
        sub: str,
        params: dict[str, Any],
        headers: dict[str, str] | None = None,
    ) -> Any:
        uid = urllib.parse.quote(ds["uid"], safe="")
        path = f"/api/datasources/proxy/uid/{uid}/loki/api/v1/{sub}"
        res = self.request_json("GET", path, params=params, headers=headers)
        if not isinstance(res, dict) or res.get("status") != "success":
            raise UpstreamError(502, json.dumps(res, ensure_ascii=False)[:1000])
        return res.get("data")

    def ds_query(
        self,
        ds: dict[str, Any],
        query: dict[str, Any],
        start_ns: int,
        end_ns: int,
    ) -> list[dict[str, Any]]:
        body = {
            "queries": [
                {
                    "refId": "A",
                    "datasource": {"type": ds["type"], "uid": ds["uid"]},
                    **query,
                }
            ],
            "from": str(start_ns // 10**6),
            "to": str(end_ns // 10**6),
        }
        r = self.request("POST", "/api/ds/query", params={"ds_type": ds["type"]}, json_body=body)
        if r.status_code == 403:
            raise ForbiddenError(f"Grafana returned HTTP 403 on /api/ds/query: {r.text.strip()[:500]}")
        try:
            res = r.json()
        except ValueError as exc:
            raise UpstreamError(r.status_code, f"non-JSON response: {r.text[:200]}") from exc
        a = (res.get("results") or {}).get("A") or {} if isinstance(res, dict) else {}
        if a.get("error"):
            raise UpstreamError(int(a.get("status") or r.status_code), str(a["error"])[:1000])
        if r.status_code >= 300:
            raise UpstreamError(r.status_code, json.dumps(res, ensure_ascii=False)[:1000])
        return a.get("frames") or []

    # ------------------------------------------------------------------ Dashboards & Folders

    def search_dashboards(
        self,
        *,
        query: str | None = None,
        tag: str | None = None,
        folder_uids: str | None = None,
        limit: int = 50,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {"type": "dash-db", "limit": max(1, min(limit, 500))}
        if query:
            params["query"] = query
        if tag:
            params["tag"] = tag
        if folder_uids:
            params["folderUIDs"] = folder_uids
        res = self.request_json("GET", "/api/search", params=params)
        return res if isinstance(res, list) else []

    def get_dashboard(self, uid: str) -> dict[str, Any]:
        enc = urllib.parse.quote(uid, safe="")
        res = self.request_json("GET", f"/api/dashboards/uid/{enc}")
        return res if isinstance(res, dict) else {}

    def save_dashboard(self, payload: dict[str, Any]) -> dict[str, Any]:
        res = self.request_json("POST", "/api/dashboards/db", json_body=payload)
        return res if isinstance(res, dict) else {}

    def delete_dashboard(self, uid: str) -> dict[str, Any]:
        enc = urllib.parse.quote(uid, safe="")
        res = self.request_json("DELETE", f"/api/dashboards/uid/{enc}", allow_empty=True)
        return res if isinstance(res, dict) else {}

    def list_folders(self) -> list[dict[str, Any]]:
        res = self.request_json("GET", "/api/folders")
        return res if isinstance(res, list) else []

    def get_folder(self, uid: str) -> dict[str, Any]:
        enc = urllib.parse.quote(uid, safe="")
        res = self.request_json("GET", f"/api/folders/{enc}")
        return res if isinstance(res, dict) else {}

    def create_folder(self, title: str, uid: str | None = None) -> dict[str, Any]:
        body: dict[str, Any] = {"title": title}
        if uid:
            body["uid"] = uid
        res = self.request_json("POST", "/api/folders", json_body=body)
        return res if isinstance(res, dict) else {}

    # ------------------------------------------------------------------ Alerting & Annotations

    def list_alert_rules(self) -> list[dict[str, Any]]:
        res = self.request_json("GET", "/api/v1/provisioning/alert-rules")
        return res if isinstance(res, list) else []

    def get_alert_rule(self, uid: str) -> dict[str, Any]:
        enc = urllib.parse.quote(uid, safe="")
        res = self.request_json("GET", f"/api/v1/provisioning/alert-rules/{enc}")
        return res if isinstance(res, dict) else {}

    def create_alert_rule(self, rule: dict[str, Any], *, disable_provenance: bool = True) -> dict[str, Any]:
        headers = {"X-Disable-Provenance": "true"} if disable_provenance else None
        res = self.request_json("POST", "/api/v1/provisioning/alert-rules", json_body=rule, headers=headers)
        return res if isinstance(res, dict) else {}

    def update_alert_rule(
        self, uid: str, rule: dict[str, Any], *, disable_provenance: bool = True
    ) -> dict[str, Any]:
        enc = urllib.parse.quote(uid, safe="")
        headers = {"X-Disable-Provenance": "true"} if disable_provenance else None
        res = self.request_json("PUT", f"/api/v1/provisioning/alert-rules/{enc}", json_body=rule, headers=headers)
        return res if isinstance(res, dict) else {}

    def delete_alert_rule(self, uid: str) -> dict[str, Any]:
        enc = urllib.parse.quote(uid, safe="")
        res = self.request_json("DELETE", f"/api/v1/provisioning/alert-rules/{enc}", allow_empty=True)
        return res if isinstance(res, dict) else {}

    def list_active_alerts(
        self,
        *,
        active: bool | None = None,
        silenced: bool | None = None,
        inhibited: bool | None = None,
        filters: list[str] | None = None,
    ) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if active is not None:
            params["active"] = "true" if active else "false"
        if silenced is not None:
            params["silenced"] = "true" if silenced else "false"
        if inhibited is not None:
            params["inhibited"] = "true" if inhibited else "false"
        if filters:
            params["filter"] = filters
        res = self.request_json("GET", "/api/alertmanager/grafana/api/v2/alerts", params=params)
        return res if isinstance(res, list) else []

    def list_silences(self) -> list[dict[str, Any]]:
        res = self.request_json("GET", "/api/alertmanager/grafana/api/v2/silences")
        return res if isinstance(res, list) else []

    def create_silence(self, payload: dict[str, Any]) -> dict[str, Any]:
        res = self.request_json("POST", "/api/alertmanager/grafana/api/v2/silences", json_body=payload)
        return res if isinstance(res, dict) else {}

    def expire_silence(self, silence_id: str) -> dict[str, Any]:
        enc = urllib.parse.quote(silence_id, safe="")
        res = self.request_json("DELETE", f"/api/alertmanager/grafana/api/v2/silence/{enc}", allow_empty=True)
        return res if isinstance(res, dict) else {}

    def list_annotations(self, params: dict[str, Any]) -> list[dict[str, Any]]:
        res = self.request_json("GET", "/api/annotations", params=params)
        return res if isinstance(res, list) else []

    def create_annotation(self, payload: dict[str, Any]) -> dict[str, Any]:
        res = self.request_json("POST", "/api/annotations", json_body=payload)
        return res if isinstance(res, dict) else {}
