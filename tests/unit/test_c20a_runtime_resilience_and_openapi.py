"""C20A: isolated runtime, browser action and local API regression tests."""

from __future__ import annotations

import asyncio
import io
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import __version__, manager, server
from fpbrowser.routes_sync_rpa import DISABLE_SCHEDULER_KEY


@pytest.fixture
def mgr(tmp_fp_home, monkeypatch):
    monkeypatch.delenv("FPB_DWM_GUARD_MB", raising=False)
    monkeypatch.delenv("FPB_DISABLE_SCREENCAST_WAKE", raising=False)
    return manager.BrowserManager()


def _client(mgr, token=""):
    app = server.create_app(manager=mgr, api_token=token)
    app[DISABLE_SCHEDULER_KEY] = True
    return TestClient(TestServer(app))


def _running(mgr, profile=None):
    profile = profile or mgr.store.create("fixture", geoip=False)
    proc = Mock(pid=810001, stderr=None, poll=Mock(return_value=None))
    rb = manager.RunningBrowser(profile.id, profile, proc, 19001, mgr.store.user_data_dir(profile.id))
    mgr._running[profile.id] = rb
    mgr.stop_all = AsyncMock()  # Never contact a dummy PID or port.
    return rb


def _plan(*args):
    return SimpleNamespace(binary=sys.executable, args=list(args), kernel_id="test",
                           timezone=None, locale=None, webrtc_ip=None, proxy=None)


def test_real_stderr_pipe_drains_while_child_is_alive(mgr, monkeypatch):
    profile = mgr.store.create(geoip=False)
    mgr.settings.set("min_free_commit_mb", 0)
    # A partial final block must become visible without waiting for EOF.
    child = (
        "import sys,time; "
        "sys.stderr.buffer.write(b'x' * (512 * 1024) + b'last line'); "
        "sys.stderr.buffer.flush(); time.sleep(20)"
    )
    monkeypatch.setattr(manager, "build_launch_args", Mock(return_value=_plan("-c", child)))
    mgr._wait_for_cdp = AsyncMock(return_value={"Browser": "fixture"})
    mgr._memory_governor = AsyncMock()

    async def run():
        await mgr.start(profile.id, headless=True)
        rb = mgr.get_running(profile.id)

        async def stop_child(pid, root_pid, **kwargs):
            assert root_pid == rb.process.pid
            rb.process.terminate()
            await asyncio.to_thread(rb.process.wait, timeout=5)
            mgr.process_guard.release_profile(pid)
            return {}

        mgr.process_guard.stop_profile_tree = stop_child
        try:
            async with asyncio.timeout(5):
                while not rb.stderr_tail().endswith("last line"):
                    await asyncio.sleep(0.01)
            assert rb.is_alive()
            assert rb.stderr_tail(9) == "last line"
            assert len(rb.stderr_tail()) == 500
            assert 3000 <= len(rb.stderr_tail(10000)) <= 4096
            assert rb._stderr_thread.daemon and rb._stderr_thread.name == f"fpb-stderr-{profile.id}"
        finally:
            await mgr.stop(profile.id)
        assert rb.process.stderr.closed

    asyncio.run(run())


