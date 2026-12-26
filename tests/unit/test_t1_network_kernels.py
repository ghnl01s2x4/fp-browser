"""Unit tests for Wave 1 Worker 1: Multi-Kernel, Streaming Installer, Proxy/GeoIP, Process Guard, and Routes."""

from __future__ import annotations

import asyncio
import hashlib
import io
import json
import os
import platform
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import context as ctx
from fpbrowser import geoip, installer, proxy_service
from fpbrowser.kernels import BUILTIN_KERNELS, KernelManager
from fpbrowser.plugin_routes import discover_and_register_routes
from fpbrowser.process_guard import (
    LifecycleStateError,
    ProfileFileLock,
    ProfileLockError,
    ProfileProcessGuard,
    async_kill_process_tree,
    cleanup_stale_locks,
    get_process_tree_stats,
    is_pid_alive,
    kill_process_tree,
)
from fpbrowser.profiles import ProfileStore, ProxyStore
from fpbrowser.proxy_service import (
    check_proxies_batch,
    detect_proxy_conflicts,
    extract_dynamic_proxy,
    parse_extracted_proxy,
)
from fpbrowser.routes_network_kernel import get_install_task, register_routes
from fpbrowser.settings import SettingsStore


# ---------------------------------------------------------------------------
# Helpers for HTTPX mocking & fake managers
# ---------------------------------------------------------------------------

class _FakeResponse:
    def __init__(
        self,
        text: str = "",
        *,
        content: bytes | None = None,
        status_code: int = 200,
        headers: dict[str, str] | None = None,
        chunks: list[bytes] | None = None,
    ):
        self._content = content if content is not None else text.encode("utf-8")
        self.text = text if content is None else self._content.decode("utf-8", errors="replace")
        self.status_code = status_code
        self.headers = headers or {"content-length": str(len(self._content))}
        self._chunks = chunks

    def raise_for_status(self) -> None:
        if self.status_code >= 400:
            req = httpx.Request("GET", "https://mock.local")
            resp = httpx.Response(self.status_code, request=req)
            raise httpx.HTTPStatusError("mock error", request=req, response=resp)

    def iter_bytes(self, chunk_size: int = 65536):
        if self._chunks is not None:
            for c in self._chunks:
                yield c
            return
        for i in range(0, len(self._content), chunk_size):
            yield self._content[i : i + chunk_size]

    def __enter__(self):
        return self

    def __exit__(self, *_args):
        return False


class _DummyManager:
    """Minimal stand-in for BrowserManager when testing plugin routes."""

    def __init__(self, store: ProfileStore, proxies: ProxyStore, running: list[dict[str, Any]] | None = None):
        self.store = store
        self.proxies = proxies
        self._running = list(running or [])

    def list_running(self) -> list[dict[str, Any]]:
        return list(self._running)


