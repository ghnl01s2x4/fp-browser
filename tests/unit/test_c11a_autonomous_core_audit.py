"""Offline runtime regressions. No personal profiles or external services."""

import asyncio
import json
import os
import sys
import threading
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
import yaml

from fpbrowser import engine, manager, process_guard, proxy_service, syncer
from fpbrowser import workflow_recorder as studio
from fpbrowser.clash import ClashManager
from fpbrowser.profiles import BrowserProfile
from fpbrowser.rpa import RPAEngine, RPAStore
from fpbrowser.window_layout import compute_layout_rects


def _dead_browser(mgr):
    profile = mgr.store.create(name="local", geoip=False)
    pid = profile.id
    directory = mgr.store.user_data_dir(pid)
    proc = Mock(pid=900001, stderr=Mock(), poll=Mock(return_value=0))
    mgr.process_guard.acquire_start(pid, directory)
    mgr.process_guard.mark_running(pid, proc.pid)
    rb = manager.RunningBrowser(pid, profile, proc, 19400, directory,
                                relay=SimpleNamespace(close=AsyncMock()),
                                pw_manager=SimpleNamespace(stop=AsyncMock()),
                                pw_browser=SimpleNamespace(close=AsyncMock()))
    mgr._running[pid] = rb
    return rb


@pytest.mark.parametrize("via", ["get", "list", "stop_all", "governor"])
def test_external_exit_releases_owned_resources(tmp_fp_home, via):
    async def run():
        mgr = manager.BrowserManager()
        rb = _dead_browser(mgr)
        pw, driver = rb.pw_browser, rb.pw_manager
        mgr.syncer = SimpleNamespace(detach_profile=AsyncMock())
        mgr.clash.release_for_profile = AsyncMock()
        mgr.process_guard.stop_profile_tree = AsyncMock(return_value={})
        try:
            if via == "get":
                assert mgr.get_running(rb.profile_id) is None
            elif via == "list":
                assert mgr.list_running() == []
            elif via == "governor":
                mgr._governor_task = asyncio.create_task(mgr._memory_governor())
                async with asyncio.timeout(2):
                    while not mgr.clash.release_for_profile.await_count:
                        await asyncio.sleep(0.02)
            await mgr.stop_all()
            mgr.process_guard.stop_profile_tree.assert_not_awaited()
            mgr.syncer.detach_profile.assert_awaited_once_with(rb.profile_id)
            mgr.clash.release_for_profile.assert_awaited_once_with(rb.profile_id)
            rb.relay.close.assert_awaited_once()
            rb.process.stderr.close.assert_called_once()
            pw.close.assert_awaited_once()
            driver.stop.assert_awaited_once()
            assert mgr.process_guard.get_state(rb.profile_id) == "idle"
            assert not (rb.user_data_dir / "profile.lock").exists()
        finally:
            await mgr.stop_all()
            mgr.process_guard.release_profile(rb.profile_id)

    asyncio.run(run())


def test_immediate_restart_waits_for_old_listener(tmp_fp_home, monkeypatch):
    async def run():
        mgr = manager.BrowserManager(binary_override=sys.executable)
        rb = _dead_browser(mgr)
        order = []

        async def release(pid):
            await asyncio.sleep(0.02)
            order.append(("released", pid))

        def spawn(*args, **kwargs):
            order.append(("spawn", rb.profile_id))
            raise OSError("fixture spawn")

        mgr.clash.release_for_profile = release
        mgr._check_launch_memory = AsyncMock()
        monkeypatch.setattr(manager.subprocess, "Popen", spawn)
        with pytest.raises(OSError, match="fixture spawn"):
            await mgr.start(rb.profile_id)
        assert order == [("released", rb.profile_id), ("spawn", rb.profile_id)]
        assert mgr.process_guard.get_state(rb.profile_id) == "idle"

    asyncio.run(run())


