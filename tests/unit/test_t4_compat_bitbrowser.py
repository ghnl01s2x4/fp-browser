"""Comprehensive contract tests for Wave 1 Worker 4:
- BitBrowser Local API 100% Drop-in Compatibility Layer (fpbrowser/compat_bitbrowser.py)
- Loopback Cross-Site Request Guard Middleware (fpbrowser/security_http.py)
- Composable v2 MCP Tools (fpbrowser/mcp_tools_v2.py)
"""

from __future__ import annotations

import asyncio
import json
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from mcp.server.fastmcp import FastMCP

from fpbrowser import context as ctx
from fpbrowser import compat_bitbrowser
from fpbrowser.audit import AuditStore
from fpbrowser.compat_bitbrowser import (
    BitBrowserPortMirror,
    bitbrowser_payload_to_profile_kwargs,
    get_port_mirror,
    register_routes,
)
from fpbrowser.mcp_tools_v2 import V2_TOOL_NAMES, register_v2_mcp_tools
from fpbrowser.plugin_routes import RouteRegistrar
from fpbrowser.profiles import DEFAULT_GROUP_ID, GroupStore, ProfileStore, ProxyStore
from fpbrowser.security_http import (
    is_cross_site_fetch,
    is_loopback_host,
    is_trusted_origin,
    loopback_csrf_middleware,
)


# ---------------------------------------------------------------------------
# Lightweight Fake BrowserManager for Deterministic Unit Tests
# ---------------------------------------------------------------------------

@dataclass
class _FakeRunning:
    profile_id: str
    name: str
    pid: int
    cdp_port: int
    ws_url: str | None = None

    def summary(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "name": self.name,
            "pid": self.pid,
            "cdp_port": self.cdp_port,
            "cdp_url": f"http://127.0.0.1:{self.cdp_port}",
            "alive": True,
        }


class _FakeBrowserManager:
    def __init__(
        self,
        store: ProfileStore,
        groups: GroupStore,
        proxies: ProxyStore,
        audit: AuditStore | None = None,
    ):
        self.store = store
        self.groups = groups
        self.proxies = proxies
        self.clash = types.SimpleNamespace(list_nodes=lambda: [])
        if audit is not None:
            self.audit = audit
        self._running: dict[str, _FakeRunning] = {}
        self._next_pid = 40000
        self._next_port = 19300
        self.fixed_port_map: dict[str, int] = {}
        self.omit_ws_for: set[str] = set()
        self.stopped_history: list[str] = []

    def get_running(self, profile_id: str) -> _FakeRunning | None:
        return self._running.get(profile_id)

    def list_running(self) -> list[dict[str, Any]]:
        return [rb.summary() for rb in self._running.values()]

    async def start(self, profile_id: str, *, headless: bool | None = None) -> dict[str, Any]:
        prof = self.store.get(profile_id)
        if prof is None:
            raise KeyError(f"Profile {profile_id!r} not found")
        existing = self._running.get(profile_id)
        if existing:
            info = existing.summary()
            info["already_running"] = True
            return info

        port = self.fixed_port_map.get(profile_id, self._next_port)
        if profile_id not in self.fixed_port_map:
            self._next_port += 1
        pid = self._next_pid
        self._next_pid += 1
        ws_url = None if profile_id in self.omit_ws_for else f"ws://127.0.0.1:{port}/devtools/browser/guid-{profile_id}"
        rb = _FakeRunning(profile_id=profile_id, name=prof.name, pid=pid, cdp_port=port, ws_url=ws_url)
        self._running[profile_id] = rb
        self.store.mark_opened(profile_id)
        info = rb.summary()
        if ws_url is not None:
            info["ws_url"] = ws_url
        info["already_running"] = False
        return info

    async def stop(self, profile_id: str) -> bool:
        self.stopped_history.append(profile_id)
        return self._running.pop(profile_id, None) is not None

    async def stop_all(self) -> None:
        for pid in list(self._running.keys()):
            await self.stop(pid)


def _build_test_app(mgr: _FakeBrowserManager, *, with_native_health: bool = True) -> web.Application:
    app = web.Application(middlewares=[loopback_csrf_middleware])
    app[ctx.MANAGER_KEY] = mgr
    app[ctx.PORT_KEY] = 9322
    if with_native_health:
        async def _native_health(_req: web.Request) -> web.Response:
            return web.json_response({"status": "ok"})

        app.router.add_get("/health", _native_health)
    register_routes(app)
    return app


def _make_fake_manager(tmp_fp_home: Path) -> _FakeBrowserManager:
    data_dir = tmp_fp_home / "data"
    store = ProfileStore(store_file=data_dir / "profiles.json", profiles_dir=data_dir / "profiles")
    groups = GroupStore(store_file=data_dir / "groups.json")
    proxies = ProxyStore(store_file=data_dir / "proxies.json")
    audit = AuditStore(storage=store.storage)
    return _FakeBrowserManager(store, groups, proxies, audit=audit)


# ---------------------------------------------------------------------------
# 1. Plugin Discovery & Health Endpoints
# ---------------------------------------------------------------------------

