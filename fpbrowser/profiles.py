"""Persistent stores for Fingerprint Profiles, Groups, and Proxy Pool.

Backed by SQLite WAL storage (``fpbrowser/storage_sqlite.py``) with transparent
at-rest credential encryption via Windows DPAPI / portable vault
(``fpbrowser/vault.py``), while preserving 100% backward-compatible class and
method signatures (including automatic lossless migration from legacy JSON
store files).

Inspired by mature anti-detect browsers (AdsPower / BitBrowser):
- Profiles with auto-incrementing seq_no, groups, tags, platform credentials,
  startup URLs, proxy-pool or Clash bindings, soft-delete Recycle Bin, clone,
  batch creation, granular cache clearing, and multi-format cookie parsing.
- Groups with ordering and safe deletion (re-assigns members to default group).
- Proxy Pool with batch import (`ip:port:user:pass`, `socks5://...`, `http://...`)
  and real connectivity + GeoIP exit-IP verification.
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
import sqlite3
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlparse

from .config import get_data_dir, get_profiles_dir, get_profiles_file
from .geoip import resolve_geo_with_ip
from .storage_sqlite import SQLiteStorage, resolve_db_path
from .vault import decrypt_secret, encrypt_secret

SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
VALID_PLATFORMS = ("windows", "macos", "linux", "android")
VALID_HEALTH_STATUSES = ("healthy", "needs_login", "needs_review", "cooldown", "restricted")
DEFAULT_GROUP_ID = "default"
_UNSET_LOCALE: Any = object()


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _generate_seed() -> str:
    return f"fp-{secrets.token_hex(8)}"


def _generate_id(prefix: str = "p") -> str:
    return f"{prefix}-{secrets.token_hex(4)}"


def _legacy_json_path(store_file: Path | str | None, default_path: Path) -> Path:
    if store_file is None:
        return default_path
    p = Path(store_file)
    if p.suffix.lower() == ".json":
        return p
    return p.parent / default_path.name


def _parse_json_list(raw: str | None) -> list[str]:
    if not raw:
        return []
    try:
        parsed = json.loads(raw)
        if isinstance(parsed, list):
            return [str(x) for x in parsed]
    except json.JSONDecodeError:
        pass
    return []


# ---------------------------------------------------------------------------
# Cookie Multi-Format Parser (JSON / Netscape TSV / Name=Value)
# ---------------------------------------------------------------------------

def parse_cookies_text(raw: str, *, default_domain: str = "") -> list[dict[str, Any]]:
    """Parse cookies from JSON array, Netscape cookies.txt, or `k=v; k2=v2` string."""
    text = raw.strip()
    if not text:
        return []

    # 1. JSON array (Playwright / EditThisCookie / AdsPower format)
    if text.startswith("[") or text.startswith("{"):
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            parsed = parsed.get("cookies", [parsed])
        out: list[dict[str, Any]] = []
        for item in parsed:
            if not isinstance(item, dict) or not item.get("name"):
                continue
            c: dict[str, Any] = {
                "name": str(item["name"]),
                "value": str(item.get("value", "")),
                "path": str(item.get("path") or "/"),
            }
            if item.get("url"):
                c["url"] = str(item["url"])
            else:
                dom = str(item.get("domain") or default_domain).strip()
                if not dom:
                    continue
                c["domain"] = dom
            exp = item.get("expires", item.get("expirationDate"))
            if isinstance(exp, (int, float)) and exp > 0:
                c["expires"] = float(exp)
            if "httpOnly" in item:
                c["httpOnly"] = bool(item["httpOnly"])
            if "secure" in item:
                c["secure"] = bool(item["secure"])
            ss = str(item.get("sameSite", "")).lower()
            if ss in ("strict", "lax", "none"):
                c["sameSite"] = ss.capitalize()
            out.append(c)
        return out

    # 2. Netscape cookies.txt (7 tab-separated columns)
    lines = [ln.strip() for ln in text.splitlines() if ln.strip() and not ln.strip().startswith("#")]
    if lines and "\t" in lines[0] and len(lines[0].split("\t")) >= 7:
        out = []
        for ln in lines:
            parts = ln.split("\t")
            if len(parts) < 7:
                continue
            dom, _flag, path, secure_s, exp_s, name, val = parts[:7]
            c = {
                "name": name,
                "value": val,
                "domain": dom,
                "path": path or "/",
                "secure": secure_s.upper() == "TRUE",
            }
            try:
                exp = float(exp_s)
                if exp > 0:
                    c["expires"] = exp
            except ValueError:
                pass
            out.append(c)
        return out

    # 3. Header style `name=value; name2=value2`
    if not default_domain:
        raise ValueError("Header-style `name=value` cookies require `default_domain` (e.g. example.com)")
    out = []
    for pair in text.split(";"):
        pair = pair.strip()
        if "=" not in pair:
            continue
        k, v = pair.split("=", 1)
        k = k.strip()
        if k:
            out.append({"name": k, "value": v.strip(), "domain": default_domain, "path": "/"})
    return out


# ---------------------------------------------------------------------------
# Groups Store (SQLite `groups` table; auto-migrates legacy `groups.json`)
# ---------------------------------------------------------------------------

@dataclass
class ProfileGroup:
    id: str
    name: str
    sort_order: int = 0
    remark: str = ""
    created_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProfileGroup:
        valid = set(cls.__dataclass_fields__.keys())
        return cls(**{k: v for k, v in data.items() if k in valid})


def _row_to_group(row: sqlite3.Row) -> ProfileGroup:
    return ProfileGroup(
        id=row["id"],
        name=row["name"],
        sort_order=int(row["sort_order"]),
        remark=row["remark"] or "",
        created_at=row["created_at"],
    )


class GroupStore:
    def __init__(self, store_file: Path | None = None):
        default_json = get_data_dir() / "groups.json"
        self._file = _legacy_json_path(store_file, default_json)
        self._storage = SQLiteStorage(resolve_db_path(store_file))
        self._storage.migrate_json_file("groups", self._file)

    @property
    def db_path(self) -> Path:
        return self._storage.db_path

    @property
    def storage(self) -> SQLiteStorage:
        return self._storage

    def _ensure_default_group(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            """
            INSERT OR IGNORE INTO groups (id, name, sort_order, remark, created_at)
            VALUES (?, ?, ?, ?, ?)
            """,
            (DEFAULT_GROUP_ID, "未分组", 0, "默认分组", _now_iso()),
        )

    def list(self, *, offset: int = 0, limit: int | None = None) -> list[ProfileGroup]:
        off = max(0, int(offset))
        with self._storage.read_connection() as conn:
            if limit is None:
                rows = conn.execute(
                    """
                    SELECT * FROM groups
                    ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END, sort_order ASC, created_at ASC
                    LIMIT -1 OFFSET ?
                    """,
                    (DEFAULT_GROUP_ID, off),
                ).fetchall()
            else:
                lim = max(0, int(limit))
                if lim == 0:
                    return []
                rows = conn.execute(
                    """
                    SELECT * FROM groups
                    ORDER BY CASE WHEN id = ? THEN 0 ELSE 1 END, sort_order ASC, created_at ASC
                    LIMIT ? OFFSET ?
                    """,
                    (DEFAULT_GROUP_ID, lim, off),
                ).fetchall()
        return [_row_to_group(r) for r in rows]

    def count(self) -> int:
        with self._storage.read_connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM groups").fetchone()
        return int(row["cnt"]) if row else 0

    def get(self, group_id: str) -> ProfileGroup | None:
        with self._storage.read_connection() as conn:
            row = conn.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
        return _row_to_group(row) if row else None

    def create(
        self,
        name: str,
        *,
        group_id: str | None = None,
        sort_order: int = 10,
        remark: str = "",
    ) -> ProfileGroup:
        gid = (group_id or _generate_id("g")).strip()
        if not SAFE_ID_RE.match(gid):
            raise ValueError(f"Invalid group_id {gid!r}")
        if not name.strip():
            raise ValueError("Group name is required")
        grp = ProfileGroup(id=gid, name=name.strip(), sort_order=int(sort_order), remark=remark.strip())
        with self._storage.write_transaction() as conn:
            self._ensure_default_group(conn)
            exists = conn.execute("SELECT 1 FROM groups WHERE id = ?", (gid,)).fetchone()
            if exists:
                raise ValueError(f"Group {gid!r} already exists")
            conn.execute(
                """
                INSERT INTO groups (id, name, sort_order, remark, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (grp.id, grp.name, grp.sort_order, grp.remark, grp.created_at),
            )
        return grp

    def update(self, group_id: str, **changes: Any) -> ProfileGroup:
        with self._storage.write_transaction() as conn:
            row = conn.execute("SELECT * FROM groups WHERE id = ?", (group_id,)).fetchone()
            if row is None:
                raise KeyError(f"Group {group_id!r} not found")
            cur = _row_to_group(row).to_dict()
            for k in ("name", "sort_order", "remark"):
                if k in changes and changes[k] is not None:
                    cur[k] = int(changes[k]) if k == "sort_order" else str(changes[k]).strip()
            grp = ProfileGroup.from_dict(cur)
            conn.execute(
                """
                UPDATE groups SET name = ?, sort_order = ?, remark = ?
                WHERE id = ?
                """,
                (grp.name, grp.sort_order, grp.remark, group_id),
            )
            return grp

    def delete(self, group_id: str) -> bool:
        if group_id == DEFAULT_GROUP_ID:
            raise ValueError("Cannot delete the built-in default group")
        with self._storage.write_transaction() as conn:
            cur = conn.execute("DELETE FROM groups WHERE id = ?", (group_id,))
            return (cur.rowcount or 0) > 0