def test_shutdown_waits_for_launch_not_yet_published(tmp_fp_home, monkeypatch):
    async def run():
        mgr = manager.BrowserManager(binary_override=sys.executable)
        pid = mgr.store.create(geoip=False).id
        launched, ready = asyncio.Event(), asyncio.Event()
        proc = Mock(pid=900003, stderr=None, poll=Mock(return_value=None))

        async def wait_for_cdp(*args, **kwargs):
            launched.set()
            await ready.wait()
            return {"Browser": "fixture"}

        async def stop(*args, **kwargs):
            proc.poll.return_value = 0
            mgr.process_guard.release_profile(pid)
            return {}

        monkeypatch.setattr(manager.subprocess, "Popen", Mock(return_value=proc))
        mgr._check_launch_memory = AsyncMock()
        mgr._wait_for_cdp = wait_for_cdp
        mgr.process_guard.stop_profile_tree = stop
        launch = asyncio.create_task(mgr.start(pid))
        try:
            await asyncio.wait_for(launched.wait(), timeout=3)
            asyncio.get_running_loop().call_soon(ready.set)
            await mgr.stop_all()
            await launch
            assert mgr.get_running(pid) is None
            assert mgr.process_guard.get_state(pid) == "idle"
        finally:
            ready.set()
            await launch
            await mgr.stop_all()

    asyncio.run(run())


def test_lock_metadata_failure_closes_fd(tmp_path, monkeypatch):
    lock = process_guard.ProfileFileLock(tmp_path)
    opened = []

    def full():
        opened.append(lock._fd)
        raise OSError("disk full")

    monkeypatch.setattr(lock, "_write_meta", full)
    with pytest.raises(OSError, match="disk full"):
        lock.acquire()
    try:
        with pytest.raises(OSError):
            os.fstat(opened[0])
    finally:
        try:
            os.close(opened[0])
        except OSError:
            pass
    with process_guard.ProfileFileLock(tmp_path):
        pass


def test_stopping_still_closes_when_lock_update_fails(tmp_path, monkeypatch):
    guard = process_guard.ProfileProcessGuard()
    lock = guard.acquire_start("local", tmp_path)
    guard.mark_running("local", 900002)
    monkeypatch.setattr(lock, "_write_meta", Mock(side_effect=OSError("disk full")))
    close = AsyncMock()
    monkeypatch.setattr(process_guard, "async_kill_process_tree", AsyncMock(return_value={"ok": True}))
    try:
        asyncio.run(guard.stop_profile_tree("local", graceful_close=close))
        close.assert_awaited_once()
        assert guard.get_state("local") == "idle"
        assert not lock.is_acquired
    finally:
        guard.release_profile("local")


def test_subscription_scoped_duplicate_matches_runtime_yaml(tmp_path):
    mgr = ClashManager(clash_dir=tmp_path)
    label = "🌐 [East]+ (test) #1"
    for sid, port in (("first", 1080), ("second", 1081)):
        node = dict(name=label, type="socks5", server="127.0.0.1", port=port)
        nodes = [node] if sid == "first" else [dict(node, name=label + " backup", port=1082), node]
        mgr.store.add_or_update(sid, sub_id=sid, yaml_content=yaml.safe_dump({"proxies": nodes}))
    mgr._ctrl_port = 24001
    cfg = yaml.safe_load(mgr._write_runtime_config().read_text(encoding="utf-8"))
    ports = {p["name"]: p["port"] for p in cfg["proxies"]}
    assert len(ports) == 3
    assert ports[mgr._select_node(clash_node=label, clash_sub="second")] == 1081
    assert ports[mgr._select_node(clash_filter="East.*#1$", clash_sub="second")] == 1081
    assert ports[mgr.list_nodes(sub_id="first")[0]["name"]] == 1080


def test_cancel_after_mihomo_reload_restores_runtime_and_memory(tmp_path, monkeypatch):
    async def run():
        mgr = ClashManager(clash_dir=tmp_path)
        snapshots = []

        async def sync():
            snapshots.append(list(mgr._bindings))

        mgr.ensure_running_and_sync = sync
        mgr.is_running = lambda: True
        # Interrupt the readiness check after the first config was accepted.
        monkeypatch.setattr(asyncio, "open_connection", AsyncMock(side_effect=asyncio.CancelledError))
        monkeypatch.setattr("fpbrowser.clash.socket.create_connection", Mock(side_effect=asyncio.CancelledError))
        with pytest.raises(asyncio.CancelledError):
            await mgr.allocate_for_profile("local", clash_node="DIRECT")
        assert not mgr._bindings
        assert snapshots == [["local"], []]

    asyncio.run(run())


