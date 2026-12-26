"""Startup and daemon compatibility, using only disposable loopback listeners."""

from __future__ import annotations

import asyncio
import json
import os
import shutil
import socket
from contextlib import ExitStack
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
from aiohttp.test_utils import TestServer

from fpbrowser import context, desktop, server


def test_stamp_uses_bundled_assets_and_core_routes_not_executable(tmp_path, monkeypatch):
    bundled = shutil.copytree(server.WEB_DIR, tmp_path / "bundle/web")
    monkeypatch.setattr(server, "WEB_DIR", bundled)
    monkeypatch.setattr(server, "sys", SimpleNamespace(frozen=True, executable="no-such.exe"))
    assert server._code_stamp() == server.CODE_STAMP

    asset = bundled / "styles.css"
    original = asset.read_bytes()
    asset.write_bytes(original + b"\n/* new build */")
    assert server._code_stamp() != server.CODE_STAMP
    asset.write_bytes(original)
    register = server._register_core_routes

    def with_extra_route(app):
        register(app)
        app.router.add_get("/new-api", server.handle_health)

    monkeypatch.setattr(server, "_register_core_routes", with_extra_route)
    assert server._code_stamp() != server.CODE_STAMP


def test_attach_to_authenticated_service(tmp_fp_home):
    async def run():
        app = server.create_app(port=0, api_token="test-only")
        manager = context.get_manager(app)
        manager.list_running = Mock(return_value=[])
        async with TestServer(app) as live:
            result = await asyncio.to_thread(desktop._probe_existing_instance, live.host, live.port, "test-only")
            assert result == "attach"
            manager.list_running.assert_called_once_with()  # /system/info only; no duplicate inventory.

    asyncio.run(run())


def test_marker_is_checked_before_http(tmp_fp_home, monkeypatch):
    marker = desktop._desktop_instance_file()
    requested = []

    def reply(request):
        requested.append(request.url.port)
        return httpx.Response(200, json={"status": "ok", "ok": True})

    client = httpx.Client(transport=httpx.MockTransport(reply))
    monkeypatch.setattr(desktop.httpx, "Client", lambda **kwargs: client)
    marker.write_text(json.dumps({"pid": 0, "port": 21212}), encoding="utf-8")
    assert desktop._probe_existing_instance("127.0.0.1", 21210) == "raised"
    assert not marker.exists()
    assert requested == [21210, 21210]
    marker.write_text(json.dumps({"pid": os.getpid(), "port": 21212}), encoding="utf-8")
    assert desktop._recorded_desktop_port() == 21212
    assert marker.is_file()


@pytest.fixture
def reserved_ports():
    # Binding without listen() reserves a closed port against unrelated services.
    for _ in range(32):
        with ExitStack() as stack:
            primary = stack.enter_context(socket.socket())
            primary.bind(("127.0.0.1", 0))
            port = primary.getsockname()[1]
            if not 20000 < port <= 65524:
                continue
            nearby = []
            try:
                for number in range(port + 1, port + 12):
                    sock = stack.enter_context(socket.socket())
                    sock.bind(("127.0.0.1", number))
                    nearby.append(sock)
            except OSError:
                continue
            yield port, nearby
            return
    pytest.fail("Could not reserve a disposable block of loopback ports")


@pytest.mark.parametrize("active", [False, True])
def test_only_live_fallback_gets_http(tmp_fp_home, monkeypatch, reserved_ports, active):
    port, nearby = reserved_ports
    if active:
        nearby[-1].listen()
    requests = []

    def reply(request):
        requests.append((request.url.port, request.url.path))
        if request.url.path == "/health":
            return httpx.Response(200, json={"status": "ok"})
        if request.url.path == "/system/show-window":
            return httpx.Response(200, json={"ok": request.url.port != port})
        return httpx.Response(200, json={"counts": {}, "system_memory": {}, "code_stamp": "old"})

    client = httpx.Client(transport=httpx.MockTransport(reply))
    monkeypatch.setattr(desktop.httpx, "Client", lambda **kwargs: client)
    result = desktop._probe_existing_instance("127.0.0.1", port)
    assert result == ("raised" if active else "occupied")
    expected = [(port, "/health"), (port, "/system/show-window"), (port, "/system/info")]
    if active:
        expected.extend([(port + 11, "/health"), (port + 11, "/system/show-window")])
    assert requests == expected


