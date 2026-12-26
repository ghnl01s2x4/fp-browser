"""C16A: exercise the guard with disposable children, fake windows and loopback CDP."""

from __future__ import annotations

import asyncio
import subprocess
import sys
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from fpbrowser import desktop_entry, engine, manager, process_guard as guard, routes_sync_rpa
from fpbrowser.profiles import BrowserProfile


@pytest.mark.parametrize(("cmdline", "protected"), [
    ("chrome.exe --type=gpu-process", True),
    ("chrome.exe --TYPE=CRASHPAD-HANDLER", True),
    ("chrome.exe --user-data-dir=demo --remote-debugging-port=19555", True),
    ("chrome.exe --remote-debugging-port=19555", True),
    ("chrome.exe --user-data-dir=demo", True),
    ("chrome.exe --type=renderer --user-data-dir=demo", False),
    ("chrome.exe --type=utility --remote-debugging-port=19555", False),
    ("python.exe -c pass", False),
    ("", False),
])
def test_protected_chromium_roles(cmdline, protected):
    assert guard._is_protected_chromium_cmdline(cmdline) is protected


@pytest.mark.skipif(sys.platform != "win32", reason="native Win32 process handles")
@pytest.mark.parametrize(("role", "affected"), [("gpu-process", 0), ("renderer", 1)])
def test_native_protection_only_on_disposable_child(monkeypatch, role, affected):
    flag = f"--type={role}"
    child = "import sys; print('ready', flush=True); sys.stdin.readline()"
    # Place the role beyond the initial 4096-byte buffer to exercise the NT retry.
    with subprocess.Popen(
        [sys.executable, "-c", child, "x" * 2500, flag], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
        creationflags=subprocess.CREATE_NO_WINDOW,
    ) as proc:
        try:
            assert proc.stdout.readline().strip() == b"ready"
            pid = proc.pid
            handle = guard._kernel32.OpenProcess(guard.PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            assert handle
            try:
                assert flag in guard._read_process_cmdline_from_handle_win32(handle)
            finally:
                guard._kernel32.CloseHandle(handle)
            read = Mock(wraps=guard._read_process_cmdline_from_handle_win32)
            monkeypatch.setattr(guard, "_read_process_cmdline_from_handle_win32", read)
            assert guard.trim_process_tree_memory(pid, tree_pids=[pid])["trimmed_pids"] == affected
            assert guard.set_process_tree_eco_qos(pid, True, tree_pids=[pid]) == affected
            read.assert_called_once()  # Same PID and creation time across both handle opens.
            assert guard.set_process_tree_eco_qos(pid, False, tree_pids=[pid]) == 1
        finally:
            proc.communicate(input=b"\n", timeout=10)


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 window callback ABI")
def test_window_filters_and_nonactivating_minimize(monkeypatch):
    api = Mock()
    monkeypatch.setattr(guard, "_user32", api)
    monkeypatch.setattr(guard, "get_foreground_pid", lambda: 0)
    api.EnumWindows.side_effect = lambda cb, param: all(cb(hwnd, param) for hwnd in range(1, 8))
    api.GetWindowThreadProcessId.side_effect = lambda hwnd, ref: setattr(ref._obj, "value", 99 if hwnd == 1 else 77)
    api.IsWindowVisible.side_effect = lambda hwnd: hwnd != 2
    api.GetWindow.side_effect = lambda hwnd, flag: hwnd == 3 and flag == 4
    api.IsIconic.side_effect = lambda hwnd: hwnd == 4
    api.GetWindowTextLengthW.side_effect = lambda hwnd: int(hwnd != 5)
    api.ShowWindowAsync.side_effect = [True, False]
    assert guard.count_unminimized_browser_windows(77) == 2
    api.ShowWindowAsync.assert_not_called()
    assert guard.minimize_browser_window_noactive(77) == 1
    assert api.ShowWindowAsync.call_args_list == [call(6, 7), call(7, 7)]
    monkeypatch.setattr(guard, "get_foreground_pid", lambda: 77)
    assert guard.minimize_browser_window_noactive(77) == 0
    assert api.ShowWindowAsync.call_count == 2


def test_dwm_cache_reuses_only_live_pids_not_commit_values(monkeypatch):
    snapshot = Mock(return_value=[
        SimpleNamespace(szExeFile=name, th32ProcessID=pid)
        for pid, name in ((1, "DWM.EXE"), (2, "dwm.exe"), (3, "chrome.exe"))
    ])
    commit = {1: 160, 2: 220, 3: 900}
    probe = Mock(side_effect=lambda pid, cpu: (0, commit[pid] << 20, 0))
    monkeypatch.setattr(guard, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(guard, "time", SimpleNamespace(monotonic=Mock(side_effect=[100, 104, 105, 106])))
    monkeypatch.setattr(guard, "_dwm_pids", ())
    monkeypatch.setattr(guard, "_dwm_snapshot_at", 0.0)
    monkeypatch.setattr(guard, "_iter_processes_win32", snapshot)
    monkeypatch.setattr(guard, "is_pid_alive", commit.__contains__)
    monkeypatch.setattr(guard, "_probe_single_pid_win32", probe)
    assert guard.get_dwm_commit_mb() == 380
    commit[2] = 230
    assert guard.get_dwm_commit_mb() == 390 and snapshot.call_count == 1
    assert guard.get_dwm_commit_mb() == 390 and snapshot.call_count == 2
    del commit[1]
    assert guard.get_dwm_commit_mb() == 230 and snapshot.call_count == 3
    assert all(c.kwargs == {"cpu": False} for c in probe.call_args_list)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop session DWM counter")
def test_live_dwm_commit_mb_reads_protected_dwm_via_ntdll():
    guard._dwm_pids = ()
    guard._dwm_snapshot_at = 0.0
    dwm_mb = guard.get_dwm_commit_mb()
    assert dwm_mb > 10.0



def test_composition_switches_and_explicit_overrides(tmp_fp_home, monkeypatch):
    binary = tmp_fp_home / "chrome.exe"
    binary.touch()
    monkeypatch.setattr(engine, "ensure_windows_igpu_preference", Mock())
    profile = BrowserProfile(id="demo", name="Demo", geoip=False)

    def args(headless=True, port=19555, settings=None):
        return engine.build_launch_args(
            profile, headless=headless, cdp_port=port, settings=settings, binary_override=str(binary),
        ).args

    disable = "--disable-direct-composition"
    for switches in (args(headless=False), desktop_entry._WEBVIEW_SWITCHES):
        features = next(s for s in switches if s.startswith("--disable-features="))
        assert "DirectCompositionGpuOverlays,DirectCompositionVideoOverlays" in features
        assert disable not in switches and "--disable-gpu" not in switches
    headless = args()
    assert disable in headless and "--disable-gpu" not in headless
    assert disable not in args(port=None)
    assert disable not in args(settings={"high_density_mode": False})
    profile.extra_args = ["--enable-direct-composition"]
    overrides = args()
    assert profile.extra_args[0] in overrides and disable not in overrides
    profile.extra_args = [disable]
    assert args().count(disable) == 1


@pytest.mark.parametrize(("version", "mpo"), [((6, 2, 0), False), ((6, 3, 0), True), ((10, 0, 26100), True)])
def test_webview_host_arguments_preserve_overrides(monkeypatch, version, mpo):
    host = SimpleNamespace(getwindowsversion=lambda: SimpleNamespace(platform_version=version))
    monkeypatch.setattr(desktop_entry, "sys", host)
    args = desktop_entry._webview_arguments("")
    assert ("DirectCompositionGpuOverlays,DirectCompositionVideoOverlays" in args) is mpo
    custom = desktop_entry._webview_arguments("--disable-features=UserChoice")
    assert custom.startswith("--disable-features=UserChoice ") and custom.count("--disable-features=") == 1


@pytest.fixture
def runtime(tmp_fp_home, monkeypatch):
    mgr = manager.BrowserManager()
    monkeypatch.setattr(manager, "time", SimpleNamespace(time=lambda: 10000.0, monotonic=lambda: 1000.0))
    monkeypatch.setattr(manager, "get_dwm_commit_mb", lambda: 0.0)
    return mgr


def _browser(mgr, i, *, age=120, commit=0, idle=100):
    profile = BrowserProfile(id=str(i), name=str(i), geoip=False)
    proc = Mock(pid=700000 + i * 2, poll=Mock(return_value=None))
    rb = manager.RunningBrowser(
        profile.id, profile, proc, 19555 + i, mgr.store.user_data_dir(profile.id),
        started_at=manager.time.time() - age, last_foreground_at=manager.time.monotonic() - idle,
        commit_mb=commit,
    )
    mgr._running[profile.id] = rb
    return rb


def test_in_flight_reserves_only_unmaterialized_recent_commit(runtime, monkeypatch):
    _browser(runtime, 0, age=0, commit=100)
    _browser(runtime, 1, age=7.99, commit=160)
    _browser(runtime, 2, age=8)
    _browser(runtime, 3, age=-1)
    _browser(runtime, 4, age=1, commit=500)
    _browser(runtime, 5, age=1).process.poll.return_value = 0
    assert runtime._in_flight_commit_mb() == 580
    relief = AsyncMock()
    monkeypatch.setattr(runtime, "_manage_memory", relief)
    memory = Mock(return_value={"commit_avail_mb": 4250})
    monkeypatch.setattr(manager, "get_system_memory_status", memory)
    with pytest.raises(RuntimeError, match="^防黑屏虚拟内存保护.*3670 MB.*3800 MB.*580 MB"):
        asyncio.run(runtime._check_launch_memory(headless=True))
    relief.assert_awaited_once_with(automatic=True)
    assert memory.call_count == 2


def test_dwm_recheck_and_headless_exemption(runtime, monkeypatch):
    _browser(runtime, 0)
    relief = AsyncMock()
    monkeypatch.setattr(runtime, "_manage_memory", relief)
    monkeypatch.setattr(manager, "get_system_memory_status", lambda: {"commit_avail_mb": 8000})
    monkeypatch.setattr(manager, "get_dwm_commit_mb", Mock(side_effect=[700, 900, 950]))
    with pytest.raises(RuntimeError, match=r"^防黑屏虚拟内存保护.*dwm\.exe.*900 MB"):
        asyncio.run(runtime._check_launch_memory())
    asyncio.run(runtime._check_launch_memory(headless=True))
    relief.assert_awaited_once_with(automatic=True)


def test_exhausted_reservation_is_not_missing_telemetry(runtime, monkeypatch):
    rb = _browser(runtime, 0, age=1)
    monkeypatch.setattr(runtime, "_manage_memory", AsyncMock())
    memory = Mock(side_effect=[{"commit_avail_mb": n} for n in (0, 200, 200, 4100, 4100)])
    monkeypatch.setattr(manager, "get_system_memory_status", memory)
    asyncio.run(runtime._check_launch_memory())  # unknown system commit
    with pytest.raises(RuntimeError, match="仅 1 MB"):
        asyncio.run(runtime._check_launch_memory())
    runtime._manage_memory.side_effect = lambda **kw: setattr(rb, "commit_mb", 120)
    asyncio.run(runtime._check_launch_memory())  # refreshed headroom = 4100 - 300
    assert memory.call_count == 5


def test_reservation_spans_spawn_to_cdp_failure(runtime, monkeypatch):
    # RunningBrowser's default factories capture the actual clock at import time.
    monkeypatch.setattr(manager, "time", time)
    profile = runtime.store.create(geoip=False)
    proc = Mock(pid=710000, poll=Mock(return_value=None), stderr=None)
    monkeypatch.setattr(manager, "get_system_memory_status", lambda: {"commit_avail_mb": 8000})
    monkeypatch.setattr(manager, "get_dwm_commit_mb", lambda: 950.0)
    plan = SimpleNamespace(binary="mock", args=[], timezone=None, locale=None, webrtc_ip=None)
    monkeypatch.setattr(manager, "build_launch_args", Mock(return_value=plan))
    monkeypatch.setattr(manager.subprocess, "Popen", Mock(return_value=proc))
    monkeypatch.setattr(runtime.process_guard, "kill_process_tree", Mock())

    async def wait_for_cdp(port, timeout):
        assert runtime._in_flight_commit_mb() == 420.0
        return None

    monkeypatch.setattr(runtime, "_wait_for_cdp", wait_for_cdp)
    with pytest.raises(RuntimeError, match="failed to expose CDP"):
        asyncio.run(runtime.start(profile.id, headless=True))
    assert runtime._in_flight_commit_mb() == 0.0


@pytest.fixture
def background(runtime, monkeypatch):
    # 0: focused child; 1: Playwright; 2/3: sync group; 4: just launched.
    browsers = [_browser(runtime, i) for i in range(12)]
    browsers[1].pw_browser = object()
    runtime.syncer = Mock(status=Mock(return_value={"running": True, "master_id": "2", "slave_ids": ["3"]}))
    browsers[4].started_at = manager.time.time() - 19
    browsers[5].headless = True

    def trees(roots):
        return {
            b.process.pid: dict(alive=True, pids=[b.process.pid, b.process.pid + 1],
                                proc_count=2, rss_mb=80, commit_mb=b.commit_mb)
            for b in browsers if b.process.pid in roots
        }

    monkeypatch.setattr(manager, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(manager, "get_multi_process_tree_stats", trees)
    monkeypatch.setattr(manager, "get_foreground_pid", lambda: browsers[0].process.pid + 1)
    monkeypatch.setattr(manager, "set_process_tree_eco_qos", Mock(return_value=1))
    monkeypatch.setattr(manager, "trim_process_tree_memory", Mock(return_value={"trimmed_pids": 0}))
    monkeypatch.setattr(manager, "count_unminimized_browser_windows", lambda pid: int(pid != browsers[6].process.pid))
    monkeypatch.setattr(manager, "minimize_browser_window_noactive", Mock(return_value=1))
    return browsers


@pytest.mark.parametrize(("dwm", "pressure", "arranged_ago", "expected"), [
    (700, "normal", None, [9, 11, 8]),
    (700, "normal", 119.99, []),
    (700, "normal", 120, [9, 11, 8]),
    (750, "normal", 0, [9, 11, 8]),
    (400, "critical", 0, [9, 11, 8]),
])
def test_minimize_oldest_visible_protecting_active_and_grid(
    runtime, background, monkeypatch, dwm, pressure, arranged_ago, expected,
):
    monkeypatch.setattr(manager, "get_dwm_commit_mb", lambda: dwm)
    monkeypatch.setattr(manager, "get_system_memory_status", lambda: {"pressure": pressure})
    for b, idle in zip(background[7:], (10, 50, 200, 25, 80)):
        b.last_foreground_at = manager.time.monotonic() - idle
    if arranged_ago is not None:
        runtime.note_windows_arranged()
        runtime._last_arranged_at -= arranged_ago
    asyncio.run(runtime._manage_memory(automatic=True))
    requests = [call(background[i].process.pid) for i in expected]
    assert manager.minimize_browser_window_noactive.call_args_list == requests
    assert {i for i, b in enumerate(background) if b.auto_minimized_at is not None} == set(expected)


@pytest.mark.parametrize(("dwm", "headed", "idle", "expected"), [
    (559, 10, 75, False), (560, 10, 75, True), (0, 11, 74.99, False), (0, 11, 75, True),
])
def test_moderate_pressure_keeps_six_visible(runtime, background, monkeypatch, dwm, headed, idle, expected):
    monkeypatch.setattr(manager, "get_dwm_commit_mb", lambda: dwm)
    monkeypatch.setattr(manager, "get_system_memory_status", lambda: {"pressure": "normal"})
    monkeypatch.setattr(manager, "count_unminimized_browser_windows", lambda pid: 1)
    # Change the total headed count without changing the seven eligible profiles.
    background[5].headless = False
    for rb in background[:len(background) - headed]:
        rb.headless = True
    for rb in background[5:]:
        rb.last_foreground_at = manager.time.monotonic() - idle
    asyncio.run(runtime._manage_memory(automatic=True))
    assert manager.minimize_browser_window_noactive.call_count == int(expected)


@pytest.mark.parametrize("pressure", ["elevated", "critical"])
def test_purge_top_four_eligible_browsers_with_cooldown(runtime, background, monkeypatch, pressure):
    monkeypatch.setattr(manager, "get_system_memory_status", lambda: {"pressure": pressure})
    for b, commit in zip(background, [999] * 5 + [300, 179, 620, 400, 800, 180, 350]):
        b.commit_mb = commit
    background[9].last_v8_purged_at = manager.time.monotonic() - 89
    background[11].last_v8_purged_at = manager.time.monotonic() - 90
    purge = AsyncMock(return_value=True)
    monkeypatch.setattr(runtime, "_purge_browser_v8_commit", purge)
    asyncio.run(runtime._manage_memory(automatic=True))
    assert purge.await_args_list == [call(background[i]) for i in (7, 8, 11, 5)]


def test_no_global_relief_when_disabled_or_trimming_one_profile(runtime, background, monkeypatch):
    monkeypatch.setattr(manager, "get_system_memory_status", lambda: {"pressure": "critical"})
    monkeypatch.setattr(runtime, "_purge_browser_v8_commit", AsyncMock())
    background[7].commit_mb = 400
    runtime.settings.set("auto_memory_trim", False)
    asyncio.run(runtime._manage_memory(automatic=True))
    asyncio.run(runtime.trim_memory(background[7].profile_id))
    manager.minimize_browser_window_noactive.assert_not_called()
    runtime._purge_browser_v8_commit.assert_not_awaited()


@pytest.mark.parametrize("renderer_only", [False, True])
def test_raw_purge_only_marks_successful_cdp_reply(runtime, renderer_only):
    browser = _browser(runtime, 1)
    messages = []

    async def version(request):
        return web.json_response({"webSocketDebuggerUrl": f"ws://{request.host}/devtools/browser/test"})

    async def targets(request):
        return web.json_response([
            {"type": kind, "webSocketDebuggerUrl": f"ws://{request.host}/devtools/{kind}/test"}
            for kind in ("service_worker", "page")
        ])

    async def websocket(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        kind = request.match_info["kind"]
        messages.append((kind, await ws.receive_json()))
        if len(messages) == 1:
            reply = {"error": {"code": -32000}}
        elif renderer_only and kind == "browser":
            reply = {"error": {"code": -32601}}
        else:
            reply = {"result": {}}
        await ws.send_json({"id": 1, **reply})
        await ws.close()
        return ws

    async def run():
        app = web.Application()
        app.router.add_get("/json/version", version)
        app.router.add_get("/json/list", targets)
        app.router.add_get("/devtools/{kind}/test", websocket)
        async with TestServer(app) as server:
            browser.cdp_port = server.port
            assert not await runtime._purge_browser_v8_commit(browser)
            assert browser.last_v8_purged_at is None
            assert await runtime._purge_browser_v8_commit(browser)
            assert browser.last_v8_purged_at == manager.time.monotonic()

    asyncio.run(run())
    kinds = ["browser", "browser"] + (["page"] if renderer_only else [])
    assert messages == [(kind, {"id": 1, "method": "Memory.forciblyPurgeJavaScriptMemory"}) for kind in kinds]


def test_layout_grace_only_after_successful_arrangement(runtime, monkeypatch):
    monkeypatch.setattr(routes_sync_rpa, "_get_services", lambda app: (runtime, None, None, None, None))
    monkeypatch.setattr(routes_sync_rpa, "_json_body", AsyncMock(return_value={"pids": [700000]}))
    arrange = Mock(side_effect=[{"arranged": 0}, {"arranged": 1}])
    monkeypatch.setattr(routes_sync_rpa, "arrange_windows_by_pids", arrange)
    for expected in (0, manager.time.monotonic()):
        response = asyncio.run(routes_sync_rpa.handle_window_layout_arrange(SimpleNamespace(app={})))
        assert response.status == 200 and runtime._last_arranged_at == expected
