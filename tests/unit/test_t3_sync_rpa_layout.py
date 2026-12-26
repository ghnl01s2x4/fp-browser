"""Unit tests for Wave 1 Worker 3: WindowSyncer, Multi-Monitor Window Layout, RPA Engine & Routes."""

from __future__ import annotations

import asyncio
import ctypes
import datetime
import json
import sys
import time
import types
from pathlib import Path
from typing import Any
from unittest.mock import Mock, call

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import context as ctx
from fpbrowser.plugin_routes import discover_and_register_routes
from fpbrowser.profiles import BrowserProfile, ProfileStore
from fpbrowser.rpa import (
    BUILTIN_TEMPLATES,
    RPAEngine,
    RPAScheduler,
    RPAStore,
    generate_totp,
    is_schedule_due,
    render_template,
    validate_steps,
)
from fpbrowser.syncer import (
    MAX_JITTER_MS,
    MOD_ALT,
    MOD_CTRL,
    MOD_META,
    MOD_SHIFT,
    SYNC_BINDING_NAME,
    SYNC_WORLD_NAME,
    WindowSyncer,
    build_cdp_commands,
    compute_modifiers,
    denormalize_point,
    normalize_point,
    resolve_vk_code,
)
from fpbrowser import window_layout
from fpbrowser.window_layout import (
    arrange_windows_by_pids,
    compute_layout_rects,
    control_windows_by_pids,
    list_monitors,
)


# ---------------------------------------------------------------------------
# Shared Mock Helpers
# ---------------------------------------------------------------------------

class MockCDPSession:
    """In-memory mock CDPSession recording all sent commands and emitting events."""

    def __init__(
        self,
        *,
        viewport: tuple[int, int] = (1280, 800),
        fail_on_method: str | None = None,
        delay_s: float = 0.0,
    ):
        self.viewport = viewport
        self.fail_on_method = fail_on_method
        self.delay_s = delay_s
        self._connected = False
        self.commands: list[tuple[str, dict[str, Any]]] = []
        self._handlers: dict[str, list[Any]] = {}

    @property
    def connected(self) -> bool:
        return self._connected

    async def connect(self) -> None:
        self._connected = True

    async def close(self) -> None:
        self._connected = False

    def on_event(self, method: str, handler: Any) -> None:
        self._handlers.setdefault(method, []).append(handler)

    def emit(self, method: str, params: dict[str, Any]) -> None:
        for cb in list(self._handlers.get(method, ())):
            cb(params)

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self._connected:
            raise ConnectionError("MockCDPSession not connected")
        if self.delay_s > 0:
            await asyncio.sleep(self.delay_s)
        if self.fail_on_method == method:
            raise RuntimeError(f"Injected CDP error on {method}")
        p = dict(params or {})
        self.commands.append((method, p))

        if method == "Page.getFrameTree":
            return {"frameTree": {"frame": {"id": "FRAME_MAIN"}}}
        if method == "Page.createIsolatedWorld":
            return {"executionContextId": 42}
        if method == "Runtime.evaluate":
            expr = str(p.get("expression") or "")
            if "innerWidth" in expr and "innerHeight" in expr:
                return {"result": {"value": {"w": self.viewport[0], "h": self.viewport[1]}}}
            return {"result": {"value": "installed"}}
        return {}


class FakeBrowserManager:
    """Mock BrowserManager for RPA & route unit tests."""

    def __init__(self, store: ProfileStore | None = None):
        self.store = store
        self.calls: list[tuple[str, str, dict[str, Any]]] = []
        self.selector_exists: dict[str, bool] = {}
        self.extract_values: dict[str, Any] = {}
        self.fail_profiles: set[str] = set()
        self.step_delay_s: float = 0.0
        self.active_now = 0
        self.max_active_seen = 0
        self._running_list: list[dict[str, Any]] = []

    def list_running(self) -> list[dict[str, Any]]:
        return list(self._running_list)

    def get_running(self, _profile_id: str) -> Any:
        return None

    async def _track(self, pid: str, action: str, data: dict[str, Any]) -> None:
        self.active_now += 1
        self.max_active_seen = max(self.max_active_seen, self.active_now)
        try:
            if self.step_delay_s > 0:
                await asyncio.sleep(self.step_delay_s)
            if pid in self.fail_profiles:
                raise RuntimeError(f"Simulated failure on {pid}")
            self.calls.append((pid, action, data))
        finally:
            self.active_now -= 1

    async def goto(self, profile_id: str, url: str, **kw: Any) -> dict[str, Any]:
        await self._track(profile_id, "goto", {"url": url, **kw})
        return {"url": url, "title": "Mock Page", "status": 200}

    async def click(self, profile_id: str, **kw: Any) -> dict[str, Any]:
        await self._track(profile_id, "click", kw)
        return {"clicked": kw.get("selector") or kw.get("ref")}

    async def type_text(self, profile_id: str, text: str, **kw: Any) -> dict[str, Any]:
        await self._track(profile_id, "type_text", {"text": text, **kw})
        return {"typed_into": kw.get("selector") or kw.get("ref"), "chars": len(text)}

    async def press_key(self, profile_id: str, key: str) -> dict[str, Any]:
        await self._track(profile_id, "press_key", {"key": key})
        return {"pressed": key}

    async def scroll(self, profile_id: str, *, delta_y: int = 500, delta_x: int = 0) -> dict[str, Any]:
        await self._track(profile_id, "scroll", {"delta_x": delta_x, "delta_y": delta_y})
        return {"scrolled": {"dx": delta_x, "dy": delta_y}}

    async def eval_js(self, profile_id: str, expression: str) -> Any:
        await self._track(profile_id, "eval_js", {"expression": expression})
        if "Boolean(document.querySelector(" in expression:
            for sel, exists in self.selector_exists.items():
                if json.dumps(sel) in expression:
                    return exists
            return False
        if "document.querySelectorAll(" in expression:
            for sel, val in self.extract_values.items():
                if json.dumps(sel) in expression:
                    return val
            return []
        if "document.querySelector(" in expression:
            for sel, val in self.extract_values.items():
                if json.dumps(sel) in expression:
                    return val
            return None
        return {"evaluated": expression}

    async def screenshot(self, profile_id: str, **kw: Any) -> dict[str, Any]:
        await self._track(profile_id, "screenshot", kw)
        return {"path": f"/tmp/{kw.get('filename') or 'shot.png'}", "size_bytes": 1024}

    async def clear_cookies(self, profile_id: str) -> dict[str, Any]:
        await self._track(profile_id, "clear_cookies", {})
        return {"cleared": True}