@pytest.mark.parametrize("ready", [True, False])
def test_singletons_and_one_fast_exit_retry(mgr, monkeypatch, ready):
    profile = mgr.store.create(geoip=False)
    mgr.settings.set("min_free_commit_mb", 0)
    directory = mgr.store.user_data_dir(profile.id)
    locks = [directory / name for name in ("SingletonLock", "SingletonCookie", "SingletonSocket")]
    for lock in locks:
        lock.touch()
    first = Mock(pid=810002, poll=Mock(return_value=1), stderr=Mock())
    second = Mock(pid=810003, poll=Mock(return_value=None if ready else 1), stderr=io.BytesIO(b"startup failure"))
    mgr._allocate_port = Mock(side_effect=[21010, 21011])
    mgr._memory_governor = AsyncMock()
    commands = []

    def plan(profile, *, cdp_port, closed_loopback_ports, **kwargs):
        assert cdp_port in closed_loopback_ports
        return _plan(f"--remote-debugging-port={cdp_port}")

    def spawn(cmd, **kwargs):
        assert mgr.process_guard.get_state(profile.id) == "starting"
        assert not any(lock.exists() for lock in locks)
        commands.append(cmd[-1])
        if len(commands) == 1:
            locks[0].touch()
            return first
        first.stderr.close.assert_called_once()
        return second

    original_wait = mgr._wait_for_cdp

    async def wait(port, timeout, proc):
        if ready and proc is second:
            return {"Browser": "ready"}
        async with asyncio.timeout(1):
            return await original_wait(port, timeout, proc=proc)

    mgr._wait_for_cdp = wait
    monkeypatch.setattr(manager, "build_launch_args", plan)
    monkeypatch.setattr(manager.subprocess, "Popen", spawn)

    async def run():
        if ready:
            result = await mgr.start(profile.id, headless=True)
            assert result["cdp_port"] == 21011
            second.poll.return_value = 0
            assert not mgr.get_running(profile.id)
            await mgr.stop(profile.id)
        else:
            async with _client(mgr) as client:
                resp = await client.post(f"/profiles/{profile.id}/start", json={"headless": True})
                assert resp.status == 503
                error = await resp.json()
                assert error["code"] == "browser_start_failed" and error["error"].endswith("startup failure")
        assert second.stderr.closed and not mgr._pending_spawns
        assert mgr.process_guard.get_state(profile.id) == "idle"
        assert commands == ["--remote-debugging-port=21010", "--remote-debugging-port=21011"]

    asyncio.run(run())


def test_settings_and_adaptive_guard(mgr, monkeypatch):
    assert mgr._effective_dwm_guard_mb() == 900
    assert mgr.settings.get("screencast_wake_enabled") is True
    for value in (True, False, 899, 16385, 900.0, "1000.2", None):
        with pytest.raises(ValueError):
            mgr.settings.set("dwm_guard_mb", value)
    for val in ("900", 16384, "1500"):
        assert mgr.settings.set("dwm_guard_mb", val)["dwm_guard_mb"] == int(val)
    assert mgr.settings.set("screencast_wake_enabled", "off")["screencast_wake_enabled"] is False
    for value in ("bad", "499", "inf", "nan"):
        monkeypatch.setenv("FPB_DWM_GUARD_MB", value)
        assert mgr._effective_dwm_guard_mb() == 1500
    monkeypatch.setenv("FPB_DWM_GUARD_MB", "1250.5")
    assert mgr._effective_dwm_guard_mb() == 1250.5
    monkeypatch.delenv("FPB_DWM_GUARD_MB")
    monkeypatch.setattr(manager, "get_system_memory_status", lambda: {"commit_avail_mb": 12000})
    monkeypatch.setattr(manager, "get_dwm_commit_mb", Mock(side_effect=[1850, 1050, 1300, 1500, 2500]))
    # Zero managed headed windows: host OS idle DWM baseline alone never blocks the first launch.
    asyncio.run(mgr._check_launch_memory())
    _running(mgr)
    mgr._manage_memory = AsyncMock()
    asyncio.run(mgr._check_launch_memory())
    mgr._manage_memory.assert_not_awaited()
    with pytest.raises(RuntimeError, match="1500 MB"):
        asyncio.run(mgr._check_launch_memory())
    asyncio.run(mgr._check_launch_memory(headless=True))
    mgr._manage_memory.assert_awaited_once_with(automatic=True)


def test_scaled_governor_emergency(mgr, monkeypatch):
    mgr.settings.update(auto_memory_trim=False, dwm_guard_mb=1800)
    monkeypatch.setattr(manager, "get_system_memory_status", lambda: {"pressure": "normal"})
    monkeypatch.setattr(manager, "get_dwm_commit_mb", Mock(side_effect=[1499, 1500]))
    mgr._relieve_background_memory = AsyncMock()
    asyncio.run(mgr._manage_memory(automatic=True, emergency_guard=True))
    mgr._relieve_background_memory.assert_not_awaited()
    asyncio.run(mgr._manage_memory(automatic=True, emergency_guard=True))
    assert mgr._relieve_background_memory.await_args.kwargs["dwm_emergency"] == 1500