# ---------------------------------------------------------------------------
# Proxy Pool Store (SQLite `proxies` table; auto-migrates `proxies.json`)
# ---------------------------------------------------------------------------

@dataclass
class ProxyItem:
    id: str
    name: str
    proxy_type: str = "socks5"  # http | https | socks5 | socks4
    host: str = ""
    port: int = 1080
    username: str = ""
    password: str = ""
    remark: str = ""
    last_check_ok: bool | None = None
    last_exit_ip: str | None = None
    last_timezone: str | None = None
    last_locale: str | None = None
    last_latency_ms: int | None = None
    last_checked_at: str | None = None
    created_at: str = field(default_factory=_now_iso)

    def to_url(self) -> str:
        scheme = self.proxy_type.lower()
        if scheme == "socks5h":
            scheme = "socks5"
        host = f"[{self.host}]" if ":" in self.host and not self.host.startswith("[") else self.host
        if self.username:
            u = quote(self.username, safe="")
            p = quote(self.password, safe="")
            auth = f"{u}:{p}@" if self.password else f"{u}@"
        else:
            auth = ""
        return f"{scheme}://{auth}{host}:{self.port}"

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["url"] = self.to_url()
        return d

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ProxyItem:
        valid = set(cls.__dataclass_fields__.keys())
        return cls(**{k: v for k, v in data.items() if k in valid})


def _row_to_proxy(row: sqlite3.Row) -> ProxyItem:
    raw_ok = row["last_check_ok"]
    return ProxyItem(
        id=row["id"],
        name=row["name"],
        proxy_type=row["proxy_type"],
        host=row["host"] or "",
        port=int(row["port"]),
        username=row["username"] or "",
        password=decrypt_secret(row["password"]),
        remark=row["remark"] or "",
        last_check_ok=None if raw_ok is None else bool(raw_ok),
        last_exit_ip=row["last_exit_ip"],
        last_timezone=row["last_timezone"],
        last_locale=row["last_locale"],
        last_latency_ms=row["last_latency_ms"],
        last_checked_at=row["last_checked_at"],
        created_at=row["created_at"],
    )


