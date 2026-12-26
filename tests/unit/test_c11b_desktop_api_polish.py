"""Desktop/API regression tests: mocked WinForms, disposable data and ephemeral loopback."""

from __future__ import annotations

import asyncio
import ctypes
import json
import os
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, Mock

import httpx
import pytest
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import context as ctx, daemon_client, desktop, routes_sync_rpa, server
from fpbrowser.daemon_client import DaemonClient
from fpbrowser.totp import generate_totp
from fpbrowser.transfer import import_profiles_csv


def _native_window(monkeypatch, owner):
    api = Mock()
    monkeypatch.setattr(desktop, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(ctypes, "windll", SimpleNamespace(user32=api), raising=False)
    api.GetWindowThreadProcessId.side_effect = lambda h, p: setattr(p._obj, "value", owner) or 1
    window = MagicMock()
    window.native.Handle.ToInt64.return_value = 0x123456789
    window.native.WindowState = "Minimized"
    return window, api


def test_show_window_restores_and_removes_topmost(tmp_fp_home, monkeypatch):
    window, api = _native_window(monkeypatch, os.getpid())
    webview = MagicMock()
    webview.create_window.return_value = window
    thread = Mock(return_value=Mock(startup_error=None))
    monkeypatch.setitem(sys.modules, "webview", webview)
    monkeypatch.setattr(desktop, "_probe_existing_instance", lambda *_: "free")
    monkeypatch.setattr(desktop, "_EmbeddedServerThread", thread)
    monkeypatch.setattr(desktop, "_configure_windows_desktop_environment", lambda: None)
    monkeypatch.setattr(desktop, "_load_window_geometry", lambda: {})
    webview.start.side_effect = lambda **kw: thread.call_args.kwargs["on_show_window"]("sync")
    desktop.run_desktop(port=0, minimize_to_tray=False)

    window.show.assert_called_once_with()
    window.restore.assert_called_once_with()
    assert "sync" in window.evaluate_js.call_args.args[0]
    assert [c[0] for c in api.method_calls] == [
        "GetWindowThreadProcessId", "ShowWindow", "SetWindowPos", "SetWindowPos", "SetForegroundWindow",
    ]
    assert all(c.args[0].value == 0x123456789 for c in api.method_calls)
    assert api.ShowWindow.call_args.args[1] == 9
    for call, after in zip(api.SetWindowPos.call_args_list, (-1, -2)):
        assert call.args[1].value == ctypes.c_void_p(after).value
        assert call.args[2:] == (0, 0, 0, 0, 0x43)


def test_raise_ignores_foreign_handles_and_preserves_maximized(monkeypatch):
    window, api = _native_window(monkeypatch, os.getpid() + 1)
    desktop._raise_win32_window(window)
    api.ShowWindow.assert_not_called()
    api.SetWindowPos.assert_not_called()
    api.SetForegroundWindow.assert_not_called()
    window, api = _native_window(monkeypatch, os.getpid())
    window.native.WindowState = "Maximized"
    api.SetWindowPos.side_effect = [OSError("transient failure"), True]
    desktop._raise_win32_window(window)
    api.ShowWindow.assert_not_called()
    assert api.SetWindowPos.call_args.args[1].value == ctypes.c_void_p(-2).value


@pytest.mark.parametrize("stamp,expected", [
    (server.CODE_STAMP, "attach"), ("old-build", "occupied"), (None, "attach"),
])
def test_attach_checks_build_and_keeps_legacy_index_check(tmp_fp_home, monkeypatch, stamp, expected):
    fields = {"counts": {}, "system_memory": {}}
    if stamp is not None:
        fields["code_stamp"] = stamp
    index = (server.WEB_DIR / "index.html").read_bytes()
    client = MagicMock()
    client.__enter__.return_value = client
    client.post.return_value = httpx.Response(200, json={"ok": False})

    def get(url, **kwargs):
        if url.endswith("/health"):
            return httpx.Response(200, json={"status": "ok"})
        if url.endswith("/system/info"):
            return httpx.Response(200, json=fields)
        return httpx.Response(200, content=index)

    client.get.side_effect = get
    monkeypatch.setattr(desktop.httpx, "Client", Mock(return_value=client))
    assert desktop._probe_existing_instance("127.0.0.1", 18001) == expected
    index = b"another console"
    assert desktop._probe_existing_instance("127.0.0.1", 18001) == "occupied"


def test_desktop_port_discovery_and_stamp(tmp_fp_home, monkeypatch):
    monkeypatch.delenv("FPBROWSER_API_URL", raising=False)
    monkeypatch.delenv("FPBROWSER_API_TOKEN", raising=False)
    original = DaemonClient.request
    calls = []

    async def request(self, method, path, *args, **kwargs):
        calls.append((self.base_url, method, path))
        if self.base_url == daemon_client.DEFAULT_API_URL:
            raise httpx.ConnectError("fixture: default port closed")
        return await original(self, method, path, *args, **kwargs)

    monkeypatch.setattr(DaemonClient, "request", request)

    async def run():
        app = server.create_app(port=0, desktop_mode=True, api_token="")
        async with TestServer(app) as live:
            addr = str(live.make_url("/")).rstrip("/")
            desktop._desktop_instance_file().write_text(json.dumps({"host": live.host, "port": live.port}))
            client = await DaemonClient.discover()
            assert client.base_url == addr
            assert client.info["code_stamp"] == server.CODE_STAMP == server._code_stamp()
            assert (await client.running())["count"] == 0
            assert calls == [
                (daemon_client.DEFAULT_API_URL, "GET", "/system/info"),
                (addr, "GET", "/system/info"), (addr, "GET", "/health"),
            ]
            assert (await daemon_client.probe_live_daemon())["desktop_mode"] is True
            monkeypatch.setenv("FPBROWSER_API_URL", daemon_client.DEFAULT_API_URL)
            assert await DaemonClient.discover() is None
            assert await DaemonClient(daemon_client.DEFAULT_API_URL).probe_live_daemon() is None

    asyncio.run(run())


def test_discovery_rejects_invalid_hints_and_wrong_owner(tmp_fp_home, monkeypatch):
    monkeypatch.delenv("FPBROWSER_API_URL", raising=False)
    hint = desktop._desktop_instance_file()
    for raw in ("{", "[]", '{"port":false}', '{"port":0}', '{"port":65536}', '{"port":1.5}',
                '{"port":8101,"host":"example.invalid"}', '{"port":8101,"host":[]}'):
        hint.write_text(raw)
        assert daemon_client._recorded_desktop_url() is None
    hint.write_text('{"port":8101,"host":"::1"}')
    assert daemon_client._recorded_desktop_url() == "http://[::1]:8101"
    request = AsyncMock()
    monkeypatch.setattr(DaemonClient, "request", request)
    other = {"service": "fpbrowser", "mcp_stdio_config": {"mcpServers": {
        "fpbrowser": {"cwd": str(tmp_fp_home.parent)},
    }}}

    async def run():
        request.side_effect = [httpx.HTTPStatusError("denied", request=Mock(), response=httpx.Response(401))]
        with pytest.raises(httpx.HTTPStatusError):
            await DaemonClient.discover()
        assert request.await_count == 1
        request.side_effect = [{"other": True}, {"unrelated": True}]
        assert await DaemonClient.discover() is None
        request.side_effect = [httpx.ConnectTimeout("closed"), other]
        with pytest.raises(RuntimeError, match="home"):
            await DaemonClient.discover()
        request.side_effect = [{"service": "fpbrowser"}]
        assert (await DaemonClient.discover()).base_url == daemon_client.DEFAULT_API_URL

    asyncio.run(run())


def test_cookie_import_preserves_http_only_and_normalizes_same_site(tmp_fp_home):
    async def run():
        app = server.create_app(port=0, api_token="")
        mgr = ctx.get_manager(app)
        mgr.set_cookies = AsyncMock(return_value={"added": 2})
        path = "/profiles/demo/cookies/import"
        async with TestClient(TestServer(app)) as client:
            raw = ("\ufeff# Netscape HTTP Cookie File\n# comment\n"
                   "#HttpOnly_.example.invalid\tTRUE\t/\tTRUE\t1893456000\tdemo\tone\n"
                   "example.invalid\tFALSE\t/other\tFALSE\t0\tblank\t\n")
            assert (await client.post(path, json={"text": raw})).status == 200
            first, second = mgr.set_cookies.await_args.args[1]
            assert first == {"name": "demo", "value": "one", "domain": ".example.invalid", "path": "/",
                             "secure": True, "httpOnly": True, "expires": 1893456000.0}
            assert not second["httpOnly"] and second["value"] == "" and "expires" not in second
            modes = ["NO_Restriction", "none", "lAx", " STRICT ", "unspecified"]
            items = [{"name": str(i), "value": "test", "sameSite": v} for i, v in enumerate(modes)]
            body = {"text": json.dumps({"cookies": items}), "default_domain": "example.invalid"}
            assert (await client.post(path, json=body)).status == 200
            assert [c.get("sameSite") for c in mgr.set_cookies.await_args.args[1]] == [
                "None", "None", "Lax", "Strict", None,
            ]

    asyncio.run(run())


def test_bom_csv_and_totp_uri(profile_store):
    result = import_profiles_csv(profile_store, "\ufeffname,notes\r\nsample,ok\r\n")
    assert result["imported"] == 1 and result["profiles"][0]["name"] == "sample"
    # RFC 6238 test vector, t = 59 seconds.
    formatted = "gezd gnbv-gy3tqojq gezdgnbv-gy3tqojq"
    raw = generate_totp(formatted, timestamp=59, digits=8)
    uri = "otpauth://totp/Test%3Ademo?secret=" + formatted.replace(" ", "%20") + "&digits=8"
    parsed = generate_totp(uri, timestamp=59)
    assert parsed["code"] == raw["code"] == "94287082"
    assert parsed["label"] == "Test:demo"


def test_pagination_rejects_negative_fractional_and_overflow(tmp_fp_home):
    async def run():
        app = server.create_app(port=0, api_token="")
        async with TestClient(TestServer(app)) as client:
            for path in ("/profiles", "/audit-logs", "/rpa/runs"):
                for key in ("offset", "limit"):
                    for value in ("-1", "", "abc", "2.5", "1_0", str(2**63)):
                        r = await client.get(path, params={key: value})
                        assert r.status == 400 and key in (await r.json())["error"], r.url
                assert (await client.get(path + "?offset=0&limit=0")).status == 200
            for path in ("/browser/list", "/group/list"):
                malformed = await client.post(path, data=b"{")
                assert malformed.status == 200 and (await malformed.json())["success"] is False
                for field in ("page", "pageSize"):
                    assert (await client.post(path, params={field: "-1"})).status == 400
                    for value in (-1, 1.2, True, None, [], {}, "abc", "1.0"):
                        r = await client.post(path, json={field: value})
                        data = await r.json()
                        assert r.status == 400 and data["success"] is False and field in data["msg"]
                for size in (0, 1001):
                    assert (await client.post(path, json={"pageSize": size})).status == 400
                valid = await client.post(path, json={"page": "0", "pageSize": "1"})
                assert valid.status == 200 and (await valid.json())["data"]["pageSize"] == 1

    asyncio.run(run())


def test_json_guards_run_before_actions(tmp_fp_home, monkeypatch):
    async def run():
        show = Mock()
        app = server.create_app(port=0, api_token="", on_show_window=show)
        mgr = ctx.get_manager(app)
        mgr.clash.test_nodes = AsyncMock(return_value=[])
        mgr.scroll = AsyncMock(return_value={})
        arrange = Mock(return_value={})
        monkeypatch.setattr(routes_sync_rpa, "arrange_windows_by_pids", arrange)
        async with TestClient(TestServer(app)) as client:
            for path in ("/profiles", "/system/show-window", "/totp/generate", "/kernels/register",
                         "/sync/start", "/studio/recorder/start",
                         "/compat/bitbrowser/toggle"):
                for raw in (b"{", b"[]", b"null", b'{"value":NaN}', b"\xff", b"[" * 1200):
                    r = await client.post(path, data=raw, headers={"Content-Type": "application/json"})
                    assert r.status == 400 and (await r.json())["error"], (path, raw[:20])
            for path, body in [
                ("/profiles/batch/create", {"count": []}),
                ("/profiles/demo/clone", {"count": -2}),
                ("/profiles/batch/start", {"delay_s": "inf"}),
                ("/profiles/demo/action", {"action": "snapshot", "max_elements": {}}),
                ("/profiles/demo/action", {"action": "tabs", "index": 1.1}),
                ("/proxies", {"host": "localhost", "port": []}),
                ("/compat/bitbrowser/toggle", {"enabled": False, "port": -1}),
                ("/clash/test", {"limit": 1.5}),
                ("/clash/test", {"timeout_ms": -1}),
                ("/totp/generate", {"secret": "MZXW6", "period": []}),
                ("/proxies/batch-check", {"concurrency": False}),
                ("/proxies/extract-preview", {"timeout": {}}),
                ("/sync/start", {"jitter_ms": -1}),
                ("/window-layout/arrange", {"cols": []}),
                ("/rpa/workflows/demo/run", {"concurrency": 1.5}),
                ("/studio/fast-replay", {"profile_ids": ["demo"], "concurrency": -1}),
            ]:
                r = await client.post(path, json=body)
                assert r.status == 400 and (await r.json())["error"], (path, body)
            mgr.clash.test_nodes.assert_not_awaited()
            show.assert_not_called()
            arrange.assert_not_called()
            assert not mgr.store.list()
            r = await client.post("/profiles/demo/action", json={"action": "scroll", "delta_y": -20})
            assert r.status == 200 and mgr.scroll.await_args.kwargs["delta_y"] == -20
            r = await client.post("/window-layout/arrange", json={"pids": [], "start_x": -100})
            assert r.status == 200 and arrange.call_args.kwargs["start_x"] == -100

    asyncio.run(run())
