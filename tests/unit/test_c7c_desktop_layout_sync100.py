"""Windows desktop startup, non-activating layout and ordered CDP replay."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import sys
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call

import pytest

from fpbrowser import cli, desktop, desktop_entry, window_layout
from fpbrowser.syncer import SYNC_BINDING_NAME, WindowSyncer


@pytest.mark.parametrize("arg", ["--version", "-V", "mcp"])
def test_cli_never_configures_desktop(monkeypatch, capsys, arg):
    configure = Mock()
    run_cli = Mock()
    monkeypatch.setattr(desktop, "_configure_windows_desktop_environment", configure)
    monkeypatch.setattr(desktop_entry, "_configure_windows_desktop_environment", configure)
    monkeypatch.setattr(cli, "main", run_cli)
    monkeypatch.setattr(sys, "argv", ["FPBrowser.exe", arg])
    desktop_entry.main()
    configure.assert_not_called()
    if arg == "mcp":
        run_cli.assert_called_once_with(["mcp"])
        assert capsys.readouterr().out == ""
    else:
        assert capsys.readouterr().out == "FPBrowser 2.0.0\n"


@pytest.mark.parametrize("frozen,skip", [(True, False), (True, True), (False, False)])
def test_desktop_gpu_and_dpi_defaults(monkeypatch, tmp_path, frozen, skip):
    exe = tmp_path / ("FPBrowser.exe" if frozen else "python.exe")
    monkeypatch.setattr(desktop_entry, "sys", SimpleNamespace(platform="win32", frozen=frozen, executable=exe))
    windll, registry = Mock(), MagicMock()
    registry.QueryValueEx.side_effect = FileNotFoundError()
    monkeypatch.setattr(ctypes, "windll", windll, raising=False)
    monkeypatch.setitem(sys.modules, "winreg", registry)
    monkeypatch.setenv("FPBROWSER_SKIP_GPU_PREF_REGISTRY", str(int(skip)))
    for key in ("SHIM_MCCOMPAT", "DXGI_GPU_PREFERENCE", "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"):
        monkeypatch.delenv(key, raising=False)
    desktop._configure_windows_desktop_environment()
    assert os.environ["SHIM_MCCOMPAT"] == "0x800000000"
    assert os.environ["DXGI_GPU_PREFERENCE"] == "1"
    assert os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"] == (
        "--disable-background-networking --disable-component-update "
        "--disable-features=SpareRendererForSitePerProcess,HardwareMediaKeyHandling,msWebOOUI,msPdfOOUI "
        "--js-flags=--max-old-space-size=256"
    )
    dpi = windll.user32.SetProcessDpiAwarenessContext
    assert dpi.call_args.args[0].value == ctypes.c_void_p(-4).value
    windll.shcore.SetProcessDpiAwareness.assert_not_called()
    if frozen and not skip:
        registry.CreateKey.assert_called_once_with(
            registry.HKEY_CURRENT_USER, r"Software\Microsoft\DirectX\UserGpuPreferences"
        )
        registry.SetValueEx.assert_called_once_with(
            registry.CreateKey.return_value.__enter__.return_value, str(exe.resolve()), 0,
            registry.REG_SZ, "GpuPreference=1;",
        )
        registry.QueryValueEx.side_effect = None
        registry.QueryValueEx.return_value = ("AutoHDREnable=0;GpuPreference=2;", registry.REG_SZ)
        desktop._configure_windows_desktop_environment()
        assert registry.SetValueEx.call_args.args[-1] == "AutoHDREnable=0;GpuPreference=1;"
    else:
        registry.CreateKey.assert_not_called()

    monkeypatch.setenv("WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS", "--custom")
    registry.CreateKey.side_effect = PermissionError()
    dpi.return_value = False
    desktop._configure_windows_desktop_environment()
    assert os.environ["WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"].startswith("--custom --disable-background-networking ")
    windll.shcore.SetProcessDpiAwareness.assert_called_once_with(2)


def test_gui_preflight_before_webview(monkeypatch):
    events = []
    webview = MagicMock()
    webview.create_window.side_effect = lambda **kwargs: events.append("window") or MagicMock()
    monkeypatch.setitem(sys.modules, "webview", webview)
    monkeypatch.setattr(desktop, "_probe_existing_instance", lambda *_: "attach")
    monkeypatch.setattr(desktop, "_configure_windows_desktop_environment", lambda: events.append("preflight"))
    desktop.run_desktop(minimize_to_tray=False)
    assert events == ["preflight", "window"]


def test_tray_trim_uses_server_loop():
    async def run():
        server = desktop._EmbeddedServerThread("127.0.0.1", 0, None, None)
        server.loop = asyncio.get_running_loop()
        loops = []

        async def trim():
            loops.append(asyncio.get_running_loop())
            return {"trimmed": 2}

        server.app = {"manager": SimpleNamespace(trim_memory=trim)}
        await asyncio.to_thread(server.trim_memory_sync)
        server.app = {"manager": object()}  # Older manager.
        await asyncio.to_thread(server.trim_memory_sync)
        assert loops == [server.loop]

    asyncio.run(run())


@pytest.mark.parametrize("mode", ["grid", "horizontal", "vertical", "cascade"])
def test_100_browser_windows_only_no_activation(monkeypatch, mode):
    api = Mock()
    monkeypatch.setattr(window_layout, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(window_layout, "time", Mock())
    monkeypatch.setattr(window_layout, "_resolve_work_area", lambda _: ((0, 0, 2560, 1600), 0))
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=api), raising=False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(window_layout, "owns_browser_windows", lambda pid: 1 <= pid <= 100)
    monkeypatch.setattr(window_layout, "browser_window_threads", lambda pids: sorted(pids, reverse=True))
    api.EnumThreadWindows.side_effect = lambda tid, cb, arg: all(
        cb(h, arg) for h in (range(105, 99, -1) if tid == 100 else [tid])
    )
    api.IsWindowVisible.side_effect = lambda h: h != 105
    api.GetWindowThreadProcessId.side_effect = lambda h, p: setattr(p._obj, "value", min(h, 100))
    api.GetWindow.side_effect = lambda h, flag: int(h == 102 and flag == 4)
    api.GetWindowLongW.side_effect = lambda h, index: 0x80 if h == 103 and index == -20 else 0
    api.GetWindowTextLengthW.return_value = 10
    api.IsIconic.return_value = api.IsZoomed.return_value = False
    api.MonitorFromRect.return_value = api.MonitorFromWindow.return_value = 1
    api.SetWindowPos.return_value = 1

    def read_class(hwnd, buf, size):
        buf.value = {101: "Notepad", 104: "IME"}.get(hwnd, "Chrome_WidgetWin_1")
        return len(buf.value)

    def rect(hwnd, ptr):
        ptr._obj.right, ptr._obj.bottom = 640, 480
        return True

    api.GetClassNameW.side_effect = read_class
    api.GetWindowRect.side_effect = rect
    pids = list(range(1, 101))
    result = window_layout.arrange_windows_by_pids(pids, mode=mode)
    assert result["arranged"] == 100
    flags = 0x4010 if mode == "cascade" else 0x4214
    assert [c.args[0] for c in api.SetWindowPos.call_args_list] == pids
    assert all(c.args[1] == 0 and c.args[-1] == flags for c in api.SetWindowPos.call_args_list)
    assert window_layout.time.sleep.call_args_list == [call(0.006)] * 9
    api.ShowWindow.assert_not_called()
    api.ShowWindowAsync.assert_not_called()
    api.MoveWindow.assert_not_called()
    api.SetForegroundWindow.assert_not_called()

    api.IsIconic.side_effect = lambda h: h == 1
    api.IsZoomed.side_effect = lambda h: h == 2
    api.SetWindowPos.return_value = 0
    assert window_layout.arrange_windows_by_pids([1, 2])["arranged"] == 0
    assert api.ShowWindowAsync.call_args_list == [call(1, 4), call(2, 4)]
    api.SetForegroundWindow.assert_not_called()


class _Session:
    def __init__(self, delay=0.0):
        self.connected = True
        self.delay = delay
        self.handlers = {}
        self.received = []
        self.active = self.peak = 0
        self.gate = asyncio.Event()
        self.gate.set()

    def on_event(self, method, handler):
        self.handlers[method] = handler

    def emit(self, kind, **params):
        self.handlers["Runtime.bindingCalled"]({
            "name": SYNC_BINDING_NAME, "payload": json.dumps({"type": kind, **params}),
        })

    async def send(self, method, params=None):
        if method == "Runtime.evaluate":
            return {"result": {"value": {"w": 1000, "h": 800}}}
        if method.startswith("Input.") or method == "Page.navigate":
            self.active += 1
            self.peak = max(self.active, self.peak)
            try:
                await self.gate.wait()
                if self.delay:
                    await asyncio.sleep(self.delay)
                self.received.append((params.get("type", method), params))
            finally:
                self.active -= 1
        return {}

    async def close(self):
        self.connected = False


async def _start(followers):
    master = _Session()

    async def factory(pid):
        return master if pid == "master" else followers[pid]

    syncer = WindowSyncer(None, session_factory=factory)
    await syncer.start("master", list(followers), sync_navigation=True)
    return syncer, master


def test_100_followers_coalesce_in_flight_and_flush_before_input():
    async def run():
        followers = {str(i): _Session(0.025) for i in range(100)}
        syncer, master = await _start(followers)
        try:
            start = time.perf_counter()
            master.emit("mousemove", rx=0.01, ry=0.5)
            await asyncio.sleep(0)
            assert all(s.active == 1 for s in followers.values())
            for i in range(2, 81):
                master.emit("mousemove", rx=i / 100, ry=0.5)
            assert len(syncer._pending_tasks) == 100
            assert all(len(h.queue) == 1 for h in syncer._slaves.values())
            master.emit("mousedown", rx=0.8, ry=0.5, button=0, buttons=1)
            master.emit("mouseup", rx=0.8, ry=0.5, button=0)
            master.emit("keydown", key="a", code="KeyA")
            master.emit("keyup", key="a", code="KeyA")
            master.emit("input", text="文")
            await asyncio.wait_for(asyncio.gather(*syncer._pending_tasks), timeout=2)
            elapsed = time.perf_counter() - start
            for s in followers.values():
                assert s.peak == 1
                assert [k for k, _ in s.received] == [
                    "mouseMoved", "mouseMoved", "mousePressed", "mouseReleased", "keyDown", "keyUp", "Input.insertText",
                ]
                assert [(p["x"], p["y"]) for _, p in s.received[1:4]] == [(800, 400)] * 3
                assert s.received[4][1]["text"] == "a"
                assert s.received[-1][1]["text"] == "文"
            stats = syncer.status()
            assert stats["events_coalesced"] == 7800
            assert stats["events_dispatched"] == 700
            assert stats["events_dropped"] == 0
            print(f"100/100 followers: 25ms RTT, 7800 frames merged, 700 delivered in {elapsed:.3f}s")
            assert elapsed < 0.5
        finally:
            await syncer.stop()

    asyncio.run(run())


def test_slow_follower_cannot_block_fast_one_or_merge_across_discrete_events():
    async def run():
        fast, slow = _Session(), _Session()
        slow.gate.clear()
        syncer, master = await _start({"fast": fast, "slow": slow})
        try:
            await syncer.dispatch_event({"type": "mouseMoved", "rx": 0.1})
            for i in range(5):
                master.emit("mousemove", rx=i / 10)
                master.emit("scroll", deltaX=2, deltaY=-3)
            master.emit("mousedown", rx=0.4)
            master.emit("mousemove", rx=0.7)
            master.emit("mouseup", rx=0.7)
            master.handlers["Page.frameNavigated"]({"frame": {"url": "https://example.test/"}})
            await asyncio.sleep(0)
            assert fast.received[-1][0] == "Page.navigate"
            assert not slow.received
            slow.gate.set()
            await syncer.dispatch_event({"type": "ime_text", "text": "X"})
            assert fast.received == slow.received
            assert [k for k, _ in slow.received] == [
                "mouseMoved", "mouseMoved", "mouseWheel", "mousePressed",
                "mouseMoved", "mouseReleased", "Page.navigate", "Input.insertText",
            ]
            assert [p["x"] for k, p in slow.received if k == "mouseMoved"] == [100, 400, 700]
            assert (slow.received[2][1]["deltaX"], slow.received[2][1]["deltaY"]) == (10, -15)
        finally:
            await syncer.stop()

    asyncio.run(run())


@pytest.mark.parametrize("detach", [True, False])
def test_shutdown_settles_queued_discrete_waiters(detach):
    async def run():
        follower = _Session()
        follower.gate.clear()
        syncer, master = await _start({"one": follower})
        master.emit("mousemove", rx=0.5)
        waiter = asyncio.create_task(syncer.dispatch_event({"type": "keydown", "key": "x"}))
        await asyncio.sleep(0)
        if detach:
            await syncer.detach_profile("one")
        else:
            await syncer.stop()
        assert await asyncio.wait_for(waiter, 1) == {"dispatched": 0, "dropped": 1}
        assert not follower.connected and not syncer._pending_tasks and not follower.received

    asyncio.run(run())
