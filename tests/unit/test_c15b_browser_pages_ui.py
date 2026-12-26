"""C15B: offline page templates, response policies and live Chromium rendering."""

import asyncio
import json
import re
import sys
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import context, get_engine_path, network_diagnostic as network, self_check, window_identity as wi
from fpbrowser.manager import BrowserManager
from fpbrowser.profiles import BrowserProfile

WORKBENCH_CSP = "default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'"
CHECK_CSP = ("default-src 'none'; base-uri 'none'; form-action 'none'; "
             "img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'")
NETWORK_CSP = "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'"


class OfflinePage(HTMLParser):
    """Check balanced template tags, unique IDs and embedded-only resources."""

    def __init__(self, html, csp):
        super().__init__()
        self.stack = []
        self.ids = set()
        self.tags = []
        self.feed(html)
        self.close()
        assert not self.stack
        assert html.lower().startswith("<!doctype html>")
        for tag in ("html", "head", "title", "body", "main", "h1", "style"):
            assert self.tags.count(tag) == 1
        assert f'<meta http-equiv="Content-Security-Policy" content="{csp}">' in html
        assert not re.search(r"https?:|wss?:|@import|\burl\s*\(|\bfetch\s*\(|XMLHttpRequest|WebSocket|sendBeacon", html, re.I)
        assert "prefers-color-scheme: dark" in html
        for color in ("#EDF2FA", "#FFFFFF", "#0F131A", "#171C26"):
            assert color in html

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        if tag not in ("link", "meta", "hr"):
            self.stack.append(tag)
        for key, value in attrs:
            if key == "id":
                assert value not in self.ids
                self.ids.add(value)
            if key in ("src", "srcset", "href", "action", "poster"):
                assert value.startswith("data:")

    def handle_endtag(self, tag):
        assert self.stack.pop() == tag


def test_workbench_identity_offline_and_redacted(tmp_path):
    proxy_secret = "fixture-" + "proxy"
    profile = BrowserProfile(
        id="fixture", name="Sales & Ops", seq_no=38, account_user="reader", tags=["<b>HQ</b>", "test"],
        account_pass="fixture-pass", totp_secret="fixture-otp", proxy=f"socks5://user:{proxy_secret}@proxy.test:5100",
        notes=f"fixture-pass fixture-otp {proxy_secret}\n</p><script>bad()</script> Bearer fixture-private",
    )
    wi.write_workbench(tmp_path, profile, [], group_name="A & B", webrtc_ip="192.0.2.10")
    path = tmp_path / "fp_workbench.html"
    html = path.read_text("utf-8")
    doc = OfflinePage(html, WORKBENCH_CSP)
    assert doc.ids == {"account", "copy", "zone", "locale", "gpu", "screen"}
    assert doc.tags.count("script") == 1 and doc.tags.count("section") == 2 and "a" not in doc.tags
    assert '<meta http-equiv="x-dns-prefetch-control" content="off">' in html
    assert "<title>[#38] Sales &amp; Ops (reader)</title>" in html
    assert f"--accent:{wi.badge_color(38)}" in html
    for value in ("A &amp; B", "&lt;b&gt;HQ&lt;/b&gt;", "192.0.2.10", "环境就绪", "浏览器实时检测", "账号信息与快捷直达"):
        assert value in html
    assert not any(s in html for s in ("fixture-pass", "fixture-otp", proxy_secret, "fixture-private", "user:"))

    wi.write_workbench(tmp_path, profile, ["javascript:bad()", "https://mail.test/?key=private-param#inbox"])
    linked = path.read_text("utf-8")
    assert 'href="https://mail.test/#inbox" target="_blank" rel="noreferrer noopener"' in linked
    assert "private-param" not in linked and "javascript:" not in linked
    assert "打开目标网站 / 收件箱" in linked


def test_workbench_without_account_or_target(tmp_path):
    wi.write_workbench(tmp_path, BrowserProfile(id="demo", name="Demo", seq_no=1), [])
    html = (tmp_path / "fp_workbench.html").read_text("utf-8")
    doc = OfflinePage(html, WORKBENCH_CSP)
    assert "<title>[#1] Demo</title>" in html
    assert "copy" not in doc.ids and "a" not in doc.tags


def test_self_check_offline_and_label_is_only_text():
    html = self_check.render_self_check_html("</small><script>bad()</script>" + "x" * 70)
    doc = OfflinePage(html, CHECK_CSP)
    assert doc.ids == {"surface-results", "compat-results", "summary", "status", "copy", "manual"}
    assert doc.tags.count("script") == 1
    assert "&lt;script&gt;bad()&lt;/script&gt;" in html and "x" * 65 not in html
    assert "不会切换浏览器" in html
    assert "关联环境：" not in self_check.render_self_check_html()


def test_warning_is_compact_script_free_and_escaped():
    html = network.render("<Demo>", "</strong><script>bad()</script>")
    doc = OfflinePage(html, NETWORK_CSP)
    assert not {"script", "link", "a", "img"}.intersection(doc.tags)
    assert doc.tags.count("li") == 3
    assert "&lt;Demo&gt;" in html and "&lt;script&gt;bad()&lt;/script&gt;" in html
    assert "未自动切换到直连" in html
    assert len(quote(html, safe="")) < 8192