# ===========================================================================
# 1. WindowSyncer: Coordinate Normalization, VK Mapping & CDP Payloads
# ===========================================================================

def test_syncer_coordinate_normalization_cross_dpi():
    # Master 1920x1080 CSS viewport (e.g. 4K monitor @ 200% DPI)
    rx, ry = normalize_point(960, 270, 1920, 1080)
    assert rx == pytest.approx(0.5)
    assert ry == pytest.approx(0.25)

    # Slave 1280x720 CSS viewport (e.g. 1080p monitor @ 150% DPI)
    sx, sy = denormalize_point(rx, ry, 1280, 720)
    assert (sx, sy) == (640.0, 180.0)

    # Slave 800x600 window
    sx2, sy2 = denormalize_point(rx, ry, 800, 600)
    assert (sx2, sy2) == (400.0, 150.0)

    # Clamping & zero-dimension safety
    assert normalize_point(-50, 9999, 1000, 500) == (0.0, 1.0)
    assert normalize_point(10, 10, 0, 0) == (1.0, 1.0)
    assert denormalize_point(-0.5, 1.8, 1000, 500) == (0.0, 500.0)


def test_syncer_modifiers_and_vk_mapping():
    assert compute_modifiers() == 0
    assert compute_modifiers(alt=True) == MOD_ALT
    assert compute_modifiers(ctrl=True, shift=True) == (MOD_CTRL | MOD_SHIFT)
    assert compute_modifiers(alt=True, ctrl=True, meta=True, shift=True) == (
        MOD_ALT | MOD_CTRL | MOD_META | MOD_SHIFT
    )

    assert resolve_vk_code("Enter", "Enter") == 13
    assert resolve_vk_code("Backspace", "Backspace") == 8
    assert resolve_vk_code("Escape", "Escape") == 27
    assert resolve_vk_code(" ", "Space") == 32
    assert resolve_vk_code("ArrowUp", "ArrowUp") == 38
    assert resolve_vk_code("F5", "F5") == 116
    assert resolve_vk_code("a", "KeyA") == 65
    assert resolve_vk_code("9", "Digit9") == 57
    assert resolve_vk_code(";", "Semicolon") == 186
    # Explicit keyCode takes precedence
    assert resolve_vk_code("Custom", "", key_code=123) == 123


def test_syncer_cdp_payload_generation():
    vp = (1000.0, 500.0)

    # Mouse down / up / move / wheel
    down = build_cdp_commands(
        {"type": "mousedown", "rx": 0.25, "ry": 0.5, "button": 2, "buttons": 2, "clickCount": 1, "modifiers": MOD_SHIFT},
        vp,
    )
    assert down == [(
        "Input.dispatchMouseEvent",
        {
            "type": "mousePressed",
            "x": 250.0,
            "y": 250.0,
            "button": "right",
            "buttons": 2,
            "clickCount": 1,
            "modifiers": MOD_SHIFT,
        },
    )]

    move = build_cdp_commands({"type": "mousemove", "rx": 0.1, "ry": 0.2, "buttons": 1, "modifiers": 0}, vp)
    assert move[0][0] == "Input.dispatchMouseEvent"
    assert move[0][1]["type"] == "mouseMoved"
    assert (move[0][1]["x"], move[0][1]["y"]) == (100.0, 100.0)

    wheel = build_cdp_commands({"type": "wheel", "rx": 0.5, "ry": 0.5, "deltaX": 0, "deltaY": 120}, vp)
    assert wheel[0][1]["type"] == "mouseWheel"
    assert wheel[0][1]["deltaY"] == 120.0

    # Printable key vs Ctrl shortcut vs IME composing
    k_char = build_cdp_commands({"type": "keydown", "key": "a", "code": "KeyA", "keyCode": 65, "modifiers": 0}, vp)
    assert k_char[0][0] == "Input.dispatchKeyEvent"
    assert k_char[0][1]["type"] == "keyDown"
    assert k_char[0][1]["text"] == "a"
    assert k_char[0][1]["windowsVirtualKeyCode"] == 65

    k_ctrl = build_cdp_commands({"type": "keydown", "key": "c", "code": "KeyC", "keyCode": 67, "modifiers": MOD_CTRL}, vp)
    assert k_ctrl[0][1]["type"] == "rawKeyDown"
    assert "text" not in k_ctrl[0][1]

    # IME composing keydown skipped; compositionend uses Input.insertText
    assert build_cdp_commands({"type": "keydown", "key": "Process", "keyCode": 229, "isComposing": True}, vp) == []
    ime = build_cdp_commands({"type": "ime_text", "text": "你好世界"}, vp)
    assert ime == [("Input.insertText", {"text": "你好世界"})]

    # Blur emits keyUp for held modifiers
    blur_cmds = build_cdp_commands({"type": "blur"}, vp, held_modifiers=["Control", "Shift"])
    assert len(blur_cmds) == 2
    assert all(m == "Input.dispatchKeyEvent" and p["type"] == "keyUp" for m, p in blur_cmds)
    assert {p["key"] for _, p in blur_cmds} == {"Control", "Shift"}

    # Navigation
    nav = build_cdp_commands({"type": "navigate", "url": "https://example.com"}, vp)
    assert nav == [("Page.navigate", {"url": "https://example.com"})]


