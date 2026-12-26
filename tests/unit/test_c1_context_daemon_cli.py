"""C1 contracts: isolated local stores, real loopback HTTP, no live Chromium required."""

from __future__ import annotations

import asyncio
import base64
import json
import os
from pathlib import Path
import subprocess
import sys
import types
from unittest.mock import AsyncMock, Mock
import warnings

import httpx
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from aiohttp.web_exceptions import NotAppKeyWarning

import fpbrowser
from fpbrowser import cli, context as ctx, mcp_server, routes_sync_rpa
from fpbrowser.audit import AuditStore
from fpbrowser.daemon_client import DaemonClient, probe_live_daemon
from fpbrowser.kernels import KernelManager
from fpbrowser.profiles import ProfileStore
from fpbrowser.rpa import RPAStore
from fpbrowser.server import create_app


def test_context_keys_and_folder_boundaries(tmp_fp_home, monkeypatch):
    fake = types.ModuleType("fpbrowser.self_check")

    async def check(request):
        return web.json_response({"port": request.app[ctx.PORT_KEY]})

    fake.handle_self_check = check
    monkeypatch.setitem(sys.modules, fake.__name__, fake)
    show = Mock()
    explore = Mock()
    monkeypatch.setattr(os, "startfile", explore, raising=False)

    async def run():
        with warnings.catch_warnings():
            warnings.simplefilter("error", NotAppKeyWarning)
            app = create_app(api_token="", desktop_mode=True, on_show_window=show, port=9111)
            assert all(isinstance(key, web.AppKey) for key in app)
            context = app[ctx.APP_CONTEXT_KEY]
            assert context.manager is ctx.get_manager(app)
            assert context.settings is ctx.get_settings(app)
            assert context.syncer is app[routes_sync_rpa.SYNCER_KEY]
            assert context.install_state is app[ctx.INSTALL_STATE_KEY]
            assert ctx.get_manager({"manager": 1, ctx.MANAGER_KEY: 2}) == 2
            assert ctx.get_settings({"settings": context.settings}) is context.settings
            async with TestClient(TestServer(app)) as client:
                assert (await (await client.get("/self-check")).json())["port"] == 9111
                assert (await (await client.get("/system/info")).json())["desktop_mode"]
                assert (await client.post("/system/show-window")).status == 200
                show.assert_called_once_with()
                url = "/system/open-folder"
                for target, rel in [
                    ("home", "."), ("data", "data"), ("logs", "data/logs"),
                    ("extensions", "data/extensions"), ("profile", "data/profiles/demo-1"),
                ]:
                    body = {"target": target, "dry_run": True, "profile_id": "demo-1"}
                    resp = await client.post(url, json=body)
                    assert resp.status == 200
                    assert await resp.json() == {"ok": True, "path": str((tmp_fp_home / rel).resolve())}
                explore.assert_not_called()
                assert not (tmp_fp_home / "data" / "profiles" / "demo-1").exists()
                for pid in ("..", "../bad", r"..\bad", "x:n", "/abs", "trailing.", None, 123):
                    body = {"target": "profile", "profile_id": pid, "dry_run": True}
                    assert (await client.post(url, json=body)).status == 400
                for body in ([], {"target": "elsewhere"}, {"target": "home", "dry_run": "false"}):
                    assert (await client.post(url, json=body)).status == 400
                if os.name == "nt":
                    assert (await client.post(url, json={"target": "home"})).status == 200
                    explore.assert_called_once_with(str(tmp_fp_home.resolve()), "explore")
                # Simulate a junction even on Windows agents lacking symlink privileges.
                resolve = Path.resolve
                link = tmp_fp_home / "data" / "logs"

                def redirected(path, *args, **kwargs):
                    return tmp_fp_home.parent if path == link else resolve(path, *args, **kwargs)

                monkeypatch.setattr(Path, "resolve", redirected)
                assert (await client.post(url, json={"target": "logs", "dry_run": True})).status == 400

    asyncio.run(run())


def test_windowed_logging(tmp_fp_home):
    # Use a child to avoid replacing pytest capture streams and root handlers.
    script = """
import logging, sys
from logging.handlers import RotatingFileHandler
from fpbrowser.logging_setup import setup_logging
sys.stdout = sys.stderr = None
logging.basicConfig()
setup_logging()
path = setup_logging('info')
print('safe')
print('safe', file=sys.stderr)
handlers = logging.getLogger().handlers
assert len(handlers) == 1 and isinstance(handlers[0], RotatingFileHandler)
assert (handlers[0].maxBytes, handlers[0].backupCount) == (5 * 1024 * 1024, 3)
logging.info('first')
handlers[0].doRollover()
logging.info('second')
setup_logging(log_to_file=False)
assert not logging.getLogger().handlers
"""
    subprocess.run([sys.executable, "-c", script], check=True, timeout=20)
    path = tmp_fp_home / "data" / "logs" / "fpbrowser.log"
    assert "second" in path.read_text(encoding="utf-8")
    assert Path(str(path) + ".1").read_text(encoding="utf-8").count("first") == 1