def test_geoip_default_locale_and_auto_rotate_fingerprint_persistence(tmp_fp_home):
    from fpbrowser.profiles import ProfileStore
    from fpbrowser.settings import SettingsStore

    store = ProfileStore()
    settings = SettingsStore(storage=store.storage)
    assert settings.get("default_auto_rotate_fingerprint") is False
    settings.set("default_auto_rotate_fingerprint", True)
    assert settings.get("default_auto_rotate_fingerprint") is True

    direct = store.create("Direct")
    assert direct.locale == "en-US"
    assert direct.auto_rotate_fingerprint is False

    geo = store.create("GeoAuto", geoip=True, auto_rotate_fingerprint=True)
    assert geo.locale is None
    assert geo.auto_rotate_fingerprint is True

    explicit_geo = store.create("GeoExplicit", geoip=True, locale="de-DE")
    assert explicit_geo.locale == "de-DE"

    batch = store.batch_create(3, prefix="Rot", geoip=True, auto_rotate_fingerprint=True)
    assert len({p.seed for p in batch}) == 3
    assert all(p.locale is None and p.auto_rotate_fingerprint is True for p in batch)

    old_seed = geo.seed
    rotated = store.rotate_seed(geo.id)
    assert rotated.seed != old_seed
    assert store.get(geo.id).seed == rotated.seed


def test_manager_and_api_auto_rotate_fingerprint_on_fresh_launch(tmp_fp_home, monkeypatch):
    from aiohttp.test_utils import TestClient
    from fpbrowser import engine, manager

    mgr = manager.BrowserManager()
    p_auto = mgr.store.create("AutoRot", auto_rotate_fingerprint=True)
    p_manual = mgr.store.create("ManualRot", auto_rotate_fingerprint=False)
    seed_auto_0 = p_auto.seed
    seed_manual_0 = p_manual.seed

    launched_seeds: list[tuple[str, str]] = []

    class _FakeProc:
        def __init__(self, pid: int):
            self.pid = pid
            self.stderr = None
            self._code = None

        def poll(self):
            return self._code

        def terminate(self):
            self._code = 0

        def kill(self):
            self._code = 0

    next_pid = [810001]

    def fake_popen(cmd, **kwargs):
        seed_arg = next((a.split("=", 1)[1] for a in cmd if a.startswith("--fingerprint=")), "")
        launched_seeds.append((cmd[0], seed_arg))
        pid = next_pid[0]
        next_pid[0] += 1
        return _FakeProc(pid)

    async def fake_wait_cdp(self, port, timeout=15.0):
        return {"Browser": "Chrome/159.0.0.0", "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/1"}

    binary = tmp_fp_home / "chrome.exe"
    binary.touch()
    mgr._binary_override = str(binary)
    monkeypatch.setattr(engine, "ensure_windows_igpu_preference", lambda *_: None)
    monkeypatch.setattr(manager.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(manager.BrowserManager, "_wait_for_cdp", fake_wait_cdp)

    async def run():
        from fpbrowser.routes_sync_rpa import DISABLE_SCHEDULER_KEY

        app = server.create_app(manager=mgr, api_token="")
        app[DISABLE_SCHEDULER_KEY] = True
        async with TestClient(TestServer(app)) as client:
            # 1) Profile with auto_rotate_fingerprint=True rotates seed on launch
            r1 = await (await client.post(f"/profiles/{p_auto.id}/start", json={"headless": True})).json()
            assert r1["fingerprint_rotated"] is True
            assert r1["previous_seed"] == seed_auto_0
            assert r1["seed"] != seed_auto_0
            assert launched_seeds[-1][1] == r1["seed"]

            # Re-calling start while already running does NOT rotate mid-session
            r1_again = await (await client.post(f"/profiles/{p_auto.id}/start", json={"headless": True})).json()
            assert r1_again["already_running"] is True
            assert r1_again["fingerprint_rotated"] is False
            assert r1_again["seed"] == r1["seed"]

            # Batch rotate skips running profile, rotates stopped profile
            rot = await (
                await client.post(
                    "/profiles/batch-rotate-fingerprint",
                    json={"ids": [p_auto.id, p_manual.id]},
                )
            ).json()
            assert rot["skipped_running"] == [p_auto.id]
            assert [u["profile_id"] for u in rot["updated"]] == [p_manual.id]
            seed_manual_1 = rot["updated"][0]["seed"]
            assert seed_manual_1 != seed_manual_0

            # Explicit rotate_fingerprint=True on start rotates even when profile setting is False
            r2 = await (
                await client.post(
                    f"/profiles/{p_manual.id}/start",
                    json={"headless": True, "rotate_fingerprint": True},
                )
            ).json()
            assert r2["fingerprint_rotated"] is True
            assert r2["previous_seed"] == seed_manual_1
            assert r2["seed"] != seed_manual_1

            await mgr.stop_all()

    asyncio.run(run())

