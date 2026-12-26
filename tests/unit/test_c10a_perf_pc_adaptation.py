"""C10A: simulated Windows geometry, process policies and loopback polling."""

from __future__ import annotations

import asyncio
import ctypes
import json
import time
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import desktop, desktop_entry, engine, manager, process_guard, server
from fpbrowser import window_layout as layout
from fpbrowser.profiles import BrowserProfile, ProfileStore
from fpbrowser.routes_sync_rpa import DISABLE_SCHEDULER_KEY

PRIMARY = {"work_area": [0, 0, 2560, 1528], "dpi_x": 144, "scale": 1.5}


@pytest.fixture
def launch(tmp_fp_home, monkeypatch):
    binary = tmp_fp_home / "chrome.exe"
    binary.touch()
    monkeypatch.setattr(engine, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(engine, "ensure_windows_igpu_preference", Mock())
    monkeypatch.setattr(layout, "list_monitors", lambda: [PRIMARY])

    def build(port=19502, **kwargs):
        profile = BrowserProfile(id="demo", name="Demo", geoip=False, screen_width=1920,
                                 screen_height=1080, **kwargs)
        return engine.build_launch_args(profile, cdp_port=port, user_data_dir=tmp_fp_home,
                                        binary_override=str(binary)).args

    return build


def test_rendering_and_feature_defaults(launch):
    args = launch()
    for switch in [*args, *desktop_entry._WEBVIEW_SWITCHES]:
        assert not switch.startswith(("--disable-gpu", "--disable-direct-composition",
                                      "--disable-accelerated-video", "--disable-zero-copy",
                                      "--disable-oop-rasterization", "--disable-webgl"))
        assert "CalculateNativeWinOcclusion" not in switch
    assert not any(a.startswith("--js-flags") for a in args)
    assert {"--renderer-process-limit=4", "--process-per-site", "--disable-domain-reliability",
            "--metrics-recording-only", "--no-pings", "--disable-breakpad"} <= set(args)
    assert any("IntensiveWakeUpThrottling" in a for a in args)
    assert len(args) == len(set(a.partition("=")[0] for a in args))
    assert "--enable-features=Custom" in launch(extra_args=["--enable-features=Custom"])


def test_window_size_position_and_screen_are_independent(launch, monkeypatch):
    assert layout.logical_work_area(PRIMARY) == (0, 0, 1706, 1018)
    positions = set()
    for port in range(19500, 19505):
        args = launch(port)
        assert {"--fingerprint-screen-width=1920", "--fingerprint-screen-height=1080",
                "--window-size=1360,860"} <= set(args)
        position = next(a.split("=")[1] for a in args if a.startswith("--window-position="))
        x, y = map(int, position.split(","))
        assert 0 <= x <= 1706 - 1360 and 0 <= y <= 1018 - 860
        positions.add(position)
    assert len(positions) == 5
    monkeypatch.setattr(layout, "list_monitors", lambda: [{"work_area": [0, 60, 1440, 900], "dpi_x": 144}])
    assert "--window-size=825,528" in launch()
    assert "--window-size=1920,1080" in launch(window_size="1920,1080")
    extra = ["--window-size=2020,1100", "--window-position=-1250,35"]
    assert set(extra) <= set(launch(window_size="900,700", extra_args=extra))


def test_no_automatic_geometry_on_restore_explain_or_headless(launch, tmp_fp_home):
    sessions = tmp_fp_home / "Default" / "Sessions"
    sessions.mkdir(parents=True)
    (sessions / "Session_1").write_bytes(b"test")
    assert "--restore-last-session" in launch()
    for args in (launch(), launch(None), launch(headless=True), launch(extra_args=["--start-maximized"])):
        assert not any(a.startswith(("--window-size", "--window-position")) for a in args)
    assert "--window-size=920,700" in launch(headless=True, window_size="920,700")


def test_winforms_geometry_save_and_recover(tmp_fp_home, monkeypatch):
    monkeypatch.setattr(desktop, "list_monitors", lambda: [PRIMARY])
    path = tmp_fp_home / "data" / "desktop_window.json"
    path.write_text("{broken")
    initial = desktop._load_window_geometry()
    assert 0.82 < initial["width"] * 1.5 / 2560 < 0.86
    assert 0.82 < initial["height"] * 1.5 / 1528 < 0.86
    assert abs((2 * initial["x"] + initial["width"]) * 1.5 - 2560) <= 2
    assert abs((2 * initial["y"] + initial["height"]) * 1.5 - 1528) <= 2
    form = SimpleNamespace(WindowState="Maximized",
                           RestoreBounds=SimpleNamespace(X=90, Y=120, Width=1800, Height=1050))
    desktop._save_window_geometry(form)
    assert desktop._load_window_geometry() == dict(x=60, y=80, width=1200, height=700,
                                                    min_size=(1024, 680), maximized=True)
    form.WindowState = "Minimized"
    desktop._save_window_geometry(form)
    assert json.loads(path.read_text())["maximized"]
    assert not path.with_suffix(".json.tmp").exists()


def test_disconnected_monitor_and_small_work_area():
    left = {"work_area": [-1920, 0, 1920, 1040], "dpi_x": 96}
    saved = dict(x=-1851, y=30, width=1260, height=780, maximized=False)
    restored = desktop._desktop_geometry([PRIMARY, left], saved)
    assert restored["x"] * 1.5 == -1851
    assert restored["width"] == 1260
    small = {"work_area": [0, 60, 1200, 720], "dpi_x": 144}
    for state in (None, saved, {"x": "bad"}, dict(saved, x=1150, y=-42, width=5000)):
        geom = desktop._desktop_geometry([small], state)
        assert 0 <= geom["x"] <= 800 - geom["width"]
        assert 40 <= geom["y"] <= 520 - geom["height"]
        assert geom["min_size"][1] <= geom["height"]


def test_monitor_devices_include_only_attached_non_mirrors():
    def enum(_, index, ptr, flags):
        if index >= 3:
            return False
        ptr._obj.DeviceName = f"Display{index}"
        ptr._obj.StateFlags = (0, 9, 1)[index]
        return True

    api = Mock()
    api.EnumDisplayDevicesW.side_effect = enum
    assert layout._desktop_devices(api) == {"display2"}


def fake_browser(mgr, name="demo", root=700001):
    profile = BrowserProfile(id=name, name=name, geoip=False)
    rb = manager.RunningBrowser(name, profile, Mock(pid=root, poll=Mock(return_value=None)),
                                19500, mgr.store.user_data_dir(name), started_at=time.time() - 200)
    mgr._running[name] = rb
    return rb


def trees(roots):
    return {pid: dict(alive=True, pids=[pid, pid + 1], proc_count=2, rss_mb=40, commit_mb=35)
            for pid in roots}


def test_foreground_child_and_strict_cooldowns(tmp_fp_home, monkeypatch):
    mgr = manager.BrowserManager()
    rb = fake_browser(mgr)
    now = [1000.0]
    clock = SimpleNamespace(time=time.time, monotonic=lambda: now[0])
    monkeypatch.setattr(manager, "time", clock)
    monkeypatch.setattr(manager, "get_multi_process_tree_stats", trees)
    monkeypatch.setattr(manager, "get_foreground_pid", lambda: 0)
    monkeypatch.setattr(manager, "get_system_memory_status", lambda: {"pressure": "critical"})
    qos = Mock(return_value=2)
    trim = Mock(return_value=dict(trimmed_pids=2, before_ws_mb=40, after_ws_mb=20, freed_ws_mb=20))
    monkeypatch.setattr(manager, "set_process_tree_eco_qos", qos)
    monkeypatch.setattr(manager, "trim_process_tree_memory", trim)

    async def run():
        rb.last_foreground_at = now[0]
        await mgr._manage_memory(automatic=True)
        assert rb.eco_mode and not trim.called
        mgr._on_foreground(700002)
        qos.assert_called_with(700001, False)
        assert not rb.eco_mode and rb.foreground
        now[0] += 200
        mgr._on_foreground(0)
        for elapsed, expected in [(59.99, 0), (60, 1), (239.99, 1), (240, 2)]:
            now[0] = 1200 + elapsed
            await mgr._manage_memory(automatic=True)
            assert trim.call_count == expected
        await mgr.trim_memory()
        assert trim.call_count == 3

    asyncio.run(run())


def test_polling_shares_snapshot_and_skips_idle(tmp_fp_home, monkeypatch):
    mgr = manager.BrowserManager()
    snapshot = Mock(side_effect=trees)
    monkeypatch.setattr(manager, "get_multi_process_tree_stats", snapshot)
    assert not process_guard.get_multi_process_tree_stats([])
    now = [1000.0]
    monkeypatch.setattr(manager, "time", SimpleNamespace(time=time.time, monotonic=lambda: now[0]))

    async def run():
        app = server.create_app(manager=mgr, api_token="")
        app[DISABLE_SCHEDULER_KEY] = True
        async with TestClient(TestServer(app)) as client:
            for expected in (0, 1):
                if expected:
                    fake_browser(mgr)
                for path in ("/health", "/system/info", "/profiles"):
                    assert (await client.get(path)).status == 200
                assert snapshot.call_count == expected
            now[0] += 1.49
            mgr.list_running()
            assert snapshot.call_count == 1
            now[0] += 0.02
            mgr.list_running()
            assert snapshot.call_count == 2
            mgr._remove_running("demo")
            assert not mgr.list_running()
            assert snapshot.call_count == 2

    asyncio.run(run())


def test_static_revalidation_and_conflict_cache(tmp_fp_home, monkeypatch):
    mgr = manager.BrowserManager()
    px = mgr.proxies.create(host="proxy.invalid")
    mgr.store.create("A", profile_id="a", proxy_id=px.id)
    mgr.store.create("B", profile_id="b", proxy_id=px.id)
    scan = Mock(wraps=mgr.store.list)
    monkeypatch.setattr(mgr.store, "list", scan)
    monkeypatch.setattr(manager, "get_multi_process_tree_stats", trees)

    async def run():
        app = server.create_app(manager=mgr, api_token="fixture")
        app[DISABLE_SCHEDULER_KEY] = True
        async with TestClient(TestServer(app)) as client:
            for path in ("/", "/static/app.js"):
                response = await client.get(path)
                assert response.status == 200 and response.headers["Cache-Control"] == "no-cache"
                await response.read()
                check = await client.get(path, headers={"If-None-Match": response.headers["ETag"]})
                assert check.status == 304 and check.headers["Cache-Control"] == "no-cache"

            async def poll():
                r = await client.get("/proxies/conflicts", headers={"Authorization": "Bearer fixture"})
                assert r.status == 200
                return (await r.json())["conflicts"]

            first = await poll()
            assert first and await poll() == first and scan.call_count == 1
            assert (await client.get("/proxies/conflicts")).status == 401
            ProfileStore().update("b", name="Renamed")
            assert "Renamed" in (await poll())[0]["profile_names"]
            mgr.proxies.update(px.id, host="changed.invalid")
            assert "changed.invalid" in (await poll())[0]["value"]
            mgr.clash.store._save({})
            await poll()
            assert scan.call_count == 4
            a, b = fake_browser(mgr, "a"), fake_browser(mgr, "b", 700003)
            a.clash_node = b.clash_node = "shared"
            assert any(c["kind"] == "clash_node" for c in await poll())
            a.webrtc_ip = b.webrtc_ip = "192.0.2.11"
            assert any(c["kind"] == "exit_ip" for c in await poll())
            mgr._running.clear()
            assert await poll() == await poll()
            assert scan.call_count == 7

    asyncio.run(run())


def test_primary_first_and_zero_size_pseudo_monitors(monkeypatch):
    api = Mock()
    monkeypatch.setattr(layout, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda name: api, raising=False)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=api), raising=False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(layout, "_desktop_devices", lambda _: {"left", "primary", "zero", "empty"})
    monkeypatch.setattr(layout, "_get_monitor_dpi", lambda _: (144, 144))
    screens = ["Left", "Detached", "Zero", "Empty", "Primary"]

    def info(handle, ptr):
        m = ptr._obj
        m.szDevice = screens[handle - 1]
        m.dwFlags = int(m.szDevice == "Primary")
        for rect in (m.rcWork, m.rcMonitor):
            rect.left = -1920 if handle == 1 else 0
            rect.right = rect.left + 1920
            rect.bottom = 1080
        if m.szDevice == "Zero":
            m.rcMonitor.right = m.rcMonitor.left
        if m.szDevice == "Empty":
            m.rcWork.bottom = 0
        return True

    api.GetMonitorInfoW.side_effect = info
    api.EnumDisplayMonitors.side_effect = lambda _, __, cb, ___: all(
        cb(i, None, None, 0) for i in range(1, len(screens) + 1)
    )
    assert [(m["device"], m["index"]) for m in layout.list_monitors()] == [
        ("Primary", 0), ("Left", 1),
    ]


def test_focus_change_aborts_inflight_trim(monkeypatch):
    kernel = Mock()
    empty = Mock(return_value=True)
    monkeypatch.setattr(process_guard, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(process_guard, "_kernel32", kernel, raising=False)
    monkeypatch.setattr(process_guard, "PROCESS_SET_QUOTA", 256, raising=False)
    monkeypatch.setattr(process_guard, "PROCESS_QUERY_LIMITED_INFORMATION", 4096, raising=False)
    monkeypatch.setattr(process_guard, "_empty_working_set", empty, raising=False)
    monkeypatch.setattr(process_guard, "_memory_counters", lambda handle: (200, 100))
    monkeypatch.setattr(process_guard, "get_foreground_pid", Mock(side_effect=[0, 102]))
    result = process_guard.trim_process_tree_memory(100, tree_pids=[100, 101, 102])
    assert result["trimmed_pids"] == 1
    assert kernel.OpenProcess.call_count == kernel.CloseHandle.call_count == 1
    assert process_guard.trim_process_tree_memory(
        100, tree_pids=[100, 101, 102], include_foreground=True,
    )["trimmed_pids"] == 3