def test_syncer_full_async_fanout_pause_blur_and_stale_drop():
    async def _run() -> None:
        sessions = {
            "master": MockCDPSession(viewport=(1920, 1080)),
            "slave-1": MockCDPSession(viewport=(1600, 900)),
            "slave-2": MockCDPSession(viewport=(800, 600)),
        }

        async def _factory(pid: str) -> MockCDPSession:
            return sessions[pid]

        syncer = WindowSyncer(manager=None, session_factory=_factory)
        st = await syncer.start(
            "master",
            ["slave-1", "slave-2", "master"],  # master should be filtered out of slaves
            jitter_ms=10,
            sync_mouse_move=True,
            sync_scroll=True,
            sync_keyboard=True,
            sync_navigation=True,
        )
        assert st["running"] is True
        assert st["state"] == "running"
        assert st["slave_ids"] == ["slave-1", "slave-2"]

        # Master got isolated-world binding + addScriptToEvaluateOnNewDocument + immediate evaluate
        master_methods = [m for m, _ in sessions["master"].commands]
        assert "Runtime.addBinding" in master_methods
        assert "Page.addScriptToEvaluateOnNewDocument" in master_methods
        assert "Page.createIsolatedWorld" in master_methods
        assert "Runtime.evaluate" in master_methods
        binding_cmd = next(p for m, p in sessions["master"].commands if m == "Runtime.addBinding")
        assert binding_cmd["name"] == SYNC_BINDING_NAME
        assert binding_cmd["executionContextName"] == SYNC_WORLD_NAME

        # Both slaves enabled focus emulation
        for sid in ("slave-1", "slave-2"):
            focus_cmds = [p for m, p in sessions[sid].commands if m == "Emulation.setFocusEmulationEnabled"]
            assert focus_cmds == [{"enabled": True}]

        # Emit mouse click via master binding -> verify cross-DPI scaling on both slaves
        sessions["master"].emit(
            "Runtime.bindingCalled",
            {
                "name": SYNC_BINDING_NAME,
                "payload": json.dumps({
                    "type": "mousedown",
                    "rx": 0.5,
                    "ry": 0.25,
                    "button": 0,
                    "buttons": 1,
                    "clickCount": 1,
                    "modifiers": 0,
                    "ts": int(time.time() * 1000),
                }),
            },
        )
        await asyncio.sleep(0.05)

        s1_clicks = [p for m, p in sessions["slave-1"].commands if m == "Input.dispatchMouseEvent" and p["type"] == "mousePressed"]
        s2_clicks = [p for m, p in sessions["slave-2"].commands if m == "Input.dispatchMouseEvent" and p["type"] == "mousePressed"]
        assert len(s1_clicks) == 1 and (s1_clicks[0]["x"], s1_clicks[0]["y"]) == (800.0, 225.0)
        assert len(s2_clicks) == 1 and (s2_clicks[0]["x"], s2_clicks[0]["y"]) == (400.0, 150.0)

        # Emit IME text & navigation
        await syncer.dispatch_event({"type": "ime_text", "text": "测试输入"})
        assert any(m == "Input.insertText" and p["text"] == "测试输入" for m, p in sessions["slave-1"].commands)

        sessions["master"].emit(
            "Page.frameNavigated",
            {"frame": {"id": "FRAME_MAIN", "url": "https://example.org/dashboard"}},
        )
        # Child iframe navigation must be ignored
        sessions["master"].emit(
            "Page.frameNavigated",
            {"frame": {"id": "SUB_1", "parentId": "FRAME_MAIN", "url": "https://ads.example.org"}},
        )
        await asyncio.sleep(0.05)
        navs = [p["url"] for m, p in sessions["slave-2"].commands if m == "Page.navigate"]
        assert navs == ["https://example.org/dashboard"]

        # Stale mousemove (old timestamp) is dropped
        stale_res = await syncer.dispatch_event({
            "type": "mousemove",
            "rx": 0.1,
            "ry": 0.1,
            "ts": int((time.time() - 5.0) * 1000),
        })
        assert stale_res == {"dispatched": 0, "dropped": 1}

        # Modifier hold + blur resets held modifier on slaves
        await syncer.dispatch_event({"type": "keydown", "key": "Control", "code": "ControlLeft", "keyCode": 17, "modifiers": MOD_CTRL})
        await syncer.dispatch_event({"type": "blur"})
        s1_keyups = [p for m, p in sessions["slave-1"].commands if m == "Input.dispatchKeyEvent" and p["type"] == "keyUp" and p["key"] == "Control"]
        assert len(s1_keyups) == 1

        # Pause suppresses forwarding; resume restores it
        syncer.pause()
        assert syncer.status()["state"] == "paused"
        before_count = syncer.status()["events_dispatched"]
        paused_res = await syncer.dispatch_event({"type": "ime_text", "text": "ignored"})
        assert paused_res == {"dispatched": 0, "dropped": 0}
        assert syncer.status()["events_dispatched"] == before_count

        syncer.resume()
        resumed_res = await syncer.dispatch_event({"type": "ime_text", "text": "resumed"})
        assert resumed_res["dispatched"] == 2

        # Stop disables focus emulation and closes all sessions
        stopped = await syncer.stop()
        assert stopped["running"] is False
        assert stopped["state"] == "idle"
        assert all(not s.connected for s in sessions.values())

    asyncio.run(_run())