def test_plugin_routes_discovers_compat_bitbrowser(tmp_fp_home: Path):
    mgr = _make_fake_manager(tmp_fp_home)
    app = web.Application()
    app[ctx.MANAGER_KEY] = mgr

    async def _native_health(_req: web.Request) -> web.Response:
        return web.json_response({"status": "ok"})

    app.router.add_get("/health", _native_health)

    registrar = RouteRegistrar(app)
    assert registrar.register_module("compat_bitbrowser", optional=False, strict=True) == "registered"
    assert registrar.register_module("compat_bitbrowser", optional=False, strict=True) == "already_registered"
    assert loopback_csrf_middleware in app.middlewares

    async def _run() -> None:
        async with TestClient(TestServer(app)) as client:
            r_native = await client.get("/health")
            assert r_native.status == 200
            assert (await r_native.json())["status"] == "ok"

            r_bit_post = await client.post("/health", json={})
            assert r_bit_post.status == 200
            assert await r_bit_post.json() == {"success": True, "data": "ok"}

            r_browser_health = await client.post("/browser/health", json={})
            assert r_browser_health.status == 200
            assert await r_browser_health.json() == {"success": True, "data": "ok"}

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 2. Browser CRUD & Proxy/Fingerprint Field Mapping
# ---------------------------------------------------------------------------

def test_browser_crud_and_field_mapping(tmp_fp_home: Path):
    mgr = _make_fake_manager(tmp_fp_home)
    grp = mgr.groups.create("Shop Accounts", group_id="g-shop")
    app = _build_test_app(mgr)

    async def _run() -> None:
        async with TestClient(TestServer(app)) as client:
            # 1) Create via POST /browser/update (no id => create)
            create_payload = {
                "name": "Amazon US #1",
                "groupId": grp.id,
                "remark": "primary store",
                "platformUrl": "https://sellercentral.amazon.com",
                "userName": "seller@example.com",
                "password": "s3cr3t!password",
                "faSecretKey": "JBSWY3DPEHPK3PXP",
                "proxyMethod": 2,
                "proxyType": "socks5",
                "host": "198.51.100.10",
                "port": "1080",
                "proxyUserName": "user@1",
                "proxyPassword": "p:ass/word",
                "openUrls": ["https://sellercentral.amazon.com/home"],
                "browserFingerPrint": {
                    "coreVersion": "130",
                    "ostype": "PC",
                    "os": "MacIntel",
                    "hardwareConcurrency": 8,
                    "deviceMemory": 16,
                    "screenResolution": "1920_1080",
                    "language": "en-US,en",
                    "timeZone": "America/New_York",
                    "isIpCreateTimeZone": True,
                    "isIpCreateLanguage": False,
                    "webrtc": "2",
                    "position": "37.7749,-122.4194,50",
                    "webGLVendor": "Apple Inc.",
                    "webGLRenderer": "Apple M2",
                },
            }
            resp = await client.post("/browser/update", json=create_payload)
            assert resp.status == 200
            body = await resp.json()
            assert body["success"] is True
            data = body["data"]
            pid = data["id"]
            assert data["name"] == "Amazon US #1"
            assert data["groupId"] == grp.id
            assert data["groupName"] == "Shop Accounts"
            assert data["remark"] == "primary store"
            assert data["platformUrl"] == "https://sellercentral.amazon.com"
            assert data["userName"] == "seller@example.com"
            assert data["password"] == "s3cr3t!password"
            assert data["faSecretKey"] == "JBSWY3DPEHPK3PXP"
            assert data["proxyMethod"] == 2
            assert data["proxyType"] == "socks5"
            assert data["host"] == "198.51.100.10"
            assert data["port"] == 1080
            assert data["proxyUserName"] == "user@1"
            assert data["proxyPassword"] == "p:ass/word"

            fp = data["browserFingerPrint"]
            assert fp["coreVersion"] == "130"
            assert fp["os"] == "MacIntel"
            assert fp["platform"] == "macos"
            assert fp["hardwareConcurrency"] == 8
            assert fp["deviceMemory"] == 16
            assert fp["screenResolution"] == "1920_1080"
            assert fp["language"] == "en-US"
            assert fp["timeZone"] == "America/New_York"
            assert fp["isIpCreateTimeZone"] is True
            assert fp["webrtc"] == "2"
            assert fp["position"] == "37.7749,-122.4194,50"

            # Verify underlying SQLite BrowserProfile mapping
            prof = mgr.store.get(pid)
            assert prof is not None
            assert prof.platform == "macos"
            assert prof.kernel_id == "chrome-130"
            assert prof.proxy == "socks5://user%401:p%3Aass%2Fword@198.51.100.10:1080"
            assert prof.hardware_concurrency == 8
            assert prof.device_memory == 16
            assert prof.screen_width == 1920
            assert prof.screen_height == 1080
            assert prof.locale == "en-US"
            assert prof.timezone == "America/New_York"
            assert prof.geoip is True
            assert prof.webrtc_udp == "block"
            assert prof.geolocation == "37.7749,-122.4194,50"

            # 2) Update via POST /browser/modify (with id => update)
            upd = await client.post(
                "/browser/modify",
                json={
                    "id": pid,
                    "name": "Amazon US #1 Updated",
                    "proxyMethod": 3,
                    "extractIpUrl": "http://api.proxy.local/extract?num=1",
                    "browserFingerPrint": {
                        "os": "Linux x86_64",
                        "screenResolution": "2560x1440",
                        "webrtc": "0",
                        "isIpCreateTimeZone": False,
                        "isIpCreateLanguage": False,
                    },
                },
            )
            assert upd.status == 200
            ub = await upd.json()
            assert ub["success"] is True
            assert ub["data"]["name"] == "Amazon US #1 Updated"
            assert ub["data"]["proxyMethod"] == 3
            assert ub["data"]["extractIpUrl"] == "http://api.proxy.local/extract?num=1"
            assert ub["data"]["browserFingerPrint"]["screenResolution"] == "2560_1440"
            assert ub["data"]["browserFingerPrint"]["os"] == "Linux x86_64"

            prof2 = mgr.store.get(pid)
            assert prof2 is not None
            assert prof2.proxy is None
            assert prof2.dynamic_proxy_url == "http://api.proxy.local/extract?num=1"
            assert prof2.platform == "linux"
            assert prof2.screen_width == 2560
            assert prof2.screen_height == 1440
            assert prof2.webrtc_ip == "auto"
            assert prof2.geoip is False

            # 3) Switch to direct via proxyMethod=1 + create via POST /browser/add
            upd_direct = await client.post("/browser/update", json={"id": pid, "proxyMethod": 1})
            assert (await upd_direct.json())["data"]["proxyMethod"] == 1
            assert mgr.store.get(pid).proxy is None
            assert mgr.store.get(pid).dynamic_proxy_url is None

            added = await client.post("/browser/add", json={"name": "Second Profile", "ostype": "Windows"})
            ab = await added.json()
            assert added.status == 200 and ab["success"] is True
            pid2 = ab["data"]["id"]

            # 4) Detail & Delete & Batch Delete
            det = await client.post("/browser/detail", json={"id": pid})
            assert det.status == 200
            db = await det.json()
            assert db["success"] is True and db["data"]["id"] == pid

            d1 = await client.post("/browser/delete", json={"id": pid})
            assert d1.status == 200 and (await d1.json())["success"] is True
            assert mgr.store.get(pid) is None

            d2 = await client.post("/browser/delete/ids", json={"ids": [pid2, "nonexistent"]})
            assert d2.status == 200
            d2b = await d2.json()
            assert d2b["success"] is True
            assert d2b["data"]["ids"] == [pid2]
            assert d2b["data"]["deletedCount"] == 1

    asyncio.run(_run())


