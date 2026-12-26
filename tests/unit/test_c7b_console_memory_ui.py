"""C7B console contracts with both telemetry-enabled and legacy managers."""

import asyncio
import re
from pathlib import Path
from unittest.mock import AsyncMock, Mock

from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import context as ctx, process_guard
from fpbrowser.routes_sync_rpa import DISABLE_SCHEDULER_KEY
from fpbrowser.server import create_app


def app_for_test():
    app = create_app(api_token="")
    app[DISABLE_SCHEDULER_KEY] = True
    return app, ctx.get_manager(app)


def test_memory_snapshots(tmp_fp_home, monkeypatch):
    async def run():
        app, mgr = app_for_test()
        running = [
            {"profile_id": "first", "rss_mb": 12.34, "commit_mb": 31.55, "eco_mode": True},
            {"profile_id": "second", "rss_mb": 7.74, "commit_mb": 10.97},
            {"profile_id": "legacy", "rss_mb": None},
        ]
        memory = {
            "phys_total_mb": 16000.0, "phys_avail_mb": 4000.0, "phys_used_pct": 75.0,
            "commit_total_mb": 32000.0, "commit_avail_mb": 3200.0, "commit_used_pct": 90.0,
            "pressure": "elevated",
        }
        monkeypatch.setattr(mgr, "list_running", Mock(return_value=running))
        monkeypatch.setattr(process_guard, "get_system_memory_status", lambda: memory, raising=False)
        async with TestClient(TestServer(app)) as client:
            for path in ("/system/memory", "/health", "/system/info"):
                mgr.list_running.reset_mock()
                response = await client.get(path)
                assert response.status == 200
                data = await response.json()
                mgr.list_running.assert_called_once_with()
                assert data["running_rss_mb"] == 20.1
                assert data["running_commit_mb"] == 42.5
                assert data["system_memory"] == memory
                if path == "/system/info":
                    assert data["service"] == "fpbrowser" and data["counts"]["running"] == 3
                elif path == "/health":
                    assert data["status"] == "ok" and data["running"] == running
                    assert data["running_count"] == 3
                else:
                    assert data["ok"] and data["running_count"] == 3

    asyncio.run(run())


def test_memory_legacy_fallbacks(tmp_fp_home, monkeypatch):
    async def run():
        app, mgr = app_for_test()
        monkeypatch.setattr(mgr, "list_running", lambda: [{"profile_id": "old"}])
        monkeypatch.setattr(mgr, "trim_memory", None, raising=False)
        monkeypatch.delattr(process_guard, "get_system_memory_status", raising=False)
        memory = {
            "phys_total_mb": 0.0, "phys_avail_mb": 0.0, "phys_used_pct": 0.0,
            "commit_total_mb": 0.0, "commit_avail_mb": 0.0, "commit_used_pct": 0.0,
            "pressure": "normal",
        }
        async with TestClient(TestServer(app)) as client:
            assert await (await client.get("/system/memory")).json() == {
                "ok": True, "running_count": 1, "running_rss_mb": 0.0,
                "running_commit_mb": 0.0, "system_memory": memory,
            }
            response = await client.post("/system/trim-memory")
            assert response.status == 200
            assert await response.json() == {
                "ok": True, "trimmed_profiles": 0, "skipped_active": 0,
                "before_ws_mb": 0.0, "after_ws_mb": 0.0, "freed_ws_mb": 0.0,
                "system_memory": memory,
            }

    asyncio.run(run())


def test_trim_memory_options_and_validation(tmp_fp_home, monkeypatch):
    async def run():
        app, mgr = app_for_test()
        result = {
            "trimmed_profiles": 2, "skipped_active": 1,
            "before_ws_mb": 300.0, "after_ws_mb": 270.0, "freed_ws_mb": 30.0,
            "system_memory": {"pressure": "normal"},
        }
        trim = AsyncMock(return_value=result)
        monkeypatch.setattr(mgr, "trim_memory", trim, raising=False)
        async with TestClient(TestServer(app)) as client:
            path = "/system/trim-memory"
            response = await client.post(path)
            assert response.status == 200 and await response.json() == {"ok": True, **result}
            trim.assert_awaited_once_with(profile_id=None, include_foreground=False)
            trim.reset_mock()
            opts = {"profile_id": "test-1", "include_foreground": True}
            assert (await client.post(path, json=opts)).status == 200
            trim.assert_awaited_once_with(**opts)
            for bad in ({"profile_id": "../file"}, {"profile_id": ""}, {"profile_id": 3},
                        {"include_foreground": "false"}, {"include_foreground": 1}, []):
                assert (await client.post(path, json=bad)).status == 400
            assert trim.await_count == 1

    asyncio.run(run())


def test_launch_memory_guard_is_a_conflict(tmp_fp_home, monkeypatch, caplog):
    async def run():
        app, mgr = app_for_test()
        message = "防黑屏虚拟内存保护：可用提交量低于阈值"
        monkeypatch.setattr(mgr, "start", AsyncMock(side_effect=RuntimeError(message)))
        async with TestClient(TestServer(app)) as client:
            response = await client.post("/profiles/demo/start", json={})
            assert response.status == 409
            assert await response.json() == {"error": message, "code": "memory_guard"}
            assert "API error on" not in caplog.text

    asyncio.run(run())


def test_memory_settings_roundtrip_and_controls(tmp_fp_home):
    web = Path(__file__).resolve().parents[2] / "fpbrowser" / "web"
    html = (web / "index.html").read_text(encoding="utf-8")
    js = (web / "app.js").read_text(encoding="utf-8")
    for control in ("stat-memory", "stat-commit", "btn-trim-memory", "filter-page-size",
                    "btn-sync-select-all", "btn-sync-clear-all", "set-high-density-mode",
                    "set-auto-memory-trim", "set-min-free-commit"):
        assert html.count(f'id="{control}"') == 1 and f"#{control}" in js
    sizes = html.split('id="filter-page-size"', 1)[1].split("</select>", 1)[0]
    assert re.findall(r'option value="(\d+)"', sizes) == ["20", "50", "100", "200"]
    assert 'value="50" selected' in sizes
    assert 'onBusyClick("#btn-trim-memory"' in js and 'api("/system/trim-memory", { method: "POST"' in js
    values = {"high_density_mode": False, "auto_memory_trim": False, "min_free_commit_mb": 3100}
    render = js.split("function renderSettings()", 1)[1].split("// Kernels dropdown", 1)[0]
    save = js.split('onBusyClick("#btn-save-settings"', 1)[1].split('api("/settings"', 1)[0]
    for key in values:
        assert f"s.{key}" in render and f"{key}:" in save

    async def run():
        app, _ = app_for_test()
        async with TestClient(TestServer(app)) as client:
            saved = await client.patch("/settings", json=values)
            assert saved.status == 200
            for response in (saved, await client.get("/settings")):
                settings = (await response.json())["settings"]
                assert {key: settings[key] for key in values} == values

    asyncio.run(run())