def test_syncer_jitter_clamped_and_filter_toggles():
    async def _run() -> None:
        sessions = {
            "m": MockCDPSession(),
            "s1": MockCDPSession(),
        }

        async def _factory(pid: str) -> MockCDPSession:
            return sessions[pid]

        syncer = WindowSyncer(manager=None, session_factory=_factory)
        st = await syncer.start(
            "m",
            ["s1"],
            jitter_ms=999,  # must clamp to MAX_JITTER_MS (45)
            sync_mouse_move=False,
            sync_scroll=False,
            sync_keyboard=False,
            sync_navigation=False,
        )
        assert st["options"]["jitter_ms"] == MAX_JITTER_MS

        assert (await syncer.dispatch_event({"type": "mousemove", "rx": 0.5, "ry": 0.5}))["dropped"] == 1
        assert (await syncer.dispatch_event({"type": "wheel", "rx": 0.5, "ry": 0.5, "deltaY": 100}))["dropped"] == 1
        assert (await syncer.dispatch_event({"type": "keydown", "key": "a", "code": "KeyA"}))["dropped"] == 1
        assert (await syncer.dispatch_event({"type": "navigate", "url": "https://a.com"}))["dropped"] == 1
        await syncer.stop()

    asyncio.run(_run())


# ===========================================================================
# 2. Multi-Monitor Window Layout & Win32 Control
# ===========================================================================

def test_window_layout_geometry_grid_horizontal_vertical_cascade():
    wa = (0, 0, 1920, 1040)

    # Auto 2x2 grid for 4 windows
    rects_4 = compute_layout_rects(4, wa, mode="grid")
    assert rects_4 == [
        (0, 0, 960, 520),
        (960, 0, 960, 520),
        (0, 520, 960, 520),
        (960, 520, 960, 520),
    ]

    # Custom grid with explicit cols, gaps, and secondary monitor offset
    wa_mon2 = (1920, 0, 2560, 1400)
    rects_custom = compute_layout_rects(
        3,
        wa_mon2,
        mode="grid",
        cols=3,
        rows=1,
        gap_x=10,
        gap_y=10,
        start_x=1930,
        start_y=20,
        cell_w=800,
        cell_h=900,
    )
    assert rects_custom == [
        (1930, 20, 800, 900),
        (2740, 20, 800, 900),
        (3550, 20, 800, 900),
    ]

    # Grid overflow wraps to second layer with +24px offset
    rects_overflow = compute_layout_rects(5, (0, 0, 1000, 1000), mode="grid", cols=2, rows=2)
    assert len(rects_overflow) == 5
    assert rects_overflow[0] == (0, 0, 500, 500)
    assert rects_overflow[4] == (24, 24, 500, 500)

    # Horizontal: 1 row, 3 columns with 12px gap
    rects_h = compute_layout_rects(3, (0, 0, 1224, 800), mode="horizontal", gap_x=12)
    assert rects_h == [
        (0, 0, 400, 800),
        (412, 0, 400, 800),
        (824, 0, 400, 800),
    ]

    # Vertical: 2 rows, 1 column with 20px gap
    rects_v = compute_layout_rects(2, (100, 50, 1000, 820), mode="vertical", gap_y=20)
    assert rects_v == [
        (100, 50, 1000, 400),
        (100, 470, 1000, 400),
    ]

    # Cascade with default step 36
    rects_c = compute_layout_rects(3, (0, 0, 1000, 800), mode="cascade")
    assert rects_c == [
        (0, 0, 720, 624),
        (36, 36, 720, 624),
        (72, 72, 720, 624),
    ]

    assert compute_layout_rects(0, wa) == []
    with pytest.raises(ValueError):
        compute_layout_rects(2, wa, mode="spiral")


