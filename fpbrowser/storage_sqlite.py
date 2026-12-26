"""Thread-safe & async-safe SQLite WAL storage backend for fpbrowser.

Provides:
- Canonical DB path resolution (mapping legacy ``*.json`` store paths to
  ``<parent>/fpbrowser.db`` so ProfileStore, GroupStore, and ProxyStore share
  one WAL database seamlessly).
- WAL mode, NORMAL synchronous, 5000ms busy_timeout, foreign_keys=ON.
- Per-database serialized ``BEGIN IMMEDIATE`` write transactions with re-entrant
  ``SAVEPOINT`` support and zero leaked file handles on Windows.
- Lossless, atomic JSON -> SQLite migration on first boot, renaming migrated
  files to ``<name>.json.migrated.bak`` and safely quarantining malformed JSON
  files to ``<name>.json.corrupt.<ts>.bak`` (NEVER silently wiping data).
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import threading
import time
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Callable, Iterator, Literal, TypeVar

from .config import get_data_dir
from .vault import encrypt_secret

logger = logging.getLogger("fpbrowser.storage")

DEFAULT_DB_FILENAME = "fpbrowser.db"
DEFAULT_GROUP_ID = "default"
BUSY_TIMEOUT_MS = 5000

T = TypeVar("T")

_LOCK_REGISTRY_GUARD = threading.Lock()
_DB_WRITE_LOCKS: dict[str, threading.RLock] = {}
_TX_LOCAL = threading.local()


class StorageMigrationError(RuntimeError):
    """Raised when a legacy JSON store file is malformed and quarantined."""


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _canonical_db_key(db_path: Path) -> str:
    return os.path.normcase(str(db_path.resolve()))


def _get_db_lock(db_path: Path) -> threading.RLock:
    key = _canonical_db_key(db_path)
    with _LOCK_REGISTRY_GUARD:
        lock = _DB_WRITE_LOCKS.get(key)
        if lock is None:
            lock = threading.RLock()
            _DB_WRITE_LOCKS[key] = lock
        return lock


def resolve_db_path(store_file: Path | str | None = None) -> Path:
    """Resolve the SQLite database path from an optional legacy or explicit path.

    - ``None`` -> ``<data_dir>/fpbrowser.db``
    - ``.../anything.json`` -> ``<parent>/fpbrowser.db``
    - ``.../custom.db`` -> ``.../custom.db``
    """
    if store_file is None:
        return (get_data_dir() / DEFAULT_DB_FILENAME).resolve()
    p = Path(store_file)
    if p.suffix.lower() == ".json":
        return (p.parent / DEFAULT_DB_FILENAME).resolve()
    return p.resolve()


_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS groups (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    sort_order INTEGER NOT NULL DEFAULT 0,
    remark TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS proxies (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    proxy_type TEXT NOT NULL DEFAULT 'socks5',
    host TEXT NOT NULL DEFAULT '',
    port INTEGER NOT NULL DEFAULT 1080,
    username TEXT NOT NULL DEFAULT '',
    password TEXT NOT NULL DEFAULT '',
    remark TEXT NOT NULL DEFAULT '',
    last_check_ok INTEGER,
    last_exit_ip TEXT,
    last_timezone TEXT,
    last_locale TEXT,
    last_latency_ms INTEGER,
    last_checked_at TEXT,
    created_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS profiles (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    seq_no INTEGER NOT NULL DEFAULT 0,
    group_id TEXT NOT NULL DEFAULT 'default',
    seed TEXT NOT NULL,
    platform TEXT NOT NULL DEFAULT 'windows',
    locale TEXT,
    timezone TEXT,
    proxy TEXT,
    proxy_id TEXT,
    dynamic_proxy_url TEXT,
    clash_node TEXT,
    clash_filter TEXT,
    clash_sub TEXT,
    geoip INTEGER NOT NULL DEFAULT 0,
    webrtc_ip TEXT,
    webrtc_udp TEXT,
    geolocation TEXT,
    noise INTEGER NOT NULL DEFAULT 1,
    gpu_host INTEGER NOT NULL DEFAULT 0,
    anchor TEXT,
    gpu_vendor TEXT,
    gpu_renderer TEXT,
    hardware_concurrency INTEGER,
    device_memory INTEGER,
    screen_width INTEGER,
    screen_height INTEGER,
    window_size TEXT,
    headless INTEGER NOT NULL DEFAULT 0,
    no_sandbox INTEGER NOT NULL DEFAULT 0,
    humanize INTEGER NOT NULL DEFAULT 1,
    human_preset TEXT NOT NULL DEFAULT 'default',
    kernel_id TEXT,
    auto_clear_cache INTEGER NOT NULL DEFAULT 0,
    auto_rotate_fingerprint INTEGER NOT NULL DEFAULT 0,
    extensions_json TEXT NOT NULL DEFAULT '[]',
    extra_args_json TEXT NOT NULL DEFAULT '[]',
    startup_urls_json TEXT NOT NULL DEFAULT '[]',
    site_url TEXT NOT NULL DEFAULT '',
    account_user TEXT NOT NULL DEFAULT '',
    account_pass TEXT NOT NULL DEFAULT '',
    totp_secret TEXT NOT NULL DEFAULT '',
    email_api_url TEXT NOT NULL DEFAULT '',
    health_status TEXT NOT NULL DEFAULT 'healthy',
    health_note TEXT NOT NULL DEFAULT '',
    last_automated_at TEXT,
    tags_json TEXT NOT NULL DEFAULT '[]',
    notes TEXT NOT NULL DEFAULT '',
    last_opened_at TEXT,
    deleted_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value_json TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    action TEXT NOT NULL,
    target_type TEXT NOT NULL DEFAULT 'profile',
    target_id TEXT NOT NULL DEFAULT '',
    actor TEXT NOT NULL DEFAULT 'local',
    detail_json TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_profiles_group_id ON profiles(group_id);
CREATE INDEX IF NOT EXISTS idx_profiles_deleted_at ON profiles(deleted_at);
CREATE INDEX IF NOT EXISTS idx_profiles_seq_no ON profiles(seq_no);
CREATE INDEX IF NOT EXISTS idx_audit_logs_created_at ON audit_logs(created_at DESC);
CREATE INDEX IF NOT EXISTS idx_audit_logs_action ON audit_logs(action);
CREATE INDEX IF NOT EXISTS idx_audit_logs_target ON audit_logs(target_type, target_id);
"""