def parse_proxy_line(line: str, default_type: str = "socks5") -> dict[str, Any] | None:
    """Parse one proxy line in AdsPower/BitBrowser formats:
    - `socks5://user:pass@host:port` / `http://host:port`
    - `host:port:user:pass`
    - `host:port`
    - `user:pass@host:port`
    """
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    remark = ""
    if " #" in s:
        s, remark = s.split(" #", 1)
        s = s.strip()
        remark = remark.strip()

    if "://" in s:
        p = urlparse(s)
        ptype = (p.scheme or default_type).lower()
        if ptype == "socks5h":
            ptype = "socks5"
        if not p.hostname or not p.port:
            return None
        return {
            "proxy_type": ptype,
            "host": p.hostname,
            "port": int(p.port),
            "username": p.username or "",
            "password": p.password or "",
            "remark": remark,
        }

    if "@" in s:
        userinfo, hp = s.rsplit("@", 1)
        host, port_s = hp.rsplit(":", 1)
        user, pwd = (userinfo.split(":", 1) + [""])[:2]
        return {
            "proxy_type": default_type,
            "host": host.strip("[]"),
            "port": int(port_s),
            "username": user,
            "password": pwd,
            "remark": remark,
        }

    parts = s.split(":")
    if len(parts) == 2:
        return {
            "proxy_type": default_type,
            "host": parts[0],
            "port": int(parts[1]),
            "username": "",
            "password": "",
            "remark": remark,
        }
    if len(parts) == 4:
        return {
            "proxy_type": default_type,
            "host": parts[0],
            "port": int(parts[1]),
            "username": parts[2],
            "password": parts[3],
            "remark": remark,
        }
    return None


def check_proxy_connectivity(proxy_url: str, timeout: float = 12.0) -> dict[str, Any]:
    """Probe proxy connectivity, latency (ms), exit IP, timezone, and locale."""
    t0 = time.monotonic()
    try:
        tz, locale, exit_ip = resolve_geo_with_ip(proxy_url)
        latency = int((time.monotonic() - t0) * 1000)
        if not exit_ip:
            return {
                "ok": False,
                "latency_ms": latency,
                "exit_ip": None,
                "timezone": None,
                "locale": None,
                "error": "Unable to reach IP echo service through proxy",
            }
        return {
            "ok": True,
            "latency_ms": latency,
            "exit_ip": exit_ip,
            "timezone": tz,
            "locale": locale,
            "error": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "exit_ip": None,
            "timezone": None,
            "locale": None,
            "error": str(exc),
        }


