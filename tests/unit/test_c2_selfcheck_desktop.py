"""Offline C2 checks: isolated storage and mock dialogs, no GUI required."""

from __future__ import annotations

import asyncio
import base64
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import desktop
from fpbrowser.desktop_bridge import DesktopJSBridge
from fpbrowser.self_check import render_self_check_html
from fpbrowser.server import create_app


def test_check_page_is_self_contained_and_escapes_labels():
    page = render_self_check_html('"><script>alert(1)</script>')
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in page
    assert page.count("<script>") == 1
    assert not re.search(r"https?:|(?:src|href)\s*=\s*['\"](?!data:)|\bfetch\s*\(|XMLHttpRequest|@import", page, re.I)
    assert "default-src 'none'" in page
    assert "navigator.clipboard.writeText" in page
    assert "关联环境：" not in render_self_check_html()


def test_check_page_registered_with_auth(tmp_fp_home):
    async def run():
        async with TestClient(TestServer(create_app(api_token="local-test"))) as client:
            assert (await client.get("/self-check")).status == 401
            resp = await client.get("/self-check?profile_id=demo", headers={"Authorization": "Bearer local-test"})
            assert resp.status == 200
            assert resp.headers["Content-Type"] == "text/html; charset=utf-8"
            assert resp.headers["Cache-Control"] == "no-store"
            assert "default-src 'none'" in resp.headers["Content-Security-Policy"]
            assert await resp.text() == render_self_check_html("demo")

    asyncio.run(run())


@pytest.fixture
def bridge(monkeypatch):
    api = DesktopJSBridge("http://127.0.0.1:9322/")
    api._window = Mock()
    api._window.get_current_url.return_value = "http://127.0.0.1:9322/#settings"
    dialogs = SimpleNamespace(SAVE=1, OPEN=2, FOLDER=3)
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(FileDialog=dialogs))
    return api


def test_unattached_and_navigated_away(bridge):
    empty = DesktopJSBridge()
    for result in (empty.save_text_file("a.txt", ""), empty.save_base64_file("a.zip", ""),
                   empty.pick_folder(), empty.pick_file(), empty.open_folder()):
        assert result["ok"] is False and result["error"]
    for url in (None, "https://example.invalid/", "http://127.0.0.1:8000/", "http://127.0.0.1:9322/other"):
        bridge._window.get_current_url.return_value = url
        assert not bridge.pick_file()["ok"]
    bridge._window.create_file_dialog.assert_not_called()


def test_save_and_cancel(bridge, tmp_path):
    dialog = bridge._window.create_file_dialog
    text = tmp_path / "测试.json"
    binary = tmp_path / "archive.zip"
    dialog.side_effect = [(str(text),), str(binary), None]
    assert bridge.save_text_file("report.json", "内容\n")["ok"]
    dialog.assert_called_once_with(1, allow_multiple=False, save_filename="report.json", file_types=("All Files (*.*)",))
    assert text.read_bytes() == "内容\n".encode()
    payload = bytes(range(256))
    assert bridge.save_base64_file("archive.zip", base64.b64encode(payload).decode())["ok"]
    assert binary.read_bytes() == payload
    assert bridge.save_text_file("a.txt", "") == {"ok": False, "cancelled": True}


def test_invalid_input_never_opens_dialog(bridge):
    for name in ("", "..", "../x.txt", r"C:\tmp\a.csv", "a.txt:stream.txt", "con.txt", "a.cmd", "x\n.txt"):
        assert not bridge.save_text_file(name, "x")["ok"]
    assert not bridge.save_base64_file("archive.zip", "%%%")["ok"]
    assert not bridge.save_text_file("a.txt", "", "bad|filter")["ok"]
    bridge._window.create_file_dialog.assert_not_called()


