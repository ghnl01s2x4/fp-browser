"""Offline Win32 display probes and WebView2 host visibility regressions."""

import ctypes
import threading
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from fpbrowser import desktop, window_layout as layout
from test_c10b_adspower_ui import HTML, JS, run_js


@pytest.fixture
def displays(monkeypatch):
    api = Mock()
    api.count = 1
    monkeypatch.setattr(layout, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "WinDLL", lambda _: api, raising=False)
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=api), raising=False)
    monkeypatch.setattr(ctypes, "WINFUNCTYPE", ctypes.CFUNCTYPE, raising=False)
    monkeypatch.setattr(layout, "_get_monitor_dpi", Mock(return_value=(96, 96)))

    def device(_, index, ptr, flags):
        if index >= api.count:
            return False
        ptr._obj.DeviceName = f"Display{index + 1}"
        ptr._obj.StateFlags = 1
        return True

    def info(handle, ptr):
        m = ptr._obj
        m.szDevice = f"Display{handle}"
        m.dwFlags = int(handle == 1)
        for rect in (m.rcWork, m.rcMonitor):
            rect.left, rect.right = (handle - 1) * 1920, handle * 1920
            rect.bottom = 1080
        return True

    api.EnumDisplayDevicesW.side_effect = device
    api.GetMonitorInfoW.side_effect = info
    api.EnumDisplayMonitors.side_effect = lambda _, __, cb, ___: all(
        cb(handle, None, None, 0) for handle in range(1, api.count + 1)
    )
    layout.clear_monitor_cache()
    yield api
    layout.clear_monitor_cache()


def test_monitor_cache_isolated_until_expiry_or_refresh(displays, monkeypatch):
    now = 100.0
    monkeypatch.setattr(layout, "time", SimpleNamespace(monotonic=lambda: now))
    first = layout.list_monitors()
    first[0]["device"] = "edited"
    first[0]["work_area"][0] = first[0]["bounds"][0] = 99
    now += 14.99
    cached = layout.list_monitors()
    assert cached[0]["device"] == "Display1"
    assert cached[0]["work_area"] == cached[0]["bounds"] == [0, 0, 1920, 1080]
    cached[0]["bounds"].clear()
    assert layout.list_monitors()[0]["bounds"] == [0, 0, 1920, 1080]
    assert displays.EnumDisplayDevicesW.call_count == 2  # one device, then end of list
    assert displays.EnumDisplayMonitors.call_count == layout._get_monitor_dpi.call_count == 1

    now = 115.0
    layout.list_monitors()
    assert displays.EnumDisplayMonitors.call_count == 2
    layout.list_monitors(refresh=True)
    assert displays.EnumDisplayMonitors.call_count == 3
    layout.clear_monitor_cache()
    layout.list_monitors()
    assert displays.EnumDisplayMonitors.call_count == 4


def test_empty_probe_and_changed_provider_are_not_cache_hits(displays, monkeypatch):
    displays.count = 0
    assert layout.list_monitors() == []
    displays.count = 1
    assert layout.list_monitors()[0]["dpi_x"] == 96
    monkeypatch.setattr(layout, "_get_monitor_dpi", lambda _: (144, 144))
    assert layout.list_monitors()[0]["dpi_x"] == 144
    assert displays.EnumDisplayMonitors.call_count == 3


def test_arrange_retries_missing_display_once(displays, monkeypatch):
    assert len(layout.list_monitors()) == 1
    displays.count = 2
    monkeypatch.setattr(layout, "_find_windows_for_pids", lambda pids: [(101, pids[0])])
    monkeypatch.setattr(layout, "_still_owned", lambda *_: True)
    displays.IsIconic.return_value = displays.IsZoomed.return_value = False
    displays.MonitorFromRect.return_value = displays.MonitorFromWindow.return_value = 2
    displays.GetWindowRect.return_value = False
    result = layout.arrange_windows_by_pids([42], monitor_index=1)
    assert result["monitor_index"] == 1
    assert result["windows"][0]["rect"] == [1920, 0, 1920, 1080]
    assert displays.EnumDisplayMonitors.call_count == 2
    for index in (-1, 2):
        before = displays.EnumDisplayMonitors.call_count
        with pytest.raises(ValueError, match="monitor_index"):
            layout.arrange_windows_by_pids([42], monitor_index=index)
        assert displays.EnumDisplayMonitors.call_count == before + 1


@pytest.mark.parametrize("hidden", [True, False])
@pytest.mark.filterwarnings("error::pytest.PytestUnhandledThreadExceptionWarning")
def test_host_notification_uses_daemon_and_tolerates_closed_webview(hidden):
    called = threading.Event()
    calls = []

    def evaluate_js(script):
        calls.append((threading.current_thread(), script))
        called.set()
        if hidden:
            raise RuntimeError("WebView already closed")

    desktop._notify_host_hidden(SimpleNamespace(evaluate_js=evaluate_js), hidden)
    assert called.wait(2)
    worker, script = calls[0]
    assert worker is not threading.current_thread() and worker.daemon
    worker.join(2)
    assert not worker.is_alive()
    assert script == f"globalThis.__fpSetHostHidden && globalThis.__fpSetHostHidden({str(hidden).lower()});"


def test_studio_resumes_when_only_the_host_visibility_changes():
    run_js("""
        const events = new EventTarget();
        document.addEventListener = events.addEventListener.bind(events);
        document.dispatchEvent = events.dispatchEvent.bind(events);
        document.querySelector = () => ({addEventListener() {}});
        drawerOpen = () => false;
        refreshAll = () => {};
        initStudio();
        const calls = [];
        state.studioRecorder.recording = true;
        recorderPoll.stop = () => calls.push("stop");
        recorderPoll.start = () => calls.push("start");
        globalThis.__fpSetHostHidden(true);
        globalThis.__fpSetHostHidden(false);
        assert.deepEqual(calls, ["stop", "start"]);
    """)


def test_commit_default_and_background_monitor_requests():
    assert 'value="3800"' in HTML.split('id="set-min-free-commit"', 1)[1].split(">", 1)[0]
    assert "commitEl.value = s.min_free_commit_mb ?? 3800" in JS
    run_js("""
        (async () => {
          assert.equal(state.settings.min_free_commit_mb, 3800);
          state.view = "sync";
          let probes = 0;
          api = async path => path === "/window-layout/monitors" ? {monitors:[{id:++probes}]} : {};
          toast = message => assert.fail(message);
          schedulePoll = refreshAuditLogs = renderShell = renderProfiles = renderGroups =
            renderProxies = refreshClashFilter = renderExtensions = renderBookmarks =
            renderSync = renderRPA = renderAI = renderSettings = renderRecycle = () => {};
          await refreshAll({background:true});
          assert.equal(probes, 1);
          const first = state.monitors;
          await refreshAll({background:true});
          assert.equal(probes, 1);
          assert.equal(state.monitors, first);
          await refreshAll();
          assert.equal(probes, 2);
          assert.deepEqual(state.monitors, [{id:2}]);
        })().catch(e => { console.error(e); process.exitCode = 1; });
    """)
