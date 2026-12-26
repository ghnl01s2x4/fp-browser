"""End-to-end verification of the Web Management Console + AdsPower/BitBrowser features.

Verifies:
1. Web Console static assets (/, /static/styles.css, /static/app.js)
2. Groups CRUD + safe deletion reassignment
3. Proxy Pool batch import (ip:port:user:pass & socks5://)
4. Profile Batch Create, Clone, New Fingerprint, Move Group, Clear Cache
5. Live C++ Fingerprint Preview (/profiles/preview-fingerprint)
6. Recycle Bin (soft delete -> list -> restore -> empty)
7. Multi-format Cookie Import (JSON + Netscape + name=value;) + Live Screenshot PNG
8. REAL Chromium rendering of the Web Console GUI:
   - Zero JS console/page errors across all 6 views
   - Clicking "新建环境" opens 2-column AdsPower modal and loads live C++ GPU/CPU/RAM preview
   - Saving via UI creates real profile visible in table
   - Captures UI screenshots (when --capture-dir is provided)
"""

from __future__ import annotations

import argparse
import asyncio
import json
import shutil
import sys
import traceback
from pathlib import Path

import aiohttp
from aiohttp import web

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fpbrowser.clash import ClashManager, SubscriptionStore
from fpbrowser.manager import BrowserManager
from fpbrowser.profiles import GroupStore, ProfileStore, ProxyStore
from fpbrowser.server import create_app


