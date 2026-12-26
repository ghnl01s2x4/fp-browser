"""Windowless child-process contracts and opt-in real Win32 release checks.

Set FPBROWSER_TEST_EXE to a separately staged build to exercise the GUI binary.
The real checks use a separate Win32 desktop so unrelated terminal launches
cannot contaminate the results. They do not switch the user's desktop.
"""

from __future__ import annotations

import ast
import asyncio
import ctypes
import json
import os
import socket
import subprocess
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, patch

import pytest

ROOT = Path(__file__).resolve().parents[2]
WIN32 = pytest.mark.skipif(sys.platform != "win32", reason="Win32 window and pipe checks")


def test_package_spawn_policy():
    from fpbrowser import child_process as child

    if sys.platform == "win32":
        assert child.CREATE_NO_WINDOW == subprocess.CREATE_NO_WINDOW
        assert child.GROUP_FLAGS == subprocess.CREATE_NO_WINDOW | subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        assert child.CREATE_NO_WINDOW == child.GROUP_FLAGS == 0

    spawns = {"run", "Popen", "call", "check_call", "check_output",
              "create_subprocess_shell", "create_subprocess_exec"}
    for path in (ROOT / "fpbrowser").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8-sig"))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.module in ("subprocess", "asyncio"):
                assert not any(n.name in spawns for n in node.names), path
            if not isinstance(node, ast.Call) or not isinstance(node.func, ast.Attribute):
                continue
            if node.func.attr not in spawns:
                continue
            owner = "asyncio" if node.func.attr.startswith("create_subprocess") else "subprocess"
            if ast.unparse(node.func.value) != owner:
                continue
            where = f"{path.name}:{node.lineno}"
            kwargs = {k.arg: ast.unparse(k.value) for k in node.keywords}
            expected = "GROUP_FLAGS" if path.name in ("manager.py", "clash.py") else "CREATE_NO_WINDOW"
            if node.func.attr == "create_subprocess_exec":
                expected = "creationflags | CREATE_NO_WINDOW"
            assert kwargs.get("creationflags") == expected, where
            if path.name == "manager.py":
                assert kwargs.get("startupinfo") in (None, "browser_startupinfo(use_silent)"), where


def test_playwright_transport_only_adds_flags(monkeypatch):
    from fpbrowser import child_process as child
    from playwright._impl import _transport

    async def run():
        original = asyncio.create_subprocess_exec
        with patch("playwright.async_api.async_playwright") as factory:
            factory.return_value.start = AsyncMock()
            await child.start_playwright()
        assert asyncio.create_subprocess_exec is original
        if sys.platform == "win32":
            assert _transport.asyncio is not asyncio
        else:
            assert _transport.asyncio is asyncio
        spawn = AsyncMock()
        monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
        await _transport.asyncio.create_subprocess_exec("node", "run-driver", creationflags=512, limit=8192)
        spawn.assert_awaited_once_with(
            "node", "run-driver", creationflags=512 | child.CREATE_NO_WINDOW, limit=8192,
        )

    asyncio.run(run())


def test_profiles_share_driver_but_not_cdp_or_failed_connections(tmp_fp_home, monkeypatch):
    from fpbrowser import manager

    async def run():
        mgr = manager.BrowserManager()
        pw = SimpleNamespace(stop=AsyncMock(), chromium=Mock())
        a, b = SimpleNamespace(close=AsyncMock()), SimpleNamespace(close=AsyncMock())
        pw.chromium.connect_over_cdp = AsyncMock(side_effect=[a, b, OSError("unreachable"), a])
        start = AsyncMock(return_value=pw)
        monkeypatch.setattr(manager, "start_playwright", start)
        first, second = await asyncio.gather(mgr._connect_playwright("a"), mgr._connect_playwright("b"))
        assert first is a and second is b
        rb = SimpleNamespace(pw_idle_task=None, pw_browser=a, pw_context=object(), pw_manager=None,
                             human_patched_pages={1}, is_alive=lambda: True)
        mgr._schedule_idle_playwright_detach(rb, delay_s=0)
        await rb.pw_idle_task
        assert rb.pw_context is rb.pw_browser is None and not rb.human_patched_pages
        a.close.assert_awaited_once()
        b.close.assert_not_awaited()
        with pytest.raises(OSError, match="unreachable"):
            await mgr._connect_playwright("c")
        assert await mgr._connect_playwright("a") is a
        start.assert_awaited_once()
        pw.stop.assert_not_awaited()
        await mgr.stop_all()
        await mgr.stop_all()
        pw.stop.assert_awaited_once()

    asyncio.run(run())