def _make_zip_bytes(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


# ---------------------------------------------------------------------------
# 1. GeoIP Hardening: trust_env=False and End-to-End Timeout Passthrough
# ---------------------------------------------------------------------------

def test_geoip_resolve_exit_ip_enforces_trust_env_false_and_timeout(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("HTTPS_PROXY", "http://127.0.0.1:9999")
    monkeypatch.setenv("ALL_PROXY", "socks5://127.0.0.1:9999")

    captured: list[dict[str, Any]] = []

    class _MockClient:
        def __init__(self, **kwargs):
            captured.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url: str):
            return _FakeResponse("203.0.113.42\n")

    monkeypatch.setattr(geoip.httpx, "Client", _MockClient)

    ip = geoip.resolve_exit_ip("socks5://user:pass@198.51.100.10:1080", timeout=2.5)
    assert ip == "203.0.113.42"
    assert len(captured) == 1
    assert captured[0]["trust_env"] is False
    assert captured[0]["proxy"] == "socks5://user:pass@198.51.100.10:1080"
    to = captured[0]["timeout"]
    assert isinstance(to, httpx.Timeout)
    assert to.connect is not None and to.connect <= 2.5

    # Direct probe (proxy_url=None) also enforces trust_env=False
    captured.clear()
    ip_direct = geoip.resolve_exit_ip(None, timeout=1.25)
    assert ip_direct == "203.0.113.42"
    assert captured[0]["trust_env"] is False
    assert captured[0]["proxy"] is None
    assert captured[0]["timeout"].read <= 1.25

    # Non-positive timeout returns None immediately without making HTTP requests
    captured.clear()
    assert geoip.resolve_exit_ip(None, timeout=0.0) is None
    assert captured == []


def test_geoip_resolve_geo_with_ip_passes_timeout_and_respects_fallback_flag(monkeypatch: pytest.MonkeyPatch):
    seen_calls: list[tuple[str | None, float]] = []

    def _fake_exit_ip(proxy_url: str | None = None, timeout: float = 15.0):
        seen_calls.append((proxy_url, timeout))
        return "198.51.100.77"

    monkeypatch.setattr(geoip, "resolve_exit_ip", _fake_exit_ip)
    monkeypatch.setattr(geoip, "lookup_geo_for_ip", lambda ip: ("America/New_York", "en-US"))

    tz, locale, ip = geoip.resolve_geo_with_ip("http://1.2.3.4:8080", timeout=3.75)
    assert (tz, locale, ip) == ("America/New_York", "en-US", "198.51.100.77")
    assert seen_calls == [("http://1.2.3.4:8080", 3.75)]

    # When probe fails and allow_host_fallback=False, do NOT treat proxy host IP as online
    monkeypatch.setattr(geoip, "resolve_exit_ip", lambda proxy_url=None, timeout=15.0: None)
    tz2, loc2, ip2 = geoip.resolve_geo_with_ip(
        "http://8.8.8.8:8080",
        timeout=2.0,
        allow_host_fallback=False,
    )
    assert (tz2, loc2, ip2) == (None, None, None)


# ---------------------------------------------------------------------------
# 2. Streaming Installer & Multi-Kernel Registry
# ---------------------------------------------------------------------------

def test_installer_streaming_progress_proxy_and_sha256(tmp_fp_home: Path, monkeypatch: pytest.MonkeyPatch):
    exe_name = "chrome.exe" if platform.system() == "Windows" else "chrome"
    archive_bytes = _make_zip_bytes({f"chrome-bundle/{exe_name}": b"FAKE-CHROME-BINARY" * 64})
    expected_sha = hashlib.sha256(archive_bytes).hexdigest()
    asset_name = "test-chromium-x64.zip"

    monkeypatch.setattr(installer, "_asset_name", lambda _assets=None: asset_name)

    client_inits: list[dict[str, Any]] = []
    chunks = [archive_bytes[: len(archive_bytes) // 2], archive_bytes[len(archive_bytes) // 2 :]]

    class _MockStreamClient:
        def __init__(self, **kwargs):
            client_inits.append(kwargs)

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url: str):
            assert url.endswith("SHA256SUMS.txt")
            return _FakeResponse(f"{expected_sha}  {asset_name}\n")

        def stream(self, method: str, url: str):
            assert method == "GET"
            assert url.endswith(asset_name)
            return _FakeResponse(
                content=archive_bytes,
                headers={"content-length": str(len(archive_bytes))},
                chunks=chunks,
            )

    monkeypatch.setattr(installer.httpx, "Client", _MockStreamClient)

    events: list[dict[str, Any]] = []
    bin_path = installer.install_engine(
        force=True,
        progress_cb=events.append,
        proxy="socks5h://127.0.0.1:7890",
    )

    assert bin_path.is_file()
    assert bin_path.name == exe_name
    assert bin_path.parent == tmp_fp_home / "engine" / "chrome-159"
    # Verify download proxy normalization and trust_env=False
    assert len(client_inits) == 2
    for kw in client_inits:
        assert kw["proxy"] == "socks5://127.0.0.1:7890"
        assert kw["trust_env"] is False

    # Verify streaming progress telemetry
    assert any(0 < e["bytes_downloaded"] < len(archive_bytes) for e in events)
    assert events[-1]["status"] == "done"
    assert events[-1]["percent"] == 100.0
    assert events[-1]["bytes_downloaded"] == len(archive_bytes)
    assert events[-1]["total_bytes"] == len(archive_bytes)
    assert events[-1]["speed_bps"] >= 0

    # Verify SHA-256 mismatch aborts cleanly
    monkeypatch.setattr(installer, "_fetch_expected_sha256", lambda *a, **kw: "0" * 64)
    with pytest.raises(RuntimeError, match="SHA-256 mismatch"):
        installer.install_engine(force=True, kernel_id="chrome-bad-sha")
    assert not (tmp_fp_home / "engine" / "chrome-bad-sha").exists()


def test_installer_mihomo_streaming_progress_and_sha256(tmp_fp_home: Path, monkeypatch: pytest.MonkeyPatch):
    exe_name = "mihomo.exe" if platform.system() == "Windows" else "mihomo"
    if platform.system() == "Windows":
        archive_bytes = _make_zip_bytes({exe_name: b"FAKE-MIHOMO" * 32})
        asset_name = "mihomo-test.zip"
    else:
        import gzip
        archive_bytes = gzip.compress(b"FAKE-MIHOMO" * 32)
        asset_name = "mihomo-test.gz"
    expected_sha = hashlib.sha256(archive_bytes).hexdigest()

    monkeypatch.setattr(
        installer,
        "MIHOMO_ASSETS",
        {(platform.system(), platform.machine()): (asset_name, expected_sha)},
    )

    seen_proxies: list[str | None] = []

    class _MockMihomoClient:
        def __init__(self, **kwargs):
            seen_proxies.append(kwargs.get("proxy"))

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def stream(self, method: str, url: str):
            return _FakeResponse(
                content=archive_bytes,
                headers={"content-length": str(len(archive_bytes))},
                chunks=[archive_bytes[:16], archive_bytes[16:]],
            )

    monkeypatch.setattr(installer.httpx, "Client", _MockMihomoClient)
    events: list[dict[str, Any]] = []
    out = installer.install_mihomo(force=True, progress_cb=events.append, proxy="http://127.0.0.1:7890")
    assert out.is_file()
    assert out.name == exe_name
    assert seen_proxies == ["http://127.0.0.1:7890"]
    assert events[-1]["status"] == "done"
    assert events[-1]["percent"] == 100.0
    assert events[-1]["bytes_downloaded"] == len(archive_bytes)


def test_kernel_registry_crud_and_default_persistence(tmp_fp_home: Path, settings_store: SettingsStore):
    km = KernelManager(home_dir=tmp_fp_home, settings=settings_store)

    # Built-in chrome-159 exists in catalog even before installation
    initial = km.list_kernels()
    assert len(initial) == 1
    assert initial[0]["id"] == "chrome-159"
    assert initial[0]["source"] == "builtin"
    assert initial[0]["installed"] is False
    assert initial[0]["is_default"] is True

    # Missing binary fails validation
    with pytest.raises(ValueError, match="does not exist"):
        km.register_kernel(
            kernel_id="custom-160",
            name="Custom Chromium 160",
            binary_path=tmp_fp_home / "nonexistent" / "chrome.exe",
            version="160.0.0.1",
        )

    # Cannot overwrite built-in id
    external_bin = tmp_fp_home / "external_builds" / "my_chrome.exe"
    external_bin.parent.mkdir(parents=True, exist_ok=True)
    external_bin.write_bytes(b"MZ-fake-chrome")

    with pytest.raises(ValueError, match="Cannot overwrite"):
        km.register_kernel(kernel_id="chrome-159", name="Hack", binary_path=external_bin)

    # Register valid local custom kernel
    reg = km.register_kernel(
        kernel_id="custom-160",
        name="Custom Chromium 160",
        binary_path=external_bin,
        version="160.0.1.0",
    )
    assert reg["id"] == "custom-160"
    assert reg["installed"] is True
    assert reg["source"] == "custom"
    assert Path(reg["binary_path"]) == external_bin.resolve()

    # Switch default kernel and verify persistence in SettingsStore
    km.set_default_kernel("custom-160")
    assert settings_store.get("default_kernel_id") == "custom-160"
    assert km.get_default_kernel_id() == "custom-160"
    assert km.resolve_binary_path() == external_bin.resolve()

    # Deleting custom kernel removes registration, resets default, preserves external binary
    del_res = km.delete_kernel("custom-160")
    assert del_res["deleted"] is True
    assert del_res["files_removed"] is False
    assert external_bin.is_file()
    assert km.get_default_kernel_id() == "chrome-159"
    assert settings_store.get("default_kernel_id") == "chrome-159"

    # Deleting built-in chrome-159 cleans managed files only and preserves metadata
    builtin_dir = tmp_fp_home / "engine" / "chrome-159"
    builtin_dir.mkdir(parents=True, exist_ok=True)
    exe_name = "chrome.exe" if platform.system() == "Windows" else "chrome"
    (builtin_dir / exe_name).write_bytes(b"chrome")
    assert km.get_kernel("chrome-159")["installed"] is True

    builtin_del = km.delete_kernel("chrome-159")
    assert builtin_del["deleted"] is False
    assert builtin_del["files_removed"] is True
    assert not builtin_dir.exists()
    after = km.get_kernel("chrome-159")
    assert after is not None and after["installed"] is False


# ---------------------------------------------------------------------------
# 3. Proxy Service: Dynamic Extraction, Bounded Batch Check, Conflict Detection
# ---------------------------------------------------------------------------

def test_dynamic_proxy_parsing_formats_and_extraction(monkeypatch: pytest.MonkeyPatch):
    # Plain ip:port
    p1 = parse_extracted_proxy("203.0.113.5:1080\n203.0.113.6:1080", default_type="socks5")
    assert p1["proxy_url"] == "socks5://203.0.113.5:1080"
    assert p1["host"] == "203.0.113.5"
    assert p1["port"] == 1080

    # ip:port:user:pass with comment preamble
    p2 = parse_extracted_proxy("# header\n\n198.51.100.8:8080:alice:p@ss!", default_type="http")
    assert p2["proxy_url"] == "http://alice:p%40ss%21@198.51.100.8:8080"
    assert p2["username"] == "alice"
    assert p2["password"] == "p@ss!"

    # socks5h normalized to socks5
    p3 = parse_extracted_proxy("socks5h://bob:sec@192.0.2.9:1081")
    assert p3["proxy_url"] == "socks5://bob:sec@192.0.2.9:1081"

    # JSON response from provider API
    p4 = parse_extracted_proxy(
        json.dumps({"code": 0, "data": [{"ip": "198.51.100.20", "port": 3128, "user": "u1", "pwd": "p1"}]}),
        default_type="http",
    )
    assert p4["proxy_url"] == "http://u1:p1@198.51.100.20:3128"

    # Rejects empty or invalid payloads
    with pytest.raises(ValueError):
        parse_extracted_proxy("   \n  ")
    with pytest.raises(ValueError):
        parse_extracted_proxy("not-a-proxy-line")

    # End-to-end extract_dynamic_proxy with template rendering and trust_env=False
    seen: list[tuple[str, dict[str, Any]]] = []

    class _MockExtractClient:
        def __init__(self, **kwargs):
            self.kwargs = kwargs

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def get(self, url: str):
            seen.append((url, self.kwargs))
            return _FakeResponse("203.0.113.99:9050:dynuser:dynpass\n")

    monkeypatch.setattr(proxy_service.httpx, "Client", _MockExtractClient)
    res = extract_dynamic_proxy(
        "https://proxy.example.com/get?country={country}&sid={profile_id}",
        default_type="socks5",
        timeout=4.0,
        template_vars={"country": "US", "profile_id": "prof-01"},
    )
    assert res["proxy_url"] == "socks5://dynuser:dynpass@203.0.113.99:9050"
    assert seen[0][0] == "https://proxy.example.com/get?country=US&sid=prof-01"
    assert seen[0][1]["trust_env"] is False


def test_batch_proxy_check_concurrency_and_store_writeback(proxy_store: ProxyStore):
    created = [
        proxy_store.create(name=f"px-{i}", proxy_type="socks5", host=f"10.0.0.{i + 1}", port=1080)
        for i in range(18)
    ]

    in_flight = 0
    peak_in_flight = 0

    async def _bounded_checker(proxy_url: str, timeout: float) -> dict[str, Any]:
        nonlocal in_flight, peak_in_flight
        in_flight += 1
        peak_in_flight = max(peak_in_flight, in_flight)
        try:
            await asyncio.sleep(0.02)
            idx = int(proxy_url.rsplit(".", 1)[-1].split(":")[0])
            if idx % 3 == 0:
                return {
                    "ok": False,
                    "latency_ms": 50,
                    "exit_ip": None,
                    "timezone": None,
                    "locale": None,
                    "error": "timeout",
                }
            return {
                "ok": True,
                "latency_ms": 25,
                "exit_ip": f"198.51.100.{idx}",
                "timezone": "America/Los_Angeles",
                "locale": "en-US",
                "error": None,
            }
        finally:
            in_flight -= 1

    report = asyncio.run(
        check_proxies_batch(
            proxy_store,
            proxy_ids=None,
            timeout=5.0,
            concurrency=5,
            checker=_bounded_checker,
        )
    )

    assert report["checked"] == 18
    assert report["ok_count"] == 12
    assert report["fail_count"] == 6
    assert 1 < peak_in_flight <= 5

    # Verify write-back persisted to SQLite ProxyStore
    p_ok = proxy_store.get(created[0].id)
    assert p_ok is not None
    assert p_ok.last_check_ok is True
    assert p_ok.last_exit_ip == "198.51.100.1"
    assert p_ok.last_timezone == "America/Los_Angeles"
    assert p_ok.last_locale == "en-US"
    assert p_ok.last_latency_ms == 25
    assert p_ok.last_checked_at is not None

    p_fail = proxy_store.get(created[2].id)
    assert p_fail is not None
    assert p_fail.last_check_ok is False


def test_detect_proxy_conflicts(profile_store: ProfileStore, proxy_store: ProxyStore):
    px1 = proxy_store.create(name="US-1", proxy_type="socks5", host="198.51.100.1", port=1080)
    proxy_store.record_check(px1.id, {"ok": True, "exit_ip": "203.0.113.10", "timezone": "UTC", "locale": "en-US", "latency_ms": 10})
    px2 = proxy_store.create(name="US-2", proxy_type="socks5", host="198.51.100.2", port=1080)
    proxy_store.record_check(px2.id, {"ok": True, "exit_ip": "203.0.113.10", "timezone": "UTC", "locale": "en-US", "latency_ms": 12})

    # Shared proxy_id & inline same host:port -> proxy conflict + exit_ip conflict
    p1 = profile_store.create(name="Acct-A", proxy_id=px1.id)
    p2 = profile_store.create(name="Acct-B", proxy="socks5://user:pass@198.51.100.1:1080")
    # Distinct proxy host but same exit_ip -> exit_ip conflict across p1, p2, p3
    p3 = profile_store.create(name="Acct-C", proxy_id=px2.id)
    # Shared Clash node
    p4 = profile_store.create(name="Acct-D", clash_node="US-LA-01")
    p5 = profile_store.create(name="Acct-E", clash_node="US-LA-01")
    # Soft-deleted profile should NOT cause a conflict
    p6 = profile_store.create(name="Acct-Deleted", clash_node="JP-Tokyo-01")
    p7 = profile_store.create(name="Acct-Solo", clash_node="JP-Tokyo-01")
    profile_store.soft_delete(p6.id)

    report = detect_proxy_conflicts(profile_store, proxy_store)
    by_key = {(c["kind"], c["value"]): c for c in report["conflicts"]}

    assert ("proxy", "198.51.100.1:1080") in by_key
    assert set(by_key[("proxy", "198.51.100.1:1080")]["profile_ids"]) == {p1.id, p2.id}

    assert ("exit_ip", "203.0.113.10") in by_key
    assert set(by_key[("exit_ip", "203.0.113.10")]["profile_ids"]) == {p1.id, p2.id, p3.id}

    assert ("clash_node", "US-LA-01") in by_key
    assert set(by_key[("clash_node", "US-LA-01")]["profile_ids"]) == {p4.id, p5.id}
    assert ("clash_node", "JP-Tokyo-01") not in by_key
    assert p7.id not in by_key.get(("clash_node", "JP-Tokyo-01"), {}).get("profile_ids", [])


# ---------------------------------------------------------------------------
# 4. Process Guard: Locks, State Machine, Concurrency Queue, Win32 Telemetry & Cleanup
# ---------------------------------------------------------------------------

def test_process_guard_locks_lifecycle_and_stale_cleanup(tmp_fp_home: Path):
    profiles_dir = tmp_fp_home / "data" / "profiles"
    prof_dir = profiles_dir / "p-lock-test"
    prof_dir.mkdir(parents=True, exist_ok=True)

    guard = ProfileProcessGuard(max_concurrent_launches=2)

    # Illegal transition before start
    with pytest.raises(LifecycleStateError):
        guard.mark_running("p-lock-test", os.getpid())

    # Start -> Running -> Stopping -> Idle
    lock = guard.acquire_start("p-lock-test", prof_dir)
    assert guard.get_state("p-lock-test") == "starting"
    assert (prof_dir / "profile.lock").is_file()

    # Double start rejected by lifecycle guard
    with pytest.raises(LifecycleStateError):
        guard.acquire_start("p-lock-test", prof_dir)

    # Independent second lock on same profile dir rejected by advisory file lock
    second_lock = ProfileFileLock(prof_dir, profile_id="p-lock-test")
    with pytest.raises(ProfileLockError):
        second_lock.acquire()

    guard.mark_running("p-lock-test", os.getpid())
    assert guard.get_state("p-lock-test") == "running"

    # Stale lock cleanup must NOT remove active lock, MUST remove dead-PID lock
    stale_dir = profiles_dir / "p-stale-crash"
    stale_dir.mkdir(parents=True, exist_ok=True)
    stale_lock_file = stale_dir / "profile.lock"
    stale_lock_file.write_text(
        json.dumps({"profile_id": "p-stale-crash", "owner_pid": 999999, "browser_pid": 999998}),
        encoding="utf-8",
    )

    cleanup = cleanup_stale_locks(profiles_dir)
    assert str(stale_lock_file) in cleanup["removed"]
    assert not stale_lock_file.exists()
    assert str(lock.lock_path) in cleanup["active"]
    assert lock.lock_path.is_file()

    guard.begin_stopping("p-lock-test")
    assert guard.get_state("p-lock-test") == "stopping"
    guard.release_profile("p-lock-test")
    assert guard.get_state("p-lock-test") == "idle"
    assert not lock.lock_path.exists()


def test_process_guard_launch_semaphore_and_tree_stats_and_kill():
    guard = ProfileProcessGuard(max_concurrent_launches=3)
    active = 0
    peak = 0

    async def _run_queue():
        nonlocal active, peak

        async def _task():
            nonlocal active, peak
            async with guard.launch_slot():
                active += 1
                peak = max(peak, active)
                await asyncio.sleep(0.02)
                active -= 1

        await asyncio.gather(*(_task() for _ in range(9)))

    asyncio.run(_run_queue())
    assert peak == 3

    # Live process tree telemetry on current Python process
    stats = get_process_tree_stats(os.getpid())
    assert stats["alive"] is True
    assert stats["pid"] == os.getpid()
    assert stats["proc_count"] >= 1
    assert stats["rss_mb"] > 0.0

    # Nonexistent PID
    dead_stats = get_process_tree_stats(999999)
    assert dead_stats["alive"] is False
    assert dead_stats["proc_count"] == 0
    assert dead_stats["rss_mb"] == 0.0

    # Spawn a child process that outlives grace timeout -> force-killed cleanly
    proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(30)"])
    try:
        assert is_pid_alive(proc.pid) is True
        res = asyncio.run(async_kill_process_tree(proc.pid, grace_timeout=0.1))
        proc.wait(timeout=5.0)
        assert res["forced"] is True
        assert is_pid_alive(proc.pid) is False
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=5.0)

    # Process that exits before grace timeout -> forced=False
    fast_proc = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(0.05)"])
    fast_res = kill_process_tree(fast_proc.pid, grace_timeout=2.0)
    fast_proc.wait(timeout=5.0)
    assert fast_res["forced"] is False


# ---------------------------------------------------------------------------
# 5. aiohttp Routes Integration (/kernels/*, /proxies/*, /system/resources)
# ---------------------------------------------------------------------------

def test_routes_network_kernel_end_to_end(
    tmp_fp_home: Path,
    profile_store: ProfileStore,
    proxy_store: ProxyStore,
    settings_store: SettingsStore,
    monkeypatch: pytest.MonkeyPatch,
):
    async def _run():
        app = web.Application()
        px = proxy_store.create(name="P1", proxy_type="socks5", host="198.51.100.5", port=1080)
        p1 = profile_store.create(name="Prof-1", proxy_id=px.id)
        p2 = profile_store.create(name="Prof-2", proxy_id=px.id)

        app[ctx.MANAGER_KEY] = _DummyManager(
            profile_store,
            proxy_store,
            running=[{"profile_id": p1.id, "pid": os.getpid()}],
        )
        app[ctx.SETTINGS_KEY] = settings_store
        app[ctx.KERNELS_KEY] = KernelManager(home_dir=tmp_fp_home, settings=settings_store)

        async def _mock_checker(_url: str, _timeout: float) -> dict[str, Any]:
            return {
                "ok": True,
                "latency_ms": 18,
                "exit_ip": "203.0.113.55",
                "timezone": "Asia/Tokyo",
                "locale": "ja-JP",
                "error": None,
            }

        app[ctx.PROXY_CHECKER_KEY] = _mock_checker

        # Verify plugin_routes auto-discovery mounts routes cleanly
        reg_report = discover_and_register_routes(app, modules=["fpbrowser.routes_network_kernel"], strict=True)
        assert "fpbrowser.routes_network_kernel" in reg_report["registered"]

        async with TestClient(TestServer(app)) as client:
            # 1. GET /kernels
            r = await client.get("/kernels")
            assert r.status == 200
            data = await r.json()
            assert data["default_kernel_id"] == "chrome-159"
            assert data["install_progress"]["status"] == "idle"
            assert any(k["id"] == "chrome-159" for k in data["kernels"])

            # 2. POST /kernels/register + POST /kernels/default + DELETE /kernels/{id}
            custom_bin = tmp_fp_home / "custom_chrome" / "chrome.exe"
            custom_bin.parent.mkdir(parents=True, exist_ok=True)
            custom_bin.write_bytes(b"fake")

            r_reg = await client.post(
                "/kernels/register",
                json={
                    "id": "custom-161",
                    "name": "Custom 161",
                    "binary_path": str(custom_bin),
                    "version": "161.0.0.1",
                },
            )
            assert r_reg.status == 201
            reg_body = await r_reg.json()
            assert reg_body["id"] == "custom-161"
            assert reg_body["installed"] is True

            r_def = await client.post("/kernels/default", json={"kernel_id": "custom-161"})
            assert r_def.status == 200
            assert (await r_def.json())["default_kernel_id"] == "custom-161"

            r_del = await client.delete("/kernels/custom-161")
            assert r_del.status == 200
            assert (await r_del.json())["deleted"] is True

            # 3. POST /kernels/install + GET /kernels/install-progress
            def _fake_install_engine(*, force=False, progress_cb=None, proxy=None, kernel_id="chrome-159", **_kw):
                if progress_cb:
                    progress_cb({
                        "status": "running",
                        "target": "chromium",
                        "percent": 50.0,
                        "bytes_downloaded": 500,
                        "total_bytes": 1000,
                        "speed_bps": 1000,
                        "message": "halfway",
                    })
                out = tmp_fp_home / "engine" / kernel_id / "chrome.exe"
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(b"installed")
                return out

            monkeypatch.setattr("fpbrowser.kernels.install_engine", _fake_install_engine)

            r_inst = await client.post(
                "/kernels/install",
                json={"target": "chromium", "kernel_id": "chrome-159", "force": True, "proxy": ""},
            )
            assert r_inst.status == 202
            task = get_install_task(app)
            if task is not None:
                await task

            r_prog = await client.get("/kernels/install-progress")
            assert r_prog.status == 200
            prog = await r_prog.json()
            assert prog["status"] == "done"
            assert prog["percent"] == 100.0
            assert prog["bytes_downloaded"] == 500
            assert prog["total_bytes"] == 1000

            # 4. POST /proxies/batch-check
            r_batch = await client.post(
                "/proxies/batch-check",
                json={"proxy_ids": [], "timeout": 5.0, "concurrency": 10},
            )
            assert r_batch.status == 200
            batch = await r_batch.json()
            assert batch["checked"] == 1
            assert batch["ok_count"] == 1
            assert batch["results"][0]["exit_ip"] == "203.0.113.55"

            # 5. GET /proxies/conflicts
            r_conf = await client.get("/proxies/conflicts")
            assert r_conf.status == 200
            conflicts = (await r_conf.json())["conflicts"]
            kinds = {c["kind"] for c in conflicts}
            assert "proxy" in kinds
            assert "exit_ip" in kinds

            # 6. POST /proxies/extract-preview
            async def _fake_async_extract(url: str, *, default_type: str = "socks5", timeout: float = 10.0, **_kw):
                assert url == "https://provider.example/extract"
                assert default_type == "socks5"
                assert timeout == 6.0
                return {
                    "proxy_url": "socks5://203.0.113.88:1080",
                    "proxy_type": "socks5",
                    "host": "203.0.113.88",
                    "port": 1080,
                    "username": "",
                    "password": "",
                    "raw": "203.0.113.88:1080",
                    "extract_url": url,
                }

            monkeypatch.setattr("fpbrowser.routes_network_kernel.async_extract_dynamic_proxy", _fake_async_extract)
            r_ext = await client.post(
                "/proxies/extract-preview",
                json={"extract_url": "https://provider.example/extract", "default_type": "socks5", "timeout": 6.0},
            )
            assert r_ext.status == 200
            ext_body = await r_ext.json()
            assert ext_body["ok"] is True
            assert ext_body["proxy_url"] == "socks5://203.0.113.88:1080"

            # 7. GET /system/resources
            r_res = await client.get("/system/resources")
            assert r_res.status == 200
            res_body = await r_res.json()
            assert p1.id in res_body["profiles"]
            assert res_body["profiles"][p1.id]["pid"] == os.getpid()
            assert res_body["profiles"][p1.id]["rss_mb"] > 0
            assert res_body["profiles"][p1.id]["proc_count"] >= 1
            assert res_body["total_rss_mb"] >= res_body["profiles"][p1.id]["rss_mb"]

            assert p2.id not in res_body["profiles"]

    asyncio.run(_run())