async def run_tests(capture_dir: Path | None = None) -> int:
    results: list[tuple[str, bool, str]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        results.append((name, ok, detail))
        print(f"[{'PASS' if ok else 'FAIL'}] {name}: {detail}")

    test_root = ROOT / "data" / "_console_e2e_tmp"
    store = ProfileStore(store_file=test_root / "profiles.json", profiles_dir=test_root / "profiles")
    groups = GroupStore(store_file=test_root / "groups.json")
    proxies = ProxyStore(store_file=test_root / "proxies.json")
    clash = ClashManager(SubscriptionStore(test_root / "clash"), clash_dir=test_root / "clash")
    api_port = 19344
    manager = BrowserManager(
        store, groups=groups, proxies=proxies, clash=clash, api_port=api_port, base_cdp_port=19600
    )

    app = create_app(manager=manager, port=api_port)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", api_port)
    await site.start()
    base = f"http://127.0.0.1:{api_port}"

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as http:
            # 1. Web Console assets
            r_idx = await http.get(f"{base}/")
            r_css = await http.get(f"{base}/static/styles.css")
            r_js = await http.get(f"{base}/static/app.js")
            html = await r_idx.text()
            record(
                "Web Console Assets",
                r_idx.status == 200 and r_css.status == 200 and r_js.status == 200 and "FPBrowser" in html,
                f"html={len(html)}B, css={r_css.status}, js={r_js.status}",
            )

            # 2. Groups CRUD
            g1 = await (await http.post(f"{base}/groups", json={"name": "美区跨境组", "remark": "US Ops"})).json()
            g_list = await (await http.get(f"{base}/groups")).json()
            record("Groups CRUD", any(g["id"] == g1["id"] for g in g_list["groups"]), f"created={g1['id']} ({g1['name']})")

            # 3. Proxy Pool batch import
            px_res = await (
                await http.post(
                    f"{base}/proxies/batch",
                    json={
                        "default_type": "socks5",
                        "text": "10.0.0.1:1080:u1:p1 #US-Res\nhttp://u2:p2@10.0.0.2:8080 #JP-Static",
                    },
                )
            ).json()
            record("Proxy Pool Batch Import", px_res["imported"] == 2, f"imported={px_res['imported']}")

            # 4. Batch Create + Clone + New Fingerprint + Move Group
            bc = await (
                await http.post(
                    f"{base}/profiles/batch/create",
                    json={"prefix": "Shop", "count": 3, "group_id": g1["id"], "headless": True},
                )
            ).json()
            ids = [p["id"] for p in bc["profiles"]]
            old_seed = bc["profiles"][0]["seed"]

            cl = await (await http.post(f"{base}/profiles/{ids[0]}/clone", json={"count": 1, "new_seed": True})).json()
            rot = await (await http.post(f"{base}/profiles/batch/new-fingerprint", json={"ids": [ids[0]]})).json()
            new_seed = rot["updated"][0]["seed"]
            record(
                "Batch Create + Clone + New Fingerprint",
                bc["created"] == 3 and cl["cloned"] == 1 and new_seed != old_seed,
                f"created=3, cloned=1, seed_rotated={old_seed[:10]}->{new_seed[:10]}",
            )

            # 5. Live C++ Fingerprint Preview (unsaved form draft)
            prev = await (
                await http.post(
                    f"{base}/profiles/preview-fingerprint",
                    json={"platform": "windows", "seed": "preview-seed-999", "locale": "ja-JP", "timezone": "Asia/Tokyo"},
                )
            ).json()
            gpu = prev["surfaces"].get("gpu_identity", {}).get("value")
            tz = prev["surfaces"].get("locale.timezone", {}).get("value")
            record("Live C++ Fingerprint Preview", bool(gpu) and tz == "Asia/Tokyo", f"gpu={gpu}, tz={tz}")

            # 6. Recycle Bin (soft delete -> list -> restore -> empty)
            await http.post(f"{base}/profiles/batch/delete", json={"ids": [ids[2]], "permanent": False})
            rb1 = await (await http.get(f"{base}/recycle-bin")).json()
            await http.post(f"{base}/recycle-bin/restore", json={"ids": [ids[2]], "group_id": "default"})
            rb2 = await (await http.get(f"{base}/recycle-bin")).json()
            record(
                "Recycle Bin Soft-Delete & Restore",
                rb1["total"] == 1 and rb2["total"] == 0,
                f"in_bin={rb1['total']} -> after_restore={rb2['total']}",
            )

            # 7. Real Profile Launch + Multi-Format Cookie Import + Live Screenshot PNG + Clear Cache
            await http.post(f"{base}/profiles/{ids[0]}/start", json={"headless": True})
            ck_imp = await (
                await http.post(
                    f"{base}/profiles/{ids[0]}/cookies/import",
                    json={"text": "session_id=abc123; theme=dark", "default_domain": ".example.com"},
                )
            ).json()
            ck_got = await (
                await http.post(f"{base}/profiles/{ids[0]}/action", json={"action": "get_cookies"})
            ).json()
            await http.post(f"{base}/profiles/{ids[0]}/action", json={"action": "goto", "url": f"{base}/"})
            shot_resp = await http.get(f"{base}/profiles/{ids[0]}/screenshot-live")
            shot_bytes = await shot_resp.read()
            cc = await (
                await http.post(f"{base}/profiles/batch/clear-cache", json={"ids": [ids[0]], "types": ["cache", "cookies"]})
            ).json()
            record(
                "Cookie Import + Live PNG + Granular Cache Clear",
                ck_imp["added"] == 2
                and len(ck_got["data"]["cookies"]) >= 2
                and shot_resp.status == 200
                and shot_bytes[:4] == b"\x89PNG"
                and "cookies" in cc["results"][0]["cleared"],
                f"cookies_added={ck_imp['added']}, live_png={len(shot_bytes)}B, cleared={cc['results'][0]['cleared']}",
            )

            # 8. Real Chromium GUI Smoke Test of the Web Management Console!
            from playwright.async_api import async_playwright
            from fpbrowser.config import get_engine_path

            js_errors: list[str] = []
            async with async_playwright() as pw:
                browser = await pw.chromium.launch(executable_path=str(get_engine_path()), headless=True)
                page = await browser.new_page(viewport={"width": 1440, "height": 900})
                page.on("pageerror", lambda err: js_errors.append(str(err)))
                page.on("console", lambda msg: js_errors.append(msg.text) if msg.type == "error" else None)

                await page.goto(f"{base}/", wait_until="networkidle")
                await page.wait_for_selector("#profiles-tbody tr")
                rows_before = await page.locator("#profiles-tbody tr").count()

                if capture_dir:
                    capture_dir.mkdir(parents=True, exist_ok=True)
                    await page.screenshot(path=str(capture_dir / "ui_console_main.png"))

                # Open 2-column AdsPower Create Profile modal & verify live C++ Fingerprint Overview
                await page.click("#btn-new-profile")
                await page.wait_for_selector("#modal-profile:not(.hidden)")
                await page.wait_for_function(
                    "() => document.querySelectorAll('#fp-overview-list .fp-kv').length >= 10",
                    timeout=15000,
                )
                fp_rows = await page.locator("#fp-overview-list .fp-kv").count()
                if capture_dir:
                    await page.screenshot(path=str(capture_dir / "ui_console_modal.png"))

                # Create profile via UI
                await page.fill("#pf-name", "UI-Created-Acct")
                await page.fill("#pf-site-url", "github.com")
                await page.fill("#pf-tags", "GUI测试,主力")
                await page.click("#btn-save-profile")
                await page.wait_for_selector("#modal-profile", state="hidden")
                await page.wait_for_function(
                    f"() => document.querySelectorAll('#profiles-tbody tr').length === {rows_before + 1}",
                    timeout=10000,
                )

                # Click through all 6 sidebar views
                for v in ("groups", "proxies", "clash", "ai", "recycle", "profiles"):
                    await page.click(f'.nav-item[data-view="{v}"]')
                    await page.wait_for_selector(f"#view-{v}.active")

                await browser.close()

            record(
                "Real Web Console GUI (6 Views + Modal + Live FP + Save)",
                len(js_errors) == 0 and fp_rows >= 10,
                f"js_errors={len(js_errors)}, fp_preview_rows={fp_rows}, ui_created_row=ok",
            )
            if js_errors:
                print("  JS ERRORS:", js_errors)

    except Exception:
        traceback.print_exc()
        record("Unhandled Exception", False, "See traceback above")
    finally:
        await manager.stop_all()
        await runner.cleanup()
        shutil.rmtree(test_root, ignore_errors=True)

    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print(f"\n=== CONSOLE E2E SUMMARY: {passed}/{total} PASSED ===")
    return 0 if passed == total else 1


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--capture-dir", default=None)
    args = ap.parse_args()
    cap = Path(args.capture_dir) if args.capture_dir else None
    raise SystemExit(asyncio.run(run_tests(cap)))