def test_stdio_config_keeps_daemon_home(tmp_fp_home, monkeypatch):
    from fpbrowser import server

    fake_sys = SimpleNamespace(platform="win32", executable=str(tmp_fp_home / "python.exe"))
    monkeypatch.setattr(server, "sys", fake_sys)
    monkeypatch.setattr(server, "__file__", str(tmp_fp_home / "fpbrowser" / "server.py"))
    source = server._mcp_stdio_entry()
    assert Path(source["command"]).name == "pythonw.exe"
    assert source["args"] == ["-m", "fpbrowser", "mcp"]
    assert source["cwd"] == str(tmp_fp_home)
    assert source["env"] == {"FPBROWSER_HOME": str(tmp_fp_home)}
    monkeypatch.setattr(server, "_windowed_exe", lambda p: p.name == "FPBrowser.exe")
    assert server._mcp_stdio_entry()["command"] == str(tmp_fp_home / "dist/FPBrowser/FPBrowser.exe")
    fake_sys.frozen = True
    fake_sys.executable = str(tmp_fp_home / "FPBrowser.exe")
    frozen = server._mcp_stdio_entry()
    assert frozen["command"] == fake_sys.executable and frozen["args"] == ["mcp"]


def test_build_preview_is_windowed():
    preview = subprocess.run(
        [sys.executable, "scripts/build_desktop.py", "--skip-build", "--print-cmd"],
        cwd=ROOT, capture_output=True, text=True, check=True, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
    ).stdout
    assert "--windowed" in preview and "--console" not in preview and "--hide-console" not in preview


@contextmanager
def _watch_console_windows():
    """Observe CREATE and SHOW events, rather than taking polling snapshots."""
    from ctypes import wintypes as wt

    user = ctypes.WinDLL("user32", use_last_error=True)
    callback = ctypes.WINFUNCTYPE(None, wt.HANDLE, wt.DWORD, wt.HWND, wt.LONG, wt.LONG, wt.DWORD, wt.DWORD)
    user.SetWinEventHook.argtypes = [wt.DWORD, wt.DWORD, wt.HMODULE, callback, wt.DWORD, wt.DWORD, wt.DWORD]
    user.SetWinEventHook.restype = wt.HANDLE
    user.UnhookWinEvent.argtypes = [wt.HANDLE]
    user.GetClassNameW.argtypes = [wt.HWND, wt.LPWSTR, ctypes.c_int]
    ready, stop = threading.Event(), threading.Event()
    hits = set()
    observed = set()

    @callback
    def record(hook, event, hwnd, obj, child, tid, stamp):
        if not hwnd or obj or child or event not in (0x8000, 0x8002):
            return
        name = ctypes.create_unicode_buffer(128)
        if user.GetClassNameW(hwnd, name, len(name)):
            observed.add(name.value)
            if name.value in {"ConsoleWindowClass", "CASCADIA_HOSTING_WINDOW_CLASS"}:
                hits.add((hwnd, name.value))

    def watch():
        hook = user.SetWinEventHook(0x8000, 0x8002, None, record, 0, 0, 0)
        if not hook:
            return
        try:
            ready.set()
            msg = wt.MSG()
            while True:
                while user.PeekMessageW(ctypes.byref(msg), None, 0, 0, 1):
                    user.DispatchMessageW(ctypes.byref(msg))
                if stop.wait(0.005):
                    break
        finally:
            user.UnhookWinEvent(hook)

    thread = threading.Thread(target=watch, daemon=True)
    thread.start()
    try:
        assert ready.wait(5), "SetWinEventHook failed"
        yield observed
        time.sleep(0.1)  # drain out-of-context events queued just before process exit
    finally:
        stop.set()
        thread.join(5)
    assert not thread.is_alive() and not hits, hits
    print("Console/Terminal HWNDs:", len(hits))


def _pythonw_worker(mode, home, **overrides):
    win32process = pytest.importorskip("win32process")
    import win32event
    import win32service

    pythonw = Path(sys.executable).with_name("pythonw.exe")
    env = dict(os.environ, FPBROWSER_HOME=str(home), FPBROWSER_API_URL="http://127.0.0.1:1",
               FPBROWSER_API_TOKEN="", FPBROWSER_SKIP_GPU_PREF_REGISTRY="1", PYTHONUTF8="1")
    env.update(overrides)
    # subprocess.STARTUPINFO does not expose lpDesktop. The GUI worker itself
    # uses ordinary creationflags=0 launches, just like an Electron MCP host.
    log = home / "worker.txt"
    startup = win32process.STARTUPINFO()
    startup.lpDesktop = f"FPBrowser-C13-{os.getpid()}-{mode}"
    desk = win32service.CreateDesktop(startup.lpDesktop, 0, 0x1FF, None)
    try:
        process, _, _, _ = win32process.CreateProcess(
            None, subprocess.list2cmdline([pythonw, __file__, mode, log]), None, None,
            False, 0, env, str(ROOT), startup,
        )
        assert win32event.WaitForSingleObject(process, 120_000) == 0, "pythonw timed out"
        output = log.read_text(encoding="utf-8")
        assert win32process.GetExitCodeProcess(process) == 0, output
        print(output.strip())
    finally:
        desk.CloseDesktop()