async def _tool(mcp, name, **params):
    result = await mcp.call_tool(name, params)
    blocks = result[0] if isinstance(result, tuple) else result
    return json.loads(blocks[0].text)


async def _cli(*args):
    proc = await asyncio.create_subprocess_exec(
        sys.executable, "-m", "fpbrowser", *args,
        stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        env={**os.environ, "PYTHONIOENCODING": "utf-8"},
    )
    out, err = await asyncio.wait_for(proc.communicate(), timeout=20)
    assert proc.returncode == 0, err.decode()
    return json.loads(out)


def test_cli_mcp_share_live_daemon_without_owning_it(tmp_fp_home, monkeypatch):
    async def run():
        token = "synthetic-local-test"
        app = create_app(api_token=token)
        manager = ctx.get_manager(app)
        manager.store.create("One", profile_id="one")
        manager.store.create("Two", profile_id="two")
        running = {}

        async def start(pid, *, headless):
            running[pid] = {"profile_id": pid, "pid": len(running) + 10, "headless": headless}
            return dict(running[pid])

        async def stop(pid):
            return running.pop(pid, None) is not None

        manager.start = start
        manager.stop = stop
        manager.list_running = lambda: list(running.values())
        manager.stop_all = AsyncMock(side_effect=running.clear)
        manager.snapshot = AsyncMock(return_value={"title": "Local fixture"})
        manager.manage_tabs = AsyncMock(return_value={"active": 1})
        manager.goto = AsyncMock(return_value={"url": "about:blank"})
        manager.scroll = AsyncMock(return_value={"y": 42})
        manager.click = AsyncMock(return_value={"clicked": True})
        manager.type_text = AsyncMock(return_value={"typed": True})
        manager.press_key = AsyncMock(return_value={"pressed": True})
        manager.screenshot = AsyncMock(return_value={"path": "test.png"})
        monkeypatch.setattr(routes_sync_rpa, "arrange_windows_by_pids",
                            lambda pids, **kw: {"pids": pids, "mode": kw["mode"]})
        monkeypatch.setattr(mcp_server, "BrowserManager", Mock(side_effect=AssertionError("second pool")))
        async with TestServer(app) as server:
            monkeypatch.setenv("FPBROWSER_API_URL", str(server.make_url("/")))
            monkeypatch.setenv("FPBROWSER_API_TOKEN", token)
            monkeypatch.setenv("HTTP_PROXY", "http://127.0.0.1:1")
            monkeypatch.delenv("NO_PROXY", raising=False)
            assert (await probe_live_daemon())["service"] == "fpbrowser"
            wf = RPAStore().create_workflow("Local wait", [{"type": "wait", "ms": 1}])
            assert (await _cli("profile", "start", "one", "--headless"))["headless"] is True
            mcp = mcp_server.create_mcp_server()
            async with mcp.settings.lifespan(mcp) as state:
                assert state["manager"] is None
                assert (await _tool(mcp, "browser_list_running"))["count"] == 1
                assert (await _tool(mcp, "browser_start", profile_id="two"))["pid"] == 11
                assert (await _cli("profile", "running"))["count"] == 2
                assert all(item["running"] for item in (await _tool(mcp, "profile_list"))["profiles"])
                for name, params, expected in [
                    ("goto", {"url": "about:blank"}, {"url": "about:blank"}),
                    ("snapshot", {"max_elements": 4}, {"title": "Local fixture"}),
                    ("click", {"ref": "e1"}, {"clicked": True}),
                    ("type", {"text": "test", "ref": "e1"}, {"typed": True}),
                    ("press_key", {"key": "Tab"}, {"pressed": True}),
                    ("scroll", {"delta_y": 42}, {"y": 42}),
                    ("tabs", {"action": "switch", "index": 1}, {"active": 1}),
                    ("screenshot", {}, {"path": "test.png"}),
                ]:
                    assert await _tool(mcp, "page_" + name, profile_id="one", **params) == expected
                manager.manage_tabs.assert_awaited_once_with("one", action="switch", index=1, url=None)
                manager.snapshot.assert_awaited_once_with("one", max_elements=4, max_text_chars=5000)
                assert (await _tool(mcp, "window_sync_control"))["status"]["state"] == "idle"
                layout = await _tool(mcp, "window_layout_arrange", mode="box", profile_ids=["two"])
                assert layout["pids"] == [11] and layout["mode"] == "grid"
                run = await _tool(mcp, "rpa_workflow_manage", action="run", workflow_id=wf["id"],
                                  profile_ids=["one"])
                assert run["run"]["status"] == "succeeded"
                assert (await _cli("rpa", "run", wf["id"], "--profiles", "one,two"))["status"] == "succeeded"
                assert (await _tool(mcp, "browser_stop", profile_id="two"))["stopped"]
                await _cli("settings", "set", "max_concurrent_launches", "2")
                assert manager.settings.get("max_concurrent_launches") == 2
            manager.stop_all.assert_not_awaited()
            assert list(running) == ["one"]
            assert (await _cli("profile", "stop", "one"))["stopped"]
            assert not running
            # An explicit stop_all is distinct from cleanup.
            async with mcp.settings.lifespan(mcp):
                await _tool(mcp, "browser_start", profile_id="one")
                assert (await _tool(mcp, "browser_stop_all"))["stopped_ids"] == ["one"]
            manager.stop_all.assert_awaited_once()
            monkeypatch.setenv("FPBROWSER_API_TOKEN", "wrong")
            assert await probe_live_daemon() is None
            with pytest.raises(httpx.HTTPStatusError) as denied:
                async with mcp.settings.lifespan(mcp):
                    pytest.fail("Authentication errors must not start a second manager")
            assert denied.value.response.status_code == 401

    asyncio.run(run())