def test_geoip_miss_does_not_repeat_the_exit_probe(tmp_fp_home, monkeypatch):
    profile = BrowserProfile(id="local", name="local", proxy="http://127.0.0.1:1",
                             geoip=True, webrtc_ip="auto", timezone="UTC")
    lookup = Mock(return_value=(None, None, None))
    duplicate = Mock(return_value=None)
    monkeypatch.setattr(engine, "resolve_geo_with_ip", lookup)
    monkeypatch.setattr(engine, "resolve_exit_ip", duplicate)
    plan = engine.build_launch_args(profile, binary_override=sys.executable)
    assert plan.timezone == "UTC" and plan.webrtc_ip is None
    lookup.assert_called_once()
    duplicate.assert_not_called()


def test_launch_does_not_wait_for_stalled_geoip_database(tmp_fp_home, monkeypatch):
    profile = BrowserProfile(id="local", name="local", geoip=True, locale="en-GB")
    gate = threading.Event()

    def stalled(*args, **kwargs):
        gate.wait(1)
        return None, None, None

    monkeypatch.setattr(engine, "_LAUNCH_LOOKUP_TIMEOUT", 0.04, raising=False)
    monkeypatch.setattr(engine, "resolve_geo_with_ip", stalled)
    try:
        start = time.monotonic()
        plan = engine.build_launch_args(profile, binary_override=sys.executable)
        assert time.monotonic() - start < 0.7
        assert plan.locale == "en-GB"
    finally:
        gate.set()


def test_proxy_check_deadline_closes_relay(tmp_fp_home, monkeypatch):
    async def run():
        gate = threading.Event()
        relay = SimpleNamespace(start=AsyncMock(return_value="http://127.0.0.1:3"), close=AsyncMock())
        monkeypatch.setattr(proxy_service.proxy_relay, "ProxyRelay", Mock(return_value=relay))
        monkeypatch.setattr(proxy_service.proxy_relay.Upstream, "probe", AsyncMock(return_value=None))

        def stalled(*args, **kwargs):
            gate.wait(1)
            return None, None, "192.0.2.1"

        monkeypatch.setattr(proxy_service, "resolve_geo_with_ip", stalled)
        try:
            result = await proxy_service.async_check_proxy_connectivity("http://192.0.2.1:8080", timeout=0.05)
            assert not result["ok"] and result["error"] and result["latency_ms"] < 700
            relay.close.assert_awaited_once()
        finally:
            gate.set()

    asyncio.run(run())


def test_immediate_rpa_cancellation_settles_each_profile(tmp_db_path):
    async def run():
        store = RPAStore(tmp_db_path, seed_templates=False)
        runner = RPAEngine(None, store)
        wf = store.create_workflow("cancel", [{"type": "wait", "ms": 5000}])
        run = await runner.start_run(wf["id"], ["one", "two"], concurrency=1)
        final = await runner.cancel_run(run["id"])
        assert final == store.get_run(run["id"])
        assert final["status"] == "cancelled" and final["finished_at"]
        assert {r["status"] for r in final["results"].values()} == {"cancelled"}

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["grid", "vertical", "horizontal", "cascade"])
def test_dense_layout_stays_inside_negative_monitor(mode):
    area = (-1366, -40, 1366, 728)
    rects = compute_layout_rects(60, area, mode=mode, gap_x=8, gap_y=10)
    assert len(rects) == 60
    assert all(-1366 <= x <= -w and -40 <= y <= 688 - h for x, y, w, h in rects)
    if mode == "grid":
        assert min(w for _, _, w, _ in rects) >= 500
        assert len(set(rects)) == len(rects)
    if mode == "cascade":
        large = compute_layout_rects(2, area, mode=mode, cell_w=1900, cell_h=1200)
        assert large[0] == area


class _Session:
    def __init__(self, *args):
        self.connected = True
        self.events = {}
        self.viewport = (800, 600)
        self.inputs = []
        self.close = AsyncMock()

    def on_event(self, method, cb):
        self.events[method] = cb

    async def connect(self):
        pass

    async def send(self, method, params=None):
        if method.startswith("Input."):
            self.inputs.append(params)
        if method == "Runtime.evaluate":
            return {"result": {"value": dict(zip(("w", "h"), self.viewport))}}
        return {}

    async def evaluate(self, expr):
        return True

    async def cleanup(self, *args):
        pass


