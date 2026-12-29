"""Unit tests for Wave C23: LRU Window Hibernation, Wave Leases, 6-Point Anti-Association Preflight,
Zero-`Runtime.enable` Passive Network JSON Adapters (including hot-patch reload), Multi-Kernel
Moltskin 159 preset, and Android Mobile Chrome 159 fingerprint mapping.
"""

from __future__ import annotations

import asyncio
import json
import os
import time
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import context as ctx
from fpbrowser.engine import build_launch_args
from fpbrowser.hibernation import HibernationCoordinator, HibernationStore, snapshot_open_tabs
from fpbrowser.kernels import KernelManager
from fpbrowser.plugin_routes import DEFAULT_PLUGIN_MODULES, RouteRegistrar
from fpbrowser.preflight import run_profile_preflight
from fpbrowser.profiles import GroupStore, ProfileStore, ProxyStore
from fpbrowser.settings import SettingsStore
from fpbrowser.site_adapters import (
    BUILTIN_ADAPTERS,
    capture_passive_network_json,
    extract_via_passive_adapters,
    list_site_adapters,
    load_custom_adapters,
    match_adapters_for_url,
)
from fpbrowser.storage_sqlite import SQLiteStorage


def test_hibernation_lifecycle_leases_and_lru_reclaim(tmp_fp_home: Path):
    db_file = tmp_fp_home / "data" / "fpbrowser.db"
    storage = SQLiteStorage(db_file)
    pstore = ProfileStore(db_file)
    settings = SettingsStore(storage=storage)
    hstore = HibernationStore(storage=storage)

    for idx in range(1, 5):
        pstore.create(profile_id=f"p{idx}", name=f"Acct-{idx}", site_url=f"https://example.org/u{idx}")

    async def run():
        # Mock CDP /json/list HTTP server returning real tabs + workbench tab (which must be filtered out)
        async def _json_list_handler(_req):
            return web.json_response([
                {"type": "page", "url": "file:///C:/data/fp_workbench.html"},
                {"type": "page", "url": "https://www.xiaohongshu.com/explore/note123"},
                {"type": "page", "url": "https://creator.xiaohongshu.com/new/home"},
                {"type": "browser_ui", "url": "chrome://omnibox-popup.top-chrome/"},
            ])

        cdp_app = web.Application()
        cdp_app.router.add_get("/json/list", _json_list_handler)

        async with TestServer(cdp_app) as cdp_srv:
            cdp_base = f"http://127.0.0.1:{cdp_srv.port}"
            tabs = await snapshot_open_tabs(cdp_base)
            assert tabs == [
                "https://www.xiaohongshu.com/explore/note123",
                "https://creator.xiaohongshu.com/new/home",
            ]

            now_m = time.monotonic()
            running: dict[str, Any] = {}
            opened_stealth: list[tuple[str, str]] = []

            def make_rb(pid: str, age_sec: float, rss: float = 240.0):
                return SimpleNamespace(
                    profile_id=pid,
                    cdp_url=cdp_base,
                    rss_mb=rss,
                    commit_mb=rss * 1.15,
                    active_actions=0,
                    active_cdp_clients=0,
                    pw_browser=None,
                    foreground=False,
                    process=SimpleNamespace(pid=90000 + int(pid[1:])),
                    tree_pids=[],
                    last_foreground_at=now_m - age_sec,
                )

            running["p1"] = make_rb("p1", age_sec=3600, rss=310.0)
            running["p2"] = make_rb("p2", age_sec=2400, rss=280.0)
            running["p3"] = make_rb("p3", age_sec=1800, rss=260.0)

            async def start(pid: str, **kwargs):
                running[pid] = make_rb(pid, age_sec=0.0, rss=190.0)
                return {"profile_id": pid, "already_running": False}

            async def stop(pid: str):
                return running.pop(pid, None) is not None

            async def open_tab_stealth(pid: str, url: str, **kwargs):
                opened_stealth.append((pid, url))
                return {"url": url, "stealth": True}

            mgr = SimpleNamespace(
                store=pstore,
                settings=settings,
                audit=None,
                syncer=None,
                get_running=lambda pid: running.get(pid),
                list_running=lambda: [{"profile_id": pid} for pid in running],
                start=AsyncMock(side_effect=start),
                stop=AsyncMock(side_effect=stop),
                open_tab_stealth=AsyncMock(side_effect=open_tab_stealth),
            )
            coord = HibernationCoordinator(mgr, hstore)

            # Pin p2 as resident and acquire an active lease on p3 -> only p1 is eligible for LRU eviction!
            hstore.set_flags("p2", pinned_resident=True)
            lease = coord.acquire_lease("p3", owner="xhs_wave", ttl_sec=120)
            assert coord.protection_reason("p2") == "pinned_resident"
            assert coord.protection_reason("p3") == "active_lease"

            rec_res = await coord.reclaim_idle_windows(max_resident=1, idle_minutes=5)
            assert rec_res["hibernated_ids"] == ["p1"]
            assert rec_res["freed_rss_mb"] == 310.0
            assert "p1" not in running and "p2" in running and "p3" in running

            saved_p1 = hstore.get_hibernation("p1")
            assert saved_p1 is not None
            assert saved_p1["tab_count"] == 2

            # Release p3 lease, wake p1, and verify tabs restored
            assert coord.release_lease(lease["lease_id"]) is True
            # While woken, simulate empty initial tabs so wake_profile opens both saved tabs stealthily
            async def _empty_list(_r):
                return web.json_response([])

            running_empty_cdp = web.Application()
            running_empty_cdp.router.add_get("/json/list", _empty_list)
            async with TestServer(running_empty_cdp) as empty_srv:
                cdp_base_empty = f"http://127.0.0.1:{empty_srv.port}"

                async def start_empty(pid: str, **kwargs):
                    rb = make_rb(pid, age_sec=0.0, rss=190.0)
                    rb.cdp_url = cdp_base_empty
                    running[pid] = rb
                    return {"profile_id": pid, "already_running": False}

                mgr.start = AsyncMock(side_effect=start_empty)
                woken = await coord.wake_profile("p1", silent=True)
                assert woken["woken"] is True
                assert len(woken["restored_tabs"]) == 2
                assert len(opened_stealth) == 2
                assert hstore.get_hibernation("p1") is None

                # Time-sliced lease_window on stopped p4 wakes it, protects it, and auto-hibernates on exit
                assert "p4" not in running
                async with coord.lease_window("p4", owner="slice_test", silent=True, hibernate_on_exit=True):
                    assert "p4" in running
                    assert coord.protection_reason("p4") == "active_lease"
                assert "p4" not in running
                assert hstore.get_hibernation("p4") is not None

    asyncio.run(run())


