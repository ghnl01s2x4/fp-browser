"""C19A: isolated owner discovery, passive screen-wall capture and governor rescue."""

from __future__ import annotations

import asyncio
import base64
import time
from contextlib import nullcontext
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import desktop, engine, manager, server
from fpbrowser.profiles import BrowserProfile
from fpbrowser.routes_sync_rpa import DISABLE_SCHEDULER_KEY


# Complete 1x1 PNG, including IEND; incomplete frames must not be replayed.
PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII="
)


def _browser(mgr, index=0):
    pid = str(index)
    profile = BrowserProfile(id=pid, name=pid, geoip=False)
    process = Mock(pid=710000 + 2 * index, poll=Mock(return_value=None), stderr=None)
    rb = manager.RunningBrowser(pid, profile, process, 19000, mgr.store.user_data_dir(pid),
                                started_at=time.time() - 300, last_foreground_at=time.monotonic() - 120)
    mgr._running[pid] = rb
    return rb


@pytest.mark.parametrize(("service", "counts", "expected"), [
    ("fpbrowser", {"running": 3}, "attach"),
    ("fpbrowser", {"running": "1"}, "attach"),
    ("fpbrowser", {"running": 0}, "occupied"),
    ("fpbrowser", {"running": "bad"}, "occupied"),
    ("fpbrowser", [], "occupied"),
    ("other", {"running": 3}, "occupied"),
])
def test_active_owner_precedes_stamp_and_fallback(tmp_fp_home, monkeypatch, service, counts, expected):
    requests = []

    def reply(request):
        requests.append((request.url.port, request.url.path))
        return httpx.Response(200, json={
            "/health": {"status": "ok"},
            "/system/show-window": {"ok": request.url.port != 21000},
            "/system/info": {"service": service, "counts": counts, "system_memory": {}, "code_stamp": "old"},
        }[request.url.path])

    client = httpx.Client(transport=httpx.MockTransport(reply))
    monkeypatch.setattr(desktop.httpx, "Client", lambda **kwargs: client)
    monkeypatch.setattr(desktop, "_recorded_desktop_port", lambda: 21001 if expected == "attach" else None)
    monkeypatch.setattr(desktop, "_listening_fallback_ports", lambda *a, **kw: [])
    assert desktop._probe_existing_instance("127.0.0.1", 21000) == expected
    assert requests == [(21000, path) for path in ("/health", "/system/show-window", "/system/info")]


def test_only_empty_fallback_reports_healthy_primary(tmp_fp_home, monkeypatch):
    async def run():
        calls = []
        body = {"status": "ok", "running_count": "3"}
        release = asyncio.Event()

        async def health(request):
            calls.append(request.headers.get("Authorization"))
            if body["status"] == "stall":
                await release.wait()
            return web.json_response(body)

        primary = web.Application()
        primary.router.add_get("/health", health)
        mgr = manager.BrowserManager()
        mgr.list_running = Mock(return_value=[])
        app = server.create_app(manager=mgr, api_token="test-only")
        app[DISABLE_SCHEDULER_KEY] = True
        async with TestServer(primary) as owner, TestClient(TestServer(app)) as client:
            async def check(port=None, count=0):
                response = await client.get("/system/info", headers={"Authorization": "Bearer test-only"})
                info = await response.json()
                assert info["listen_port"] == client.server.port
                assert info["split_brain_owner_port"] == port
                assert info["split_brain_running_count"] == count

            monkeypatch.setattr(server, "DEFAULT_API_PORT", owner.port)
            await check(owner.port, 3)
            mgr.list_running.return_value = [{"profile_id": "here"}]
            await check()
            mgr.list_running.return_value = []
            assert calls == [None]  # No credentials forwarded to the other listener.
            for status, count in [("busy", 3), ("ok", 0), ("ok", "bad"), ("stall", 3)]:
                body.update(status=status, running_count=count)
                try:
                    async with asyncio.timeout(1):
                        await check()
                finally:
                    if status == "stall":
                        release.set()
            monkeypatch.setattr(server, "DEFAULT_API_PORT", client.server.port)
            monkeypatch.setattr(server, "_primary_running_count", AsyncMock())
            await check()
            server._primary_running_count.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["fast", "stalled", "cancel"])
