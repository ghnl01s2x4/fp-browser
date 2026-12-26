"""Windows release gate: python tests/verify_v2_commercial.py after build_desktop.py.

Use disposable profiles, the installed Chromium/Mihomo binaries, and loopback
fixtures only. The BitBrowser mirror must be able to bind 127.0.0.1:19445.
"""

from __future__ import annotations

import asyncio
import json
import os
import secrets
import sqlite3
import subprocess
import sys
import tempfile
import tomllib
from contextlib import closing
from pathlib import Path
from unittest.mock import patch

import aiohttp
from aiohttp import web
from aiohttp.test_utils import TestServer, unused_port
from playwright.async_api import Page, async_playwright

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from fpbrowser import context, transfer
from fpbrowser.bookmarks import compute_bookmarks_checksum
from fpbrowser.config import get_engine_path, get_mihomo_path
from fpbrowser.daemon_client import DaemonClient
from fpbrowser.extensions import compute_extension_id, parse_crx
from fpbrowser.manager import BrowserManager
from fpbrowser.mcp_server import create_mcp_server
from fpbrowser.profiles import ProfileStore
from fpbrowser.server import create_app
from fpbrowser.totp import generate_totp_from_bytes
from fpbrowser.vault import DPAPI_PREFIX

MIRROR = 19445
LAB = """<!doctype html><title>C4 input lab</title>
<input id="entry" style="position:absolute;left:60vw;top:35vh;width:15vw;height:10vh">
<script>
window.received = [];
for (const type of ['click', 'input'])
  document.querySelector('#entry').addEventListener(type, e => received.push([type, e.isTrusted]));
</script>"""


async def lab_page(request):
    return web.Response(text=LAB, content_type="text/html")


def watch_errors(page: Page) -> list[str]:
    errors = []
    page.on("pageerror", lambda err: errors.append(str(err)))
    page.on("console", lambda msg: errors.append(msg.text) if msg.type == "error" else None)
    return errors


def migrated_store(home: Path) -> ProfileStore:
    legacy = home / "data" / "profiles.json"
    legacy.parent.mkdir(exist_ok=True)
    row = {"id": "archive", "name": "本地, QA", "seq_no": 7, "seed": "c4-migration",
           "account_pass": secrets.token_hex(16), "tags": ["local", "测试"]}
    original = json.dumps({"archive": row}, ensure_ascii=False).encode()
    legacy.write_bytes(original)
    store = ProfileStore()
    assert not legacy.exists() and legacy.with_suffix(".json.migrated.bak").read_bytes() == original
    restored = store.get("archive")
    assert all(getattr(restored, key) == value for key, value in row.items())
    with closing(sqlite3.connect(store.db_path)) as db:
        assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        raw, = db.execute("SELECT account_pass FROM profiles WHERE id='archive'").fetchone()
        assert raw.startswith(DPAPI_PREFIX) and row["account_pass"] not in raw
    return store


