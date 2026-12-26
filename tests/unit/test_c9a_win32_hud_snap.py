"""No live desktop mutations: simulate native handles, frame bounds and races."""

from __future__ import annotations

import ctypes
import os
import sys
from types import SimpleNamespace
from unittest.mock import Mock, call
from xml.etree import ElementTree

import pytest

from fpbrowser import desktop, desktop_entry, engine, process_guard, window_layout as layout
from fpbrowser.profiles import BrowserProfile
from scripts.build_desktop import write_windows_manifest


def test_webview_preserves_quoted_arguments_and_does_not_leak(monkeypatch):
    original = '--lang=zh-CN --custom="two words" --renderer-process-limit=3'
    merged = desktop_entry._webview_arguments(original)
    assert merged.startswith(original)
    assert merged.count("--renderer-process-limit=") == 1
    assert not {"--disable-gpu", "--disable-gpu-compositing", "--disable-direct-composition",
                "--disable-accelerated-video-decode", "--disable-accelerated-video-encode"} & set(merged.split())
    assert "--disable-background-networking" in merged.split()
    assert desktop_entry._webview_arguments(merged) == merged
    key = "WEBVIEW2_ADDITIONAL_BROWSER_ARGUMENTS"
    monkeypatch.setenv(key, merged)
    assert key not in engine.chromium_env()
    assert os.environ[key] == merged


def test_packaged_per_monitor_v2_precedes_winforms(tmp_path):
    root = ElementTree.parse(write_windows_manifest(tmp_path))
    assert root.findtext(".//{*}dpiAwareness") == "PerMonitorV2,PerMonitor"
    assert root.findtext(".//{*}dpiAware") == "true/pm"
    assert root.findtext(".//{*}longPathAware") == "true"


@pytest.mark.parametrize("platform,headed,density,launch,expected", [
    ("win32", True, True, True, True),
    ("win32", False, True, True, False),
    ("win32", True, False, True, True),
    ("win32", True, True, False, False),
    ("linux", True, True, True, False),
])
def test_compositor_and_initial_placement(tmp_path, monkeypatch, platform, headed, density, launch, expected):
    binary = tmp_path / "chrome.exe"
    binary.touch()
    monkeypatch.setattr(engine, "sys", SimpleNamespace(platform=platform))
    monkeypatch.setattr(engine, "ensure_windows_igpu_preference", Mock())
    monkeypatch.setattr(layout, "list_monitors", lambda: [{"work_area": [0, 0, 2560, 1528], "dpi_x": 144}])
    profile = BrowserProfile(id="test", name="test", geoip=False, headless=not headed,
                             window_size="900,700", seed="test", gpu_vendor="vendor", gpu_renderer="renderer")
    args = engine.build_launch_args(
        profile, settings={"high_density_mode": density}, binary_override=str(binary),
        cdp_port=19511 if launch else None,
    ).args
    assert any(arg.startswith("--window-position=") for arg in args) is expected
    assert not {"--disable-gpu", "--disable-webgl", "--use-angle", "--disable-gpu-compositing",
                "--start-maximized"} & {s.split("=")[0] for s in args}
    assert {"--fingerprint=test", "--fingerprint-gpu-vendor=vendor",
            "--fingerprint-gpu-renderer=renderer", "--window-size=900,700"} <= set(args)


def test_native_titlebar_rejects_other_process(monkeypatch):
    api, dwm = Mock(), Mock()
    monkeypatch.setattr(desktop, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=api, dwmapi=dwm), raising=False)
    api.GetWindowThreadProcessId.side_effect = lambda h, p: setattr(p._obj, "value", os.getpid() + 1) or 15
    native = Mock()
    native.Handle.ToInt64.return_value = 0x123456789
    desktop._apply_win32_window_polish(SimpleNamespace(native=native))
    api.FindWindowW.assert_not_called()
    dwm.DwmSetWindowAttribute.assert_not_called()
    api.SendMessageW.assert_not_called()


@pytest.fixture
def managed(tmp_path, monkeypatch):
    birth = Mock(return_value=123456789012345678)
    monkeypatch.setattr(process_guard, "_process_birth", birth)
    guard = process_guard.ProfileProcessGuard()
    guard.acquire_start("c9a", tmp_path / "profile")
    try:
        guard.mark_running("c9a", 101)
        yield guard, birth
    finally:
        guard.release_profile("c9a")


def test_ownership_stopping_reuse_and_query_failure(managed):
    guard, birth = managed
    assert process_guard.owns_browser_windows(101)
    assert not process_guard.owns_browser_windows(102)
    birth.return_value += 1
    assert not process_guard.owns_browser_windows(101)
    birth.return_value = None
    assert not process_guard.owns_browser_windows(101)
    birth.return_value = 123456789012345678
    guard.begin_stopping("c9a")
    assert not process_guard.owns_browser_windows(101)
    guard.release_profile("c9a")
    assert not process_guard.owns_browser_windows(101)