def test_window_layout_monitors_backward_compat_and_control(monkeypatch: pytest.MonkeyPatch):
    # Backward-compatible empty call
    assert arrange_windows_by_pids([], mode="grid")["arranged"] == 0
    assert control_windows_by_pids([], "minimize")["affected"] == 0

    with pytest.raises(ValueError):
        arrange_windows_by_pids([1234], mode="unknown")
    with pytest.raises(ValueError):
        control_windows_by_pids([1234], "explode")

    # On Windows, list_monitors() returns real displays (or valid list)
    if sys.platform == "win32":
        mons = list_monitors()
        assert isinstance(mons, list)
        if mons:
            assert mons[0]["index"] == 0
            assert len(mons[0]["work_area"]) == 4
            assert mons[0]["dpi_x"] >= 72

    # Mock Win32 helpers to verify arrange_windows_by_pids & control_windows_by_pids deterministically
    monkeypatch.setattr(window_layout.sys, "platform", "win32")
    monkeypatch.setattr(
        window_layout,
        "list_monitors",
        lambda: [
            {"index": 0, "device": "DISPLAY1", "work_area": [0, 0, 1920, 1040], "is_primary": True, "dpi_x": 96, "dpi_y": 96, "scale": 1.0},
            {"index": 1, "device": "DISPLAY2", "work_area": [1920, 0, 1600, 900], "is_primary": False, "dpi_x": 144, "dpi_y": 144, "scale": 1.5},
        ],
    )

    user32 = Mock()
    monkeypatch.setattr(ctypes, "windll", types.SimpleNamespace(user32=user32), raising=False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(window_layout, "owns_browser_windows", lambda pid: pid in (1001, 1002))
    monkeypatch.setattr(window_layout, "browser_window_threads", lambda pids: sorted(pids, reverse=True))
    user32.EnumThreadWindows.side_effect = lambda tid, cb, arg: all(
        cb(h, arg) for h in ((102,) if tid == 1002 else (103, 101))
    )
    user32.GetWindowThreadProcessId.side_effect = lambda h, p: setattr(p._obj, "value", 1002 if h == 102 else 1001)
    user32.GetWindow.return_value = user32.GetWindowLongW.return_value = 0
    user32.GetWindowTextLengthW.return_value = 5
    user32.IsIconic.return_value = False
    user32.IsZoomed.side_effect = lambda h: h == 102
    user32.MonitorFromRect.return_value = user32.MonitorFromWindow.return_value = 2

    def class_name(hwnd, buf, size):
        buf.value = "IME" if hwnd == 103 else "Chrome_WidgetWin_1"
        return len(buf.value)

    def rect(hwnd, ptr):
        ptr._obj.right, ptr._obj.bottom = 800, 600
        return True

    user32.GetClassNameW.side_effect = class_name
    user32.GetWindowRect.side_effect = rect

    res = arrange_windows_by_pids([1001, 1002], mode="horizontal", monitor_index=1, gap_x=10)
    assert res["arranged"] == 2
    assert res["monitor_index"] == 1
    assert res["work_area"] == [1600, 900]
    assert user32.SetWindowPos.call_args_list == [
        call(101, 0, 1920, 0, 795, 900, 0x4214),
        call(102, 0, 2725, 0, 795, 900, 0x4214),
    ]
    user32.ShowWindowAsync.assert_called_once_with(102, 4)
    user32.ShowWindow.assert_not_called()
    user32.MoveWindow.assert_not_called()
    user32.SetForegroundWindow.assert_not_called()
    user32.SetWindowPos.reset_mock()

    for act in ("minimize", "restore", "bring_to_front", "topmost", "notopmost"):
        cres = control_windows_by_pids([1001, 1002], act)
        assert cres["affected"] == 2
        assert cres["action"] == act
    assert user32.SetWindowPos.call_count == 4  # 2 windows x (topmost + notopmost)
    assert user32.SetForegroundWindow.call_args_list == [call(101), call(102)]


# ===========================================================================
# 3. RPA Store, TOTP, Step Execution, Branching, Loops & Scheduler
# ===========================================================================

def test_totp_rfc6238_and_template_rendering():
    # RFC 6238 SHA-1 test secret ("12345678901234567890" in Base32)
    rfc_secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"
    assert generate_totp(rfc_secret, timestamp=59, digits=6) == "287082"
    assert generate_totp(rfc_secret, timestamp=1111111109, digits=6) == "081804"
    # Whitespace/dashes tolerated
    assert generate_totp("gezd gnbv-gy3t qojq gezd gnbv gy3t qojq", timestamp=59, digits=6) == "287082"

    with pytest.raises(ValueError):
        generate_totp("")

    # Template variable rendering including nested profile fields
    rendered = render_template(
        "Hello {{profile.name}} #{{loop_index}} -> {{item}} ({{missing}})",
        {"profile": {"name": "Shop-01"}, "loop_index": 2, "item": "shoes"},
    )
    assert rendered == "Hello Shop-01 #2 -> shoes ({{missing}})"


def test_rpa_store_templates_crud_and_validation(tmp_db_path: Path):
    store = RPAStore(db_path=tmp_db_path)
    wfs = store.list_workflows()
    assert len(wfs) == len(BUILTIN_TEMPLATES)
    assert {w["id"] for w in wfs} == {"tpl-ip-fp-check", "tpl-site-warmup"}

    # Create custom workflow
    created = store.create_workflow(
        name="My Workflow",
        steps=[{"type": "goto", "url": "https://example.com"}, {"type": "wait", "ms": 100}],
        description="desc",
        variables={"k": "v"},
        schedule={"enabled": True, "type": "interval", "interval_minutes": 15, "profile_ids": ["p1"]},
    )
    assert store.get_workflow(created["id"])["name"] == "My Workflow"

    updated = store.update_workflow(created["id"], name="Renamed", enabled=False)
    assert updated["name"] == "Renamed"
    assert updated["enabled"] is False

    # Deleting a built-in template does not resurrect it on next store open
    assert store.delete_workflow("tpl-ip-fp-check") is True
    store2 = RPAStore(db_path=tmp_db_path)
    assert store2.get_workflow("tpl-ip-fp-check") is None
    assert store2.get_workflow(created["id"])["name"] == "Renamed"

    # Validation checks
    with pytest.raises(ValueError):
        validate_steps([{"type": "unknown_step"}])
    with pytest.raises(ValueError):
        validate_steps([{"type": "if_selector", "then": []}])  # missing selector
    with pytest.raises(ValueError):
        validate_steps([{"type": "loop", "count": 99999, "steps": []}])


def test_rpa_engine_all_steps_branching_loops_and_totp(tmp_db_path: Path, profile_store: ProfileStore):
    prof = profile_store.create(
        name="Seller-01",
        profile_id="p-seller",
        account_user="seller@example.com",
        account_pass="SuperSecretPass!",
        totp_secret="GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ",
    )
    mgr = FakeBrowserManager(store=profile_store)
    mgr.selector_exists["#cookie-banner"] = True
    mgr.selector_exists["#missing-modal"] = False
    mgr.extract_values["h1"] = "Welcome Seller"
    mgr.extract_values[".tag"] = ["alpha", "beta"]

    rpa_store = RPAStore(db_path=tmp_db_path)
    engine = RPAEngine(mgr, rpa_store)

    wf = rpa_store.create_workflow(
        name="Full 13-Step Test",
        variables={"base_url": "https://shop.test"},
        steps=[
            {"type": "goto", "url": "{{base_url}}/login"},
            {"type": "wait", "ms": 1},
            {"type": "type", "selector": "#user", "text": "{{profile.account_user}}"},
            {"type": "type", "selector": "#pass", "text": "{{profile.account_pass}}"},
            {"type": "totp_type", "selector": "#otp"},
            {"type": "click", "selector": "#submit"},
            {"type": "press_key", "key": "Enter"},
            {"type": "scroll", "delta_y": 300},
            {"type": "eval_js", "expression": "document.title", "save_as": "eval_out"},
            {"type": "extract", "selector": "h1", "attribute": "innerText", "save_as": "title_text"},
            {"type": "extract", "selector": ".tag", "attribute": "innerText", "all": True, "save_as": "tags"},
            {
                "type": "if_selector",
                "selector": "#cookie-banner",
                "exists": True,
                "then": [{"type": "click", "selector": "#accept-cookie"}],
                "else": [{"type": "click", "selector": "#never-clicked"}],
            },
            {
                "type": "if_selector",
                "selector": "#missing-modal",
                "exists": True,
                "then": [{"type": "click", "selector": "#should-not-run"}],
                "else": [{"type": "press_key", "key": "Escape"}],
            },
            {
                "type": "loop",
                "items": "tags",
                "var": "cur_tag",
                "steps": [{"type": "goto", "url": "{{base_url}}/tag/{{cur_tag}}"}],
            },
            {
                "type": "loop",
                "count": 2,
                "steps": [{"type": "scroll", "delta_y": 100}],
            },
            {"type": "screenshot", "filename": "shot_{{profile.id}}.png"},
            {"type": "clear_cookies"},
        ],
    )

    run = asyncio.run(engine.start_run(wf["id"], [prof.id], concurrency=1, wait=True))
    assert run["status"] == "succeeded"
    pdata = run["results"][prof.id]
    assert pdata["status"] == "succeeded"
    assert pdata["extracted"]["title_text"] == "Welcome Seller"
    assert pdata["extracted"]["tags"] == ["alpha", "beta"]

    # Verify branching executed `then` for #cookie-banner and `else` for #missing-modal
    clicked_selectors = [d.get("selector") for _, act, d in mgr.calls if act == "click"]
    assert "#accept-cookie" in clicked_selectors
    assert "#never-clicked" not in clicked_selectors
    assert "#should-not-run" not in clicked_selectors

    pressed_keys = [d.get("key") for _, act, d in mgr.calls if act == "press_key"]
    assert pressed_keys == ["Enter", "Escape"]

    # Verify loop over extracted items visited both tags
    gotos = [d["url"] for _, act, d in mgr.calls if act == "goto"]
    assert gotos == [
        "https://shop.test/login",
        "https://shop.test/tag/alpha",
        "https://shop.test/tag/beta",
    ]

    # Verify TOTP typed 6 numeric digits and secret/password never leaked into persisted step logs
    otp_calls = [d for _, act, d in mgr.calls if act == "type_text" and d.get("selector") == "#otp"]
    assert len(otp_calls) == 1
    assert len(otp_calls[0]["text"]) == 6 and otp_calls[0]["text"].isdigit()

    serialized_logs = json.dumps(pdata["steps"])
    assert "SuperSecretPass!" not in serialized_logs
    assert "GEZDGNBVGY3TQOJQ" not in serialized_logs


def test_rpa_concurrency_partial_failure_and_cancellation(tmp_db_path: Path):
    async def _run() -> None:
        mgr = FakeBrowserManager()
        mgr.step_delay_s = 0.03
        mgr.fail_profiles = {"p-bad"}

        store = RPAStore(db_path=tmp_db_path)
        engine = RPAEngine(mgr, store)

        wf = store.create_workflow(
            name="Concurrent Test",
            steps=[{"type": "goto", "url": "https://example.com"}],
        )

        # Concurrency cap = 2 across 5 profiles (1 fails -> partial)
        run = await engine.start_run(
            wf["id"],
            ["p-1", "p-2", "p-bad", "p-3", "p-4"],
            concurrency=2,
            wait=True,
        )
        assert run["status"] == "partial"
        assert mgr.max_active_seen <= 2
        assert run["results"]["p-1"]["status"] == "succeeded"
        assert run["results"]["p-bad"]["status"] == "failed"

        # Cancellation test on slow workflow
        wf_slow = store.create_workflow(
            name="Slow Workflow",
            steps=[
                {"type": "wait", "ms": 2000},
                {"type": "goto", "url": "https://never.reached"},
            ],
        )
        started = await engine.start_run(wf_slow["id"], ["p-1"], concurrency=1, wait=False)
        assert started["status"] == "running"
        await asyncio.sleep(0.03)
        cancelled = await engine.cancel_run(started["id"])
        assert cancelled["status"] == "cancelled"
        assert cancelled["finished_at"] is not None

    asyncio.run(_run())


def test_rpa_scheduler_interval_and_daily(tmp_db_path: Path):
    now_dt = datetime.datetime(2026, 6, 15, 10, 0, 0, tzinfo=datetime.timezone.utc)
    now_ts = now_dt.timestamp()

    # Interval schedule: never run -> due; run 10 min ago with 30m interval -> not due; run 31m ago -> due
    wf_interval = {
        "id": "wf-int",
        "enabled": True,
        "last_run_at": None,
        "schedule": {"enabled": True, "type": "interval", "interval_minutes": 30, "profile_ids": ["p1"]},
    }
    assert is_schedule_due(wf_interval, now_ts=now_ts, use_utc=True) is True
    wf_interval["last_run_at"] = "2026-06-15T09:50:00Z"
    assert is_schedule_due(wf_interval, now_ts=now_ts, use_utc=True) is False
    wf_interval["last_run_at"] = "2026-06-15T09:29:00Z"
    assert is_schedule_due(wf_interval, now_ts=now_ts, use_utc=True) is True

    # Daily schedule at 09:30 UTC
    wf_daily = {
        "id": "wf-day",
        "enabled": True,
        "last_run_at": None,
        "schedule": {"enabled": True, "type": "daily", "daily_time": "09:30", "profile_ids": ["p1"]},
    }
    # At 09:00 UTC -> not due yet
    before_ts = datetime.datetime(2026, 6, 15, 9, 0, 0, tzinfo=datetime.timezone.utc).timestamp()
    assert is_schedule_due(wf_daily, now_ts=before_ts, use_utc=True) is False
    # At 10:00 UTC -> due (never run)
    assert is_schedule_due(wf_daily, now_ts=now_ts, use_utc=True) is True
    # Already ran today at 09:31 UTC -> not due again today
    wf_daily["last_run_at"] = "2026-06-15T09:31:00Z"
    assert is_schedule_due(wf_daily, now_ts=now_ts, use_utc=True) is False
    # Ran yesterday -> due today
    wf_daily["last_run_at"] = "2026-06-14T09:31:00Z"
    assert is_schedule_due(wf_daily, now_ts=now_ts, use_utc=True) is True

    # Live RPAScheduler.tick()
    async def _run_sched() -> None:
        mgr = FakeBrowserManager()
        store = RPAStore(db_path=tmp_db_path, seed_templates=False)
        engine = RPAEngine(mgr, store)
        wf = store.create_workflow(
            name="Scheduled Job",
            steps=[{"type": "goto", "url": "https://sched.test"}],
            schedule={"enabled": True, "type": "interval", "interval_minutes": 10, "profile_ids": ["p1"], "concurrency": 1},
        )
        sched = RPAScheduler(store, engine, tick_interval_s=60.0)
        triggered = await sched.tick()
        assert len(triggered) == 1
        assert triggered[0]["workflow_id"] == wf["id"]
        assert triggered[0]["trigger"] == "schedule"
        await asyncio.sleep(0.05)
        # Immediate second tick should NOT re-trigger (last_run_at just updated)
        triggered2 = await sched.tick()
        assert triggered2 == []
        await engine.shutdown()

    asyncio.run(_run_sched())


# ===========================================================================
# 4. aiohttp Routes Plugin Integration (/sync/*, /window-layout/*, /rpa/*)
# ===========================================================================

def test_routes_sync_rpa_full_http_contract(tmp_db_path: Path, monkeypatch: pytest.MonkeyPatch):
    async def _run() -> None:
        mgr = FakeBrowserManager()
        mgr._running_list = [
            {"profile_id": "p-master", "pid": 4001},
            {"profile_id": "p-slave", "pid": 4002},
        ]

        sessions = {
            "p-master": MockCDPSession(viewport=(1440, 900)),
            "p-slave": MockCDPSession(viewport=(1280, 720)),
        }

        async def _factory(pid: str) -> MockCDPSession:
            if pid not in sessions:
                raise ValueError(f"Profile {pid} is not running")
            return sessions[pid]

        from fpbrowser import routes_sync_rpa

        app = web.Application()
        app[ctx.MANAGER_KEY] = mgr
        app[routes_sync_rpa.SYNCER_KEY] = WindowSyncer(mgr, session_factory=_factory)
        app[routes_sync_rpa.RPA_STORE_KEY] = RPAStore(db_path=tmp_db_path)
        app[routes_sync_rpa.DISABLE_SCHEDULER_KEY] = True

        # Register via Wave 0 plugin auto-discovery
        report = discover_and_register_routes(app, modules=["fpbrowser.routes_sync_rpa"], strict=True)
        assert report["registered"] == ["fpbrowser.routes_sync_rpa"]

        # Patch layout Win32 calls inside routes module for deterministic test

        monkeypatch.setattr(
            routes_sync_rpa,
            "list_monitors",
            lambda: [{"index": 0, "device": "DISPLAY1", "work_area": [0, 0, 1920, 1040], "is_primary": True, "dpi_x": 96, "dpi_y": 96, "scale": 1.0}],
        )
        monkeypatch.setattr(
            routes_sync_rpa,
            "arrange_windows_by_pids",
            lambda pids, **kw: {"arranged": len(pids), "pids": pids, **kw},
        )
        monkeypatch.setattr(
            routes_sync_rpa,
            "control_windows_by_pids",
            lambda pids, action: {"affected": len(pids), "pids": pids, "action": action},
        )

        async with TestClient(TestServer(app)) as client:
            # --- /sync/* ---
            r = await client.get("/sync/status")
            assert r.status == 200
            assert (await r.json())["state"] == "idle"

            r = await client.post(
                "/sync/start",
                json={
                    "master_id": "p-master",
                    "slave_ids": ["p-slave"],
                    "jitter_ms": 15,
                    "sync_mouse_move": True,
                    "sync_scroll": True,
                    "sync_keyboard": True,
                    "sync_navigation": False,
                },
            )
            assert r.status == 200
            body = await r.json()
            assert body["running"] is True
            assert body["options"]["jitter_ms"] == 15

            r = await client.post("/sync/pause")
            assert r.status == 200 and (await r.json())["paused"] is True

            r = await client.post("/sync/resume")
            assert r.status == 200 and (await r.json())["paused"] is False

            r = await client.post("/sync/stop")
            assert r.status == 200 and (await r.json())["running"] is False

            # Pause while stopped -> 400
            r = await client.post("/sync/pause")
            assert r.status == 400

            # --- /window-layout/* ---
            r = await client.get("/window-layout/monitors")
            assert r.status == 200
            mon_data = await r.json()
            assert mon_data["count"] == 1
            assert mon_data["monitors"][0]["work_area"] == [0, 0, 1920, 1040]

            r = await client.post(
                "/window-layout/arrange",
                json={"profile_ids": ["p-master", "p-slave"], "mode": "grid", "monitor_index": 0, "cols": 2, "gap_x": 6, "gap_y": 6},
            )
            assert r.status == 200
            arr = await r.json()
            assert arr["arranged"] == 2
            assert arr["pids"] == [4001, 4002]
            assert arr["gap_x"] == 6

            r = await client.post(
                "/window-layout/control",
                json={"profile_ids": ["p-slave"], "action": "topmost"},
            )
            assert r.status == 200
            ctrl = await r.json()
            assert ctrl["affected"] == 1
            assert ctrl["pids"] == [4002]
            assert ctrl["action"] == "topmost"

            # --- /rpa/* ---
            r = await client.get("/rpa/workflows")
            assert r.status == 200
            wfs = await r.json()
            assert wfs["total"] == 2  # 2 built-in templates

            r = await client.post(
                "/rpa/workflows",
                json={
                    "name": "API Created Flow",
                    "steps": [{"type": "goto", "url": "https://api.test"}],
                },
            )
            assert r.status == 201
            wf = await r.json()
            wid = wf["id"]

            r = await client.patch(f"/rpa/workflows/{wid}", json={"name": "API Updated Flow"})
            assert r.status == 200
            assert (await r.json())["name"] == "API Updated Flow"

            r = await client.post(
                f"/rpa/workflows/{wid}/run",
                json={"profile_ids": ["p-master", "p-slave"], "concurrency": 2, "wait": True},
            )
            assert r.status == 200
            run_data = await r.json()
            assert run_data["status"] == "succeeded"
            run_id = run_data["id"]

            r = await client.get("/rpa/runs")
            assert r.status == 200
            runs_list = await r.json()
            assert runs_list["total"] >= 1

            r = await client.post(f"/rpa/runs/{run_id}/cancel")
            assert r.status == 200

            r = await client.delete(f"/rpa/workflows/{wid}")
            assert r.status == 200

            # 404 on deleted workflow
            r = await client.get(f"/rpa/workflows/{wid}")
            assert r.status == 404

    asyncio.run(_run())
