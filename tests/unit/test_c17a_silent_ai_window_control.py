"""C17A: managed Win32 frames, launch policy and driver-free loopback capture."""

from __future__ import annotations

import asyncio
import base64
import ctypes
import json
import subprocess
import sys
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import child_process, engine, manager, mcp_server, server, window_layout as layout
from fpbrowser import workflow_recorder as studio
from fpbrowser.daemon_client import DaemonClient
from fpbrowser.profiles import BrowserProfile
from fpbrowser.routes_sync_rpa import DISABLE_SCHEDULER_KEY
from fpbrowser.rpa import RPAEngine, RPAStore


def test_settings_and_launch_flags(settings_store):
    assert settings_store.get("ai_default_silent") is True
    assert settings_store.set("ai_default_silent", "off")["ai_default_silent"] is False
    with pytest.raises(ValueError, match="ai_default_silent"):
        settings_store.set("ai_default_silent", "maybe")
    features = next(a for a in engine.HIGH_DENSITY_CHROME_ARGS if a.startswith("--disable-features="))
    assert "CalculateNativeWinOcclusion" in features.split("=", 1)[1].split(",")
    assert child_process.browser_startupinfo(False) is None
    info = child_process.browser_startupinfo(True)
    if sys.platform == "win32":
        assert info.dwFlags & subprocess.STARTF_USESHOWWINDOW and info.wShowWindow == 0
    else:
        assert info is None


@pytest.mark.parametrize("density", [True, False])
def test_managed_frames_keep_rendering_even_if_hidden_after_launch(monkeypatch, density):
    monkeypatch.setattr(engine, "ensure_windows_igpu_preference", Mock())
    profile = BrowserProfile(id="managed", name="Managed", geoip=False)
    plan = engine.build_launch_args(
        profile, cdp_port=19200, binary_override=sys.executable, window_visibility_control=True,
        settings={"high_density_mode": density},
    )
    assert any(a.startswith("--disable-features=") and "CalculateNativeWinOcclusion" in a for a in plan.args)


def test_find_and_toggle_only_owned_browser_frames(monkeypatch):
    api = Mock()
    monkeypatch.setattr(layout, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=api), raising=False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(layout, "owns_browser_windows", lambda pid: pid == 101)
    monkeypatch.setattr(layout, "browser_window_threads", lambda pids: [901] if pids == {101} else [])
    api.EnumThreadWindows.side_effect = lambda tid, cb, arg: all(cb(h, arg) for h in range(1, 9))
    api.GetWindowThreadProcessId.side_effect = lambda h, p: setattr(p._obj, "value", 999 if h == 8 else 101) or 901
    api.GetWindow.side_effect = lambda h, flag: int(h == 6)
    api.GetWindowLongW.side_effect = lambda h, flag: 0x80 if h == 7 else 0
    api.GetClassNameW.side_effect = lambda h, buf, n: setattr(
        buf, "value", "Chrome_WidgetWin_0" if h == 5 else "Chrome_WidgetWin_1",
    ) or 18
    api.IsWindowVisible.side_effect = lambda h: h >= 4
    api.GetWindowTextLengthW.side_effect = lambda h: 4 if h == 1 else 0
    api.IsIconic.side_effect = lambda h: h == 2

    def rect(hwnd, ptr):
        ptr._obj.right = ptr._obj.bottom = 300 if hwnd == 2 else 0
        return 1

    api.GetWindowRect.side_effect = rect
    assert layout._find_browser_frame_windows_for_pids([101, 999]) == [(1, 101), (2, 101), (4, 101)]
    assert layout._find_browser_frame_windows_for_pids([101], include_hidden=False) == [(4, 101)]
    assert layout.set_windows_silent_by_pids([101], True)["affected"] == 1
    api.ShowWindow.assert_called_once_with(4, 0)
    api.ShowWindow.reset_mock()
    layout.set_windows_silent_by_pids([101], False, activate=False)
    assert api.ShowWindow.call_args_list == [call(1, 8), call(2, 4)]
    api.SetForegroundWindow.assert_not_called()
    api.ShowWindow.reset_mock()
    assert layout.control_windows_by_pids([101], "show_window") == {
        "action": "show_window", "affected": 3, "supported": True,
    }
    assert api.ShowWindow.call_args_list == [call(1, 5), call(2, 9), call(4, 5)]
    api.SetForegroundWindow.assert_called_once_with(1)
    monkeypatch.setattr(layout, "_find_browser_frame_windows_for_pids", lambda *a, **kw: [(8, 101)])
    api.ShowWindow.reset_mock()
    assert layout.set_windows_silent_by_pids([101], True)["affected"] == 0
    api.ShowWindow.assert_not_called()