def test_browser_error_envelopes_always_http_200(tmp_fp_home: Path):
    mgr = _make_fake_manager(tmp_fp_home)
    app = _build_test_app(mgr)

    async def _run() -> None:
        async with TestClient(TestServer(app)) as client:
            # Malformed JSON -> HTTP 200 with success=False
            r_bad_json = await client.post(
                "/browser/update",
                data="{not-json",
                headers={"Content-Type": "application/json"},
            )
            assert r_bad_json.status == 200
            b = await r_bad_json.json()
            assert b["success"] is False and "Invalid JSON" in b["msg"]

            # Missing id on detail
            r_miss = await client.post("/browser/detail", json={})
            assert r_miss.status == 200
            assert (await r_miss.json())["success"] is False

            # Update nonexistent id
            r_nf = await client.post("/browser/update", json={"id": "does-not-exist", "name": "X"})
            assert r_nf.status == 200
            assert (await r_nf.json())["success"] is False

            # Invalid proxyMethod=3 without extractIpUrl
            r_ext = await client.post("/browser/add", json={"name": "BadProxy", "proxyMethod": 3})
            assert r_ext.status == 200
            assert (await r_ext.json())["success"] is False

            # Invalid screenResolution
            r_res = await client.post(
                "/browser/add",
                json={"name": "BadRes", "browserFingerPrint": {"screenResolution": "not-a-res"}},
            )
            assert r_res.status == 200
            assert (await r_res.json())["success"] is False

            # Invalid proxyType
            r_pt = await client.post(
                "/browser/add",
                json={"name": "BadScheme", "proxyMethod": 2, "proxyType": "ftp", "host": "1.2.3.4", "port": 21},
            )
            assert r_pt.status == 200
            assert (await r_pt.json())["success"] is False

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 3. 0-Indexed Pagination & Filtering (/browser/list)
# ---------------------------------------------------------------------------

def test_browser_list_zero_indexed_pagination_and_filters(tmp_fp_home: Path):
    mgr = _make_fake_manager(tmp_fp_home)
    g1 = mgr.groups.create("US Ops", group_id="g-us")
    g2 = mgr.groups.create("EU Ops", group_id="g-eu")
    for i in range(1, 8):
        mgr.store.create(
            name=f"Alpha-{i:02d}" if i <= 5 else f"Beta-{i:02d}",
            group_id=g1.id if i <= 4 else g2.id,
        )
    app = _build_test_app(mgr)

    async def _run() -> None:
        async with TestClient(TestServer(app)) as client:
            p0 = await (await client.post("/browser/list", json={"page": 0, "pageSize": 3})).json()
            p1 = await (await client.post("/browser/list", json={"page": 1, "pageSize": 3})).json()
            p2 = await (await client.post("/browser/list", json={"page": 2, "pageSize": 3})).json()
            p3 = await (await client.post("/browser/list", json={"page": 3, "pageSize": 3})).json()

            assert p0["success"] is True
            assert p0["data"]["page"] == 0
            assert p0["data"]["pageSize"] == 3
            assert p0["data"]["totalNum"] == 7
            assert [x["seq"] for x in p0["data"]["list"]] == [1, 2, 3]
            assert [x["seq"] for x in p1["data"]["list"]] == [4, 5, 6]
            assert [x["seq"] for x in p2["data"]["list"]] == [7]
            assert p3["data"]["list"] == []
            assert p3["data"]["totalNum"] == 7

            # Group filter
            by_grp = await (
                await client.post("/browser/list", json={"page": 0, "pageSize": 50, "groupId": g1.id})
            ).json()
            assert by_grp["data"]["totalNum"] == 4
            assert all(x["groupId"] == g1.id for x in by_grp["data"]["list"])

            # Name substring filter (case-insensitive)
            by_name = await (
                await client.post("/browser/list", json={"page": 0, "pageSize": 50, "name": "beta"})
            ).json()
            assert by_name["data"]["totalNum"] == 2
            assert [x["name"] for x in by_name["data"]["list"]] == ["Beta-06", "Beta-07"]

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 4. Open / Close / BySeqs / ClosingReset / PIDs / Ports + Browser-Level WS
# ---------------------------------------------------------------------------