def test_dialog_destination_and_navigation_are_checked(bridge, tmp_path):
    path = tmp_path / "existing.cmd"
    path.write_bytes(b"original")
    bridge._window.create_file_dialog.return_value = str(path)
    assert not bridge.save_text_file("a.txt", "overwrite")["ok"]
    assert path.read_bytes() == b"original"
    destination = tmp_path / "report.txt"
    bridge._window.create_file_dialog.return_value = str(destination)
    bridge._window.get_current_url.side_effect = ["http://127.0.0.1:9322/", "about:blank"]
    assert not bridge.save_text_file("a.txt", "not saved")["ok"]
    assert not destination.exists()


def test_legacy_picker_results(bridge, tmp_path, monkeypatch):
    monkeypatch.setitem(sys.modules, "webview", SimpleNamespace(FOLDER_DIALOG=4, OPEN_DIALOG=5))
    file = tmp_path / "example.crx"
    file.touch()
    dialog = bridge._window.create_file_dialog
    dialog.side_effect = [[str(tmp_path)], (str(file),), str(tmp_path), ()]
    assert bridge.pick_folder() == {"ok": True, "path": str(tmp_path)}
    dialog.assert_called_with(4, allow_multiple=False)
    assert bridge.pick_file() == {"ok": True, "path": str(file)}
    dialog.assert_called_with(5, allow_multiple=False)
    assert not bridge.pick_file()["ok"]
    assert bridge.pick_folder()["cancelled"]


def test_open_only_known_directories(bridge, tmp_fp_home, monkeypatch):
    explore = Mock()
    monkeypatch.setattr(os, "startfile", explore, raising=False)
    data = tmp_fp_home / "data"
    profile = data / "profiles" / "demo"
    for invalid in ("", "../demo", r"..\demo", "..", "NUL", "x.", "x:y", "/root", None):
        assert not bridge.open_folder("profile", invalid)["ok"]
    assert not bridge.open_folder(str(tmp_fp_home))["ok"]
    assert not bridge.open_folder("profile", "demo")["ok"]
    assert not profile.exists()
    explore.assert_not_called()
    profile.mkdir(parents=True)
    for target, path in (("data", data), ("logs", data / "logs"), ("profile", profile)):
        assert bridge.open_folder(target, "demo")["ok"]
        assert path.is_dir()
        explore.assert_called_with(str(path), "explore")
    resolve = Path.resolve
    monkeypatch.setattr(Path, "resolve", lambda p: tmp_fp_home.parent if p == profile else resolve(p))
    assert not bridge.open_folder("profile", "demo")["ok"]
    assert explore.call_count == 3


@pytest.mark.parametrize("probe, has_api", [("free", True), ("attach", False)])
def test_bridge_lifetime(monkeypatch, probe, has_api):
    server = Mock(startup_error=None)
    monkeypatch.setattr(desktop, "_probe_existing_instance", lambda *args: probe)
    monkeypatch.setattr(desktop, "_EmbeddedServerThread", Mock(return_value=server))
    webview = MagicMock()
    monkeypatch.setitem(sys.modules, "webview", webview)

    def start(**kwargs):
        api = webview.create_window.call_args.kwargs["js_api"]
        if has_api:
            assert isinstance(api, DesktopJSBridge)
            assert api._window is webview.create_window.return_value
        else:
            assert api is None

    webview.start.side_effect = start
    desktop.run_desktop(minimize_to_tray=False)
    webview.start.assert_called_once()
    if has_api:
        assert webview.create_window.call_args.kwargs["js_api"]._window is None
        server.shutdown_sync.assert_called_once()


def test_unready_server_does_not_expose_bridge(monkeypatch):
    server = Mock()
    server.ready_event.wait.return_value = False
    monkeypatch.setattr(desktop, "_probe_existing_instance", lambda *args: "free")
    monkeypatch.setattr(desktop, "_EmbeddedServerThread", Mock(return_value=server))
    webview = Mock()
    monkeypatch.setitem(sys.modules, "webview", webview)
    with pytest.raises(RuntimeError, match="Timed out"):
        desktop.run_desktop()
    server.shutdown_sync.assert_called_once()
    webview.create_window.assert_not_called()


