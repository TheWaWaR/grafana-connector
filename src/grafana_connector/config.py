"""Multi-instance configuration (zero local credentials) and protected-instance matching."""

from __future__ import annotations

import fnmatch
import json
import os
import re
import shutil
import tomllib
import urllib.parse
from dataclasses import dataclass
from pathlib import Path

from grafana_connector.errors import BadRequest

DEFAULT_PORT = 7788
DEFAULT_PROTECTED_INSTANCES: tuple[str, ...] = (
    "prod",
    "*-prod",
    "prod-*",
)

INSTANCE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")
LEGACY_NAME = "default"


def env(name: str, default: str | None = None) -> str | None:
    return os.environ.get(f"GRAFANA_CONNECTOR_{name}") or default


def default_server_url() -> str:
    return (env("SERVER") or f"http://127.0.0.1:{DEFAULT_PORT}").rstrip("/")


def config_dir() -> Path:
    cfg = env("CONFIG")
    if cfg:
        return Path(cfg).expanduser().resolve().parent
    return Path("~/.config/grafana-connector").expanduser()


def config_file() -> Path:
    cfg = env("CONFIG")
    if cfg:
        return Path(cfg).expanduser().resolve()
    return config_dir() / "config.toml"


def server_log_file() -> Path:
    return config_dir() / "server.log"


def server_pid_file() -> Path:
    return config_dir() / "server.pid"


def audit_log_file() -> Path:
    return config_dir() / "audit.jsonl"


def purge_legacy_credentials(directory: Path | None = None) -> list[Path]:
    """Delete any leftover cookie files/directories from v1 so disk holds zero browser secrets."""
    base = directory or config_dir()
    removed: list[Path] = []
    for name in ("cookie.txt", "cookie.txt.tmp"):
        candidate = base / name
        try:
            if candidate.exists() or candidate.is_symlink():
                candidate.unlink()
                removed.append(candidate)
        except OSError:
            pass
    cookies_dir = base / "cookies"
    try:
        if cookies_dir.is_symlink():
            cookies_dir.unlink()
            removed.append(cookies_dir)
        elif cookies_dir.is_dir():
            shutil.rmtree(cookies_dir)
            removed.append(cookies_dir)
    except OSError:
        pass
    return removed


def try_normalize_url(url: str | None) -> str | None:
    raw = (url or "").strip()
    if not raw:
        return None
    parsed = urllib.parse.urlparse(raw)
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    path = parsed.path.rstrip("/")
    return f"{parsed.scheme}://{parsed.netloc}{path}"


def normalize_url(url: str) -> str:
    norm = try_normalize_url(url)
    if not norm:
        raise BadRequest(f"bad Grafana URL {url!r}, expected e.g. https://grafana.example.com")
    return norm


def validate_instance_name(name: str) -> str:
    clean = (name or "").strip()
    if not clean or not INSTANCE_NAME_RE.match(clean):
        raise BadRequest(f"bad instance name {name!r} (expected letters, digits, '_', '.', '-')")
    return clean


@dataclass(frozen=True)
class GrafanaInstanceConfig:
    name: str
    url: str

    @property
    def host(self) -> str:
        return urllib.parse.urlparse(self.url).hostname or ""


@dataclass(frozen=True)
class Config:
    instances: tuple[GrafanaInstanceConfig, ...] = ()
    default: str | None = None
    protected_instances: tuple[str, ...] = DEFAULT_PROTECTED_INSTANCES
    writable_instances: tuple[str, ...] | None = None
    read_only: bool = False

    def instance_map(self) -> dict[str, GrafanaInstanceConfig]:
        return {inst.name: inst for inst in self.instances}

    def effective_default(self) -> str | None:
        imap = self.instance_map()
        if self.default and self.default in imap:
            return self.default
        if LEGACY_NAME in imap:
            return LEGACY_NAME
        if len(self.instances) == 1:
            return self.instances[0].name
        return None

    def is_instance_protected(self, name: str) -> bool:
        s = (name or "").strip().lower()
        if not s:
            return False
        return any(fnmatch.fnmatchcase(s, pat.lower()) for pat in self.protected_instances)

    def is_instance_writable(self, name: str | None) -> bool:
        if self.writable_instances is None:
            return True
        if name is None:
            return False
        return name in self.writable_instances

    def to_public_dict(self) -> dict:
        return {
            "auth_mode": "browser_proxy",
            "stores_local_credentials": False,
            "default": self.effective_default(),
            "grafanas": [{"name": inst.name, "url": inst.url} for inst in self.instances],
            "protected_instances": list(self.protected_instances),
            "writable_instances": (
                list(self.writable_instances) if self.writable_instances is not None else None
            ),
            "read_only": self.read_only,
            "config_file": str(config_file()),
        }


def load_raw_config() -> dict:
    path = config_file()
    if not path.exists():
        return {}
    try:
        with path.open("rb") as f:
            return tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise BadRequest(f"bad config file {path}: {exc}") from exc


def load_config(url_override: str | None = None) -> Config:
    raw = load_raw_config()
    inst_dict: dict[str, str] = {}

    raw_grafanas = raw.get("grafana")
    if isinstance(raw_grafanas, dict):
        for name, val in raw_grafanas.items():
            url = val.get("url") if isinstance(val, dict) else val
            if url:
                inst_dict[str(name)] = normalize_url(str(url))

    if raw.get("grafana_url") and LEGACY_NAME not in inst_dict:
        inst_dict[LEGACY_NAME] = normalize_url(str(raw["grafana_url"]))

    override = url_override or env("GRAFANA_URL")
    if override:
        inst_dict[LEGACY_NAME] = normalize_url(str(override))

    instances = tuple(GrafanaInstanceConfig(name=n, url=u) for n, u in inst_dict.items())

    default = raw.get("default")
    if default is not None:
        default = str(default).strip() or None
    if default not in inst_dict:
        default = None

    raw_protected = raw.get("protected_instances")
    if isinstance(raw_protected, list):
        protected = tuple(str(x).strip() for x in raw_protected if str(x).strip())
    else:
        protected = DEFAULT_PROTECTED_INSTANCES

    raw_writable = raw.get("writable_instances")
    if isinstance(raw_writable, list):
        writable_instances: tuple[str, ...] | None = tuple(
            dict.fromkeys(str(x).strip() for x in raw_writable if str(x).strip())
        )
    else:
        writable_instances = None

    read_only = bool(raw.get("read_only", False))
    return Config(
        instances=instances,
        default=default,
        protected_instances=protected,
        writable_instances=writable_instances,
        read_only=read_only,
    )


def save_config(cfg: Config) -> Path:
    path = config_file()
    path.parent.mkdir(parents=True, mode=0o700, exist_ok=True)
    lines: list[str] = []
    eff_default = cfg.effective_default()
    if eff_default:
        lines.append(f"default = {json.dumps(eff_default)}")
    lines.append(f"protected_instances = {json.dumps(list(cfg.protected_instances))}")
    if cfg.writable_instances is not None:
        lines.append(f"writable_instances = {json.dumps(list(cfg.writable_instances))}")
    if cfg.read_only:
        lines.append("read_only = true")
    for inst in cfg.instances:
        lines.extend(
            [
                "",
                f"[grafana.{json.dumps(inst.name)}]",
                f"url = {json.dumps(inst.url)}",
            ]
        )
    content = "\n".join(lines).lstrip("\n") + "\n"
    tmp = path.with_suffix(".toml.tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(content)
    os.replace(tmp, path)
    return path