def test_browser_open_close_pids_ports_and_ws_resolution(tmp_fp_home: Path):
    mgr = _make_fake_manager(tmp_fp_home)
    p1 = mgr.store.create(name="Env-One", notes="first note")
    p2 = mgr.store.create(name="Env-Two", notes="second note")
    app = _build_test_app(mgr)

    async def _run() -> None:
        # Spin up a tiny mock CDP /json/version endpoint to verify browser-level WS fallback
        cdp_app = web.Application()

        async def _cdp_version(req: web.Request) -> web.Response:
            port = req.transport.get_extra_info("sockname")[1]
            return web.json_response(
                {
                    "Browser": "Chrome/159.0.8154.34",
                    "webSocketDebuggerUrl": f"ws://127.0.0.1:{port}/devtools/browser/live-cdp-guid-999",
                }
            )

        cdp_app.router.add_get("/json/version", _cdp_version)
        cdp_server = TestServer(cdp_app)
        await cdp_server.start_server()
        try:
            mgr.fixed_port_map[p2.id] = cdp_server.port
            mgr.omit_ws_for.add(p2.id)  # Force live /json/version lookup

            async with TestClient(TestServer(app)) as client:
                # Open p1 (ws provided directly by manager.start)
                r1 = await client.post("/browser/open", json={"id": p1.id, "args": [], "loadExtensions": True})
                assert r1.status == 200
                b1 = await r1.json()
                assert b1["success"] is True
                d1 = b1["data"]
                assert d1["id"] == p1.id
                assert d1["name"] == "Env-One"
                assert d1["remark"] == "first note"
                assert d1["seq"] == p1.seq_no
                assert d1["http"].startswith("127.0.0.1:")
                assert d1["ws"].startswith("ws://127.0.0.1:")
                assert "/devtools/browser/" in d1["ws"]
                assert "/devtools/page/" not in d1["ws"]
                assert isinstance(d1["pid"], int) and d1["pid"] > 0

                # Open p2 (ws resolved live via /json/version)
                r2 = await client.post("/browser/open", json={"id": p2.id})
                b2 = await r2.json()
                assert b2["success"] is True
                assert b2["data"]["http"] == f"127.0.0.1:{cdp_server.port}"
                assert b2["data"]["ws"] == f"ws://127.0.0.1:{cdp_server.port}/devtools/browser/live-cdp-guid-999"

                # PIDs & Ports
                pids_some = await (await client.post("/browser/pids", json={"ids": [p1.id, "missing"]})).json()
                assert pids_some == {"success": True, "data": {p1.id: d1["pid"]}}

                pids_all = await (await client.post("/browser/pids/all", json={})).json()
                assert pids_all["success"] is True
                assert set(pids_all["data"].keys()) == {p1.id, p2.id}

                ports_all = await (await client.post("/browser/ports", json={})).json()
                assert ports_all["success"] is True
                assert ports_all["data"][p2.id] == str(cdp_server.port)
                assert all(isinstance(v, str) for v in ports_all["data"].values())

                # Close p1 by id
                c1 = await (await client.post("/browser/close", json={"id": p1.id})).json()
                assert c1["success"] is True and c1["data"]["closed"] is True
                assert mgr.get_running(p1.id) is None

                # Close p2 by seqs
                c2 = await (await client.post("/browser/close/byseqs", json={"seqs": [p2.seq_no]})).json()
                assert c2["success"] is True
                assert c2["data"]["closedIds"] == [p2.id]
                assert mgr.get_running(p2.id) is None

                # ClosingReset (re-open p1 then reset it)
                await client.post("/browser/open", json={"id": p1.id})
                rst = await (await client.post("/browser/ClosingReset", json={"id": p1.id})).json()
                assert rst["success"] is True and rst["data"]["reset"] is True
                assert mgr.get_running(p1.id) is None
        finally:
            await cdp_server.close()

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 5. Groups, Window Bounds, and Cache Clear
# ---------------------------------------------------------------------------