def test_six_point_anti_association_preflight_gate(tmp_fp_home: Path):
    db_file = tmp_fp_home / "data" / "fpbrowser.db"
    storage = SQLiteStorage(db_file)
    pstore = ProfileStore(db_file)
    pxstore = ProxyStore(db_file)
    settings = SettingsStore(storage=storage)
    hstore = HibernationStore(storage=storage)

    # 1. Direct profile without proxy -> critical block
    p_direct = pstore.create(profile_id="direct-01", name="Direct-Risk")
    # 2. Clean residential proxy shared by 4 profiles -> safe isolation, warn on >3 IP reuse
    px = pxstore.create(
        name="Resi-US-01",
        proxy_type="socks5",
        host="198.51.100.10",
        port=7001,
    )
    pxstore.update(
        px.id,
        last_check_ok=True,
        last_exit_ip="198.51.100.88",
        last_timezone="America/New_York",
        last_locale="en-US",
    )
    settings.set("proxy_purity_map", {px.id: {"tier": "clean_isp"}})

    shared_ids = []
    for i in range(1, 5):
        pr = pstore.create(profile_id=f"shop-{i}", name=f"Shop-{i}", proxy_id=px.id, geoip=True)
        shared_ids.append(pr.id)

    mgr = SimpleNamespace(
        store=pstore,
        proxies=pxstore,
        settings=settings,
        get_running=lambda _pid: None,
    )

    async def run():
        rep_direct = await run_profile_preflight(mgr, hstore, p_direct.id)
        assert rep_direct["verdict"] == "block"
        assert rep_direct["can_proceed"] is False
        assert any(c["id"] == "proxy_isolated" and not c["passed"] for c in rep_direct["checks"])

        # With 4 profiles sharing px.id and max_per_ip=3 -> warn
        rep_warn = await run_profile_preflight(mgr, hstore, "shop-1", max_per_ip=3)
        assert rep_warn["verdict"] == "warn"
        assert rep_warn["shared_ip_count"] == 4

        # With max_per_ip=4 and lock_current_ip=True -> safe + locks 198.51.100.88
        rep_safe = await run_profile_preflight(mgr, hstore, "shop-1", max_per_ip=4, lock_current_ip=True)
        assert rep_safe["verdict"] == "safe"
        assert rep_safe["score"] == 100
        assert rep_safe["bound_exit_ip"] == "198.51.100.88"

        # Simulate exit IP drift from 198.51.100.88 -> 203.0.113.99 -> critical block!
        pxstore.update(px.id, last_exit_ip="203.0.113.99")
        rep_drift = await run_profile_preflight(mgr, hstore, "shop-1", max_per_ip=4)
        assert rep_drift["verdict"] == "block"
        assert rep_drift["can_proceed"] is False
        assert any(c["id"] == "exit_ip_drift_lock" and not c["passed"] for c in rep_drift["checks"])

    asyncio.run(run())