def test_sync_refreshes_after_navigation_and_skips_zero_viewport():
    async def run():
        sessions = {"master": _Session(), "follower": _Session()}

        async def connect(pid):
            return sessions[pid]

        service = syncer.WindowSyncer(None, session_factory=connect)
        await service.start("master", ["follower"])
        follower = sessions["follower"]
        event = {"type": "mousedown", "rx": 0.5, "ry": 0.25}
        try:
            follower.viewport = (0, 0)
            follower.events["Page.frameNavigated"]({"frame": {"id": "main"}})
            assert await service.dispatch_event(event) == {"dispatched": 0, "dropped": 1}
            assert not follower.inputs
            follower.viewport = (1200, 720)
            assert (await service.dispatch_event(event))["dispatched"] == 1
            assert (follower.inputs[0]["x"], follower.inputs[0]["y"]) == (600, 180)
        finally:
            await service.stop()

    asyncio.run(run())


def test_follower_eof_detaches_only_its_own_session():
    async def run():
        end = asyncio.Event()
        follower = syncer.WebSocketCDPSession("ws://localhost")
        follower._ws = SimpleNamespace(close=AsyncMock())
        follower._recv_task = asyncio.create_task(end.wait())
        follower.send = AsyncMock(return_value={})
        sessions = {"master": _Session(), "closing": follower, "staying": _Session()}

        async def connect(pid):
            return sessions[pid]

        service = syncer.WindowSyncer(None, session_factory=connect)
        await service.start("master", ["closing", "staying"])
        try:
            follower._closed = True
            end.set()
            await follower._recv_task
            async with asyncio.timeout(1):
                while "closing" in service.status()["slave_ids"]:
                    await asyncio.sleep(0.01)
            assert service.status()["connected_slaves"] == ["staying"]
            assert service.status()["running"]
        finally:
            await service.stop()

    asyncio.run(run())


@pytest.mark.parametrize("start_url,include", [
    ("https://docs.invalid/guide", True),
    ("https://docs.invalid/#/help", True),
    ("about:blank", False),
    ("https://docs.invalid/?private=example", False),
    ("https://docs.invalid/#private=example", False),
])
def test_preloaded_recording_uses_interacted_tab_only(monkeypatch, start_url, include):
    async def run():
        recorder = studio.WorkflowMacroRecorder()
        pages = [_Session(), _Session()]
        monkeypatch.setattr(studio, "_Page", Mock(side_effect=pages))
        targets = [("one", "ws://localhost/one", "https://other.invalid/"),
                   ("two", "ws://localhost/two", start_url)]
        monkeypatch.setattr(studio, "_all_page_targets", AsyncMock(return_value=targets))
        await recorder.start_recording("http://localhost", profile_id="demo")
        pages[1].events["Runtime.bindingCalled"]({
            "name": studio._BINDING, "payload": json.dumps({"type": "click", "selector": "#help"}),
        })
        assert recorder.status()["step_count"] == 1
        result = await recorder.stop_recording()
        if not include:
            assert result["step_count"] == 1
        else:
            assert result["step_count"] == 2
            assert result["steps"][0]["url"] == start_url
        assert result["steps"][-1]["selector"] == "#help"

    asyncio.run(run())


def test_select_change_does_not_reopen_the_picker():
    click = {"type": "click", "tag": "select", "selector": "#color"}
    change = {"type": "type", "tag": "select", "selector": "#color", "text": "blue"}
    assert studio.normalize_recorded_steps([click, change]) == [change]


def test_same_document_navigation_filters_subframes_and_prunes_closed_tabs(monkeypatch):
    async def run():
        recorder = studio.WorkflowMacroRecorder()
        first, second = _Session(), _Session()
        monkeypatch.setattr(studio, "_Page", Mock(side_effect=[first, second]))
        targets = [("one", "ws://localhost/one", "https://docs.invalid/"),
                   ("two", "ws://localhost/two", "about:blank")]
        monkeypatch.setattr(studio, "_all_page_targets", AsyncMock(return_value=targets))
        await recorder.start_recording("http://localhost", profile_id="demo")
        try:
            second.connected = False
            targets.pop()
            async with asyncio.timeout(1.5):
                while "two" in recorder._pages:
                    await asyncio.sleep(0.02)
            second.close.assert_awaited_once()
            assert recorder.status()["recording"]
            navigate = first.events["Page.navigatedWithinDocument"]
            for frame in ("child", "one", "one"):
                navigate({"frameId": frame, "url": f"https://docs.invalid/#{frame}"})
        finally:
            result = await recorder.stop_recording()
        assert [s["url"] for s in result["steps"]] == ["https://docs.invalid/#one"]

    asyncio.run(run())