def test_unrelated_service_and_standalone_ownership(tmp_fp_home, monkeypatch):
    async def run():
        with pytest.raises(ValueError):
            DaemonClient("https://example.org")
        unrelated = web.Application()

        async def info(_request):
            return web.json_response({"status": "ok", "api_base": "unrelated"})

        unrelated.router.add_get("/system/info", info)
        async with TestServer(unrelated) as server:
            monkeypatch.setenv("FPBROWSER_API_URL", str(server.make_url("/")))
            monkeypatch.delenv("FPBROWSER_API_TOKEN", raising=False)
            assert await DaemonClient().probe_live_daemon() is None
            manager = Mock(list_running=Mock(return_value=[]), stop_all=AsyncMock())
            factory = Mock(return_value=manager)
            monkeypatch.setattr(mcp_server, "BrowserManager", factory)
            mcp = mcp_server.create_mcp_server()
            async with mcp.settings.lifespan(mcp) as state:
                assert state["manager"] is manager
                async with mcp.settings.lifespan(mcp):
                    assert (await _tool(mcp, "browser_list_running"))["count"] == 0
                manager.stop_all.assert_not_awaited()
            manager.stop_all.assert_awaited_once_with()
            factory.assert_called_once()

    asyncio.run(run())


def test_v2_cli_commands(tmp_fp_home, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(cli, "setup_logging", Mock())
    monkeypatch.setattr(DaemonClient, "discover", AsyncMock(return_value=None))

    def call(*args):
        cli.main(list(args))
        return json.loads(capsys.readouterr().out)

    with pytest.raises(SystemExit) as result:
        cli.main(["--version"])
    assert result.value.code == 0
    assert fpbrowser.__version__ in capsys.readouterr().out
    assert call("profile", "create", "One", "--id", "one")["id"] == "one"
    seed = base64.b32encode(b"synthetic-test-only").decode()
    ProfileStore().update("one", totp_secret=seed, account_pass="test-only")
    code = call("profile", "totp", "one")
    assert len(code["code"]) == 6 and seed not in str(code)
    assert call("profile", "clone", "one")["cloned"] == 1
    assert call("profile", "running")["count"] == 0
    assert not call("profile", "stop", "one")["stopped"]
    for suffix in ("json", "csv"):
        path = tmp_path / ("settings." + suffix)
        assert call("profile", "export", str(path), "--ids", "one")["exported"] == 1
        contents = path.read_text(encoding="utf-8")
        assert seed not in contents and "test-only" not in contents
        assert call("profile", "import", str(path))["imported"] == 1
    assert len(call("profile", "list")) == 4
    assert call("settings", "set", "theme", "dark")["theme"] == "dark"
    assert call("settings", "set", "example", "[1,2]")["example"] == [1, 2]
    assert call("settings", "get")["theme"] == "dark"
    kernel_id = call("kernel", "list")["default_kernel_id"]
    assert call("kernel", "default", kernel_id)["default_kernel_id"] == kernel_id
    install = Mock(return_value={"installed": True})
    monkeypatch.setattr(KernelManager, "install_target", install)
    assert call("kernel", "install")["installed"]
    install.assert_called_once_with(kernel_id=kernel_id, force=False)
    src = tmp_path / "extension"
    src.mkdir()
    (src / "manifest.json").write_text('{"manifest_version":3,"name":"Test","version":"1.0"}')
    assert call("ext", "import", str(src))["name"] == "Test"
    assert len(call("ext", "list")["extensions"]) == 1
    wf = RPAStore().create_workflow("Wait", [{"type": "wait", "ms": 1}])
    assert wf["id"] in {item["id"] for item in call("rpa", "list")["workflows"]}
    assert call("rpa", "run", wf["id"], "--profiles", "one")["status"] == "succeeded"
    AuditStore().record("fixture")
    assert len(call("audit", "list", "--limit", "1")["entries"]) == 1
    assert call("profile", "delete", "one")["deleted"]