@pytest.fixture
def runtime(tmp_fp_home, monkeypatch):
    mgr = manager.BrowserManager()
    monkeypatch.setattr(manager, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(manager, "set_windows_silent_by_pids", Mock(return_value={"affected": 1}))
    monkeypatch.setattr(manager, "get_multi_process_tree_stats", lambda roots: {})
    return mgr


def _running(mgr, name, *, silent=False, headless=False):
    profile = BrowserProfile(id=name, name=name, geoip=False)
    proc = Mock(pid=700001 + len(mgr._running), poll=Mock(return_value=None))
    rb = manager.RunningBrowser(name, profile, proc, 19000, mgr.store.user_data_dir(name),
                                headless=headless, silent=silent, identity=Mock())
    mgr._running[name] = rb
    return rb


@pytest.mark.parametrize("opts,default,expected", [
    ({}, True, False),
    *[({"actor": actor}, True, True) for actor in ("ai", "mcp", "rpa", "studio")],
    ({"actor": "ai"}, False, False),
    ({"actor": "mcp", "silent": False}, True, False),
    ({"silent": True}, False, True),
    ({"silent": True, "headless": True}, True, False),
])
def test_launch_policy(runtime, monkeypatch, opts, default, expected):
    mgr = runtime
    mgr.settings.update(ai_default_silent=default, min_free_commit_mb=0, open_workbench_tab=False)
    pid = mgr.store.create(geoip=False).id
    mgr.process_guard = Mock(launch_slot=Mock(return_value=nullcontext()))
    mgr._wait_for_cdp = AsyncMock(return_value={"Browser": "local"})
    mgr._memory_governor = AsyncMock()
    spawn = Mock(return_value=Mock(pid=700001, poll=Mock(return_value=None)))
    monkeypatch.setattr(manager.subprocess, "Popen", spawn)
    monkeypatch.setattr(manager, "build_launch_args", Mock(return_value=Mock(binary="test", args=[])))
    monkeypatch.setattr(manager, "WindowIdentity", Mock())
    if sys.platform != "win32":
        monkeypatch.setattr(manager, "browser_startupinfo", lambda hide: object() if hide else None)

    async def run():
        info = await mgr.start(pid, **opts)
        rb = mgr.get_running(pid)
        assert rb.silent is info["silent"] is expected
        assert manager.build_launch_args.call_args.kwargs["window_visibility_control"] is not rb.headless
        assert (spawn.call_args.kwargs["startupinfo"] is not None) is expected
        if expected:
            assert rb.identity is not None and rb.identity_task is None
            manager.set_windows_silent_by_pids.assert_called_once_with([rb.process.pid], True, activate=False)
        else:
            manager.set_windows_silent_by_pids.assert_not_called()
        if not rb.headless:
            assert (await mgr.start(pid, actor="ai"))["silent"] is expected
            other = await mgr.start(pid, silent=not expected)
            assert other["already_running"] and not other["fingerprint_rotated"]
            assert other["silent"] is not expected and mgr.get_running(pid) is rb
            spawn.assert_called_once()

    asyncio.run(run())


def test_ai_auto_start_and_batch_forwarding(runtime):
    mgr = runtime
    mgr.start = AsyncMock(return_value={})

    async def run():
        for action in (mgr._ensure_page("a"), mgr.open_tab_stealth("b", "about:blank", silent=False)):
            with pytest.raises(RuntimeError, match="failed to start"):
                await action
        await mgr.batch_start(["c"], actor="studio", silent=True)
        assert mgr.start.await_args_list == [
            call("a", actor="ai"), call("b", actor="ai", silent=False),
            call("c", headless=None, rotate_fingerprint=None, silent=True, actor="studio"),
        ]

    asyncio.run(run())


def test_visibility_rest_and_focus_without_restart(runtime):
    mgr = runtime
    a = _running(mgr, "a", silent=True)
    b = _running(mgr, "b")
    _running(mgr, "headless", headless=True)
    mgr.stop_all = AsyncMock()
    mgr._record_audit = Mock()
    toggle = manager.set_windows_silent_by_pids

    async def run():
        app = server.create_app(manager=mgr, api_token="")
        app[DISABLE_SCHEDULER_KEY] = True
        async with TestClient(TestServer(app)) as client:
            single, batch = "/profiles/a/visibility", "/profiles/batch/visibility"
            for path, body in [(single, {}), (single, {"visible": 1}), (batch, {"visible": False, "ids": "a"}),
                               (batch, {"visible": True, "focus": 1}), ("/profiles/a/start", {"silent": "no"}),
                               ("/profiles/batch/start", {"actor": 1, "ids": ["a"]})]:
                assert (await client.post(path, json=body)).status == 400
            info = await (await client.post(single, json={"visible": True})).json()
            assert info["affected"] == 1 and not a.silent
            toggle.assert_called_once_with([a.process.pid], False, activate=True)
            a.identity.refresh.assert_called_once_with(focus=True)
            info = await (await client.post(batch, json={"visible": False})).json()
            assert info["updated"] == ["a", "b"] and a.silent and b.silent
            toggle.assert_called_with([b.process.pid], True, activate=False)
            mgr._record_audit.assert_called_with(
                "browser.visibility", target_id="b", detail={"visible": False, "silent": True},
            )
            toggle.reset_mock()
            assert (await client.post("/profiles/a/start", json={})).status == 200
            assert a.silent and not toggle.called
            ids = ["missing", "headless", "a", "a", "b"]
            res = await (await client.post(batch, json={"ids": ids, "visible": True, "focus": True})).json()
            assert res == {"ok": True, "visible": True, "silent": False, "updated": ["a", "b"],
                           "skipped": ["missing", "headless"], "affected_windows": 2}
            assert toggle.call_args_list == [
                call([a.process.pid], False, activate=True), call([b.process.pid], False, activate=False),
            ]
            assert (await mgr.batch_set_window_visibility([], visible=False))["updated"] == []
            await mgr.set_window_visibility("a", visible=False)
            assert a.silent
            assert (await mgr.focus("a"))["focused"] == 1
            assert not a.silent and mgr.get_running("a") is a
            with pytest.raises(ValueError, match="--headless"):
                await mgr.set_window_visibility("headless", visible=True)
            assert (await mgr.set_window_visibility("headless", visible=False))["silent"] is False

    asyncio.run(run())


def test_governor_hides_popups_and_never_minimizes_silent(runtime, monkeypatch):
    browsers = [_running(runtime, str(i), silent=(i == 0)) for i in range(4)]
    for i, rb in enumerate(browsers):
        rb.started_at -= 300
        rb.last_foreground_at = time.monotonic() - 300 + i
    monkeypatch.setattr(manager, "get_dwm_commit_mb", lambda: 800)
    monkeypatch.setattr(manager, "count_unminimized_browser_windows", Mock(return_value=1))
    monkeypatch.setattr(manager, "minimize_browser_window_noactive", Mock(return_value=1))
    asyncio.run(runtime._manage_memory(automatic=True))
    manager.set_windows_silent_by_pids.assert_called_once_with([browsers[0].process.pid], True, activate=False)
    manager.minimize_browser_window_noactive.assert_called_once_with(browsers[1].process.pid)


def test_raw_screenshot_uses_only_capture_command_and_falls_back(runtime, monkeypatch):
    rb = _running(runtime, "wall", silent=True)
    driver = AsyncMock(side_effect=AssertionError("unexpected Playwright launch"))
    monkeypatch.setattr(manager, "start_playwright", driver)
    page = SimpleNamespace(screenshot=AsyncMock(return_value=b"fallback"))
    runtime._ensure_page = AsyncMock(return_value=(rb, None, page))
    png = b"\x89PNG\r\n\x1a\nframe"
    calls = []
    wake_commands = []
    urls = ["devtools://tools", "chrome-extension://id", "file:///test/fp_workbench.html", "about:blank"]

    async def targets(request):
        return web.json_response([
            {"type": "page", "url": url, "webSocketDebuggerUrl": f"ws://{request.host}/ws/{i}"}
            for i, url in enumerate(urls)
        ])

    async def capture(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        calls.append((request.path, await ws.receive_json()))
        if request.path == "/ws/4":
            wake_commands.append(await ws.receive_json())
            await ws.send_json({"id": 2, "result": {}})
            await ws.send_json({"method": "Page.screencastFrame", "params": {"data": "not-the-viewport"}})
        await ws.send_json({"method": "Page.event"})
        await ws.send_json({"id": 1, "result": {"data": base64.b64encode(png).decode()}})
        if request.path == "/ws/4":
            wake_commands.append(await ws.receive_json())
        await ws.close()
        return ws

    async def run():
        app = web.Application()
        app.router.add_get("/json/list", targets)
        app.router.add_get("/ws/{id}", capture)
        async with TestServer(app) as local:
            rb.cdp_port = local.port
            assert await runtime.screenshot_bytes("wall") == png
            urls.pop()
            assert await runtime.screenshot_bytes("wall") == png
            await runtime.set_window_visibility("wall", visible=True)
            await runtime.set_window_visibility("wall", visible=False)
            urls.extend(["devtools://ignored", "https://example.test/"])
            assert await runtime.screenshot_bytes("wall") == png
            assert [c["method"] for c in wake_commands] == ["Page.startScreencast", "Page.stopScreencast"]
            runtime._ensure_page.assert_not_awaited()
            driver.assert_not_awaited()
            assert await runtime.screenshot_bytes("wall", full_page=True) == b"fallback"
            urls.clear()
            assert await runtime.screenshot_bytes("wall") == b"fallback"
            assert page.screenshot.await_args_list == [call(full_page=True, type="png"), call(full_page=False, type="png")]
        cmd = {"id": 1, "method": "Page.captureScreenshot", "params": {"format": "png"}}
        assert calls == [("/ws/3", cmd), ("/ws/2", cmd), ("/ws/4", cmd)]

    asyncio.run(run())


@pytest.mark.parametrize("daemon", [False, True])
def test_mcp_same_39_tools_and_correct_owner(runtime, monkeypatch, daemon):
    profile = runtime.store.create(profile_id="one", geoip=False)
    runtime.start = AsyncMock(return_value={"silent": False})
    runtime.batch_set_window_visibility = AsyncMock(return_value={"ok": True})
    monkeypatch.setattr(mcp_server, "BrowserManager", Mock(return_value=runtime))

    async def run():
        app = server.create_app(manager=runtime, api_token="")
        app[DISABLE_SCHEDULER_KEY] = True
        async with TestServer(app) as service:
            client = DaemonClient(str(service.make_url("/")), token="") if daemon else None
            monkeypatch.setattr(DaemonClient, "discover", AsyncMock(return_value=client))
            mcp = mcp_server.create_mcp_server()
            assert len(await mcp.list_tools()) == 39

            async def tool(name, **params):
                result = await mcp.call_tool(name, params)
                blocks = result[0] if isinstance(result, tuple) else result
                return json.loads(blocks[0].text)

            assert not (await tool("browser_start", profile_id="one", silent=False))["silent"]
            runtime.start.assert_awaited_once_with("one", headless=None, silent=False, actor="mcp")
            for action, seqs in [("hide_silent", [profile.seq_no]), ("show_window", None), ("show_window", [999])]:
                assert (await tool("window_layout_arrange", action=action, seqs=seqs))["ok"]
            assert runtime.batch_set_window_visibility.await_args_list == [
                call(["one"], visible=False, focus=False), call(None, visible=True, focus=True),
                call([], visible=True, focus=True),
            ]

    asyncio.run(run())


def test_rpa_and_fast_studio_preserve_launch_options(runtime, monkeypatch):
    pid = runtime.store.create(geoip=False).id
    runtime.start = AsyncMock(return_value={"cdp_port": 19001})
    runtime.goto = AsyncMock(return_value={})
    monkeypatch.setattr(studio, "_page_target", AsyncMock(return_value=("ws://127.0.0.1/", "")))
    monkeypatch.setattr(studio, "_Page", Mock(return_value=AsyncMock()))

    async def run():
        store = RPAStore(storage=runtime.store.storage, seed_templates=False)
        wf = store.create_workflow("test", [{"type": "goto", "url": "https://example.test/"}])
        await RPAEngine(runtime, store).start_run(wf["id"], [pid], silent=False, wait=True)
        runtime.start.assert_awaited_once_with(pid, actor="rpa", silent=False)
        app = server.create_app(manager=runtime, api_token="")
        app[DISABLE_SCHEDULER_KEY] = True
        async with TestClient(TestServer(app)) as client:
            body = {"profile_ids": [pid], "steps": [{"type": "wait", "ms": 1}], "auto_start": True, "wait": True}
            path = "/studio/fast-replay"
            assert (await client.post(path, json={**body, "silent": 1})).status == 400
            res = await client.post(path, json={**body, "silent": True})
            assert (await res.json())["run"]["status"] == "succeeded"
            runtime.start.assert_awaited_with(pid, actor="studio", silent=True)

    asyncio.run(run())


def test_live_screenshot_coalesces_and_never_spawns_playwright_or_allows_zero_commit_patch(runtime, monkeypatch):
    rb = _running(runtime, "wall", silent=True)
    driver = AsyncMock(side_effect=AssertionError("unexpected Playwright launch"))
    monkeypatch.setattr(manager, "start_playwright", driver)
    runtime._ensure_page = AsyncMock(side_effect=AssertionError("unexpected _ensure_page fallback"))
    runtime.start = AsyncMock(side_effect=AssertionError("unexpected browser auto-start"))
    png = b"\x89PNG\r\n\x1a\nframe"
    captures = 0
    fail_mode = False

    async def targets(request):
        if fail_mode:
            return web.json_response([])
        return web.json_response([{"type": "page", "url": "https://example.test/", "webSocketDebuggerUrl": f"ws://{request.host}/ws"}])

    async def capture(request):
        nonlocal captures
        captures += 1
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.receive_json()
        await asyncio.sleep(0.05)
        await ws.send_json({"id": 1, "result": {"data": base64.b64encode(png).decode()}})
        await ws.close()
        return ws

    async def run():
        nonlocal fail_mode
        cdp_app = web.Application()
        cdp_app.router.add_get("/json/list", targets)
        cdp_app.router.add_get("/ws", capture)
        api_app = server.create_app(manager=runtime, api_token="")
        api_app[DISABLE_SCHEDULER_KEY] = True
        async with TestServer(cdp_app) as local_cdp, TestClient(TestServer(api_app)) as client:
            rb.cdp_port = local_cdp.port
            responses = await asyncio.gather(*[client.get("/profiles/wall/screenshot-live") for _ in range(6)])
            assert all(r.status == 200 for r in responses)
            bodies = await asyncio.gather(*[r.read() for r in responses])
            assert all(b == png for b in bodies)
            assert captures == 1

            fail_mode = True
            failed = await client.get("/profiles/wall/screenshot-live")
            assert failed.status == 409
            payload = await failed.json()
            assert payload["code"] == "frame_unavailable"
            runtime._ensure_page.assert_not_awaited()
            runtime.start.assert_not_awaited()
            driver.assert_not_awaited()

            # External HTTP callers cannot disable anti-black-screen commit floor below 1800 MB.
            for bad_floor in (0, 500, 1799):
                rejected = await client.patch("/settings", json={"min_free_commit_mb": bad_floor})
                assert rejected.status == 400
            accepted = await client.patch("/settings", json={"min_free_commit_mb": 3800})
            assert accepted.status == 200

    asyncio.run(run())