def test_groups_windowbounds_and_cache_clear(tmp_fp_home: Path, monkeypatch: pytest.MonkeyPatch):
    mgr = _make_fake_manager(tmp_fp_home)
    app = _build_test_app(mgr)

    arranged_calls: list[tuple[list[int], str]] = []

    def _fake_arrange(pids: list[int], *, mode: str = "grid") -> dict[str, Any]:
        arranged_calls.append((list(pids), mode))
        return {"arranged": len(pids), "mode": mode, "supported": True}

    monkeypatch.setattr(compat_bitbrowser, "arrange_windows_by_pids", _fake_arrange)

    async def _run() -> None:
        async with TestClient(TestServer(app)) as client:
            # Group CRUD
            ga = await (
                await client.post("/group/add", json={"groupName": "TikTok", "sortNum": 5, "remark": "short video"})
            ).json()
            assert ga["success"] is True
            gid = ga["data"]["id"]
            assert ga["data"]["groupName"] == "TikTok"
            assert ga["data"]["sortNum"] == 5

            ge = await (
                await client.post("/group/edit", json={"id": gid, "groupName": "TikTok US", "sortNum": 2})
            ).json()
            assert ge["success"] is True
            assert ge["data"]["groupName"] == "TikTok US"
            assert ge["data"]["sortNum"] == 2

            # Create 2 profiles in that group & start them
            p1 = mgr.store.create(name="TT-1", group_id=gid)
            p2 = mgr.store.create(name="TT-2", group_id=gid)

            gl = await (await client.post("/group/list", json={"page": 0, "pageSize": 20})).json()
            assert gl["success"] is True
            assert gl["data"]["totalNum"] >= 2
            tk_item = next(g for g in gl["data"]["list"] if g["id"] == gid)
            assert tk_item["profileCount"] == 2

            r1 = (await (await client.post("/browser/open", json={"id": p1.id})).json())["data"]
            r2 = (await (await client.post("/browser/open", json={"id": p2.id})).json())["data"]

            # Window bounds: box -> grid; diagonal with seqlist -> cascade in requested seq order
            wb_box = await (
                await client.post(
                    "/windowbounds",
                    json={"type": "box", "col": 2, "startX": 0, "startY": 0, "spaceX": 10, "spaceY": 10, "width": 800, "height": 600},
                )
            ).json()
            assert wb_box["success"] is True
            assert wb_box["data"]["arranged"] == 2
            assert arranged_calls[-1] == ([r1["pid"], r2["pid"]], "grid")

            wb_diag = await (
                await client.post("/windowbounds", json={"type": "diagonal", "seqlist": [p2.seq_no, p1.seq_no]})
            ).json()
            assert wb_diag["success"] is True
            assert arranged_calls[-1] == ([r2["pid"], r1["pid"]], "cascade")

            wb_flex = await (
                await client.post("/windowbounds/flexable", json={"seqlist": [p1.seq_no]})
            ).json()
            assert wb_flex["success"] is True
            assert wb_flex["data"]["flexable"] is True
            assert arranged_calls[-1] == ([r1["pid"]], "grid")

            # Cache clear stops running profile and wipes cache directory
            cache_dir = mgr.store.user_data_dir(p1.id) / "Default" / "Cache"
            cache_dir.mkdir(parents=True, exist_ok=True)
            (cache_dir / "data_0").write_bytes(b"cached-bytes")

            cc = await (await client.post("/cache/clear", json={"ids": [p1.id]})).json()
            assert cc["success"] is True
            assert mgr.get_running(p1.id) is None
            assert not cache_dir.exists()

            # Group delete reassigns profiles back to default; deleting default fails gracefully
            gd_def = await (await client.post("/group/del", json={"id": DEFAULT_GROUP_ID})).json()
            assert gd_def["success"] is False

            gd = await (await client.post("/group/del", json={"id": gid})).json()
            assert gd["success"] is True
            assert gd["data"]["reassignedProfiles"] == 2
            assert mgr.store.get(p1.id).group_id == DEFAULT_GROUP_ID

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 6. BitBrowserPortMirror Dynamic Secondary Port (54345 / ephemeral)
# ---------------------------------------------------------------------------

def test_bitbrowser_port_mirror_toggle_and_shared_app(tmp_fp_home: Path):
    mgr = _make_fake_manager(tmp_fp_home)
    p = mgr.store.create(name="Mirror-Visible-Profile")
    app = _build_test_app(mgr)

    async def _run() -> None:
        async with TestClient(TestServer(app)) as client:
            st0 = await (await client.get("/compat/bitbrowser/status")).json()
            assert st0["enabled"] is False
            assert st0["running"] is False

            # Dynamically enable secondary TCPSite on ephemeral loopback port (port=0)
            tog_on = await client.post("/compat/bitbrowser/toggle", json={"enabled": True, "port": 0})
            assert tog_on.status == 200
            on_data = await tog_on.json()
            assert on_data["ok"] is True
            assert on_data["enabled"] is True
            assert on_data["running"] is True
            mirror_port = on_data["port"]
            assert isinstance(mirror_port, int) and mirror_port > 0
            assert on_data["url"] == f"http://127.0.0.1:{mirror_port}"

            # Directly hit the secondary TCPSite over real loopback HTTP!
            async with aiohttp.ClientSession(trust_env=False) as http:
                async with http.post(f"http://127.0.0.1:{mirror_port}/browser/list", json={"page": 0, "pageSize": 10}) as r:
                    assert r.status == 200
                    payload = await r.json()
                    assert payload["success"] is True
                    assert payload["data"]["totalNum"] == 1
                    assert payload["data"]["list"][0]["id"] == p.id

                # Cross-site browser probe is ALSO blocked on the mirrored port!
                async with http.post(
                    f"http://127.0.0.1:{mirror_port}/browser/list",
                    json={},
                    headers={"Sec-Fetch-Site": "cross-site", "Origin": "https://evil.example"},
                ) as r_blocked:
                    assert r_blocked.status == 403

            # Toggle off and verify secondary port is closed while primary keeps serving
            tog_off = await client.post("/compat/bitbrowser/toggle", json={"enabled": False})
            assert tog_off.status == 200
            off_data = await tog_off.json()
            assert off_data["ok"] is True
            assert off_data["enabled"] is False
            assert get_port_mirror(app).running is False

            # Primary server still responds normally
            still_ok = await client.post("/browser/health", json={})
            assert still_ok.status == 200
            assert (await still_ok.json()) == {"success": True, "data": "ok"}

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 7. Loopback Cross-Site Request Guard Middleware (security_http.py)
# ---------------------------------------------------------------------------