_PROFILE_EXTRA_COLUMNS: tuple[tuple[str, str], ...] = (
    ("kernel_id", "TEXT"),
    ("dynamic_proxy_url", "TEXT"),
    ("auto_clear_cache", "INTEGER NOT NULL DEFAULT 0"),
    ("auto_rotate_fingerprint", "INTEGER NOT NULL DEFAULT 0"),
    ("email_api_url", "TEXT NOT NULL DEFAULT ''"),
    ("health_status", "TEXT NOT NULL DEFAULT 'healthy'"),
    ("health_note", "TEXT NOT NULL DEFAULT ''"),
    ("last_automated_at", "TEXT"),
)


def _active_tx_map() -> dict[str, tuple[sqlite3.Connection, int]]:
    mapping = getattr(_TX_LOCAL, "active", None)
    if mapping is None:
        mapping = {}
        _TX_LOCAL.active = mapping
    return mapping


def _quarantine_corrupt_json(json_path: Path, reason: Exception) -> Path:
    ts = time.strftime("%Y%m%d%H%M%S", time.gmtime())
    candidate = json_path.with_name(f"{json_path.name}.corrupt.{ts}.bak")
    suffix = 1
    while candidate.exists():
        candidate = json_path.with_name(f"{json_path.name}.corrupt.{ts}.{suffix}.bak")
        suffix += 1
    os.replace(json_path, candidate)
    logger.error(
        "Malformed JSON in %s; quarantined to %s (database untouched): %s",
        json_path,
        candidate,
        reason,
    )
    return candidate


def _json_list(val: Any) -> str:
    if isinstance(val, list):
        return json.dumps([str(x) for x in val], ensure_ascii=False)
    return "[]"