def test_expand_accept_languages_and_launch_args():
    from fpbrowser.engine import build_launch_args, expand_accept_languages
    from fpbrowser.profiles import BrowserProfile

    assert expand_accept_languages("ja-JP") == "ja-JP,ja,en-US,en"
    assert expand_accept_languages("zh-CN") == "zh-CN,zh,en-US,en"
    assert expand_accept_languages("en-US") == "en-US,en"
    assert expand_accept_languages("en-GB") == "en-GB,en,en-US"
    assert expand_accept_languages("fr-FR, fr") == "fr-FR,fr"

    prof = BrowserProfile(id="loc-test", name="loc-test", locale="ja-JP", geoip=False)
    plan = build_launch_args(prof, binary_override="chrome.exe")
    assert "--fingerprint-locale=ja-JP,ja,en-US,en" in plan.args


def test_self_check_includes_12_surface_probes_and_global_hotkey_cleanup():
    page = render_self_check_html("prof-01")
    for token in (
        "navigator.webdriver",
        "UNMASKED_RENDERER_WEBGL",
        "OfflineAudioContext",
        "RTCPeerConnection",
        "hardwareConcurrency",
        "deviceMemory",
        "surface-results",
    ):
        assert token in page

    hk = desktop._GlobalSyncHotkeyThread(lambda: None)
    hk.start()
    assert hk.ready_event.wait(timeout=3.0)
    hk.stop()
    assert not hk.is_alive()


def test_profile_startup_url_resolution_for_email_notes_and_sessions(tmp_path):
    from fpbrowser.engine import build_launch_args, resolve_profile_startup_urls
    from fpbrowser.profiles import BrowserProfile

    # 1. Explicit site_url without scheme is normalized and passed to Chromium
    p_site = BrowserProfile(id="p1", name="Site", site_url="outlook.live.com/mail/", geoip=False)
    plan1 = build_launch_args(p_site, cdp_port=19210, headless=False, binary_override="chrome.exe")
    assert plan1.args[-1] == "https://outlook.live.com/mail/"

    # 2. Email inbox link inside notes (e.g. '收信API: https://...') auto-opens in interactive GUI mode
    p_note = BrowserProfile(
        id="p2",
        name="Acct-01",
        account_user="demo@163.com",
        notes="收信API: https://mail-api.example.test/api/email?token=abc123",
        geoip=False,
    )
    urls_gui, restore_gui = resolve_profile_startup_urls(p_note, headless=False)
    assert urls_gui == ["https://mail-api.example.test/api/email?token=abc123"]
    assert restore_gui is False
    # Headless automation stays clean unless explicit site_url/startup_urls are given
    urls_hl, restore_hl = resolve_profile_startup_urls(p_note, headless=True)
    assert urls_hl == [] and restore_hl is False

    # 3. Existing Chromium Default/Sessions triggers --restore-last-session when no URLs are set
    sessions_dir = tmp_path / "Default" / "Sessions"
    sessions_dir.mkdir(parents=True)
    (sessions_dir / "Tabs_1337").write_bytes(b"tabdata")
    p_sess = BrowserProfile(id="p3", name="mail-outlook", geoip=False)
    plan_sess = build_launch_args(
        p_sess, user_data_dir=tmp_path, cdp_port=19211, headless=False, binary_override="chrome.exe"
    )
    assert "--restore-last-session" in plan_sess.args

    # 4. Brand-new profile with @163.com or mail-outlook name infers webmail URL
    p_163 = BrowserProfile(id="p4", name="NewMail", account_user="user@163.com", geoip=False)
    urls_163, _ = resolve_profile_startup_urls(p_163, headless=False)
    assert urls_163 == ["https://mail.163.com/"]