def test_security_http_helpers_and_middleware(tmp_fp_home: Path):
    # Pure unit checks on host / origin / Sec-Fetch-Site helpers
    assert is_loopback_host("127.0.0.1") is True
    assert is_loopback_host("127.0.0.42") is True
    assert is_loopback_host("localhost") is True
    assert is_loopback_host("LOCALHOST.") is True
    assert is_loopback_host("::1") is True
    assert is_loopback_host("[::1]") is True
    assert is_loopback_host("evil.com") is False
    assert is_loopback_host("127.0.0.1.evil.com") is False
    assert is_loopback_host("192.168.1.10") is False
    assert is_loopback_host("") is False

    assert is_cross_site_fetch("cross-site") is True
    assert is_cross_site_fetch("CROSS-SITE") is True
    assert is_cross_site_fetch("same-origin") is False
    assert is_cross_site_fetch("same-site") is False
    assert is_cross_site_fetch("none") is False
    assert is_cross_site_fetch(None) is False

    assert is_trusted_origin(None) is True
    assert is_trusted_origin("http://127.0.0.1:9322") is True
    assert is_trusted_origin("http://localhost:54345") is True
    assert is_trusted_origin("https://[::1]:9322") is True
    assert is_trusted_origin("devtools://devtools") is True
    assert is_trusted_origin("chrome-devtools://devtools") is True
    assert is_trusted_origin("https://evil.example") is False
    assert is_trusted_origin("http://127.0.0.1@evil.example") is False
    assert is_trusted_origin("null") is False
    assert is_trusted_origin("") is False
    assert is_trusted_origin("file:///C:/evil.html") is False

    mgr = _make_fake_manager(tmp_fp_home)
    app = _build_test_app(mgr)

    async def _run() -> None:
        async with TestClient(TestServer(app)) as client:
            # 1) Non-browser SDK / RPA client (no Origin, no Sec-Fetch-Site) -> 200
            r_sdk = await client.post("/browser/list", json={"page": 0, "pageSize": 10})
            assert r_sdk.status == 200

            # 2) Allowed browser console / WebView2 / DevTools origins -> 200
            for origin in (
                "http://127.0.0.1:9322",
                "http://localhost:54345",
                "http://[::1]:9322",
                "devtools://devtools",
                "chrome-devtools://devtools",
            ):
                r_ok = await client.post(
                    "/browser/list",
                    json={"page": 0, "pageSize": 10},
                    headers={"Origin": origin, "Sec-Fetch-Site": "same-origin"},
                )
                assert r_ok.status == 200, f"Expected 200 for trusted origin {origin}"

            # 3) Cross-site Sec-Fetch-Site blocked with 403 even on GET /health or POST /browser/open
            for path, method in (("/health", "GET"), ("/browser/list", "POST"), ("/browser/open", "POST")):
                req_fn = client.get if method == "GET" else client.post
                r_cs = await req_fn(path, headers={"Sec-Fetch-Site": "cross-site"})
                assert r_cs.status == 403
                body = await r_cs.json()
                assert body["success"] is False

            # 4) Untrusted / opaque Origin headers blocked with 403
            for bad_origin in (
                "https://evil.example",
                "http://phishing.site:9322",
                "http://127.0.0.1.nip.io:9322",
                "http://127.0.0.1@evil.example",
                "null",
                "file://",
            ):
                r_bad = await client.post(
                    "/browser/list",
                    json={},
                    headers={"Origin": bad_origin},
                )
                assert r_bad.status == 403, f"Expected 403 for untrusted origin {bad_origin}"

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# 8. Composable v2 MCP Tools (fpbrowser/mcp_tools_v2.py)
# ---------------------------------------------------------------------------

def _extract_mcp_json(call_result: Any) -> dict[str, Any]:
    # FastMCP.call_tool returns (list[TextContent], dict) or list[TextContent]
    contents = call_result[0] if isinstance(call_result, tuple) else call_result
    text = contents[0].text
    return json.loads(text)