def _opt_int(val: Any) -> int | None:
    if val is None or val == "":
        return None
    return int(val)


def _opt_bool_int(val: Any) -> int | None:
    if val is None:
        return None
    return 1 if bool(val) else 0


class SQLiteStorage:
    """WAL-mode SQLite database manager shared across fpbrowser stores."""

    def __init__(self, db_path: Path | str | None = None):
        self._db_path = resolve_db_path(db_path)
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._db_key = _canonical_db_key(self._db_path)
        self._write_lock = _get_db_lock(self._db_path)
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._db_path

    def _connect(self, *, enable_wal: bool = False) -> sqlite3.Connection:
        conn = sqlite3.connect(
            str(self._db_path),
            timeout=BUSY_TIMEOUT_MS / 1000.0,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS};")
            if enable_wal:
                conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            conn.execute("PRAGMA foreign_keys=ON;")
            return conn
        except BaseException:
            conn.close()
            raise

    def _init_schema(self) -> None:
        with self._write_lock:
            init_conn = self._connect(enable_wal=True)
            init_conn.close()
        with self.write_transaction() as conn:
            for stmt in _SCHEMA_SQL.strip().split(";"):
                s = stmt.strip()
                if s:
                    conn.execute(s)

            # Forward-compatible column upgrades on existing databases
            existing_cols = {
                row["name"]
                for row in conn.execute("PRAGMA table_info(profiles)").fetchall()
            }
            for col_name, col_ddl in _PROFILE_EXTRA_COLUMNS:
                if col_name not in existing_cols:
                    conn.execute(f"ALTER TABLE profiles ADD COLUMN {col_name} {col_ddl}")

            # Ensure built-in default group always exists
            conn.execute(
                """
                INSERT OR IGNORE INTO groups (id, name, sort_order, remark, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (DEFAULT_GROUP_ID, "未分组", 0, "默认分组", _now_iso()),
            )

    @contextmanager
    def read_connection(self) -> Iterator[sqlite3.Connection]:
        """Yield a read connection.

        If the current thread is already inside a ``write_transaction`` for this
        database, reuse that connection so uncommitted writes in the same thread
        remain visible without deadlock. Otherwise open a short-lived WAL reader
        connection and close it on exit so no file handles linger on Windows.
        """
        active = _active_tx_map().get(self._db_key)
        if active is not None:
            yield active[0]
            return

        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    @contextmanager
    def write_transaction(self) -> Iterator[sqlite3.Connection]:
        """Serialized ``BEGIN IMMEDIATE`` write transaction (re-entrant via SAVEPOINT)."""
        with self._write_lock:
            tx_map = _active_tx_map()
            existing = tx_map.get(self._db_key)
            if existing is not None:
                conn, depth = existing
                sp_name = f"fp_sp_{depth}"
                conn.execute(f"SAVEPOINT {sp_name}")
                tx_map[self._db_key] = (conn, depth + 1)
                try:
                    yield conn
                except BaseException:
                    conn.execute(f"ROLLBACK TO SAVEPOINT {sp_name}")
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                    raise
                else:
                    conn.execute(f"RELEASE SAVEPOINT {sp_name}")
                finally:
                    tx_map[self._db_key] = (conn, depth)
                return

            conn = self._connect()
            try:
                conn.execute("BEGIN IMMEDIATE")
                tx_map[self._db_key] = (conn, 1)
                try:
                    yield conn
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
                else:
                    if conn.in_transaction:
                        conn.execute("COMMIT")
                finally:
                    tx_map.pop(self._db_key, None)
            finally:
                conn.close()

    async def async_read(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run a read callback in a worker thread without blocking the event loop."""

        def _runner() -> T:
            with self.read_connection() as conn:
                return fn(conn)

        return await asyncio.to_thread(_runner)

    async def async_write(self, fn: Callable[[sqlite3.Connection], T]) -> T:
        """Run a write callback inside ``BEGIN IMMEDIATE`` in a worker thread."""

        def _runner() -> T:
            with self.write_transaction() as conn:
                return fn(conn)

        return await asyncio.to_thread(_runner)

    def close(self) -> None:
        """No-op compatibility hook (connections are always closed per operation)."""
        return None

    # ------------------------------------------------------------------
    # Legacy JSON -> SQLite Auto-Migration (with Corruption Quarantine)
    # ------------------------------------------------------------------

    def migrate_json_file(
        self,
        entity: Literal["groups", "proxies", "profiles"],
        json_path: Path,
    ) -> int:
        """Atomically migrate one legacy JSON store file into SQLite.

        - Missing or empty/whitespace-only files return 0 without changes.
        - Malformed JSON (or non-object root) is quarantined to
          ``<name>.json.corrupt.<ts>.bak``, logged at ERROR level, and raises
          :class:`StorageMigrationError` without wiping existing DB data.
        - Valid JSON is imported inside a single ``BEGIN IMMEDIATE`` transaction
          (encrypting sensitive secrets via DPAPI/vault), and the original file
          is renamed to ``<name>.json.migrated.bak``.
        """
        path = Path(json_path)
        if not path.is_file():
            return 0

        with self._write_lock:
            if _active_tx_map().get(self._db_key) is not None:
                raise RuntimeError(
                    "migrate_json_file() must not be called inside an active write_transaction()"
                )
            if not path.is_file():
                return 0

            raw_text = path.read_text(encoding="utf-8")
            if not raw_text.strip():
                return 0

            try:
                parsed = json.loads(raw_text)
            except json.JSONDecodeError as exc:
                quarantined = _quarantine_corrupt_json(path, exc)
                raise StorageMigrationError(
                    f"Malformed JSON in {path}; quarantined to {quarantined}: {exc}"
                ) from exc

            if not isinstance(parsed, dict):
                err = ValueError(f"Expected JSON object at root of {path}, got {type(parsed).__name__}")
                quarantined = _quarantine_corrupt_json(path, err)
                raise StorageMigrationError(
                    f"Invalid JSON structure in {path}; quarantined to {quarantined}: {err}"
                ) from err

            imported = 0
            with self.write_transaction() as conn:
                if entity == "groups":
                    imported = self._import_groups_tx(conn, parsed)
                elif entity == "proxies":
                    imported = self._import_proxies_tx(conn, parsed)
                elif entity == "profiles":
                    imported = self._import_profiles_tx(conn, parsed)
                else:
                    raise ValueError(f"Unknown migration entity: {entity!r}")

            migrated_bak = path.with_name(f"{path.name}.migrated.bak")
            os.replace(path, migrated_bak)
            logger.info(
                "Migrated %d %s record(s) from %s to %s (backup: %s)",
                imported,
                entity,
                path,
                self._db_path,
                migrated_bak,
            )
            return imported

    def migrate_legacy_json(self, data_dir: Path | None = None) -> dict[str, int]:
        """Migrate all standard legacy JSON files in *data_dir* (defaults to DB dir)."""
        root = Path(data_dir) if data_dir is not None else self._db_path.parent
        return {
            "groups": self.migrate_json_file("groups", root / "groups.json"),
            "proxies": self.migrate_json_file("proxies", root / "proxies.json"),
            "profiles": self.migrate_json_file("profiles", root / "profiles.json"),
        }

    def _import_groups_tx(self, conn: sqlite3.Connection, data: dict[str, Any]) -> int:
        count = 0
        now = _now_iso()
        for key, item in data.items():
            if not isinstance(item, dict):
                raise ValueError(f"Invalid group record for key {key!r}")
            gid = str(item.get("id") or key).strip()
            if not gid:
                continue
            conn.execute(
                """
                INSERT OR REPLACE INTO groups (id, name, sort_order, remark, created_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    gid,
                    str(item.get("name") or gid).strip(),
                    int(item.get("sort_order") or 0),
                    str(item.get("remark") or "").strip(),
                    str(item.get("created_at") or now),
                ),
            )
            count += 1
        return count

    def _import_proxies_tx(self, conn: sqlite3.Connection, data: dict[str, Any]) -> int:
        count = 0
        now = _now_iso()
        for key, item in data.items():
            if not isinstance(item, dict):
                raise ValueError(f"Invalid proxy record for key {key!r}")
            pid = str(item.get("id") or key).strip()
            if not pid:
                continue
            enc_password = encrypt_secret(str(item.get("password") or ""))
            conn.execute(
                """
                INSERT OR REPLACE INTO proxies (
                    id, name, proxy_type, host, port, username, password, remark,
                    last_check_ok, last_exit_ip, last_timezone, last_locale,
                    last_latency_ms, last_checked_at, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    pid,
                    str(item.get("name") or pid).strip(),
                    str(item.get("proxy_type") or "socks5").strip().lower(),
                    str(item.get("host") or "").strip(),
                    int(item.get("port") or 1080),
                    str(item.get("username") or ""),
                    enc_password,
                    str(item.get("remark") or ""),
                    _opt_bool_int(item.get("last_check_ok")),
                    item.get("last_exit_ip"),
                    item.get("last_timezone"),
                    item.get("last_locale"),
                    _opt_int(item.get("last_latency_ms")),
                    item.get("last_checked_at"),
                    str(item.get("created_at") or now),
                ),
            )
            count += 1
        return count

    def _import_profiles_tx(self, conn: sqlite3.Connection, data: dict[str, Any]) -> int:
        count = 0
        now = _now_iso()
        for key, item in data.items():
            if not isinstance(item, dict):
                raise ValueError(f"Invalid profile record for key {key!r}")
            pid = str(item.get("id") or key).strip()
            if not pid:
                continue
            enc_pass = encrypt_secret(str(item.get("account_pass") or ""))
            enc_totp = encrypt_secret(str(item.get("totp_secret") or ""))
            conn.execute(
                """
                INSERT OR REPLACE INTO profiles (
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
                (
                    pid,
                    str(item.get("name") or pid).strip(),
                    int(item.get("seq_no") or 0),
                    str(item.get("group_id") or DEFAULT_GROUP_ID).strip(),
                    str(item.get("seed") or f"fp-{pid}"),
                    str(item.get("platform") or "windows").strip().lower(),
                    item.get("locale", "en-US"),
                    item.get("timezone"),
                    item.get("proxy"),
                    item.get("proxy_id"),
                    item.get("dynamic_proxy_url"),
                    item.get("clash_node"),
                    item.get("clash_filter"),
                    item.get("clash_sub"),
                    1 if bool(item.get("geoip", False)) else 0,
                    item.get("webrtc_ip"),
                    item.get("webrtc_udp"),
                    item.get("geolocation"),
                    1 if bool(item.get("noise", True)) else 0,
                    1 if bool(item.get("gpu_host", False)) else 0,
                    item.get("anchor"),
                    item.get("gpu_vendor"),
                    item.get("gpu_renderer"),
                    _opt_int(item.get("hardware_concurrency")),
                    _opt_int(item.get("device_memory")),
                    _opt_int(item.get("screen_width")),
                    _opt_int(item.get("screen_height")),
                    item.get("window_size"),
                    1 if bool(item.get("headless", False)) else 0,
                    1 if bool(item.get("no_sandbox", False)) else 0,
                    1 if bool(item.get("humanize", True)) else 0,
                    str(item.get("human_preset") or "default"),
                    item.get("kernel_id"),
                    1 if bool(item.get("auto_clear_cache", False)) else 0,
                    1 if bool(item.get("auto_rotate_fingerprint", False)) else 0,
                    _json_list(item.get("extensions")),
                    _json_list(item.get("extra_args")),
                    _json_list(item.get("startup_urls")),
                    str(item.get("site_url") or ""),
                    str(item.get("account_user") or ""),
                    enc_pass,
                    enc_totp,
                    encrypt_secret(str(item.get("email_api_url") or "")),
                    str(item.get("health_status") or "healthy"),
                    str(item.get("health_note") or ""),
                    item.get("last_automated_at"),
                    _json_list(item.get("tags")),
                    str(item.get("notes") or ""),
                    item.get("last_opened_at"),
                    item.get("deleted_at"),
                    str(item.get("created_at") or now),
                    str(item.get("updated_at") or now),
                ),
            )
            count += 1
        return count