@pytest.mark.parametrize("theme", ["light", "dark", 'dark" onload="bad()'])
def test_diagnostic_headers_and_theme_allowlist(theme):
    async def run():
        app = web.Application()
        running = SimpleNamespace(profile=SimpleNamespace(name="Demo"), proxy_warning="offline")
        app[context.MANAGER_KEY] = SimpleNamespace(get_running={"demo": running}.get)
        app.router.add_get("/self-check", self_check.handle_self_check)
        app.router.add_get("/network-diagnostic", network.handle_network_diagnostic)
        async with TestClient(TestServer(app)) as client:
            for path, csp in (("/self-check", CHECK_CSP), ("/network-diagnostic", NETWORK_CSP)):
                res = await client.get(path, params={"profile_id": "demo", "theme": theme})
                assert res.status == 200 and res.content_type == "text/html"
                assert res.headers["Cache-Control"] == "no-store"
                if path == "/network-diagnostic":
                    assert res.headers["Referrer-Policy"] == "no-referrer"
                    csp += "; frame-ancestors 'none'"
                assert res.headers["Content-Security-Policy"] == csp
                html = await res.text()
                attr = f' data-theme="{theme}"' if theme in ("light", "dark") else ""
                assert f'<html lang="zh-CN"{attr}>' in html and "bad()" not in html
            assert (await client.get("/network-diagnostic?profile_id=absent")).status == 404

    asyncio.run(run())


def test_chromium_offline_dom_and_sandboxed_console(tmp_fp_home):
    try:
        binary = get_engine_path()
    except FileNotFoundError:
        name = "chrome.exe" if sys.platform == "win32" else "chrome"
        binary = Path(__file__).resolve().parents[2] / "engine/chrome-159" / name
        if not binary.is_file():
            pytest.skip("Local Chromium 159 unavailable")

    async def run():
        mgr = BrowserManager(api_port=19420, base_cdp_port=21890, binary_override=str(binary))
        assert not mgr.list_running() and not mgr.store.list()
        p = mgr.store.create(name="C15B", account_user="reader", geoip=False, humanize=False, headless=True)
        workbench = wi.write_workbench(tmp_fp_home, p, ["https://example.test/"])
        warning = "data:text/html;charset=utf-8," + quote(network.render("Demo", "offline"), safe="")
        light, dark = "rgb(237, 242, 250)", "rgb(15, 19, 26)"
        background = "el => getComputedStyle(el).backgroundColor"
        columns = "el => getComputedStyle(el).gridTemplateColumns.split(' ').length"
        fits = "document.documentElement.scrollWidth <= innerWidth"
        requests, errors = [], []
        try:
            await mgr.start(p.id)
            rb, _, page = await mgr._ensure_page(p.id)
            mgr._schedule_idle_playwright_detach(rb, 60)
            assert rb.pw_browser.version.startswith("159.")
            page.on("pageerror", lambda error: errors.append(str(error)))
            page.on("request", lambda req: requests.append(req.url.split(":", 1)[0]))
            await page.set_viewport_size({"width": 1100, "height": 760})
            await page.emulate_media(color_scheme="light")
            await page.goto(workbench)
            assert await page.locator("body").evaluate(background) == light
            assert await page.locator(".grid").evaluate(columns) == 2
            assert await page.locator("#locale").text_content() == await page.evaluate("navigator.language")
            for key in ("zone", "screen", "gpu"):
                assert await page.locator("#" + key).text_content() not in ("", "—")
            await page.goto(workbench + "?theme=dark")
            assert await page.locator("body").evaluate(background) == dark
            await page.set_viewport_size({"width": 340, "height": 720})
            assert await page.locator(".grid").evaluate(columns) == 1 and await page.evaluate(fits)
            await page.goto(warning)
            assert await page.locator("body").evaluate(background) == light and await page.evaluate(fits)
            await page.emulate_media(color_scheme="dark")
            assert await page.locator("body").evaluate(background) == dark

            # The console assigns a fetched HTML string to an opaque-origin srcdoc.
            shell = tmp_fp_home / "console.html"
            shell.write_text('<!doctype html><iframe sandbox="allow-scripts" width="790"></iframe>', "utf-8")
            await page.goto(shell.as_uri())
            iframe = page.locator("iframe")
            assign = "(el, html) => { el.srcdoc = html }"
            await iframe.evaluate(assign, self_check.render_self_check_html("demo", theme="light"))
            frame = page.frame_locator("iframe")
            await frame.locator("#compat-results li").nth(11).wait_for()
            assert await frame.locator("body").evaluate(background) == light
            assert await frame.locator("#surface-results").evaluate(columns) == 3
            for selector in ("#surface-results", "#compat-results"):
                assert await frame.locator(selector + " li b").count() == 12
            assert (await frame.locator("#summary").text_content()).count("/12") == 2
            await iframe.evaluate("el => { el.width = '320' }")
            await iframe.evaluate(assign, self_check.render_self_check_html("demo"))
            await frame.locator("html:not([data-theme]) #compat-results li").nth(11).wait_for()
            assert await frame.locator("body").evaluate(background) == dark
            assert await frame.locator("#surface-results").evaluate(columns) == 1
            assert await frame.locator("body").evaluate("el => el.scrollWidth <= window.innerWidth")
            # Exercise fallback without touching the system clipboard.
            await frame.locator("body").evaluate("""() => {
                Object.defineProperty(navigator, 'clipboard', {value: undefined});
                document.execCommand = () => false;
            }""")
            await frame.locator("#copy").evaluate("el => el.click()")
            report = json.loads(await frame.locator("#manual").input_value())
            assert set(report["surfaces"]) == {
                "webdriver", "user_agent", "hardware", "screen", "timezone", "languages",
                "webgl", "webgpu", "canvas", "audio", "speech_media", "webrtc_local",
            }
            assert len(report["compatibility"]) == 12
            assert await frame.locator("#status").text_content() == "请手动复制下方报告"
            assert not errors and set(requests) <= {"file", "data", "about"}, (errors, requests)
        finally:
            await mgr.stop_all()
        assert not mgr.list_running()

    asyncio.run(run())