@WIN32
def test_pythonw_real_actions_and_visible_headed_browser(tmp_fp_home):
    binary = Path(os.getenv("FPBROWSER_BINARY_PATH", ROOT / "engine/chrome-159/chrome.exe"))
    if not binary.is_file():
        pytest.skip("Chromium 159 is not installed")
    _pythonw_worker("actions", tmp_fp_home, FPBROWSER_BINARY_PATH=str(binary))


@WIN32
def test_staged_windowed_exe_version_and_mcp(tmp_fp_home):
    if not os.getenv("FPBROWSER_TEST_EXE"):
        pytest.skip("Set FPBROWSER_TEST_EXE to an isolated staged build")
    _pythonw_worker("exe", tmp_fp_home)


async def _actions():
    from fpbrowser import process_guard, server, window_layout
    from fpbrowser.manager import BrowserManager
    from aiohttp.test_utils import TestClient, TestServer

    mgr = BrowserManager()
    async with TestClient(TestServer(server.create_app(manager=mgr, api_token=""))) as api:
        assert not mgr.list_running() and not mgr.store.list()
        if os.environ.get("FPBROWSER_MIHOMO_PATH"):
            assert (await mgr.clash.ensure_running_and_sync())["pid"]
        p = mgr.store.create(name="C13", headless=True, geoip=False, humanize=False)
        base = f"/profiles/{p.id}"
        assert (await api.get(base + "/explain")).status == 200
        info = await mgr.start(p.id)
        assert not window_layout._find_windows_for_pids([info["pid"]])

        async def action(name, **data):
            res = await api.post(base + "/action", json={"action": name, **data})
            body = await res.json()
            assert res.status == 200 and body["ok"], body
            return body["data"]

        url = str(api.make_url("/self-check"))
        with patch.object(asyncio, "create_subprocess_exec", wraps=asyncio.create_subprocess_exec) as spawn:
            assert (await action("goto", url=url))["status"] == 200
            assert (await action("snapshot"))["url"] == url
            rb = mgr.get_running(p.id)
            old_browser = rb.pw_browser
            assert (await action("detach_cdp"))["detached"]
            assert not old_browser.is_connected() and rb.pw_browser is None
            driver = mgr._pw._impl_obj._connection._transport._proc
            rss = process_guard.get_process_tree_stats(driver.pid)["rss_mb"]
            assert rss > 0
            assert (await action("snapshot"))["url"] == url
            assert rb.pw_browser is not old_browser and driver.returncode is None
            drivers = [c for c in spawn.await_args_list if "run-driver" in c.args]
            assert len(drivers) == 1 and drivers[0].kwargs["creationflags"] & subprocess.CREATE_NO_WINDOW
            print(f"goto/snapshot/detach/snapshot: one Node driver, idle RSS {rss:.1f} MiB")
        await mgr.stop(p.id)
        headed = await mgr.start(p.id, headless=False)
        async with asyncio.timeout(15):
            while not window_layout._find_windows_for_pids([headed["pid"]]):
                await asyncio.sleep(0.05)
        print("headed Chromium visible; headless hidden")
        await mgr.stop(p.id)
    assert driver.returncode is not None


