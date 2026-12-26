"""High-density runtime regressions. Never use a personal profile or tune the test runner."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import time
from unittest.mock import AsyncMock, MagicMock, Mock

import pytest

from fpbrowser import engine, manager, process_guard as guard
from fpbrowser.manager import BrowserManager, RunningBrowser
from fpbrowser.profiles import BrowserProfile


def test_density_settings(settings_store):
    assert settings_store.get("high_density_mode") is True
    assert settings_store.get("auto_memory_trim") is True
    assert settings_store.get("min_free_commit_mb") == 3800
    values = settings_store.update(high_density_mode="off", auto_memory_trim=0, min_free_commit_mb="0")
    assert values["high_density_mode"] is values["auto_memory_trim"] is False
    assert values["min_free_commit_mb"] == 0
    assert settings_store.set("min_free_commit_mb", 65536)["min_free_commit_mb"] == 65536
    for invalid in (-1, 65537, True, 3.5, None, "x"):
        with pytest.raises(ValueError):
            settings_store.set("min_free_commit_mb", invalid)
    for key in ("high_density_mode", "auto_memory_trim"):
        with pytest.raises(ValueError):
            settings_store.set(key, "invalid")


def test_density_launch_only_and_override(tmp_fp_home, monkeypatch):
    binary = tmp_fp_home / "chrome.exe"
    binary.write_bytes(b"MZ")
    pin = Mock()
    monkeypatch.setattr(engine, "ensure_windows_igpu_preference", pin)
    profile = BrowserProfile(id="test", name="Test", headless=True, geoip=False)
    assert engine.resolve_profile_startup_urls(profile, headless=True) == ([], False)
    assert engine.resolve_profile_startup_urls(profile) == ([], False)
    plan = engine.build_launch_args(profile, cdp_port=19333, binary_override=str(binary))
    pin.assert_called_once_with(binary.resolve())
    assert set(engine.HIGH_DENSITY_CHROME_ARGS) <= set(plan.args)
    assert plan.args[-1] == "about:blank"
    assert not {"--disable-gpu", "--in-process-gpu", "--js-flags"} & {a.split("=")[0] for a in plan.args}
    for port, settings in [(None, None), (19333, {"high_density_mode": False})]:
        args = engine.build_launch_args(profile, cdp_port=port, binary_override=str(binary), settings=settings).args
        assert not set(args).intersection(engine.HIGH_DENSITY_CHROME_ARGS)
    assert pin.call_count == 1
    for arg in ("--app=https://example.test/", "https://example.test/", "about:version"):
        profile.extra_args = [arg]
        args = engine.build_launch_args(profile, cdp_port=19333, binary_override=str(binary)).args
        assert arg in args and "about:blank" not in args
    profile.extra_args = ["--renderer-process-limit=6"]
    profile.startup_urls = ["https://example.test/"]
    args = engine.build_launch_args(profile, cdp_port=19333, binary_override=str(binary)).args
    assert "--renderer-process-limit=6" in args and "--renderer-process-limit=4" not in args
    assert args[-1] == "https://example.test/" and "about:blank" not in args


def test_child_environment(monkeypatch):
    monkeypatch.setenv("WebView2_Additional_Browser_Arguments", "--disable-gpu")
    monkeypatch.setenv("FPBROWSER_API_TOKEN", "fixture")
    for key in ("SHIM_MCCOMPAT", "DXGI_GPU_PREFERENCE"):
        monkeypatch.delenv(key, raising=False)
    env = engine.chromium_env()
    assert env["SHIM_MCCOMPAT"] == "0x800000000"
    assert env["DXGI_GPU_PREFERENCE"] == "1"
    plain = engine.chromium_env(prefer_igpu=False)
    assert "SHIM_MCCOMPAT" not in plain and "DXGI_GPU_PREFERENCE" not in plain
    for child in (env, plain):
        assert not {"webview2_additional_browser_arguments", "fpbrowser_api_token"} & set(map(str.lower, child))


@pytest.mark.skipif(sys.platform != "win32", reason="HKCU preference")
def test_gpu_registry_respects_existing_preferences(tmp_path, monkeypatch):
    import winreg

    key = MagicMock()
    create = MagicMock()
    create.return_value.__enter__.return_value = key
    read = Mock(side_effect=FileNotFoundError)
    write = Mock()
    monkeypatch.setattr(winreg, "CreateKeyEx", create)
    monkeypatch.setattr(winreg, "QueryValueEx", read)
    monkeypatch.setattr(winreg, "SetValueEx", write)
    monkeypatch.delenv("FPBROWSER_SKIP_GPU_PREF_REGISTRY", raising=False)
    binary = tmp_path / "chrome.exe"
    binary.write_bytes(b"MZ")
    assert not guard.ensure_windows_igpu_preference(binary)
    binary.write_bytes(b"MZ" + bytes(65536))
    monkeypatch.setenv("FPBROWSER_SKIP_GPU_PREF_REGISTRY", "1")
    assert not guard.ensure_windows_igpu_preference(binary)
    create.assert_not_called()
    monkeypatch.delenv("FPBROWSER_SKIP_GPU_PREF_REGISTRY")
    assert guard.ensure_windows_igpu_preference(binary)
    write.assert_called_once_with(key, str(binary.resolve()), 0, winreg.REG_SZ, "GpuPreference=1;")
    read.side_effect = None
    read.return_value = ("GpuPreference=2;", winreg.REG_SZ)
    assert not guard.ensure_windows_igpu_preference(binary)
    create.side_effect = PermissionError
    assert not guard.ensure_windows_igpu_preference(binary)
    assert write.call_count == 1


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 memory counters")
def test_system_pressure_boundaries(monkeypatch):
    assert guard.get_system_memory_status()["phys_total_mb"] > 0
    assert isinstance(guard.get_foreground_pid(), int)

    def status(ref):
        data = ref._obj
        data.ullTotalPageFile = 40000 << 20
        data.ullAvailPageFile = commit << 20
        data.ullTotalPhys = 10000 << 20
        data.ullAvailPhys = phys << 20
        return True

    monkeypatch.setattr(guard._kernel32, "GlobalMemoryStatusEx", status)
    for commit, phys, expected in [
        (5000, 1501, "normal"), (5000, 1500, "elevated"),
        (4999, 2000, "elevated"), (3200, 2000, "critical"), (2000, 2000, "critical"),
    ]:
        mem = guard.get_system_memory_status()
        assert mem["pressure"] == expected and mem["commit_avail_mb"] == commit
        assert mem["commit_used_pct"] == round(100 * (40000 - commit) / 40000, 2)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 native process management")
def test_single_snapshot_and_native_trim_only_disposable_process(monkeypatch):
    snapshot = Mock(wraps=guard._kernel32.CreateToolhelp32Snapshot)
    monkeypatch.setattr(guard._kernel32, "CreateToolhelp32Snapshot", snapshot)
    child = (
        "import os, sys; data = bytearray(12 * 1024 * 1024); "
        "print(os.getpid(), flush=True); sys.stdin.readline()"
    )
    with subprocess.Popen(
        [sys.executable, "-c", child], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as proc:
        try:
            pid = int(proc.stdout.readline())
            stats = guard.get_multi_process_tree_stats([os.getpid(), pid, 0])
            assert pid in stats[os.getpid()]["pids"] and stats[pid]["alive"]
            assert stats[pid]["rss_mb"] > 0 and stats[pid]["commit_mb"] >= 12
            assert stats[pid]["proc_count"] == len(stats[pid]["pids"])
            assert not stats[0]["alive"] and stats[0]["pids"] == []
            assert guard.set_process_tree_eco_qos(pid, True, tree_pids=[pid]) == 1
            result = guard.trim_process_tree_memory(pid, tree_pids=[pid])
            assert result["trimmed_pids"] == 1 and result["before_ws_mb"] > 0
            assert result["freed_ws_mb"] >= 0 and result["after_ws_mb"] >= 0
            assert guard.set_process_tree_eco_qos(pid, False, tree_pids=[pid]) == 1
            snapshot.assert_called_once_with(guard.TH32CS_SNAPPROCESS, 0)
        finally:
            proc.communicate(input=b"\n", timeout=10)


@pytest.fixture
def runtime(tmp_fp_home, monkeypatch):
    binary = tmp_fp_home / "chrome.exe"
    binary.write_bytes(b"MZ")
    mgr = BrowserManager(binary_override=str(binary))
    monkeypatch.setattr(mgr, "_wait_for_cdp", AsyncMock(return_value={"Browser": "fixture"}))
    return mgr


def test_commit_guard_rechecks_before_launch(runtime, monkeypatch):
    profile = runtime.store.create(geoip=False)
    trim = AsyncMock()
    _browsers(runtime, 1)
    spawn = Mock(side_effect=AssertionError("unexpected Popen"))
    monkeypatch.setattr(runtime, "_manage_memory", trim)
    monkeypatch.setattr(manager.subprocess, "Popen", spawn)
    memory = Mock(side_effect=[{"commit_avail_mb": 2999}, {"commit_avail_mb": 1900}])
    monkeypatch.setattr(manager, "get_system_memory_status", memory)
    with pytest.raises(RuntimeError, match="防黑屏虚拟内存保护.*1900 MB.*3800 MB"):
        asyncio.run(runtime.start(profile.id))
    trim.assert_awaited_once_with(automatic=True)
    runtime._remove_running("0")
    assert memory.call_count == 2 and runtime.process_guard.get_state(profile.id) == "idle"
    spawn.assert_not_called()
    assert not runtime.list_running() and runtime._governor_task is None


def test_batch_actual_spawn_spacing_and_shutdown(runtime, monkeypatch):
    ids = [runtime.store.create(geoip=False).id for _ in range(3)]
    runtime.settings.update(min_free_commit_mb=0, high_density_mode=False)
    monkeypatch.setattr(manager, "get_system_memory_status", Mock(side_effect=AssertionError))
    stamps = []
    processes = {}

    def spawn(*args, **kwargs):
        stamps.append(time.monotonic())
        assert "--process-per-site" not in args[0]
        proc = Mock(pid=700000 + len(stamps), poll=Mock(return_value=None), stderr=None)
        processes[proc.pid] = proc
        return proc

    async def stop(profile_id, pid, **kwargs):
        processes[pid].poll.return_value = 0
        runtime.process_guard.release_profile(profile_id)
        return {}

    monkeypatch.setattr(manager.subprocess, "Popen", spawn)
    monkeypatch.setattr(runtime.process_guard, "stop_profile_tree", stop)
    env = Mock(wraps=engine.chromium_env)
    monkeypatch.setattr(manager, "chromium_env", env)

    async def run():
        results = await runtime.batch_start(ids, delay_s=0)
        task = runtime._governor_task
        assert [r["profile_id"] for r in results if r["ok"]] == ids
        assert task is not None and not task.done()
        await runtime.stop_all()
        assert task.done() and runtime._governor_task is None

    asyncio.run(run())
    assert len(stamps) == 3 and all(b - a >= 0.18 for a, b in zip(stamps, stamps[1:]))
    assert all(c.kwargs["prefer_igpu"] is False for c in env.call_args_list)


def _browsers(mgr, count):
    for i in range(count):
        pid = 700000 + 2 * i
        profile = BrowserProfile(id=str(i), name=str(i), geoip=False)
        mgr._running[profile.id] = RunningBrowser(
            profile.id, profile, Mock(pid=pid, poll=Mock(return_value=None)), 19400 + i,
            mgr.store.user_data_dir(profile.id), started_at=time.time() - 60,
        )


def _stats(roots):
    return {
        pid: {"pid": pid, "pids": [pid, pid + 1], "alive": True,
              "rss_mb": 100.0, "commit_mb": 80.0, "proc_count": 2}
        for pid in roots
    }


def test_100_profile_telemetry_cache(runtime, monkeypatch):
    _browsers(runtime, 100)
    snapshot = Mock(side_effect=_stats)
    monkeypatch.setattr(manager, "get_multi_process_tree_stats", snapshot)
    rows = runtime.list_running()
    assert len(rows) == 100 and rows[-1]["commit_mb"] == 80.0
    assert rows[0]["rss_mb"] == 100.0 and rows[0]["proc_count"] == 2 and not rows[0]["eco_mode"]
    runtime.list_running()
    assert snapshot.call_count == 1 and len(snapshot.call_args.args[0]) == 100
    runtime._stats_valid_until = time.monotonic() - 1
    runtime.list_running()
    assert snapshot.call_count == 2


def test_active_exemptions_manual_and_automatic_cooldown(runtime, monkeypatch):
    _browsers(runtime, 6)
    runtime._running["0"].eco_mode = True
    runtime._running["1"].pw_browser = object()
    runtime._running["2"].started_at = time.time()
    runtime.syncer = Mock(status=Mock(return_value={"running": True, "master_id": "3", "slave_ids": ["4"]}))
    monkeypatch.setattr(manager, "get_multi_process_tree_stats", _stats)
    monkeypatch.setattr(manager, "get_foreground_pid", lambda: 700001)
    mem = {"pressure": "normal"}
    monkeypatch.setattr(manager, "get_system_memory_status", lambda: mem)
    qos = Mock(return_value=2)
    trim = Mock(return_value={"trimmed_pids": 2, "before_ws_mb": 100.0, "after_ws_mb": 5.0, "freed_ws_mb": 95.0})
    monkeypatch.setattr(manager, "set_process_tree_eco_qos", qos)
    monkeypatch.setattr(manager, "trim_process_tree_memory", trim)

    async def run():
        assert await runtime.trim_memory() == {
            "trimmed_profiles": 1, "skipped_active": 5, "before_ws_mb": 100.0,
            "after_ws_mb": 5.0, "freed_ws_mb": 95.0, "system_memory": mem,
        }
        qos.assert_any_call(700000, False, tree_pids=[700000, 700001])
        qos.assert_any_call(700010, True, tree_pids=[700010, 700011])
        trim.assert_called_once_with(700010, tree_pids=[700010, 700011], include_foreground=False)
        assert not runtime._running["0"].eco_mode and runtime._running["5"].eco_mode
        await runtime._manage_memory(automatic=True)
        assert trim.call_count == 1
        mem["pressure"] = "critical"
        await runtime._manage_memory(automatic=True)
        assert trim.call_count == 1  # pressure alone cannot bypass the cooldown
        runtime._running["5"].last_trimmed_at -= 180
        runtime._running["5"].last_foreground_at -= 60
        await runtime._manage_memory(automatic=True)
        assert trim.call_count == 2
        runtime.settings.set("auto_memory_trim", False)
        await runtime._manage_memory(automatic=True)
        assert trim.call_count == 2
        result = await runtime.trim_memory("0", include_foreground=True)
        assert result["trimmed_profiles"] == 1 and not runtime._running["0"].eco_mode

    asyncio.run(run())