def test_delayed_wake_preserves_one_reader_and_stops_on_cancel(mode):
    async def run():
        sent = []
        woken = asyncio.Event()
        started = time.monotonic()

        async def send(cmd):
            sent.append(cmd)
            if cmd["id"] == 2:
                assert time.monotonic() - started >= 0.15
                woken.set()

        async def receive():
            if mode != "fast":
                await woken.wait()
            if mode == "cancel":
                await asyncio.Event().wait()
            return {"id": 1, "result": {"data": base64.b64encode(PNG).decode()}}

        ws = SimpleNamespace(closed=False, send_json=send, receive_json=AsyncMock(side_effect=receive))
        async with asyncio.timeout(2):
            capture = asyncio.create_task(manager.BrowserManager._capture_viewport(ws, wake=False))
            if mode == "cancel":
                await woken.wait()
                capture.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await capture
            else:
                assert await capture == PNG
        ws.receive_json.assert_awaited_once()
        assert sent[0] == {"id": 1, "method": "Page.captureScreenshot", "params": {"format": "png"}}
        assert sent[1:] == ([] if mode == "fast" else [
            {"id": 2, "method": "Page.startScreencast", "params": {"maxWidth": 1, "maxHeight": 1}},
            {"id": 3, "method": "Page.stopScreencast"},
        ])

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["frozen", "empty", "disconnect"])
def test_live_failover_and_transient_cache(tmp_fp_home, monkeypatch, failure):
    mgr = manager.BrowserManager()
    rb = _browser(mgr)
    rb.silent = True
    mgr.start = AsyncMock(side_effect=AssertionError("unexpected launch"))
    mgr._ensure_page = AsyncMock(side_effect=AssertionError("unexpected Playwright attachment"))
    visited = []
    now = [100.0]
    monkeypatch.setattr(manager, "time", SimpleNamespace(time=time.time, monotonic=lambda: now[0]))

    async def targets(request):
        return web.json_response([] if visited else [
            {"type": "page", "url": "about:blank", "webSocketDebuggerUrl": f"ws://{request.host}/ws/{i}"}
            for i in range(3)
        ])

    async def capture(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        visited.append(request.path)
        assert (await ws.receive_json())["method"] == "Page.captureScreenshot"
        if request.path == "/ws/0":
            if failure == "frozen":
                assert (await ws.receive_json())["method"] == "Page.startScreencast"
                assert (await ws.receive_json())["method"] == "Page.stopScreencast"
            elif failure == "empty":
                await ws.send_json({"id": 1, "error": {"message": "navigating"}})
        else:
            await ws.send_json({"id": 1, "result": {"data": base64.b64encode(PNG).decode()}})
        await ws.close()
        return ws

    async def run():
        cdp = web.Application()
        cdp.router.add_get("/json/list", targets)
        cdp.router.add_get("/ws/{index}", capture)
        api = server.create_app(manager=mgr, api_token="")
        api[DISABLE_SCHEDULER_KEY] = True
        mgr.stop_all = AsyncMock()
        path = "/profiles/0/screenshot-live"
        async with TestServer(cdp) as local, TestClient(TestServer(api)) as client:
            rb.cdp_port = local.port
            assert await (await client.get(path)).read() == PNG
            assert visited == ["/ws/0", "/ws/1"]
            assert (rb.last_live_png, rb.last_live_png_at) == (PNG, 100.0)
            now[0] += 15
            assert await (await client.get(path)).read() == PNG
            assert rb.last_live_png_at == 100.0
            mgr._capture_raw_cdp_viewport = AsyncMock(side_effect=TimeoutError)
            assert await mgr._capture_live_only("0") == PNG
            now[0] += 0.01
            response = await client.get(path)
            assert response.status == 409 and (await response.json())["code"] == "frame_unavailable"
            mgr._remove_running("0")
            assert (rb.last_live_png, rb.last_live_png_at) == (None, 0.0)
            _browser(mgr)
            with pytest.raises(manager.LiveScreenshotUnavailableError):
                await mgr._capture_live_only("0")
            mgr._ensure_page.assert_not_awaited()
            mgr.start.assert_not_awaited()

    asyncio.run(run())


def test_restart_does_not_leak_inflight_frame(tmp_fp_home):
    mgr = manager.BrowserManager()
    rb = _browser(mgr)
    rb.last_live_png, rb.last_live_png_at = PNG, time.monotonic()

    async def restart(*args, **kwargs):
        mgr._remove_running(rb.profile_id)
        _browser(mgr)
        return PNG

    mgr._capture_raw_cdp_viewport = restart
    with pytest.raises(ValueError, match="not running"):
        asyncio.run(mgr.screenshot_bytes(rb.profile_id, live_only=True))
    assert mgr.get_running(rb.profile_id).last_live_png is None


def test_density_bounds_renderers_without_js_heap_switches():
    args = engine.HIGH_DENSITY_CHROME_ARGS
    assert [arg for arg in args if arg.startswith("--renderer-process-limit")] == ["--renderer-process-limit=4"]
    assert not any(arg.startswith("--js-flags") for arg in args)


@pytest.mark.parametrize(("dwm", "pressure", "rss", "rescue"), [
    (749.99, "normal", 1799.99, False),
    (0, "elevated", 80, False),
    (750, "normal", 80, True),
    (0, "critical", 80, True),
    (0, "normal", 1800, True),
])
def test_governor_emergencies_with_automatic_trim_off(tmp_fp_home, monkeypatch, dwm, pressure, rss, rescue):
    mgr = manager.BrowserManager()
    mgr.settings.update(auto_memory_trim=False, high_density_mode=False, min_free_commit_mb=0)
    focused, big, *others = [_browser(mgr, i) for i in range(4)]
    now = [time.monotonic()]

    def stats(roots):
        return {
            pid: dict(alive=True, pids=[pid, pid + 1], proc_count=2,
                      rss_mb=3000 if pid == focused.process.pid else rss if pid == big.process.pid else 80,
                      commit_mb=400 if pid == big.process.pid and rss < 1800 else 100)
            for pid in roots
        }

    async def one_tick(delay):
        now[0] += 4
        mgr._governor_task = None  # finish this pass and exit before the next sleep

    async def run():
        mgr._governor_task = asyncio.current_task()
        await mgr._memory_governor()

    monkeypatch.setattr(manager, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(manager, "time", SimpleNamespace(time=time.time, monotonic=lambda: now[0]))
    monkeypatch.setattr(asyncio, "sleep", one_tick)
    monkeypatch.setattr(manager, "watch_foreground", lambda callback: nullcontext())
    monkeypatch.setattr(manager, "get_foreground_pid", lambda: focused.process.pid + 1)
    monkeypatch.setattr(manager, "get_multi_process_tree_stats", stats)
    monkeypatch.setattr(manager, "get_dwm_commit_mb", lambda: dwm)
    monkeypatch.setattr(manager, "get_system_memory_status", lambda: {"pressure": pressure})
    monkeypatch.setattr(manager, "set_process_tree_eco_qos", Mock(return_value=1))
    monkeypatch.setattr(manager, "count_unminimized_browser_windows", lambda pid: 1)
    minimize = Mock(return_value=1)
    trim = Mock(return_value=dict(trimmed_pids=1, before_ws_mb=80, after_ws_mb=40, freed_ws_mb=40))
    monkeypatch.setattr(manager, "minimize_browser_window_noactive", minimize)
    monkeypatch.setattr(manager, "trim_process_tree_memory", trim)
    mgr._purge_browser_v8_commit = AsyncMock()
    asyncio.run(run())
    assert focused.foreground
    assert not mgr.settings.get("auto_memory_trim")
    if rescue:
        assert [c.args[0] for c in trim.call_args_list] == [b.process.pid for b in (big, *others)]
        assert all(not c.kwargs["include_foreground"] for c in trim.call_args_list)
        mgr._purge_browser_v8_commit.assert_awaited_once_with(big)
        minimize.assert_called_once_with(big.process.pid)
    else:
        trim.assert_not_called()
        mgr._purge_browser_v8_commit.assert_not_awaited()
        minimize.assert_not_called()