class ProxyStore:
    def __init__(self, store_file: Path | None = None):
        default_json = get_data_dir() / "proxies.json"
        self._file = _legacy_json_path(store_file, default_json)
        self._storage = SQLiteStorage(resolve_db_path(store_file))
        self._storage.migrate_json_file("proxies", self._file)

    @property
    def db_path(self) -> Path:
        return self._storage.db_path

    @property
    def storage(self) -> SQLiteStorage:
        return self._storage

    def list(self, *, offset: int = 0, limit: int | None = None) -> list[ProxyItem]:
        off = max(0, int(offset))
        with self._storage.read_connection() as conn:
            if limit is None:
                rows = conn.execute(
                    "SELECT * FROM proxies ORDER BY created_at ASC, rowid ASC LIMIT -1 OFFSET ?",
                    (off,),
                ).fetchall()
            else:
                lim = max(0, int(limit))
                if lim == 0:
                    return []
                rows = conn.execute(
                    "SELECT * FROM proxies ORDER BY created_at ASC, rowid ASC LIMIT ? OFFSET ?",
                    (lim, off),
                ).fetchall()
        return [_row_to_proxy(r) for r in rows]

    def count(self) -> int:
        with self._storage.read_connection() as conn:
            row = conn.execute("SELECT COUNT(*) AS cnt FROM proxies").fetchone()
        return int(row["cnt"]) if row else 0

    def get(self, proxy_id: str) -> ProxyItem | None:
        with self._storage.read_connection() as conn:
            row = conn.execute("SELECT * FROM proxies WHERE id = ?", (proxy_id,)).fetchone()
        return _row_to_proxy(row) if row else None

    def create(
        self,
        *,
        name: str | None = None,
        proxy_type: str = "socks5",
        host: str = "",
        port: int = 1080,
        username: str = "",
        password: str = "",
        remark: str = "",
        proxy_id: str | None = None,
    ) -> ProxyItem:
        pid = (proxy_id or _generate_id("px")).strip()
        if not SAFE_ID_RE.match(pid):
            raise ValueError(f"Invalid proxy_id {pid!r}")
        if not host.strip():
            raise ValueError("Proxy host is required")
        item = ProxyItem(
            id=pid,
            name=(name or f"{proxy_type}://{host}:{port}").strip(),
            proxy_type=proxy_type.strip().lower(),
            host=host.strip(),
            port=int(port),
            username=username,
            password=password,
            remark=remark,
        )
        enc_password = encrypt_secret(item.password)
        with self._storage.write_transaction() as conn:
            conn.execute(
                """
                INSERT OR REPLACE INTO proxies (
                    id, name, proxy_type, host, port, username, password, remark,
                    last_check_ok, last_exit_ip, last_timezone, last_locale,
                    last_latency_ms, last_checked_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    item.id,
                    item.name,
                    item.proxy_type,
                    item.host,
                    item.port,
                    item.username,
                    enc_password,
                    item.remark,
                    None if item.last_check_ok is None else (1 if item.last_check_ok else 0),
                    item.last_exit_ip,
                    item.last_timezone,
                    item.last_locale,
                    item.last_latency_ms,
                    item.last_checked_at,
                    item.created_at,
                ),
            )
        return item

    def batch_import(self, text: str, default_type: str = "socks5") -> list[ProxyItem]:
        created: list[ProxyItem] = []
        with self._storage.write_transaction():
            for line in text.splitlines():
                parsed = parse_proxy_line(line, default_type=default_type)
                if parsed:
                    created.append(self.create(**parsed))
        return created

    def update(self, proxy_id: str, **changes: Any) -> ProxyItem:
        with self._storage.write_transaction() as conn:
            row = conn.execute("SELECT * FROM proxies WHERE id = ?", (proxy_id,)).fetchone()
            if row is None:
                raise KeyError(f"Proxy {proxy_id!r} not found")
            cur = asdict(_row_to_proxy(row))
            valid = set(ProxyItem.__dataclass_fields__.keys()) - {"id", "created_at"}
            for k, v in changes.items():
                if k in valid:
                    cur[k] = int(v) if k == "port" else v
            item = ProxyItem.from_dict(cur)
            enc_password = encrypt_secret(item.password)
            conn.execute(
                """
                UPDATE proxies SET
                    name = ?, proxy_type = ?, host = ?, port = ?,
                    username = ?, password = ?, remark = ?,
                    last_check_ok = ?, last_exit_ip = ?, last_timezone = ?,
                    last_locale = ?, last_latency_ms = ?, last_checked_at = ?
                WHERE id = ?
                """,
                (
                    item.name,
                    item.proxy_type,
                    item.host,
                    item.port,
                    item.username,
                    enc_password,
                    item.remark,
                    None if item.last_check_ok is None else (1 if item.last_check_ok else 0),
                    item.last_exit_ip,
                    item.last_timezone,
                    item.last_locale,
                    item.last_latency_ms,
                    item.last_checked_at,
                    proxy_id,
                ),
            )
            return item

    def delete(self, proxy_id: str) -> bool:
        with self._storage.write_transaction() as conn:
            cur = conn.execute("DELETE FROM proxies WHERE id = ?", (proxy_id,))
            return (cur.rowcount or 0) > 0

    def record_check(self, proxy_id: str, res: dict[str, Any]) -> ProxyItem | None:
        if not self.get(proxy_id):
            return None
        return self.update(
            proxy_id,
            last_check_ok=bool(res.get("ok")),
            last_exit_ip=res.get("exit_ip"),
            last_timezone=res.get("timezone"),
            last_locale=res.get("locale"),
            last_latency_ms=res.get("latency_ms"),
            last_checked_at=_now_iso(),
        )


# ---------------------------------------------------------------------------
# Browser Profiles Store (SQLite `profiles` table; auto-migrates `profiles.json`)
# ---------------------------------------------------------------------------

def _validate_health(health_status: str, health_note: str) -> None:
    if health_status not in VALID_HEALTH_STATUSES:
        raise ValueError(f"Invalid health_status; choose from {VALID_HEALTH_STATUSES}")
    if not isinstance(health_note, str):
        raise ValueError("health_note must be a string")


@dataclass
class BrowserProfile:
    id: str
    name: str
    seq_no: int = 0
    group_id: str = DEFAULT_GROUP_ID
    seed: str = field(default_factory=_generate_seed)
    platform: str = "windows"  # windows | macos | linux
    locale: str | None = "en-US"
    timezone: str | None = None
    proxy: str | None = None  # direct proxy URL
    proxy_id: str | None = None  # reference to ProxyStore item
    dynamic_proxy_url: str | None = None  # optional dynamic/rotating proxy endpoint
    clash_node: str | None = None  # exact/substring Clash node name
    clash_filter: str | None = None  # regex filter (e.g. "US|美国")
    clash_sub: str | None = None  # optional subscription id
    geoip: bool = False  # auto-match timezone/locale/webrtc_ip to proxy exit IP
    webrtc_ip: str | None = None  # explicit IP or "auto"
    webrtc_udp: str | None = None  # None (follows proxy) | "direct" | "block"
    geolocation: str | None = None  # "lat,lon,accuracy"
    noise: bool = True  # --fingerprint-noise
    gpu_host: bool = False  # --fingerprint-gpu-host
    anchor: str | None = None
    gpu_vendor: str | None = None
    gpu_renderer: str | None = None
    hardware_concurrency: int | None = None
    device_memory: int | None = None
    screen_width: int | None = None
    screen_height: int | None = None
    window_size: str | None = None
    headless: bool = False
    no_sandbox: bool = False  # OS sandbox stays ENABLED by default
    humanize: bool = True
    human_preset: str = "default"  # default | careful
    kernel_id: str | None = None  # optional pinned Chromium kernel ID
    auto_clear_cache: bool = False  # optionally clear cache when stopping
    auto_rotate_fingerprint: bool = False  # rotate seed automatically on every fresh launch
    extensions: list[str] = field(default_factory=list)
    extra_args: list[str] = field(default_factory=list)
    startup_urls: list[str] = field(default_factory=list)
    site_url: str = ""
    account_user: str = ""
    account_pass: str = ""
    totp_secret: str = ""
    tags: list[str] = field(default_factory=list)
    notes: str = ""
    last_opened_at: str | None = None
    deleted_at: str | None = None  # non-null => in Recycle Bin
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)
    email_api_url: str = field(default="", repr=False)
    health_status: str = "healthy"
    health_note: str = ""
    last_automated_at: str | None = None

    def to_dict(self) -> dict[str, Any]:
        # Mailbox URLs may contain credentials. Never put them in public serializers.
        data = asdict(self)
        data.pop("email_api_url")
        return data

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> BrowserProfile:
        valid_fields = set(cls.__dataclass_fields__.keys())
        filtered = {k: v for k, v in data.items() if k in valid_fields}
        return cls(**filtered)


def _row_to_profile(row: sqlite3.Row) -> BrowserProfile:
    return BrowserProfile(
        id=row["id"],
        name=row["name"],
        seq_no=int(row["seq_no"] or 0),
        group_id=row["group_id"] or DEFAULT_GROUP_ID,
        seed=row["seed"],
        platform=row["platform"] or "windows",
        locale=row["locale"],
        timezone=row["timezone"],
        proxy=row["proxy"],
        proxy_id=row["proxy_id"],
        dynamic_proxy_url=row["dynamic_proxy_url"],
        clash_node=row["clash_node"],
        clash_filter=row["clash_filter"],
        clash_sub=row["clash_sub"],
        geoip=bool(row["geoip"]),
        webrtc_ip=row["webrtc_ip"],
        webrtc_udp=row["webrtc_udp"],
        geolocation=row["geolocation"],
        noise=bool(row["noise"]),
        gpu_host=bool(row["gpu_host"]),
        anchor=row["anchor"],
        gpu_vendor=row["gpu_vendor"],
        gpu_renderer=row["gpu_renderer"],
        hardware_concurrency=row["hardware_concurrency"],
        device_memory=row["device_memory"],
        screen_width=row["screen_width"],
        screen_height=row["screen_height"],
        window_size=row["window_size"],
        headless=bool(row["headless"]),
        no_sandbox=bool(row["no_sandbox"]),
        humanize=bool(row["humanize"]),
        human_preset=row["human_preset"] or "default",
        kernel_id=row["kernel_id"],
        auto_clear_cache=bool(row["auto_clear_cache"]),
        auto_rotate_fingerprint=bool(row["auto_rotate_fingerprint"]),
        extensions=_parse_json_list(row["extensions_json"]),
        extra_args=_parse_json_list(row["extra_args_json"]),
        startup_urls=_parse_json_list(row["startup_urls_json"]),
        site_url=row["site_url"] or "",
        account_user=row["account_user"] or "",
        account_pass=decrypt_secret(row["account_pass"]),
        totp_secret=decrypt_secret(row["totp_secret"]),
        email_api_url=decrypt_secret(row["email_api_url"]),
        health_status=row["health_status"],
        health_note=row["health_note"],
        last_automated_at=row["last_automated_at"],
        tags=_parse_json_list(row["tags_json"]),
        notes=row["notes"] or "",
        last_opened_at=row["last_opened_at"],
        deleted_at=row["deleted_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


def _profile_insert_params(prof: BrowserProfile) -> tuple[Any, ...]:
    return (
        prof.id,
        prof.name,
        int(prof.seq_no),
        prof.group_id,
        prof.seed,
        prof.platform,
        prof.locale,
        prof.timezone,
        prof.proxy,
        prof.proxy_id,
        prof.dynamic_proxy_url,
        prof.clash_node,
        prof.clash_filter,
        prof.clash_sub,
        1 if prof.geoip else 0,
        prof.webrtc_ip,
        prof.webrtc_udp,
        prof.geolocation,
        1 if prof.noise else 0,
        1 if prof.gpu_host else 0,
        prof.anchor,
        prof.gpu_vendor,
        prof.gpu_renderer,
        prof.hardware_concurrency,
        prof.device_memory,
        prof.screen_width,
        prof.screen_height,
        prof.window_size,
        1 if prof.headless else 0,
        1 if prof.no_sandbox else 0,
        1 if prof.humanize else 0,
        prof.human_preset,
        prof.kernel_id,
        1 if prof.auto_clear_cache else 0,
        1 if prof.auto_rotate_fingerprint else 0,
        json.dumps(list(prof.extensions), ensure_ascii=False),
        json.dumps(list(prof.extra_args), ensure_ascii=False),
        json.dumps(list(prof.startup_urls), ensure_ascii=False),
        prof.site_url,
        prof.account_user,
        encrypt_secret(prof.account_pass),
        encrypt_secret(prof.totp_secret),
        encrypt_secret(prof.email_api_url),
        prof.health_status,
        prof.health_note,
        prof.last_automated_at,
        json.dumps(list(prof.tags), ensure_ascii=False),
        prof.notes,
        prof.last_opened_at,
        prof.deleted_at,
        prof.created_at,
        prof.updated_at,
    )


class ProfileStore:
    """Thread-safe SQLite WAL registry for persistent fingerprint profiles."""

    def __init__(self, store_file: Path | None = None, profiles_dir: Path | None = None):
        self._file = _legacy_json_path(store_file, get_profiles_file())
        self._dir = profiles_dir or get_profiles_dir()
        self._dir.mkdir(parents=True, exist_ok=True)
        self._storage = SQLiteStorage(resolve_db_path(store_file))
        self._storage.migrate_json_file("profiles", self._file)

    @property
    def db_path(self) -> Path:
        return self._storage.db_path

    @property
    def storage(self) -> SQLiteStorage:
        return self._storage

    def user_data_dir(self, profile_id: str) -> Path:
        if not SAFE_ID_RE.match(profile_id):
            raise ValueError(f"Invalid profile id: {profile_id!r}")
        d = (self._dir / profile_id).resolve()
        if not d.is_relative_to(self._dir.resolve()):
            raise ValueError(f"Unsafe profile path for {profile_id!r}")
        d.mkdir(parents=True, exist_ok=True)
        return d

    def _build_sql_filters(
        self,
        *,
        include_deleted: bool = False,
        only_deleted: bool = False,
        group_id: str | None = None,
        health_status: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if only_deleted:
            clauses.append("deleted_at IS NOT NULL AND deleted_at != ''")
        elif not include_deleted:
            clauses.append("(deleted_at IS NULL OR deleted_at = '')")
        if group_id and group_id != "all":
            clauses.append("group_id = ?")
            params.append(group_id)
        if health_status is not None:
            clauses.append("health_status = ?")
            params.append(health_status)
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    @staticmethod
    def _matches_post_filters(p: BrowserProfile, *, search: str | None, tag: str | None) -> bool:
        if tag and tag not in p.tags:
            return False
        q = (search or "").strip().lower()
        if q:
            hay = " ".join([
                p.id,
                str(p.seq_no),
                p.name,
                p.notes,
                p.site_url,
                p.account_user,
                p.proxy or "",
                p.dynamic_proxy_url or "",
                p.clash_node or "",
                p.clash_filter or "",
                " ".join(p.tags),
            ]).lower()
            if q not in hay:
                return False
        return True

    def count(
        self,
        *,
        include_deleted: bool = False,
        only_deleted: bool = False,
        group_id: str | None = None,
        health_status: str | None = None,
        search: str | None = None,
        tag: str | None = None,
    ) -> int:
        where_sql, params = self._build_sql_filters(
            include_deleted=include_deleted,
            only_deleted=only_deleted,
            group_id=group_id,
            health_status=health_status,
        )
        if not (search or "").strip() and not tag:
            with self._storage.read_connection() as conn:
                row = conn.execute(f"SELECT COUNT(*) AS cnt FROM profiles {where_sql}", params).fetchone()
            return int(row["cnt"]) if row else 0

        with self._storage.read_connection() as conn:
            rows = conn.execute(f"SELECT * FROM profiles {where_sql}", params).fetchall()
        return sum(
            1
            for r in rows
            if self._matches_post_filters(_row_to_profile(r), search=search, tag=tag)
        )

    def list(
        self,
        *,
        include_deleted: bool = False,
        only_deleted: bool = False,
        group_id: str | None = None,
        health_status: str | None = None,
        search: str | None = None,
        tag: str | None = None,
        offset: int = 0,
        limit: int | None = None,
    ) -> list[BrowserProfile]:
        off = max(0, int(offset))
        lim = None if limit is None else max(0, int(limit))
        if lim == 0:
            return []

        where_sql, params = self._build_sql_filters(
            include_deleted=include_deleted,
            only_deleted=only_deleted,
            group_id=group_id,
            health_status=health_status,
        )
        order_sql = "ORDER BY CASE WHEN seq_no IS NULL OR seq_no = 0 THEN 999999 ELSE seq_no END ASC, created_at ASC"

        # Fast SQL-native pagination when tag/search filters are unused
        if not (search or "").strip() and not tag:
            if lim is None:
                sql = f"SELECT * FROM profiles {where_sql} {order_sql} LIMIT -1 OFFSET ?"
                q_params = [*params, off]
            else:
                sql = f"SELECT * FROM profiles {where_sql} {order_sql} LIMIT ? OFFSET ?"
                q_params = [*params, lim, off]
            with self._storage.read_connection() as conn:
                rows = conn.execute(sql, q_params).fetchall()
            return [_row_to_profile(r) for r in rows]

        with self._storage.read_connection() as conn:
            rows = conn.execute(f"SELECT * FROM profiles {where_sql} {order_sql}", params).fetchall()

        out = [
            p
            for r in rows
            if self._matches_post_filters((p := _row_to_profile(r)), search=search, tag=tag)
        ]
        if lim is None:
            return out[off:]
        return out[off : off + lim]

    def export_metadata(self, ids: list[str]) -> dict[str, dict[str, Any]]:
        """Load only report columns, without reading or decrypting credentials."""
        metadata = {}
        with self._storage.read_connection() as conn:
            for start in range(0, len(ids), 900):
                batch = ids[start : start + 900]
                placeholders = ",".join("?" for _ in batch)
                rows = conn.execute(
                    f"""SELECT id, seq_no, name, account_user FROM profiles
                        WHERE (deleted_at IS NULL OR deleted_at = '') AND id IN ({placeholders})""",
                    batch,
                )
                for row in rows:
                    metadata[row["id"]] = dict(row)
        return metadata

    def get(self, profile_id: str, *, include_deleted: bool = False) -> BrowserProfile | None:
        with self._storage.read_connection() as conn:
            row = conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
        if row is None:
            return None
        prof = _row_to_profile(row)
        if prof.deleted_at and not include_deleted:
            return None
        return prof

    def create(
        self,
        name: str | None = None,
        *,
        profile_id: str | None = None,
        group_id: str = DEFAULT_GROUP_ID,
        seed: str | None = None,
        platform: str = "windows",
        locale: str | None = _UNSET_LOCALE,
        timezone: str | None = None,
        proxy: str | None = None,
        proxy_id: str | None = None,
        dynamic_proxy_url: str | None = None,
        clash_node: str | None = None,
        clash_filter: str | None = None,
        clash_sub: str | None = None,
        geoip: bool = False,
        webrtc_ip: str | None = None,
        webrtc_udp: str | None = None,
        geolocation: str | None = None,
        noise: bool = True,
        gpu_host: bool = False,
        anchor: str | None = None,
        gpu_vendor: str | None = None,
        gpu_renderer: str | None = None,
        hardware_concurrency: int | None = None,
        device_memory: int | None = None,
        screen_width: int | None = None,
        screen_height: int | None = None,
        window_size: str | None = None,
        headless: bool = False,
        no_sandbox: bool = False,
        humanize: bool = True,
        human_preset: str = "default",
        kernel_id: str | None = None,
        auto_clear_cache: bool = False,
        auto_rotate_fingerprint: bool = False,
        extensions: list[str] | None = None,
        extra_args: list[str] | None = None,
        startup_urls: list[str] | None = None,
        site_url: str = "",
        account_user: str = "",
        account_pass: str = "",
        totp_secret: str = "",
        email_api_url: str = "",
        health_status: str = "healthy",
        health_note: str = "",
        last_automated_at: str | None = None,
        tags: list[str] | None = None,
        notes: str = "",
    ) -> BrowserProfile:
        pid = (profile_id or _generate_id("p")).strip()
        if not SAFE_ID_RE.match(pid):
            raise ValueError(
                f"Invalid profile_id {pid!r}: must match ^[A-Za-z0-9][A-Za-z0-9._-]{{0,63}}$"
            )
        plat = platform.strip().lower()
        if plat not in VALID_PLATFORMS:
            raise ValueError(f"Invalid platform {platform!r}; choose from {VALID_PLATFORMS}")
        _validate_health(health_status, health_note)
        if not isinstance(email_api_url, str):
            raise ValueError("email_api_url must be a string")

        if locale is _UNSET_LOCALE:
            resolved_locale: str | None = None if geoip else "en-US"
        elif isinstance(locale, str):
            resolved_locale = locale.strip() or None
        else:
            resolved_locale = None

        with self._storage.write_transaction() as conn:
            exists = conn.execute("SELECT 1 FROM profiles WHERE id = ?", (pid,)).fetchone()
            if exists:
                raise ValueError(f"Profile {pid!r} already exists")
            seq_row = conn.execute("SELECT COALESCE(MAX(seq_no), 0) + 1 AS next_seq FROM profiles").fetchone()
            seq = int(seq_row["next_seq"]) if seq_row else 1

            prof = BrowserProfile(
                id=pid,
                name=(name or f"环境-{seq}").strip(),
                seq_no=seq,
                group_id=(group_id or DEFAULT_GROUP_ID).strip(),
                seed=(seed.strip() if seed else _generate_seed()),
                platform=plat,
                locale=resolved_locale,
                timezone=timezone,
                proxy=proxy,
                proxy_id=proxy_id,
                dynamic_proxy_url=dynamic_proxy_url,
                clash_node=clash_node,
                clash_filter=clash_filter,
                clash_sub=clash_sub,
                geoip=geoip,
                webrtc_ip=webrtc_ip,
                webrtc_udp=webrtc_udp,
                geolocation=geolocation,
                noise=noise,
                gpu_host=gpu_host,
                anchor=anchor,
                gpu_vendor=gpu_vendor,
                gpu_renderer=gpu_renderer,
                hardware_concurrency=hardware_concurrency,
                device_memory=device_memory,
                screen_width=screen_width,
                screen_height=screen_height,
                window_size=window_size,
                headless=headless,
                no_sandbox=no_sandbox,
                humanize=humanize,
                human_preset=human_preset,
                kernel_id=kernel_id,
                auto_clear_cache=auto_clear_cache,
                auto_rotate_fingerprint=bool(auto_rotate_fingerprint),
                extensions=list(extensions or []),
                extra_args=list(extra_args or []),
                startup_urls=list(startup_urls or []),
                site_url=site_url,
                account_user=account_user,
                account_pass=account_pass,
                totp_secret=totp_secret,
                email_api_url=email_api_url,
                health_status=health_status,
                health_note=health_note,
                last_automated_at=last_automated_at,
                tags=list(tags or []),
                notes=notes,
            )
            conn.execute(
                """
                INSERT INTO profiles (
                    id, name, seq_no, group_id, seed, platform, locale, timezone,
                    proxy, proxy_id, dynamic_proxy_url, clash_node, clash_filter, clash_sub,
                    geoip, webrtc_ip, webrtc_udp, geolocation, noise, gpu_host,
                    anchor, gpu_vendor, gpu_renderer, hardware_concurrency, device_memory,
                    screen_width, screen_height, window_size, headless, no_sandbox,
                    humanize, human_preset, kernel_id, auto_clear_cache, auto_rotate_fingerprint,
                    extensions_json, extra_args_json, startup_urls_json,
                    site_url, account_user, account_pass, totp_secret,
                    email_api_url, health_status, health_note, last_automated_at,
                    tags_json, notes, last_opened_at, deleted_at, created_at, updated_at
                ) VALUES (
                    ?, ?, ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?, ?, ?,
                    ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?,
                    ?, ?, ?, ?, ?, ?
                )
                """,
                _profile_insert_params(prof),
            )
            self.user_data_dir(pid)
            return prof

    def batch_create(
        self,
        count: int,
        prefix: str = "Env",
        **kwargs: Any,
    ) -> list[BrowserProfile]:
        count = max(1, min(int(count), 100))
        kwargs.pop("profile_id", None)
        kwargs.pop("seed", None)
        kwargs.pop("name", None)
        created: list[BrowserProfile] = []
        with self._storage.write_transaction():
            for i in range(1, count + 1):
                created.append(self.create(name=f"{prefix}-{i:02d}", **kwargs))
        return created

    def batch_set_health(self, ids: list[str], health_status: str, health_note: str = "") -> int:
        _validate_health(health_status, health_note)
        if not isinstance(ids, list) or not all(isinstance(pid, str) for pid in ids):
            raise ValueError("ids must be a list of profile IDs")
        if not ids:
            return 0
        unique_ids = list(dict.fromkeys(ids))
        now = _now_iso()
        updated = 0
        with self._storage.write_transaction() as conn:
            # Keep each statement within older SQLite host-parameter limits.
            for start in range(0, len(unique_ids), 900):
                batch = unique_ids[start : start + 900]
                placeholders = ",".join("?" for _ in batch)
                cur = conn.execute(
                    f"""UPDATE profiles SET health_status = ?, health_note = ?, updated_at = ?
                        WHERE (deleted_at IS NULL OR deleted_at = '') AND id IN ({placeholders})""",
                    (health_status, health_note, now, *batch),
                )
                updated += cur.rowcount
        return updated

    def clone(
        self,
        profile_id: str,
        *,
        count: int = 1,
        new_seed: bool = True,
        copy_proxy: bool = True,
    ) -> list[BrowserProfile]:
        src = self.get(profile_id)
        if not src:
            raise KeyError(f"Profile {profile_id!r} not found")
        count = max(1, min(int(count), 50))
        out: list[BrowserProfile] = []
        with self._storage.write_transaction():
            for i in range(1, count + 1):
                d = src.to_dict()
                for k in ("id", "seq_no", "created_at", "updated_at", "last_opened_at", "deleted_at",
                          "last_automated_at", "health_status", "health_note"):
                    d.pop(k, None)
                d["name"] = f"{src.name} (副本{'' if count == 1 else f'-{i}'})"
                if new_seed:
                    d["seed"] = None
                if not copy_proxy:
                    d["proxy"] = None
                    d["proxy_id"] = None
                    d["dynamic_proxy_url"] = None
                    d["clash_node"] = None
                    d["clash_filter"] = None
                out.append(self.create(**d))
        return out

    def update(self, profile_id: str, **changes: Any) -> BrowserProfile:
        with self._storage.write_transaction() as conn:
            row = conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
            if row is None:
                raise KeyError(f"Profile {profile_id!r} not found")
            current = asdict(_row_to_profile(row))
            immutable = {"id", "seq_no", "created_at"}
            valid = set(BrowserProfile.__dataclass_fields__.keys()) - immutable
            for k, v in changes.items():
                if k not in valid:
                    raise ValueError(f"Unknown or immutable profile field: {k!r}")
                if k == "platform" and v not in VALID_PLATFORMS:
                    raise ValueError(f"Invalid platform {v!r}")
                if k == "email_api_url" and not isinstance(v, str):
                    raise ValueError("email_api_url must be a string")
                if k == "locale" and isinstance(v, str):
                    v = v.strip() or None
                elif k == "auto_rotate_fingerprint":
                    v = bool(v)
                current[k] = v
            if "health_status" in changes or "health_note" in changes:
                _validate_health(current["health_status"], current["health_note"])
            current["updated_at"] = _now_iso()
            prof = BrowserProfile.from_dict(current)
            conn.execute(
                """
                UPDATE profiles SET
                    name = ?, group_id = ?, seed = ?, platform = ?, locale = ?, timezone = ?,
                    proxy = ?, proxy_id = ?, dynamic_proxy_url = ?, clash_node = ?, clash_filter = ?, clash_sub = ?,
                    geoip = ?, webrtc_ip = ?, webrtc_udp = ?, geolocation = ?, noise = ?, gpu_host = ?,
                    anchor = ?, gpu_vendor = ?, gpu_renderer = ?, hardware_concurrency = ?, device_memory = ?,
                    screen_width = ?, screen_height = ?, window_size = ?, headless = ?, no_sandbox = ?,
                    humanize = ?, human_preset = ?, kernel_id = ?, auto_clear_cache = ?, auto_rotate_fingerprint = ?,
                    extensions_json = ?, extra_args_json = ?, startup_urls_json = ?,
                    site_url = ?, account_user = ?, account_pass = ?, totp_secret = ?,
                    email_api_url = ?, health_status = ?, health_note = ?, last_automated_at = ?,
                    tags_json = ?, notes = ?, last_opened_at = ?, deleted_at = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    prof.name,
                    prof.group_id,
                    prof.seed,
                    prof.platform,
                    prof.locale,
                    prof.timezone,
                    prof.proxy,
                    prof.proxy_id,
                    prof.dynamic_proxy_url,
                    prof.clash_node,
                    prof.clash_filter,
                    prof.clash_sub,
                    1 if prof.geoip else 0,
                    prof.webrtc_ip,
                    prof.webrtc_udp,
                    prof.geolocation,
                    1 if prof.noise else 0,
                    1 if prof.gpu_host else 0,
                    prof.anchor,
                    prof.gpu_vendor,
                    prof.gpu_renderer,
                    prof.hardware_concurrency,
                    prof.device_memory,
                    prof.screen_width,
                    prof.screen_height,
                    prof.window_size,
                    1 if prof.headless else 0,
                    1 if prof.no_sandbox else 0,
                    1 if prof.humanize else 0,
                    prof.human_preset,
                    prof.kernel_id,
                    1 if prof.auto_clear_cache else 0,
                    1 if prof.auto_rotate_fingerprint else 0,
                    json.dumps(list(prof.extensions), ensure_ascii=False),
                    json.dumps(list(prof.extra_args), ensure_ascii=False),
                    json.dumps(list(prof.startup_urls), ensure_ascii=False),
                    prof.site_url,
                    prof.account_user,
                    encrypt_secret(prof.account_pass),
                    encrypt_secret(prof.totp_secret),
                    encrypt_secret(prof.email_api_url),
                    prof.health_status,
                    prof.health_note,
                    prof.last_automated_at,
                    json.dumps(list(prof.tags), ensure_ascii=False),
                    prof.notes,
                    prof.last_opened_at,
                    prof.deleted_at,
                    prof.updated_at,
                    profile_id,
                ),
            )
            return prof

    def rotate_seed(self, profile_id: str, new_seed: str | None = None) -> BrowserProfile:
        candidate = (new_seed or "").strip() or None
        if candidate is None:
            current = self.get(profile_id, include_deleted=True)
            old_seed = current.seed if current is not None else None
            candidate = _generate_seed()
            while candidate == old_seed:
                candidate = _generate_seed()
        return self.update(profile_id, seed=candidate)

    def mark_opened(self, profile_id: str) -> None:
        try:
            self.update(profile_id, last_opened_at=_now_iso())
        except KeyError:
            pass

    def move_to_group(self, profile_ids: list[str], group_id: str) -> list[str]:
        moved: list[str] = []
        with self._storage.write_transaction():
            for pid in profile_ids:
                if self.get(pid, include_deleted=True):
                    self.update(pid, group_id=group_id)
                    moved.append(pid)
        return moved

    def reassign_group(self, old_group_id: str, new_group_id: str = DEFAULT_GROUP_ID) -> int:
        now = _now_iso()
        with self._storage.write_transaction() as conn:
            cur = conn.execute(
                "UPDATE profiles SET group_id = ?, updated_at = ? WHERE group_id = ?",
                (new_group_id, now, old_group_id),
            )
            return int(cur.rowcount or 0)

    def soft_delete(self, profile_id: str) -> bool:
        now = _now_iso()
        with self._storage.write_transaction() as conn:
            cur = conn.execute(
                "UPDATE profiles SET deleted_at = ?, updated_at = ? WHERE id = ?",
                (now, now, profile_id),
            )
            return (cur.rowcount or 0) > 0

    def restore(self, profile_id: str, *, group_id: str | None = None) -> BrowserProfile:
        with self._storage.write_transaction() as conn:
            row = conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
            if row is None:
                raise KeyError(f"Profile {profile_id!r} not found")
            now = _now_iso()
            if group_id:
                conn.execute(
                    "UPDATE profiles SET deleted_at = NULL, group_id = ?, updated_at = ? WHERE id = ?",
                    (group_id, now, profile_id),
                )
            else:
                conn.execute(
                    "UPDATE profiles SET deleted_at = NULL, updated_at = ? WHERE id = ?",
                    (now, profile_id),
                )
            updated = conn.execute("SELECT * FROM profiles WHERE id = ?", (profile_id,)).fetchone()
            assert updated is not None
            return _row_to_profile(updated)

    def delete(self, profile_id: str, wipe_data: bool = True) -> bool:
        """Permanently delete a profile (and optionally wipe its user_data_dir)."""
        with self._storage.write_transaction() as conn:
            cur = conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))
            if (cur.rowcount or 0) == 0:
                return False
        if wipe_data and SAFE_ID_RE.match(profile_id):
            d = (self._dir / profile_id).resolve()
            if d.is_relative_to(self._dir.resolve()) and d.exists():
                shutil.rmtree(d, ignore_errors=True)
        return True

    def clear_cache(self, profile_id: str, types: list[str] | None = None) -> dict[str, Any]:
        """Granularly clear Chromium cache files inside a stopped profile's user_data_dir.

        Supported types (AdsPower/BitBrowser style):
          cache, cookies, local_storage, indexeddb, history, all
        """
        prof = self.get(profile_id, include_deleted=True)
        if not prof:
            raise KeyError(f"Profile {profile_id!r} not found")
        selected = set(types or ["cache"])
        ud = self.user_data_dir(profile_id)
        default_dir = ud / "Default"

        if "all" in selected:
            if ud.exists():
                shutil.rmtree(ud, ignore_errors=True)
            ud.mkdir(parents=True, exist_ok=True)
            return {"profile_id": profile_id, "cleared": ["all"]}

        targets_map: dict[str, list[Path]] = {
            "cache": [
                default_dir / "Cache",
                default_dir / "Code Cache",
                default_dir / "GPUCache",
                default_dir / "Service Worker" / "CacheStorage",
                ud / "GrShaderCache",
                ud / "ShaderCache",
            ],
            "cookies": [
                default_dir / "Network" / "Cookies",
                default_dir / "Network" / "Cookies-journal",
                default_dir / "Cookies",
                default_dir / "Cookies-journal",
            ],
            "local_storage": [
                default_dir / "Local Storage",
                default_dir / "Session Storage",
            ],
            "indexeddb": [
                default_dir / "IndexedDB",
            ],
            "history": [
                default_dir / "History",
                default_dir / "History-journal",
                default_dir / "Visited Links",
            ],
        }

        removed: list[str] = []
        for t in selected:
            for path in targets_map.get(t, []):
                if path.is_dir():
                    shutil.rmtree(path, ignore_errors=True)
                    removed.append(t)
                elif path.is_file():
                    path.unlink(missing_ok=True)
                    removed.append(t)
        return {"profile_id": profile_id, "cleared": sorted(set(removed))}