async def install_extension(api: DaemonClient, home: Path) -> dict:
    # Chromium's pack utility signs a fresh fixture. Both .pem and .crx stay
    # in the disposable home. The unpacked ID must come from the CRX proof.
    src = home / "fixture"
    src.mkdir()
    manifest = {"manifest_version": 3, "name": "C4", "version": "1.0"}
    (src / "manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    (src / "check.html").write_text("<title>Local extension</title>", encoding="utf-8")
    await asyncio.to_thread(
        subprocess.run,
        [get_engine_path(), f"--user-data-dir={home / 'packer'}", "--no-first-run",
         "--disable-background-networking", "--headless=new", f"--pack-extension={src}"],
        check=True, timeout=30, capture_output=True,
    )
    crx = home / "fixture.crx"
    version, _, key = parse_crx(crx.read_bytes())
    assert version == 3 and key
    ext = await api.request("POST", "/extensions/import", {
        "source_path": str(crx), "profile_ids": ["master"],
    })
    assert ext["source_type"] == "crx3" and ext["id"] == compute_extension_id(key)
    assert (Path(ext["path"]) / "check.html").is_file()
    return ext


async def bookmarks(api: DaemonClient, store: ProfileStore) -> Path:
    link = api.base_url + "/self-check"
    template = await api.request("POST", "/bookmarks", {
        "name": "Offline", "items": [{"title": "诊断", "url": link}],
    })
    report = await api.request("POST", "/bookmarks/apply", {
        "template_id": template["id"], "profile_ids": ["archive"],
    })
    assert report["applied"] == 1
    path = store.user_data_dir("archive") / "Default" / "Bookmarks"
    doc = json.loads(path.read_text(encoding="utf-8"))
    assert doc["roots"]["bookmark_bar"]["children"][0]["url"] == link
    assert doc["checksum"] == compute_bookmarks_checksum(doc)
    return path


async def transfers(api: DaemonClient, page: Page, store: ProfileStore, home: Path, path: Path):
    # RFC 6238 Appendix B, SHA-1 at t=59; only a non-authentication preference cookie.
    assert generate_totp_from_bytes(b"1234567890" * 2, timestamp=59, digits=8)["code"] == "94287082"
    await page.context.add_cookies([{"url": api.base_url, "name": "theme", "value": "blue"}])
    texts = {}
    for fmt in ("json", "netscape", "header"):
        result = await api.request("POST", "/profiles/master/cookies/export",
                                   {"format": fmt, "urls": [api.base_url]})
        assert result["count"] == 1
        texts[fmt] = result["text"]
    cookie, = json.loads(texts["json"])
    assert (cookie["name"], cookie["value"]) == ("theme", "blue")
    assert texts["netscape"].rstrip().endswith("\ttheme\tblue")
    assert texts["header"] == "theme=blue"

    dest = ProfileStore(home / "csv/profiles.json", home / "csv/profiles")
    rows = [store.get(pid) for pid in ("archive", "master")]
    csv = transfer.export_profiles_csv(rows, include_secrets=False)
    result = transfer.import_profiles_csv(dest, csv)
    assert result["imported"] == 2 and not result["errors"]
    assert all(dest.get(row.id).name == row.name for row in rows)
    bundle = home / "portable.zip"
    secret_for_zip = secrets.token_hex(16)
    transfer.export_profile_bundle(store, ["archive"], output_path=bundle, password=secret_for_zip)
    target = ProfileStore(home / "zip/profiles.json", home / "zip/profiles")
    report = transfer.import_profile_bundle(target, bundle, password=secret_for_zip)
    assert report["imported"] == 1 and report["restored_files"] >= 1
    assert target.get("archive").account_pass == rows[0].account_pass
    assert (target.user_data_dir("archive") / "Default/Bookmarks").read_bytes() == path.read_bytes()


async def local_probe(proxy: str, timeout: float):
    # Only the Internet geo-IP provider is replaced. Each proxy receives a
    # real absolute-form HTTP request; neither listener forwards any traffic.
    async with aiohttp.ClientSession() as session:
        async with session.get("http://egress.invalid/probe", proxy=proxy, timeout=timeout) as resp:
            resp.raise_for_status()
            return {"ok": True, "exit_ip": await resp.text()}


async def network(api: DaemonClient, mgr: BrowserManager):
    barrier = asyncio.Barrier(2)

    async def probe(request):
        assert request.raw_path == "http://egress.invalid/probe"
        await asyncio.wait_for(barrier.wait(), timeout=5)
        return web.Response(text=request.remote)

    def listener():
        app = web.Application()
        app.router.add_get("/probe", probe)
        return TestServer(app)

    async with listener() as a, listener() as b:
        for n, server in enumerate((a, b)):
            px = mgr.proxies.create(proxy_type="http", host=server.host, port=server.port)
            mgr.store.create(profile_id=f"net{n}", proxy_id=px.id, clash_node="local-node")
        batch = await api.request("POST", "/proxies/batch-check", {"concurrency": 2})
        assert batch["ok_count"] == batch["checked"] == 2, batch
    conflicts = (await api.request("GET", "/proxies/conflicts"))["conflicts"]
    hits = {(item["kind"], item["value"]) for item in conflicts
            if set(item["profile_ids"]) == {"net0", "net1"}}
    assert {("exit_ip", "127.0.0.1"), ("clash_node", "local-node")} <= hits
    kernels = await api.request("GET", "/kernels")
    assert any(k["id"] == kernels["default_kernel_id"] == "chrome-159" for k in kernels["kernels"])


async def bitbrowser(api: DaemonClient, pw):
    status = await api.request("GET", "/compat/bitbrowser/status")
    assert status["running"] and status["port"] == MIRROR, status
    mirror = DaemonClient(status["url"])

    async def bit(route, **kwargs):
        result = await mirror.request("POST", "/browser/" + route, kwargs)
        assert result["success"], result.get("msg")
        return result["data"]

    pid = (await bit("update", name="Mirror", headless=True))["id"]
    assert pid in [p["id"] for p in (await bit("list"))["list"]]
    info = await bit("open", id=pid, headless=True)
    try:
        assert any(r["pid"] == info["pid"] for r in (await api.running())["running"])
        browser = await pw.chromium.connect_over_cdp(info["ws"])
        page = browser.contexts[0].pages[0]
        await page.goto(api.base_url + "/c4-lab")
        assert await page.title() == "C4 input lab"
        await browser.close()
    finally:
        closed = await bit("close", id=pid)
    assert closed["closed"] and pid not in [r["profile_id"] for r in (await api.running())["running"]]


async def origins(api: DaemonClient):
    async with aiohttp.ClientSession() as http:
        for base in (api.base_url, f"http://127.0.0.1:{MIRROR}"):
            for headers, expected in [
                ({"Sec-Fetch-Site": "cross-site"}, 403),
                ({"Sec-Fetch-Site": "same-origin", "Origin": base}, 200),
                ({}, 200),
            ]:
                async with http.get(base + "/health", headers=headers) as response:
                    assert response.status == expected, (base, headers, response.status)


async def bridge(api: DaemonClient):
    mcp = create_mcp_server()

    async def tool(name, **kwargs):
        result = await mcp.call_tool(name, kwargs)
        blocks = result[0] if isinstance(result, tuple) else result
        return json.loads(blocks[0].text)

    def owners(items):
        return {item["profile_id"]: item["pid"] for item in items["running"]}

    async with mcp.settings.lifespan(mcp) as state:
        assert state["manager"] is None and state["daemon"].base_url == api.base_url
        assert (await tool("browser_list_running"))["count"] == 1
        assert any(p["id"] == "slave" for p in (await tool("profile_list"))["profiles"])
        started = await tool("browser_start", profile_id="slave", headless=True)
        current = owners(await tool("browser_list_running"))
        assert current == owners(await api.running()) and len(current) == 2
        assert current["slave"] == started["pid"]
    assert owners(await api.running()) == current


async def sync(api: DaemonClient, master: Page, slave: Page):
    for page, width, scale in [(master, 1200, 1), (slave, 800, 1.5)]:
        await page.goto(api.base_url + "/c4-lab")
        cdp = await page.context.new_cdp_session(page)
        await cdp.send("Emulation.setDeviceMetricsOverride", {
            "width": width, "height": 640, "deviceScaleFactor": scale, "mobile": False,
        })
        metrics = await page.evaluate("[innerWidth, innerHeight, devicePixelRatio]")
        assert metrics == [width, 640, scale], metrics
    state = await api.request("POST", "/sync/start", {"master_id": "master", "slave_ids": ["slave"]})
    try:
        assert state["connected_slaves"] == ["slave"]
        await master.locator("#entry").click()
        await slave.wait_for_function("received.length > 0", timeout=5000)
        await master.keyboard.press("x")
        await slave.wait_for_function("document.querySelector('#entry').value === 'x'", timeout=5000)
        assert await slave.evaluate("received") == [["click", True], ["input", True]]
        assert (await api.request("GET", "/sync/status"))["events_dispatched"] > 0
    finally:
        await api.request("POST", "/sync/stop", {})


async def workflow(api: DaemonClient, page: Page, store: ProfileStore):
    steps = [{"type": "goto", "url": api.base_url + "/c4-lab"},
             {"type": "click", "selector": "#entry"},
             {"type": "type", "selector": "#entry", "text": "done"}]
    wf = await api.request("POST", "/rpa/workflows", {"name": "Local form", "steps": steps})
    run = await api.run_workflow(wf["id"], ["master"])
    assert run["status"] == "succeeded" and await page.input_value("#entry") == "done", run
    with closing(sqlite3.connect(store.db_path)) as db:
        status, results = db.execute("SELECT status, results_json FROM rpa_runs WHERE id=? AND workflow_id=?",
                                     (run["id"], wf["id"])).fetchone()
    assert status == "succeeded" and len(json.loads(results)["master"]["steps"]) == len(steps)


async def console(api: DaemonClient, page: Page):
    errors = watch_errors(page)
    await page.set_viewport_size({"width": 1440, "height": 900})
    await page.goto(api.base_url + "/", wait_until="networkidle")
    nav = page.locator(".nav-item[data-view]")
    views = await nav.evaluate_all("items => items.map(item => item.dataset.view)")
    expected = {"profiles", "groups", "proxies", "clash", "extensions", "bookmarks",
                "sync", "rpa", "ai", "settings"}
    assert set(views) - {"recycle"} == expected, views
    for view in [v for v in views if v != "profiles"] + ["profiles"]:
        await page.locator(f'.nav-item[data-view="{view}"]').click()
        await page.locator(f"#view-{view}.active").wait_for()
    await page.locator("#btn-new-profile").click()
    await page.locator("#modal-profile").wait_for()
    await page.locator("#fp-overview-list .fp-kv").nth(13).wait_for()
    for field in ("platform", "seed", "anchor", "locale", "timezone", "cpu", "ram", "screen-width",
                  "screen-height", "gpu-vendor", "gpu-renderer", "gpu-host", "webrtc-ip", "webrtc-udp",
                  "geolocation", "noise"):
        assert await page.locator(f"#modal-profile #pf-{field}").count() == 1, field
    await page.wait_for_load_state("networkidle")
    assert not errors, errors


def executable():
    exe = ROOT / "dist" / "FPBrowser" / "FPBrowser.exe"
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]

    def output(arg):
        result = subprocess.run([exe, arg], capture_output=True, text=True, errors="replace", timeout=60)
        assert result.returncode == 0, (arg, result.returncode, result.stderr)
        return result.stdout.strip()

    for flag in ("--version", "-V"):
        assert output(flag) == "FPBrowser " + version
    doctor = output("doctor")
    for marker in ["Engine: OK", "Mihomo: OK", "Chrome: 159."]:
        assert marker in doctor, marker
    for module in "playwright aiohttp websockets httpx mcp geoip2 socksio yaml".split():
        assert f"mod/{module}: ok" in doctor, module