def test_mcp_tools_v2_registration_and_execution(tmp_fp_home: Path, monkeypatch: pytest.MonkeyPatch):
    mgr = _make_fake_manager(tmp_fp_home)
    prof = mgr.store.create(name="TOTP-Acct", totp_secret="JBSWY3DPEHPK3PXP")
    px1 = mgr.proxies.create(name="PX-1", proxy_type="http", host="127.0.0.1", port=8888)
    px2 = mgr.proxies.create(name="PX-2", proxy_type="socks5", host="127.0.0.1", port=1080)
    mgr.audit.record("profile.create", "profile", prof.id, "local", {"name": prof.name})
    mgr.audit.record("profile.start", "profile", prof.id, "api", {"headless": True})

    # Patch proxy checker & window layout so MCP tool tests stay offline and deterministic
    from fpbrowser import profiles as profiles_mod
    from fpbrowser import window_layout as layout_mod

    def _fake_check_proxy(url: str, timeout: float = 12.0) -> dict[str, Any]:
        return {
            "ok": "8888" in url,
            "latency_ms": 42,
            "exit_ip": "203.0.113.5" if "8888" in url else None,
            "timezone": "America/New_York" if "8888" in url else None,
            "locale": "en-US" if "8888" in url else None,
            "error": None if "8888" in url else "timeout",
        }

    monkeypatch.setattr(profiles_mod, "check_proxy_connectivity", _fake_check_proxy)
    monkeypatch.setattr(
        layout_mod,
        "arrange_windows_by_pids",
        lambda pids, mode="grid": {"arranged": len(pids), "mode": mode, "supported": True},
    )

    mcp = FastMCP("fpbrowser-v2-test")
    registered = register_v2_mcp_tools(mcp, lambda: mgr)
    assert set(registered) == set(V2_TOOL_NAMES)

    async def _run() -> None:
        tools = await mcp.list_tools()
        tool_names = {t.name for t in tools}
        assert set(V2_TOOL_NAMES).issubset(tool_names)

        # 1) totp_generate (by profile_id and by direct secret)
        totp_res = _extract_mcp_json(await mcp.call_tool("totp_generate", {"profile_id": prof.id}))
        assert totp_res["ok"] is True
        assert len(totp_res["code"]) == 6 and totp_res["code"].isdigit()
        assert 1 <= totp_res["remaining_seconds"] <= 30

        # 2) proxy_batch_check
        px_res = _extract_mcp_json(await mcp.call_tool("proxy_batch_check", {"proxy_ids": [px1.id, px2.id]}))
        assert px_res["ok"] is True
        assert px_res["checked"] == 2
        assert px_res["ok_count"] == 1
        assert px_res["failed_count"] == 1
        assert mgr.proxies.get(px1.id).last_exit_ip == "203.0.113.5"

        # 3) window_layout_arrange
        await mgr.start(prof.id)
        lay_res = _extract_mcp_json(await mcp.call_tool("window_layout_arrange", {"mode": "diagonal"}))
        assert lay_res["ok"] is True
        assert lay_res["mode"] == "cascade"
        assert lay_res["arranged"] == 1

        # 4) audit_log_list
        aud_res = _extract_mcp_json(await mcp.call_tool("audit_log_list", {"action": "profile.start"}))
        assert aud_res["ok"] is True
        assert aud_res["total"] == 1
        assert aud_res["entries"][0]["target_id"] == prof.id

        # 5) Graceful behavior when optional sibling modules are absent
        from fpbrowser import mcp_tools_v2 as mcp_v2_mod

        with monkeypatch.context() as mp_absent:
            mp_absent.setattr(mcp_v2_mod, "_lazy_import", lambda _name: None)
            ext_absent = _extract_mcp_json(await mcp.call_tool("extension_list", {}))
            assert ext_absent["ok"] is True and ext_absent["available"] is False

            sync_absent = _extract_mcp_json(await mcp.call_tool("window_sync_control", {"action": "status"}))
            assert sync_absent["ok"] is False and sync_absent["available"] is False

            rpa_absent = _extract_mcp_json(await mcp.call_tool("rpa_workflow_manage", {"action": "list"}))
            assert rpa_absent["ok"] is False and rpa_absent["available"] is False

            bm_absent = _extract_mcp_json(await mcp.call_tool("bookmark_apply", {"profile_ids": [prof.id]}))
            assert bm_absent["ok"] is False and bm_absent["available"] is False

        # 6) Lazy delegation when synthetic sibling modules are installed
        fake_ext = types.ModuleType("fpbrowser.extensions")

        class _FakeExtStore:
            def list(self):
                return [{"id": "ext-1", "name": "MetaMask"}]

            def import_extension(self, source_path: str, name: str | None = None, enabled: bool = True):
                return {"id": "ext-2", "name": name or "Imported", "path": source_path, "enabled": enabled}

        fake_ext.ExtensionStore = _FakeExtStore  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "fpbrowser.extensions", fake_ext)

        ext_list = _extract_mcp_json(await mcp.call_tool("extension_list", {}))
        assert ext_list["ok"] is True and ext_list["count"] == 1
        ext_imp = _extract_mcp_json(
            await mcp.call_tool("extension_import", {"source_path": "/tmp/ext", "name": "Wallet"})
        )
        assert ext_imp["ok"] is True and ext_imp["extension"]["name"] == "Wallet"

        fake_bm = types.ModuleType("fpbrowser.bookmarks")
        fake_bm.apply_bookmarks = lambda profile_ids, bookmarks=None, folder="FPBrowser": {  # type: ignore[attr-defined]
            "applied": profile_ids,
            "folder": folder,
            "count": len(bookmarks or []),
        }
        monkeypatch.setitem(sys.modules, "fpbrowser.bookmarks", fake_bm)
        bm_res = _extract_mcp_json(
            await mcp.call_tool(
                "bookmark_apply",
                {"profile_ids": [prof.id], "bookmarks": [{"title": "Shop", "url": "https://example.com"}]},
            )
        )
        assert bm_res["ok"] is True and bm_res["result"]["count"] == 1

        fake_sync = types.ModuleType("fpbrowser.syncer")

        class _FakeSyncer:
            def __init__(self, _mgr: Any):
                self.active = False

            def status(self):
                return {"active": self.active}

            async def start(self, master: str, slaves: list[str]):
                self.active = True
                return {"master": master, "slaves": slaves}

            async def stop(self):
                self.active = False
                return {"stopped": True}

        fake_sync.WindowSyncer = _FakeSyncer  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "fpbrowser.syncer", fake_sync)
        s_start = _extract_mcp_json(
            await mcp.call_tool(
                "window_sync_control",
                {"action": "start", "master_profile_id": prof.id, "slave_profile_ids": ["p-slave"]},
            )
        )
        assert s_start["ok"] is True and s_start["result"]["master"] == prof.id
        s_status = _extract_mcp_json(await mcp.call_tool("window_sync_control", {"action": "status"}))
        assert s_status["status"]["active"] is True

        fake_rpa = types.ModuleType("fpbrowser.rpa")

        class _FakeRPA:
            def list_workflows(self):
                return [{"id": "wf-1", "name": "Warmup"}]

            async def run_workflow(self, workflow_id: str, profile_ids: list[str]):
                return {"run_id": "run-1", "workflow_id": workflow_id, "profiles": profile_ids}

        fake_rpa.RPAEngine = _FakeRPA  # type: ignore[attr-defined]
        monkeypatch.setitem(sys.modules, "fpbrowser.rpa", fake_rpa)
        rpa_list = _extract_mcp_json(await mcp.call_tool("rpa_workflow_manage", {"action": "list"}))
        assert rpa_list["ok"] is True and rpa_list["count"] == 1
        rpa_run = _extract_mcp_json(
            await mcp.call_tool(
                "rpa_workflow_manage",
                {"action": "run", "workflow_id": "wf-1", "profile_ids": [prof.id]},
            )
        )
        assert rpa_run["ok"] is True and rpa_run["run"]["run_id"] == "run-1"

    asyncio.run(_run())