async def _mcp(*command, cwd):
    pipe = asyncio.subprocess.PIPE
    proc = await asyncio.create_subprocess_exec(
        *command, cwd=cwd, stdin=pipe, stdout=pipe, stderr=pipe, creationflags=0, limit=1024 * 1024,
    )

    async def send(method, params, request_id=None):
        payload = {"jsonrpc": "2.0", "method": method, "params": params}
        if request_id is not None:
            payload["id"] = request_id
        proc.stdin.write(json.dumps(payload).encode() + b"\n")
        await proc.stdin.drain()
        if request_id is not None:
            line = await asyncio.wait_for(proc.stdout.readline(), 30)
            assert line, await proc.stderr.read()
            reply = json.loads(line)
            assert reply["id"] == request_id and "result" in reply, reply
            return reply["result"]

    try:
        await send("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                  "clientInfo": {"name": "c13", "version": "1"}}, 1)
        await send("notifications/initialized", {})
        result = await send("tools/list", {}, 2)
        assert len({item["name"] for item in result["tools"]}) == 39
        proc.stdin.close()
        assert await asyncio.wait_for(proc.wait(), 15) == 0, await proc.stderr.read()
        assert not await proc.stdout.read()
        print(Path(command[0]).name, "initialize + tools/list: 39 tools")
    finally:
        if proc.returncode is None:
            proc.terminate()
            await proc.wait()


async def _exe():
    import win32api
    from fpbrowser import server

    exe = Path(os.environ["FPBROWSER_TEST_EXE"]).resolve(strict=True)
    assert server._windowed_exe(exe)
    version = win32api.GetFileVersionInfo(str(exe), "\\")
    assert version["FileVersionMS"] == version["ProductVersionMS"] == 2 << 16
    assert version["FileVersionLS"] == version["ProductVersionLS"] == 0
    print("PE subsystem 2; RT_VERSION file and product 2.0.0")
    for flag in ("--version", "-V"):
        result = subprocess.run([exe, flag], capture_output=True, text=True, timeout=15, creationflags=0)
        assert (result.returncode, result.stdout, result.stderr) == (0, "FPBrowser 2.0.0\n", ""), result
        print(flag, result.stdout.strip())
    await _mcp(exe, "mcp", cwd=exe.parent)
    entry = server._mcp_stdio_entry()
    await _mcp(entry["command"], *entry["args"], cwd=entry["cwd"])
    await _desktop(exe)


async def _desktop(exe):
    import win32gui
    import win32process
    from fpbrowser.daemon_client import DaemonClient

    # Get a disposable desktop instance first. A no-argument second launch
    # then uses its desktop_instance.json instead of probing a user's :9322.
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    home = Path(os.environ["FPBROWSER_HOME"])
    marker = home / "data/desktop_instance.json"
    proc = subprocess.Popen([exe, "desktop", "--no-tray", "--port", str(port)], creationflags=0)
    window = None
    try:
        async with asyncio.timeout(40):
            while not window:
                assert proc.poll() is None, proc.returncode
                hwnd = win32gui.FindWindow(None, "FPBrowser — 独立指纹浏览器")
                if hwnd and win32gui.IsWindowVisible(hwnd) and win32process.GetWindowThreadProcessId(hwnd)[1] == proc.pid:
                    window = hwnd
                await asyncio.sleep(0.1)
        info = json.loads(marker.read_text(encoding="utf-8"))
        assert info["pid"] == proc.pid and info["port"] == port
        api = DaemonClient(f"http://127.0.0.1:{port}", token="")
        details = await api.request("GET", "/system/info")
        config = details["mcp_stdio_config"]["mcpServers"]["fpbrowser"]
        assert Path(config["command"]) == exe and config["args"] == ["mcp"]
        assert Path(config["cwd"]) == home
        if details["engine_ready"]:
            assert not (await api.running())["running"]
            assert not (await api.request("GET", "/profiles"))["profiles"]
            profile = await api.request("POST", "/profiles", {
                "name": "C13 packaged", "geoip": False, "humanize": False, "headless": True,
            })
            pid = profile["id"]
            await api.start(pid, headless=True)
            try:
                for action in ("goto", "snapshot", "detach_cdp", "snapshot"):
                    body = {"action": action}
                    if action == "goto":
                        body["url"] = api.base_url + "/self-check"
                    assert (await api.request("POST", f"/profiles/{pid}/action", body))["ok"]
                print("Packaged API: goto/snapshot/detach/snapshot")
            finally:
                assert (await api.stop(pid))["stopped"]
        subprocess.run([exe], check=True, timeout=20, creationflags=0)
        assert proc.poll() is None
        print("WebView2 visible; no-argument relaunch returned to the isolated desktop")
    finally:
        if window:
            win32gui.PostMessage(window, 0x0010, 0, 0)  # WM_CLOSE, --no-tray
        try:
            proc.wait(timeout=12)
        except subprocess.TimeoutExpired:
            proc.terminate()
            proc.wait(timeout=5)
    assert proc.returncode == 0


if __name__ == "__main__":
    sys.path.insert(0, str(ROOT))
    with open(sys.argv[2], "w", encoding="utf-8", buffering=1) as log:
        sys.stdout = sys.stderr = log
        try:
            assert not ctypes.windll.kernel32.GetConsoleWindow(), "worker has a console"
            with _watch_console_windows() as observed:
                asyncio.run({"actions": _actions, "exe": _exe}[sys.argv[1]]())
            assert observed, "no WinEvents were delivered"
            if sys.argv[1] == "actions":
                assert any(name.startswith("Chrome_WidgetWin_") for name in observed), "window hook was inactive"
        except Exception:
            traceback.print_exc()
            sys.exit(1)