async def run(home: Path):
    # A disconnected CDP client must not leave failed forwarding tasks behind.
    loop = asyncio.get_running_loop()
    errors = []

    def record_error(loop, event):
        errors.append(event.get("message", str(event.get("exception"))))
        loop.default_exception_handler(event)

    previous = loop.get_exception_handler()
    loop.set_exception_handler(record_error)
    try:
        await verify(home)
    finally:
        loop.set_exception_handler(previous)
    assert not errors, errors


async def verify(home: Path):
    store = migrated_store(home)
    port = unused_port()
    mgr = BrowserManager(store, api_port=port, base_cdp_port=27000)
    app = create_app(manager=mgr, port=port, compat_port=MIRROR, api_token="")
    app[context.PROXY_CHECKER_KEY] = local_probe
    app.router.add_get("/c4-lab", lab_page)
    os.environ["FPBROWSER_API_URL"] = f"http://127.0.0.1:{port}"
    async with TestServer(app, port=port), async_playwright() as pw:
        api = await DaemonClient.discover()
        assert api and not (await api.running())["running"]
        assert [p["id"] for p in (await api.request("GET", "/profiles"))["profiles"]] == ["archive"]
        await api.request("PATCH", "/settings", {"max_concurrent_launches": 2})
        settings = (await api.request("GET", "/settings"))["settings"]
        assert settings["max_concurrent_launches"] == 2
        assert not settings["bitbrowser_compat_port_enabled"] and settings["bitbrowser_compat_port"] == 54345
        assert (await api.request("GET", "/audit-logs?action=settings.update"))["total"] == 1
        folder = await api.request("POST", "/system/open-folder", {"target": "data", "dry_run": True})
        assert Path(folder["path"]) == home / "data"
        print("[PASS] 01 JSON migration, WAL, DPAPI, settings, folder and audit log")

        for pid in ("master", "slave"):
            store.create(profile_id=pid, name=pid, seed="c4-" + pid, headless=True, humanize=False, locale="ja-JP")
        ext = await install_extension(api, home)
        started = await api.start("master", headless=True)
        browser = await pw.chromium.connect_over_cdp(started["proxied_cdp_url"])
        assert browser.version.startswith("159.")
        page = browser.contexts[0].pages[0]
        errors = watch_errors(page)
        requests = []
        page.on("request", lambda req: requests.append(req.url))
        await page.goto(api.base_url + "/self-check")
        await page.locator("#compat-results li").nth(11).wait_for()
        assert await page.locator("#compat-results li").count() == 12
        assert await page.locator("#surface-results li").count() == 12
        assert await page.evaluate("navigator.webdriver === false")
        assert not errors and all(url.startswith(api.base_url + "/") for url in requests), (errors, requests)
        args = mgr.get_running("master").process.args
        assert "--fingerprint-locale=ja-JP,ja,en-US,en" in args
        print("[PASS] 02 Chromium 159 offline self-check, webdriver=false, locale, 0 errors")
        assert "--load-extension=" + ext["path"] in args
        await page.goto("chrome-extension://" + ext["id"] + "/check.html")
        assert await page.title() == "Local extension" and await page.evaluate("chrome.runtime.id") == ext["id"]
        print("[PASS] 03 CRX3 import, fixed ID, real extension page")
        path = await bookmarks(api, store)
        print("[PASS] 04 Offline BookmarkCodec checksum")
        await transfers(api, page, store, home, path)
        print("[PASS] 05 RFC 6238, JSON/Netscape/Header, CSV and ZIP restore")
        await network(api, mgr)
        print("[PASS] 06 Concurrent loopback proxies, exit IP/node conflicts, kernels")
        await bitbrowser(api, pw)
        print("[PASS] 07 BitBrowser :19445 update/list/open/CDP/close")
        await origins(api)
        print("[PASS] 08 Both listeners cross-site 403, same-origin and SDK 200")
        await bridge(api)
        print("[PASS] 09 MCP and daemon PID ownership survives MCP shutdown")
        follower = await pw.chromium.connect_over_cdp(api.base_url + "/cdp/slave")
        await sync(api, page, follower.contexts[0].pages[0])
        print("[PASS] 10 DPR 1/1.5, trusted click and input on slave")
        await workflow(api, page, store)
        print("[PASS] 11 RPA 3-step form, DOM and persisted rpa_runs")
        await console(api, page)
        await asyncio.to_thread(executable)
        await follower.close()
        await browser.close()
        for pid in ("slave", "master"):
            assert (await api.stop(pid))["stopped"]
        assert not (await api.running())["running"]
    print("[PASS] 12 Console 10 modules + recycle, fingerprint modal, 0 JS errors, EXE version/doctor")


if __name__ == "__main__":
    if sys.platform != "win32" or not __debug__:
        raise SystemExit("Run with normal Windows Python, not -O; requires DPAPI and FPBrowser.exe")
    with tempfile.TemporaryDirectory(prefix="fpbrowser-c4-") as tmp:
        with patch.dict(os.environ, FPBROWSER_HOME=tmp, FPBROWSER_API_TOKEN="",
                        FPBROWSER_BINARY_PATH=str(get_engine_path()),
                        FPBROWSER_MIHOMO_PATH=str(get_mihomo_path())):
            asyncio.run(run(Path(tmp).resolve()))
    print("=== COMMERCIAL E2E SUMMARY: 12/12 PASSED ===")