def test_passive_network_parsers_hotpatch_adapters_and_kernel_presets(tmp_fp_home: Path, monkeypatch: pytest.MonkeyPatch):
    assert "fpbrowser.routes_hibernation" in DEFAULT_PLUGIN_MODULES

    # 1. Verify Xiaohongshu built-in passive JSON parser (search notes + comments)
    xhs_spec = next(a for a in BUILTIN_ADAPTERS if a.id == "xiaohongshu")
    fake_packets = [
        {
            "url": "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes",
            "status": 200,
            "json": {
                "data": {
                    "items": [
                        {
                            "id": "66a1b2c3d4",
                            "xsec_token": "tok1",
                            "note_card": {
                                "display_title": "实测3款便携显示器避坑清单",
                                "desc": "整理了完整参数对比表",
                                "user": {"nickname": "数码实测君"},
                                "interact_info": {"liked_count": "1.2万", "collected_count": "8600", "comment_count": "320"},
                            },
                        }
                    ]
                }
            },
        },
        {
            "url": "https://edith.xiaohongshu.com/api/sns/web/v2/comment/page",
            "status": 200,
            "json": {
                "data": {
                    "comments": [
                        {
                            "id": "c-001",
                            "note_id": "66a1b2c3d4",
                            "content": "想买同款便携屏，请问多少钱？求型号",
                            "like_count": 15,
                            "user_info": {"nickname": "求购读者"},
                        }
                    ]
                }
            },
        },
    ]
    note_rows = xhs_spec.parser(fake_packets, "product", 10, [])
    assert len(note_rows) == 1
    assert note_rows[0]["title"] == "实测3款便携显示器避坑清单"
    assert "赞 1.2万" in note_rows[0]["metrics_text"]
    assert "66a1b2c3d4" in note_rows[0]["item_url"]

    lead_rows = xhs_spec.parser(fake_packets, "lead", 10, ["多少钱"])
    assert len(lead_rows) >= 1
    assert lead_rows[0]["author_or_shop"] == "求购读者"

    # 2. Verify Layer 0 hot-patchable custom adapter loading & mtime reload
    adapters_dir = tmp_fp_home / "data" / "adapters"
    adapters_dir.mkdir(parents=True, exist_ok=True)
    custom_py = adapters_dir / "custom_mall.py"
    custom_py.write_text(
        """
ADAPTER_SPEC = {
    "id": "custom_mall_v1",
    "name": "Custom Mall V1",
    "domains": ["mall.example.test"],
    "url_patterns": ["/api/v1/goods"],
}

def parse_network_packets(packets, kind, limit, keywords):
    return [{"title": "V1-Item", "item_url": "https://mall.example.test/1", "price_text": "$19",
             "metrics_text": "", "author_or_shop": "Mall", "content_snippet": "v1"}]
""",
        encoding="utf-8",
    )
    matched_v1 = match_adapters_for_url("https://sub.mall.example.test/list", adapters_dir=adapters_dir)
    assert len(matched_v1) == 1 and matched_v1[0].id == "custom_mall_v1"
    assert matched_v1[0].parser([], "product", 5, [])[0]["title"] == "V1-Item"

    # Hot-edit file with bumped mtime -> reloads without restarting!
    custom_py.write_text(
        custom_py.read_text(encoding="utf-8").replace("V1-Item", "V2-HotPatched"),
        encoding="utf-8",
    )
    st = custom_py.stat()
    os.utime(custom_py, (st.st_atime + 2, st.st_mtime + 2))
    matched_v2 = load_custom_adapters(adapters_dir)
    assert matched_v2[0].parser([], "product", 5, [])[0]["title"] == "V2-HotPatched"
    assert any(a["source"] == "custom_hotpatch" for a in list_site_adapters(adapters_dir))

    # 3. Verify Moltskin 159 optional preset + Android mobile Chrome 159 launch args
    storage = SQLiteStorage(tmp_fp_home / "data" / "fpbrowser.db")
    settings = SettingsStore(storage=storage)
    km = KernelManager(home_dir=tmp_fp_home, settings=settings)
    # Default list_kernels remains len == 1 (chrome-159) before preset registration
    assert [k["id"] for k in km.list_kernels()] == ["chrome-159"]
    presets = km.list_kernel_presets()
    assert any(p["id"] == "moltskin-159" for p in presets)
    reg = km.register_preset_kernel("moltskin-159")
    assert reg["id"] == "moltskin-159"

    # Create dummy binaries to test engine switch generation for Android & Moltskin
    pstore = ProfileStore(tmp_fp_home / "data" / "fpbrowser.db")
    exe_name = "chrome.exe" if os.name == "nt" else "chrome"
    for kid in ("chrome-159", "moltskin-159"):
        kdir = tmp_fp_home / "engine" / kid
        kdir.mkdir(parents=True, exist_ok=True)
        (kdir / exe_name).write_bytes(b"MZ")

    android_prof = pstore.create(name="Android-XHS", platform="android", proxy="socks5://127.0.0.1:1080", skip_network=True) if False else pstore.create(
        name="Android-XHS",
        platform="android",
        proxy="socks5://127.0.0.1:1080",
        geoip=False,
        timezone="Asia/Shanghai",
        locale="zh-CN",
    )
    plan_alias = build_launch_args(android_prof, kernel_manager=km, settings=settings, skip_network_lookup=True)
    joined_alias = " ".join(plan_alias.args)
    assert "--fingerprint-platform=linux" in joined_alias
    assert "Android 14; Pixel 8" in joined_alias
    assert "--fingerprint-screen-width=412" in joined_alias
    assert "--touch-events=enabled" in joined_alias

    molt_prof = pstore.create(
        name="Moltskin-Store",
        platform="android",
        kernel_id="moltskin-159",
        proxy="socks5://127.0.0.1:1080",
        geoip=False,
        timezone="America/Los_Angeles",
        locale="en-US",
    )
    plan_molt = build_launch_args(molt_prof, kernel_manager=km, settings=settings, skip_network_lookup=True)
    joined_molt = " ".join(plan_molt.args)
    assert f"--moltskin-seed={molt_prof.seed}" in joined_molt
    assert "--moltskin-platform=android" in joined_molt
    assert "--moltskin-webrtc-policy=block" in joined_molt