def test_bitbrowser_payload_helper_edge_cases():
    # Dict-style position & explicit IP WebRTC
    kw = bitbrowser_payload_to_profile_kwargs(
        {
            "name": "Geo-Test",
            "browserFingerPrint": {
                "ostype": "PC",
                "webrtc": "203.0.113.77",
                "position": {"latitude": 35.6895, "longitude": 139.6917, "accuracy": 25},
            },
        }
    )
    assert kw["platform"] == "windows"
    assert kw["webrtc_ip"] == "203.0.113.77"
    assert kw["geolocation"] == "35.6895,139.6917,25"

    # Separate latitude/longitude keys inside browserFingerPrint
    kw2 = bitbrowser_payload_to_profile_kwargs(
        {
            "browserFingerPrint": {
                "position": "2",
                "latitude": "51.5074",
                "longitude": "-0.1278",
            }
        }
    )
    assert kw2["geolocation"] == "51.5074,-0.1278,100"


def test_real_server_create_app_integration_and_rfc6238_totp(tmp_fp_home: Path):
    """Verify compat_bitbrowser + security_http integrate cleanly into server.create_app()."""
    from fpbrowser.mcp_tools_v2 import _fallback_rfc6238_totp
    from fpbrowser.plugin_routes import discover_and_register_routes
    from fpbrowser.server import create_app

    # RFC 6238 Appendix B SHA-1 test vector: key="12345678901234567890" at t=59 => 94287082
    rfc_vec = _fallback_rfc6238_totp("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", digits=8, period=30, now=59)
    assert rfc_vec["code"] == "94287082"
    assert rfc_vec["remaining_seconds"] == 1

    mgr = _make_fake_manager(tmp_fp_home)
    app = create_app(manager=mgr, port=9322)  # type: ignore[arg-type]
    report = discover_and_register_routes(app)
    assert "fpbrowser.compat_bitbrowser" in report["registered"]
    assert report["failed"] == []

    async def _run() -> None:
        async with TestClient(TestServer(app)) as client:
            # Native REST GET /health works
            r_get_h = await client.get("/health")
            assert r_get_h.status == 200
            assert (await r_get_h.json())["status"] == "ok"

            # BitBrowser POST /health works on the exact same app
            r_post_h = await client.post("/health", json={})
            assert r_post_h.status == 200
            assert await r_post_h.json() == {"success": True, "data": "ok"}

            # Cross-site browser probe is blocked across BOTH REST (/profiles) & compat (/browser/list)
            r_rest_cs = await client.get("/profiles", headers={"Origin": "https://evil.example"})
            assert r_rest_cs.status == 403
            r_bit_cs = await client.post("/browser/list", json={}, headers={"Sec-Fetch-Site": "cross-site"})
            assert r_bit_cs.status == 403

            # Group pagination check (0-indexed)
            await client.post("/group/add", json={"groupName": "G-A", "sortNum": 1})
            await client.post("/group/add", json={"groupName": "G-B", "sortNum": 2})
            gp0 = await (await client.post("/group/list", json={"page": 0, "pageSize": 2})).json()
            gp1 = await (await client.post("/group/list", json={"page": 1, "pageSize": 2})).json()
            assert gp0["success"] is True and len(gp0["data"]["list"]) == 2
            assert gp1["success"] is True and gp0["data"]["totalNum"] >= 3
            assert len(gp1["data"]["list"]) == gp0["data"]["totalNum"] - 2

            # Start port mirror and leave it running so TestServer shutdown exercises auto-cleanup
            tog = await client.post("/compat/bitbrowser/toggle", json={"enabled": True, "port": 0})
            assert tog.status == 200 and (await tog.json())["running"] is True

        assert get_port_mirror(app).running is False

    asyncio.run(_run())