@pytest.fixture
def win32(monkeypatch, managed):
    api, dwm = Mock(), Mock()
    monkeypatch.setattr(layout, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=api, dwmapi=dwm), raising=False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(layout, "_resolve_work_area", lambda i: ((-1600, 0, 1600, 900), 0))
    monkeypatch.setattr(layout, "browser_window_threads", Mock(return_value=[901]))
    monkeypatch.setattr(layout, "time", Mock())
    api.SetThreadDpiAwarenessContext.return_value = 88
    api.MonitorFromWindow.return_value = api.MonitorFromRect.return_value = 1
    api.IsZoomed.return_value = api.IsIconic.return_value = False
    api.GetWindow.return_value = api.GetWindowLongW.return_value = 0
    api.IsWindowVisible.return_value = api.SetWindowPos.return_value = 1
    api.GetWindowTextLengthW.return_value = 6
    api.EnumThreadWindows.side_effect = lambda tid, cb, arg: all(cb(h, arg) for h in (55, 56))
    api.GetWindowThreadProcessId.side_effect = lambda h, p: setattr(p._obj, "value", 101 if h == 55 else 999) or 901
    api.GetClassNameW.side_effect = lambda h, buf, n: setattr(buf, "value", "Chrome_WidgetWin_1") or 18

    def rect(ptr, edges):
        ptr._obj.left, ptr._obj.top, ptr._obj.right, ptr._obj.bottom = edges
        return 1

    api.GetWindowRect.side_effect = lambda h, ptr: rect(ptr, (-7, 5, 810, 615))
    dwm.DwmGetWindowAttribute.side_effect = lambda h, attr, ptr, n: rect(ptr, (0, 6, 800, 606)) - 1
    return api, dwm


def test_thread_scope_frame_delta_and_dpi_restore(win32):
    api, dwm = win32
    assert layout.arrange_windows_by_pids([999])["arranged"] == 0
    layout.browser_window_threads.assert_not_called()
    result = layout.arrange_windows_by_pids([101, 999, 101])
    layout.browser_window_threads.assert_called_once_with({101})
    api.EnumWindows.assert_not_called()
    assert [c.args[0] for c in api.GetClassNameW.call_args_list] == [55]
    assert dwm.DwmGetWindowAttribute.call_args.args[1] == 9
    assert result["windows"] == [{"pid": 101, "hwnd": 55, "rect": [-1600, 0, 1600, 900]}]
    api.SetWindowPos.assert_called_once_with(55, 0, -1607, -1, 1617, 910, 0x4214)
    assert api.SetThreadDpiAwarenessContext.call_args_list[-2:] == [call(-4), call(88)]
    api.SetForegroundWindow.assert_not_called()
    api.SystemParametersInfoW.assert_not_called()


@pytest.mark.parametrize("failure", [OSError(), -1, 0])
def test_frame_failure_or_empty_bounds_use_raw_target(win32, failure):
    api, dwm = win32
    dwm.DwmGetWindowAttribute.side_effect = failure if isinstance(failure, OSError) else None
    dwm.DwmGetWindowAttribute.return_value = failure
    layout.arrange_windows_by_pids([101])
    api.SetWindowPos.assert_called_once_with(55, 0, -1600, 0, 1600, 900, 0x4214)


def test_remeasure_after_restore_and_monitor_change(win32):
    api, _ = win32
    api.IsZoomed.side_effect = [True, False, False]
    api.MonitorFromWindow.side_effect = [2, 1]
    layout.arrange_windows_by_pids([101])
    api.ShowWindowAsync.assert_called_once_with(55, 4)
    assert api.SetWindowPos.call_args_list == [
        call(55, 0, -1600, 0, 1600, 900, 0x4214),
        call(55, 0, -1607, -1, 1617, 910, 0x4214),
    ]


@pytest.mark.parametrize("action", [None, *layout.VALID_WINDOW_ACTIONS])
def test_recycled_hwnd_is_not_touched(win32, monkeypatch, action):
    api, _ = win32
    monkeypatch.setattr(layout, "_find_windows_for_pids", lambda _: [(56, 101)])
    if action:
        assert layout.control_windows_by_pids([101], action)["affected"] == 0
    else:
        assert layout.arrange_windows_by_pids([101])["arranged"] == 0
    api.ShowWindowAsync.assert_not_called()
    api.ShowWindow.assert_not_called()
    api.SetWindowPos.assert_not_called()
    api.SetForegroundWindow.assert_not_called()


@pytest.mark.skipif(sys.platform != "win32", reason="Win32 process handle")
def test_native_thread_snapshot_and_birth_are_read_only():
    assert process_guard._process_birth(os.getpid())
    assert process_guard.browser_window_threads({os.getpid()})
    assert not process_guard.owns_browser_windows(os.getpid())