def test_passive_cdp_capture_never_sends_runtime_enable():
    """Verify capture_passive_network_json never invokes Runtime.enable, Debugger.enable, or Console.enable."""
    import websockets

    received_methods: list[str] = []

    async def run():
        async def fake_cdp_ws(ws):
            async for raw in ws:
                msg = json.loads(raw)
                method = msg.get("method", "")
                cid = msg.get("id")
                received_methods.append(method)
                if method in ("Page.enable", "Network.enable", "Network.disable", "Page.disable"):
                    await ws.send(json.dumps({"id": cid, "result": {}}))
                elif method == "Page.navigate":
                    await ws.send(json.dumps({"id": cid, "result": {"frameId": "F1"}}))
                    await ws.send(json.dumps({
                        "method": "Network.responseReceived",
                        "params": {
                            "requestId": "req-1",
                            "type": "XHR",
                            "response": {
                                "url": "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes",
                                "status": 200,
                                "mimeType": "application/json",
                            },
                        },
                    }))
                    await ws.send(json.dumps({
                        "method": "Network.loadingFinished",
                        "params": {"requestId": "req-1"},
                    }))
                    await ws.send(json.dumps({"method": "Page.loadEventFired", "params": {"timestamp": 1.0}}))
                elif method == "Network.getResponseBody":
                    body = json.dumps({
                        "data": {
                            "items": [{
                                "id": "n999",
                                "note_card": {
                                    "display_title": "零Runtime被动嗅探成功",
                                    "desc": "无任何页面JS钩子",
                                    "user": {"nickname": "测试号"},
                                    "interact_info": {"liked_count": 88, "collected_count": 66, "comment_count": 12},
                                },
                            }]
                        }
                    })
                    await ws.send(json.dumps({"id": cid, "result": {"body": body, "base64Encoded": False}}))

        ws_srv = await websockets.serve(fake_cdp_ws, "127.0.0.1", 0)
        ws_port = ws_srv.sockets[0].getsockname()[1]

        async def _ws_list(_r):
            return web.json_response([{
                "id": "T1",
                "type": "page",
                "url": "about:blank",
                "webSocketDebuggerUrl": f"ws://127.0.0.1:{ws_port}",
            }])

        http_app = web.Application()
        http_app.router.add_get("/json/list", _ws_list)
        try:
            async with TestServer(http_app) as cdp_http:
                cdp_url = f"http://127.0.0.1:{cdp_http.port}"
                res = await extract_via_passive_adapters(
                    cdp_url,
                    "https://www.xiaohongshu.com/search_result?keyword=test",
                    kind="product",
                    limit=5,
                )
                assert res["matched"] is True
                assert res["runtime_enabled"] is False
                assert len(res["rows"]) == 1
                assert res["rows"][0]["title"] == "零Runtime被动嗅探成功"
                assert "Runtime.enable" not in received_methods
                assert "Debugger.enable" not in received_methods
                assert "Console.enable" not in received_methods
                assert "Network.enable" in received_methods
                assert "Network.disable" in received_methods
        finally:
            ws_srv.close()
            await ws_srv.wait_closed()

    asyncio.run(run())