def test_wake_suppression_for_settings_clients_and_late_actions(mgr, monkeypatch):
    rb = _running(mgr)
    sent = []

    async def discover(request):
        return web.json_response([{"type": "page", "url": "about:blank",
                                   "webSocketDebuggerUrl": f"ws://{request.host}/devtools/page/fixture"}])

    async def capture(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        sent.append((await ws.receive_json())["method"])
        if not rb._hidden_after_show:
            rb.active_actions += 1  # Started while the delayed wake timer was pending.
            await asyncio.sleep(0.24)
        await ws.send_json({"id": 1, "result": {"data": "YWJj"}})
        async for msg in ws:
            sent.append(msg.json()["method"])
        return ws

    async def run():
        app = web.Application()
        app.router.add_get("/json/list", discover)
        app.router.add_get("/devtools/page/fixture", capture)
        async with TestServer(app) as upstream:
            rb.cdp_port = upstream.port
            rb._hidden_after_show = True
            for guard in ("setting", "env", "action", "client", "late"):
                mgr.settings.set("screencast_wake_enabled", guard != "setting")
                monkeypatch.setenv("FPB_DISABLE_SCREENCAST_WAKE", "1" if guard == "env" else "0")
                rb.active_actions = int(guard == "action")
                rb.active_cdp_clients = int(guard == "client")
                rb._hidden_after_show = guard != "late"
                assert await mgr._capture_raw_cdp_viewport(rb) == b"abc"
                assert sent == ["Page.captureScreenshot"]
                sent.clear()

    asyncio.run(run())


def test_external_cdp_connection_is_counted_until_disconnect(mgr):
    rb = _running(mgr)

    async def echo(request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for msg in ws:
            await ws.send_str(msg.data)
        return ws

    async def run():
        app = web.Application()
        app.router.add_get("/devtools/page/test", echo)
        async with TestServer(app) as upstream, _client(mgr) as client:
            rb.cdp_port = upstream.port
            async with client.ws_connect(f"/cdp/{rb.profile_id}/devtools/page/test") as ws:
                await ws.send_str("ok")
                assert await ws.receive_str() == "ok"
                assert rb.active_cdp_clients == 1
            async with asyncio.timeout(2):
                while rb.active_cdp_clients:
                    await asyncio.sleep(0.01)

    asyncio.run(run())


def test_navigation_title_and_snapshot_retry(mgr):
    rb = _running(mgr)
    page = AsyncMock(url="about:blank")
    page.goto.return_value = SimpleNamespace(status=200)
    page.title.side_effect = RuntimeError("Execution context was destroyed")
    page.evaluate.side_effect = RuntimeError("Cannot find context with specified id")
    new_page = AsyncMock()
    new_page.evaluate.return_value = {"title": "ready"}
    mgr._ensure_page = AsyncMock(side_effect=[(rb, None, page)] * 3 + [(rb, None, new_page)])

    async def run():
        assert (await mgr.click(rb.profile_id, selector="button"))["title"] == ""
        assert (await mgr.goto(rb.profile_id, page.url))["title"] == ""
        assert await mgr.snapshot(rb.profile_id) == {"title": "ready"}
        page.click.assert_awaited_once()
        page.goto.assert_awaited_once()
        page.evaluate.assert_awaited_once()
        new_page.evaluate.assert_awaited_once_with(*page.evaluate.await_args.args)
        assert rb.active_actions == 0

    asyncio.run(run())


def test_closed_title_does_not_repeat_click_or_leave_a_stale_handle(mgr):
    rb = _running(mgr)
    page = AsyncMock(url="about:blank")
    page.title.side_effect = RuntimeError("Target page, context or browser has been closed")
    browser = rb.pw_browser = AsyncMock()
    mgr._ensure_page = AsyncMock(return_value=(rb, None, page))
    result = asyncio.run(mgr.click(rb.profile_id, selector="button"))
    assert result["title"] == "" and rb.pw_browser is None
    page.click.assert_awaited_once()
    browser.close.assert_awaited_once()


def test_action_errors_detach_and_release_counters(mgr):
    rb = _running(mgr)
    page = AsyncMock(url="about:blank")
    mgr._ensure_page = AsyncMock(return_value=(rb, None, page))
    mgr._detach_playwright = AsyncMock()
    target_closed = type("TargetClosedError", (Exception,), {})
    playwright_timeout = type("TimeoutError", (Exception,), {})

    async def run():
        path = f"/profiles/{rb.profile_id}/action"
        async with _client(mgr) as client:
            for exc, status, code in [
                (TimeoutError("deadline"), 408, "action_timeout"),
                (playwright_timeout("slow"), 408, "action_timeout"),
                (target_closed("closed"), 409, "target_closed"),
                (RuntimeError("Target page, context or browser has been closed"), 409, "target_closed"),
            ]:
                page.click.side_effect = exc
                resp = await client.post(path, json={"action": "click", "selector": "button"})
                assert resp.status == status and await resp.json() == {"error": str(exc), "code": code}
                assert rb.active_actions == 0
            assert mgr._detach_playwright.await_count == 2
            page.evaluate.side_effect = RuntimeError("navigating")
            resp = await client.post(path, json={"action": "snapshot"})
            assert resp.status == 409 and page.evaluate.await_count == 2
        started = asyncio.Event()

        async def block(*args, **kwargs):
            started.set()
            await asyncio.Event().wait()

        page.wait_for_selector.side_effect = block
        task = asyncio.create_task(mgr.wait_for(rb.profile_id, "button"))
        await asyncio.wait_for(started.wait(), 1)
        assert rb.active_actions == 1
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert rb.active_actions == 0

    asyncio.run(run())


def test_concurrent_actions_are_counted_independently(mgr):
    rb = _running(mgr)
    page = AsyncMock()
    mgr._ensure_page = AsyncMock(return_value=(rb, None, page))

    async def run():
        entered = asyncio.Event()
        release = asyncio.Event()

        async def evaluate(expression):
            entered.set()
            await release.wait()

        async def press(key):
            assert rb.active_actions == 2

        page.evaluate.side_effect = evaluate
        page.keyboard.press.side_effect = press
        task = asyncio.create_task(mgr.evaluate(rb.profile_id, "document.title"))
        await asyncio.wait_for(entered.wait(), 1)
        await mgr.press_key(rb.profile_id, "Tab")
        assert rb.active_actions == 1
        release.set()
        await task
        assert rb.active_actions == 0

    asyncio.run(run())


def test_openapi_auth_settings_and_fast_status(mgr):
    profile = mgr.store.create("unique name", geoip=False)
    mgr.store.create("ambiguous")
    mgr.store.create("ambiguous")
    mgr.store.soft_delete(mgr.store.create("unique name").id)
    mgr.list_running = Mock(side_effect=AssertionError("status must not collect process telemetry"))

    async def run():
        token = "fixture"
        async with _client(mgr, token=token) as client:
            assert (await client.get("/openapi.json")).status == 401
            resp = await client.get("/openapi.json", headers={"Authorization": f"Bearer {token}"})
            doc = await resp.json()
            assert doc["openapi"] == "3.1.0"
            assert doc["info"] == {"title": "FPBrowser Local API", "version": __version__}
            paths = doc["paths"]
            assert "post" in paths["/proxies/batch-delete"]
            assert paths["/profiles/{id}/status"]["get"]["summary"]
            assert [p["name"] for p in paths["/cdp/{id}/devtools/{path}"]["get"]["parameters"]] == ["id", "path"]
            for methods in paths.values():
                for operation in methods.values():
                    assert operation["responses"] and all(p["required"] for p in operation["parameters"])
        async with _client(mgr) as client:
            for body in ({"dwm_guard_mb": 899}, {"dwm_guard_mb": 900.0}, {"dwm_guard_mb": True},
                         {"dwm_guard_mb": 16385}, {"screencast_wake_enabled": "maybe"}):
                assert (await client.patch("/settings", json=body)).status == 400
            resp = await client.patch("/settings", json={"dwm_guard_mb": "1200", "screencast_wake_enabled": False})
            assert resp.status == 200 and mgr.settings.get("dwm_guard_mb") == 1200
            for token in (profile.id, "unique%20name", f"%23{profile.seq_no}", str(profile.seq_no)):
                resp = await client.get(f"/profiles/{token}/status")
                result = await resp.json()
                assert result["profile_id"] == profile.id and not result["running"] and result["runtime"] is None
            for token in ("missing", "ambiguous"):
                assert (await client.get(f"/profiles/{token}/status")).status == 404
            mgr.store.create(str(profile.seq_no))
            assert (await client.get(f"/profiles/{profile.seq_no}/status")).status == 404
            rb = _running(mgr, profile)
            result = await (await client.get(f"/profiles/{profile.id}/status")).json()
            assert result["running"] and result["runtime"]["pid"] == rb.process.pid

    asyncio.run(run())


def test_batch_rollback_preserves_all_bindings_on_write_error(mgr, monkeypatch):
    px = mgr.proxies.create(host="127.0.0.1")
    profile = mgr.store.create("stopped", proxy_id=px.id)
    purity = {px.id: {"tier": "dead"}}
    mgr.settings.set("proxy_purity_map", purity)
    monkeypatch.setattr(mgr.settings, "set", Mock(side_effect=ValueError("write failed")))

    async def run():
        async with _client(mgr) as client:
            resp = await client.post("/proxies/batch-delete", json={"tiers": ["dead"]})
            assert resp.status == 400 and (await resp.json())["error"] == "write failed"
            assert mgr.proxies.get(px.id) and mgr.store.get(profile.id).proxy_id == px.id
            assert mgr.settings.get("proxy_purity_map") == purity

    asyncio.run(run())


def test_batch_delete_skips_running_unbinds_and_prunes(mgr, monkeypatch):
    ids = ["in-use", "dead", "flagged", "explicit", "keep"]
    for key in ids:
        mgr.proxies.create(proxy_id=key, host="127.0.0.1")
    mgr.proxies.record_check("dead", {"ok": False})
    mgr.settings.set("proxy_purity_map", {
        "in-use": {"tier": "dead"}, "flagged": {"tier": "flagged_proxy"}, "keep": {"tier": "clean_isp"},
    })
    _running(mgr, mgr.store.create("running", proxy_id="in-use"))
    monkeypatch.setattr(manager, "get_multi_process_tree_stats", lambda roots: {})
    shared = mgr.store.create("shared", proxy_id="in-use")
    stopped = mgr.store.create("stopped", proxy_id="dead")
    recycled = mgr.store.create("recycled", proxy_id="flagged")
    mgr.store.soft_delete(recycled.id)
    keep = mgr.store.create("keep", proxy_id="keep")

    async def run():
        async with _client(mgr) as client:
            route = "/proxies/batch-delete"
            for bad in ({}, {"proxy_ids": []}, {"proxy_ids": [1]}, {"tiers": "dead"}, {"tiers": [None]},
                        {"tiers": ["dead"], "unbind_stopped_profiles": 1}):
                assert (await client.post(route, json=bad)).status == 400
            resp = await client.post(route, json={
                "proxy_ids": ["explicit", "explicit", "unknown", "flagged"], "tiers": ["dead", "flagged_proxy"],
            })
            data = await resp.json()
            assert data["ok"] and data["deleted_count"] == 3 and data["unbound_profiles"] == 2
            assert set(data["deleted"]) == {"explicit", "flagged", "dead"}
            assert data["skipped_running"] == ["in-use"]
            assert mgr.store.get(shared.id).proxy_id == "in-use"
            assert mgr.store.get(stopped.id).proxy_id is None
            assert mgr.store.get(recycled.id, include_deleted=True).proxy_id is None
            assert set(mgr.settings.get("proxy_purity_map")) == {"keep", "in-use"}
            assert {item.id for item in mgr.proxies.list()} == {"keep", "in-use"}
            resp = await client.post(route, json={"proxy_ids": ["keep"], "unbind_stopped_profiles": False})
            assert (await resp.json())["unbound_profiles"] == 0
            assert mgr.store.get(keep.id).proxy_id == "keep"

    asyncio.run(run())
