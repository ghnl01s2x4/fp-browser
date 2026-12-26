"""Unit tests for Wave 0 Foundation: DPAPI Vault, SQLite WAL, Migration, Settings, Audit, and Plugin Routes."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import sys
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from aiohttp import web

from fpbrowser import vault
from fpbrowser.audit import AuditStore
from fpbrowser.plugin_routes import DEFAULT_PLUGIN_MODULES, RouteRegistrar, discover_and_register_routes
from fpbrowser.profiles import DEFAULT_GROUP_ID, GroupStore, ProfileStore, ProxyStore
from fpbrowser.settings import DEFAULT_SETTINGS, SettingsStore
from fpbrowser.storage_sqlite import SQLiteStorage, StorageMigrationError, resolve_db_path
from fpbrowser.vault import DPAPI_PREFIX, FALLBACK_PREFIX, VaultError, decrypt_secret, encrypt_secret, is_encrypted


# ---------------------------------------------------------------------------
# 1. Credential Vault (Windows DPAPI + Non-Windows Fallback)
# ---------------------------------------------------------------------------

def test_vault_round_trip_and_prefix():
    samples = [
        "P@ssw0rd!#2026",
        "中文密码-密钥-🔑",
        "JBSWY3DPEHPK3PXP",
        "a" * 2048,
    ]
    expected_prefix = DPAPI_PREFIX if sys.platform == "win32" else FALLBACK_PREFIX
    for secret in samples:
        enc = encrypt_secret(secret)
        assert enc.startswith(expected_prefix)
        assert secret not in enc
        assert is_encrypted(enc) is True
        assert decrypt_secret(enc) == secret
        # Idempotent encryption does not double-wrap already encrypted payloads
        assert encrypt_secret(enc) == enc


def test_vault_empty_and_legacy_plaintext():
    assert encrypt_secret("") == ""
    assert encrypt_secret(None) == ""
    assert decrypt_secret("") == ""
    assert decrypt_secret(None) == ""
    assert is_encrypted("") is False
    # Legacy unencrypted values pass through transparently
    assert decrypt_secret("legacy-plain-secret") == "legacy-plain-secret"


def test_vault_corrupt_ciphertext_raises():
    with pytest.raises(VaultError):
        decrypt_secret(f"{DPAPI_PREFIX}%%%not-valid-base64%%%")
    if sys.platform == "win32":
        with pytest.raises(VaultError):
            decrypt_secret(f"{DPAPI_PREFIX}AAAA")


def test_vault_non_windows_fallback(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(vault.sys, "platform", "linux")
    enc = encrypt_secret("portable-secret-123")
    assert enc.startswith(FALLBACK_PREFIX)
    assert decrypt_secret(enc) == "portable-secret-123"
    with pytest.raises(VaultError):
        decrypt_secret(f"{DPAPI_PREFIX}AAAA")


# ---------------------------------------------------------------------------
# 2. SQLite WAL Storage, Shared Path Resolution, Transactions & Concurrency
# ---------------------------------------------------------------------------

def test_sqlite_wal_pragmas_and_path_resolution(tmp_fp_home: Path):
    data_dir = tmp_fp_home / "data"
    expected_db = (data_dir / "fpbrowser.db").resolve()
    assert resolve_db_path() == expected_db
    assert resolve_db_path(data_dir / "profiles.json") == expected_db
    assert resolve_db_path(data_dir / "groups.json") == expected_db
    assert resolve_db_path(data_dir / "proxies.json") == expected_db

    storage = SQLiteStorage(data_dir / "profiles.json")
    assert storage.db_path == expected_db
    with storage.read_connection() as conn:
        jm = conn.execute("PRAGMA journal_mode;").fetchone()[0]
        fk = conn.execute("PRAGMA foreign_keys;").fetchone()[0]
        bt = conn.execute("PRAGMA busy_timeout;").fetchone()[0]
    assert str(jm).lower() == "wal"
    assert int(fk) == 1
    assert int(bt) == 5000


def test_sqlite_reentrant_savepoint_and_async_helpers(sqlite_storage: SQLiteStorage):
    # Inner failure rolls back only the nested SAVEPOINT while outer tx commits
    with sqlite_storage.write_transaction() as conn:
        conn.execute(
            "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
            ("outer_key", '"ok"', "2026-01-01T00:00:00Z"),
        )
        with pytest.raises(RuntimeError):
            with sqlite_storage.write_transaction() as inner_conn:
                inner_conn.execute(
                    "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                    ("inner_key", '"rolled_back"', "2026-01-01T00:00:00Z"),
                )
                raise RuntimeError("abort inner")

    async def _check() -> tuple[str | None, str | None]:
        await sqlite_storage.async_write(
            lambda c: c.execute(
                "INSERT INTO settings (key, value_json, updated_at) VALUES (?, ?, ?)",
                ("async_key", '"done"', "2026-01-01T00:00:00Z"),
            )
        )
        outer = await sqlite_storage.async_read(
            lambda c: c.execute("SELECT value_json FROM settings WHERE key='outer_key'").fetchone()
        )
        inner = await sqlite_storage.async_read(
            lambda c: c.execute("SELECT value_json FROM settings WHERE key='inner_key'").fetchone()
        )
        return (outer["value_json"] if outer else None, inner["value_json"] if inner else None)

    outer_val, inner_val = asyncio.run(_check())
    assert outer_val == '"ok"'
    assert inner_val is None


def test_concurrent_profile_writes_wal(profile_store: ProfileStore):
    def _worker(idx: int) -> int:
        prof = profile_store.create(name=f"Concurrent-{idx:02d}", account_pass=f"pw-{idx}")
        return prof.seq_no

    with ThreadPoolExecutor(max_workers=8) as pool:
        seq_nos = list(pool.map(_worker, range(24)))

    assert sorted(seq_nos) == list(range(1, 25))
    assert profile_store.count() == 24


# ---------------------------------------------------------------------------
# 3. JSON -> SQLite Auto-Migration & At-Rest Vault Encryption Verification
# ---------------------------------------------------------------------------

def test_legacy_json_migration_and_at_rest_dpapi(tmp_fp_home: Path):
    data_dir = tmp_fp_home / "data"
    groups_json = data_dir / "groups.json"
    proxies_json = data_dir / "proxies.json"
    profiles_json = data_dir / "profiles.json"

    groups_json.write_text(
        json.dumps(
            {
                "default": {"id": "default", "name": "未分组", "sort_order": 0, "remark": "默认"},
                "g-ops": {"id": "g-ops", "name": "US Ops", "sort_order": 5, "remark": "Migrated"},
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    proxies_json.write_text(
        json.dumps(
            {
                "px-01": {
                    "id": "px-01",
                    "name": "US-Res",
                    "proxy_type": "socks5",
                    "host": "10.1.2.3",
                    "port": 1080,
                    "username": "alice",
                    "password": "proxy-secret-password",
                    "remark": "migrated proxy",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )
    profiles_json.write_text(
        json.dumps(
            {
                "p-01": {
                    "id": "p-01",
                    "name": "Migrated Shop",
                    "seq_no": 7,
                    "group_id": "g-ops",
                    "seed": "fp-migrated-seed",
                    "platform": "windows",
                    "proxy_id": "px-01",
                    "account_user": "shop@example.com",
                    "account_pass": "super-secret-login-pass",
                    "totp_secret": "JBSWY3DPEHPK3PXP",
                    "tags": ["VIP", "US"],
                    "notes": "from json",
                }
            },
            ensure_ascii=False,
        ),
        encoding="utf-8",
    )

    g_store = GroupStore(store_file=groups_json)
    px_store = ProxyStore(store_file=proxies_json)
    p_store = ProfileStore(store_file=profiles_json, profiles_dir=data_dir / "profiles")

    # All three stores share one WAL database
    assert g_store.db_path == px_store.db_path == p_store.db_path == (data_dir / "fpbrowser.db").resolve()

    # Original JSON files were renamed to *.json.migrated.bak
    for src in (groups_json, proxies_json, profiles_json):
        assert not src.exists()
        assert src.with_name(f"{src.name}.migrated.bak").is_file()

    # In-memory reads transparently decrypt credentials
    assert g_store.get("g-ops") is not None
    px = px_store.get("px-01")
    assert px is not None
    assert px.password == "proxy-secret-password"
    assert px.to_url() == "socks5://alice:proxy-secret-password@10.1.2.3:1080"

    prof = p_store.get("p-01")
    assert prof is not None
    assert prof.seq_no == 7
    assert prof.account_pass == "super-secret-login-pass"
    assert prof.totp_secret == "JBSWY3DPEHPK3PXP"
    assert prof.tags == ["VIP", "US"]

    # Direct raw SQLite column inspection: secrets MUST be encrypted at rest!
    expected_prefix = DPAPI_PREFIX if sys.platform == "win32" else FALLBACK_PREFIX
    conn = sqlite3.connect(str(p_store.db_path))
    try:
        raw_px_pw = conn.execute("SELECT password FROM proxies WHERE id = 'px-01'").fetchone()[0]
        raw_p_pass, raw_p_totp = conn.execute(
            "SELECT account_pass, totp_secret FROM profiles WHERE id = 'p-01'"
        ).fetchone()
    finally:
        conn.close()

    assert raw_px_pw.startswith(expected_prefix)
    assert raw_px_pw != "proxy-secret-password"
    assert raw_p_pass.startswith(expected_prefix)
    assert raw_p_pass != "super-secret-login-pass"
    assert raw_p_totp.startswith(expected_prefix)
    assert raw_p_totp != "JBSWY3DPEHPK3PXP"


def test_corrupt_json_quarantined_never_silently_wiped(tmp_fp_home: Path):
    data_dir = tmp_fp_home / "data"
    profiles_json = data_dir / "profiles.json"

    # Seed an existing valid profile in SQLite first
    store1 = ProfileStore(store_file=profiles_json, profiles_dir=data_dir / "profiles")
    store1.create(name="Existing Safe Profile", profile_id="p-safe")
    assert store1.count() == 1

    # Drop a corrupted profiles.json in the data directory
    corrupt_payload = "{this is truncated json!!!"
    profiles_json.write_text(corrupt_payload, encoding="utf-8")

    with pytest.raises(StorageMigrationError):
        ProfileStore(store_file=profiles_json, profiles_dir=data_dir / "profiles")

    # Corrupt file was quarantined, never deleted or silently replaced with {}
    assert not profiles_json.exists()
    quarantined = list(data_dir.glob("profiles.json.corrupt.*.bak"))
    assert len(quarantined) == 1
    assert quarantined[0].read_text(encoding="utf-8") == corrupt_payload

    # Existing database data remains completely intact
    store2 = ProfileStore(store_file=profiles_json, profiles_dir=data_dir / "profiles")
    assert store2.count() == 1
    assert store2.get("p-safe") is not None


def test_non_dict_json_root_also_quarantined(tmp_fp_home: Path):
    data_dir = tmp_fp_home / "data"
    proxies_json = data_dir / "proxies.json"
    proxies_json.write_text("[1, 2, 3]", encoding="utf-8")

    with pytest.raises(StorageMigrationError):
        ProxyStore(store_file=proxies_json)

    assert not proxies_json.exists()
    assert len(list(data_dir.glob("proxies.json.corrupt.*.bak"))) == 1


# ---------------------------------------------------------------------------
# 4. New BrowserProfile Fields, At-Rest CRUD Encryption, and Pagination/Count
# ---------------------------------------------------------------------------

def test_profile_new_fields_and_encrypted_crud(profile_store: ProfileStore, proxy_store: ProxyStore):
    px = proxy_store.create(
        name="JP-1",
        proxy_type="http",
        host="127.0.0.1",
        port=8080,
        username="bob",
        password="bob-secret-pw",
    )
    assert px.password == "bob-secret-pw"
    assert px.to_url() == "http://bob:bob-secret-pw@127.0.0.1:8080"

    prof = profile_store.create(
        name="Kernel-Test",
        kernel_id="chrome-160",
        dynamic_proxy_url="http://dyn.local:9000/rotate",
        auto_clear_cache=True,
        account_pass="initial-pw",
        totp_secret="SECRETKEY234567",
    )
    assert prof.kernel_id == "chrome-160"
    assert prof.dynamic_proxy_url == "http://dyn.local:9000/rotate"
    assert prof.auto_clear_cache is True

    updated = profile_store.update(prof.id, account_pass="rotated-pw", kernel_id="chrome-161")
    assert updated.account_pass == "rotated-pw"
    assert updated.kernel_id == "chrome-161"

    clones = profile_store.clone(prof.id, count=1, copy_proxy=False)
    assert len(clones) == 1
    assert clones[0].kernel_id == "chrome-161"
    assert clones[0].auto_clear_cache is True
    assert clones[0].dynamic_proxy_url is None

    # Verify raw DB holds ciphertext after create & update
    expected_prefix = DPAPI_PREFIX if sys.platform == "win32" else FALLBACK_PREFIX
    conn = sqlite3.connect(str(profile_store.db_path))
    try:
        raw_pass = conn.execute("SELECT account_pass FROM profiles WHERE id = ?", (prof.id,)).fetchone()[0]
        raw_px_pw = conn.execute("SELECT password FROM proxies WHERE id = ?", (px.id,)).fetchone()[0]
    finally:
        conn.close()
    assert raw_pass.startswith(expected_prefix)
    assert raw_pass != "rotated-pw"
    assert raw_px_pw.startswith(expected_prefix)
    assert raw_px_pw != "bob-secret-pw"


def test_profile_pagination_and_count(profile_store: ProfileStore, group_store: GroupStore):
    g_vip = group_store.create("VIP Group", group_id="g-vip")
    created_ids: list[str] = []
    for i in range(1, 13):
        gid = g_vip.id if i <= 7 else DEFAULT_GROUP_ID
        tags = ["alpha"] if i % 2 == 0 else ["beta"]
        p = profile_store.create(
            name=f"Acct-{i:02d}",
            group_id=gid,
            tags=tags,
            notes=f"note-{i}",
        )
        created_ids.append(p.id)

    # Soft-delete 2 profiles
    profile_store.soft_delete(created_ids[0])
    profile_store.soft_delete(created_ids[11])

    assert profile_store.count() == 10
    assert profile_store.count(only_deleted=True) == 2
    assert profile_store.count(include_deleted=True) == 12
    assert profile_store.count(group_id=g_vip.id) == 6
    assert profile_store.count(tag="alpha") == 5
    assert profile_store.count(search="Acct-05") == 1

    page1 = profile_store.list(offset=0, limit=4)
    page2 = profile_store.list(offset=4, limit=4)
    page3 = profile_store.list(offset=8, limit=4)
    assert [p.seq_no for p in page1] == [2, 3, 4, 5]
    assert [p.seq_no for p in page2] == [6, 7, 8, 9]
    assert [p.seq_no for p in page3] == [10, 11]
    assert profile_store.list(offset=0, limit=0) == []

    # Filtered pagination (tag + offset/limit)
    alpha_page = profile_store.list(tag="alpha", offset=1, limit=2)
    assert [p.seq_no for p in alpha_page] == [4, 6]


# ---------------------------------------------------------------------------
# 5. Settings Store & Audit Log Store
# ---------------------------------------------------------------------------

def test_settings_store_defaults_update_validation_reset(tmp_db_path: Path):
    s1 = SettingsStore(db_path=tmp_db_path)
    all_defaults = s1.get_all()
    assert all_defaults == DEFAULT_SETTINGS
    assert s1.get("max_concurrent_launches") == 6
    assert s1.get("bitbrowser_compat_port_enabled") is False
    assert s1.get("bitbrowser_compat_port") == 54345
    assert s1.get("auto_clear_cache_on_stop") is False
    assert s1.get("download_proxy") == ""
    assert s1.get("default_kernel_id") == "chrome-159"

    updated = s1.update(
        max_concurrent_launches=12,
        bitbrowser_compat_port_enabled=True,
        bitbrowser_compat_port=54346,
        auto_clear_cache_on_stop=True,
        download_proxy="http://127.0.0.1:7890",
        default_kernel_id="chrome-160",
    )
    assert updated["max_concurrent_launches"] == 12
    assert updated["bitbrowser_compat_port_enabled"] is True
    assert updated["bitbrowser_compat_port"] == 54346

    # Re-open fresh instance to verify SQLite persistence
    s2 = SettingsStore(db_path=tmp_db_path)
    assert s2.get("max_concurrent_launches") == 12
    assert s2.get("download_proxy") == "http://127.0.0.1:7890"
    assert s2.get("default_kernel_id") == "chrome-160"

    with pytest.raises(ValueError):
        s2.update(max_concurrent_launches=0)
    with pytest.raises(ValueError):
        s2.update(bitbrowser_compat_port=70000)

    s2.reset(["max_concurrent_launches"])
    assert s2.get("max_concurrent_launches") == 6
    assert s2.get("bitbrowser_compat_port") == 54346


def test_audit_store_record_filter_and_paginate(audit_store: AuditStore):
    e1 = audit_store.record("profile.create", "profile", "p-1", "local", {"name": "Env-1"})
    e2 = audit_store.record("profile.start", "profile", "p-1", "api", "launched headless")
    e3 = audit_store.record("proxy.check", "proxy", "px-9", "local", {"ok": True, "ip": "1.2.3.4"})

    assert e1["id"] < e2["id"] < e3["id"]
    assert e2["detail"] == {"message": "launched headless"}
    assert audit_store.count() == 3

    # Newest-first ordering & pagination
    latest_two = audit_store.list(limit=2, offset=0)
    assert [e["action"] for e in latest_two] == ["proxy.check", "profile.start"]
    third = audit_store.list(limit=2, offset=2)
    assert [e["action"] for e in third] == ["profile.create"]

    # Filtering by action & search
    assert len(audit_store.list(action="profile.start")) == 1
    search_hits = audit_store.list(search="1.2.3.4")
    assert len(search_hits) == 1
    assert search_hits[0]["target_id"] == "px-9"

    deleted = audit_store.clear()
    assert deleted == 3
    assert audit_store.count() == 0


# ---------------------------------------------------------------------------
# 6. Plugin Route Registration Hook
# ---------------------------------------------------------------------------

def test_plugin_routes_discovery_and_registration(monkeypatch: pytest.MonkeyPatch):
    app = web.Application()

    # Missing Wave 1 modules are safely skipped without raising
    report = discover_and_register_routes(app)
    assert set(report["skipped"]).issubset(set(DEFAULT_PLUGIN_MODULES))
    assert report["failed"] == []

    # Inject a synthetic plugin module exposing register_routes(app)
    calls: list[str] = []
    dummy_mod = types.ModuleType("fpbrowser._dummy_plugin_test")

    async def _ping(_request: web.Request) -> web.Response:
        return web.json_response({"pong": True})

    def _register_routes(target_app: web.Application) -> None:
        calls.append("mounted")
        target_app.router.add_get("/plugin/ping", _ping)

    dummy_mod.register_routes = _register_routes  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fpbrowser._dummy_plugin_test", dummy_mod)

    registrar = RouteRegistrar(app)
    assert registrar.register_module("_dummy_plugin_test") == "registered"
    # Second call is idempotent
    assert registrar.register_module("_dummy_plugin_test") == "already_registered"
    assert calls == ["mounted"]

    # Verify the route is actually registered on the aiohttp router
    paths = [r.canonical for r in app.router.resources()]
    assert "/plugin/ping" in paths

    # Broken plugin module (missing register_routes) is recorded as failed (or raises when strict=True)
    bad_mod = types.ModuleType("fpbrowser._bad_plugin_test")
    monkeypatch.setitem(sys.modules, "fpbrowser._bad_plugin_test", bad_mod)
    assert registrar.register_module("_bad_plugin_test", strict=False) == "failed"
    with pytest.raises(AttributeError):
        registrar.register_module("_bad_plugin_test", strict=True)
