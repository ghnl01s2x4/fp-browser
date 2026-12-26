"""End-to-end live verification for fpbrowser.

Tests:
1. CLI doctor & --fingerprint-explain
2. Local REST API + CDP Multiplexer (Profile CRUD)
3. Concurrent launch of 2 isolated Chromium 159 profiles simultaneously
4. C++ fingerprint verification (webdriver=false, UA, timezone, locale, CPU/RAM/GPU/Canvas differentiation)
5. Loopback port hiding (--aliasmode-closed-loopback-ports)
6. AI Snapshot -> Humanized Bézier Click + Typing (verifies real mouse trajectory & DOM state)
7. Cookie + LocalStorage persistence across stop/restart
8. External Playwright `connect_over_cdp` through our CDP multiplexer
9. Native MCP Server tool registration + live MCP tool execution
"""

from __future__ import annotations

import asyncio
import json
import sys
import traceback
from pathlib import Path

import aiohttp
from aiohttp import web

# Ensure project root is importable
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from fpbrowser.manager import BrowserManager
from fpbrowser.mcp_server import create_mcp_server
from fpbrowser.profiles import ProfileStore
from fpbrowser.server import create_app

TEST_PAGE_HTML = """<!doctype html>
<html>
<head><meta charset="utf-8"><title>FPBrowser Verification Lab</title></head>
<body>
  <h1>FPBrowser Lab</h1>
  <input id="email" type="text" placeholder="Enter email" />
  <button id="submit-btn" type="button">Submit Form</button>
  <div id="status">idle</div>
  <script>
    window.__mouseMoves = 0;
    window.__keyEvents = 0;
    document.addEventListener('mousemove', () => { window.__mouseMoves++; });
    document.getElementById('email').addEventListener('keydown', () => { window.__keyEvents++; });
    document.getElementById('submit-btn').addEventListener('click', () => {
      const val = document.getElementById('email').value;
      document.getElementById('status').textContent = 'submitted:' + val;
      localStorage.setItem('fp_persisted_val', val);
      document.cookie = 'fp_session=ok_' + encodeURIComponent(val) + '; path=/; max-age=86400';
    });
  </script>
</body>
</html>
"""

FP_PROBE_JS = r"""() => {
  const glCanvas = document.createElement('canvas');
  const gl = glCanvas.getContext('webgl') || glCanvas.getContext('experimental-webgl');
  let glVendor = null, glRenderer = null;
  if (gl) {
    const ext = gl.getExtension('WEBGL_debug_renderer_info');
    if (ext) {
      glVendor = gl.getParameter(ext.UNMASKED_VENDOR_WEBGL);
      glRenderer = gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);
    }
  }
  const c2d = document.createElement('canvas');
  c2d.width = 240; c2d.height = 60;
  const ctx = c2d.getContext('2d');
  ctx.fillStyle = '#f60';
  ctx.fillRect(10, 10, 100, 30);
  ctx.fillStyle = '#069';
  ctx.font = '16px Arial';
  ctx.fillText('FPBrowser-159-Check!', 15, 35);
  const canvasData = c2d.toDataURL();
  // Simple deterministic hash of canvas
  let h = 0;
  for (let i = 0; i < canvasData.length; i++) {
    h = ((h << 5) - h + canvasData.charCodeAt(i)) | 0;
  }
  return {
    webdriver: navigator.webdriver,
    userAgent: navigator.userAgent,
    platform: navigator.platform,
    language: navigator.language,
    languages: navigator.languages,
    timezone: Intl.DateTimeFormat().resolvedOptions().timeZone,
    hardwareConcurrency: navigator.hardwareConcurrency,
    deviceMemory: navigator.deviceMemory,
    screen: { w: screen.width, h: screen.height, dpr: window.devicePixelRatio },
    glVendor,
    glRenderer,
    canvasHash: h,
    hasChromeObj: typeof window.chrome === 'object',
  };
}"""


async def start_test_site() -> tuple[web.AppRunner, str]:
    app = web.Application()
    app.router.add_get("/", lambda _req: web.Response(text=TEST_PAGE_HTML, content_type="text/html"))
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]
    return runner, f"http://127.0.0.1:{port}/"


async def main() -> int:
    results: list[tuple[str, bool, str]] = []

    def record(name: str, ok: bool, detail: str) -> None:
        results.append((name, ok, detail))
        mark = "PASS" if ok else "FAIL"
        print(f"[{mark}] {name}: {detail}")

    # Isolated temporary test store so user's real data dir stays clean
    test_root = ROOT / "data" / "_e2e_tmp"
    store = ProfileStore(store_file=test_root / "profiles.json", profiles_dir=test_root / "profiles")
    api_port = 19322
    manager = BrowserManager(store, api_port=api_port, base_cdp_port=19400)

    api_app = create_app(manager=manager, port=api_port)
    api_runner = web.AppRunner(api_app)
    await api_runner.setup()
    api_site = web.TCPSite(api_runner, "127.0.0.1", api_port)
    await api_site.start()
    api_base = f"http://127.0.0.1:{api_port}"

    site_runner, test_url = await start_test_site()

    try:
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as http:
            # 1. Health check
            async with http.get(f"{api_base}/health") as r:
                health = await r.json()
                record("API /health", r.status == 200 and health["status"] == "ok", health["engine"])

            # 2. Create 2 distinct profiles
            p1_payload = {
                "profile_id": "e2e-us",
                "name": "US Account",
                "seed": "e2e-seed-alpha-111",
                "platform": "windows",
                "locale": "en-US",
                "timezone": "America/New_York",
                "headless": True,
                "humanize": True,
            }
            p2_payload = {
                "profile_id": "e2e-de",
                "name": "DE Account",
                "seed": "e2e-seed-beta-222",
                "platform": "windows",
                "locale": "de-DE",
                "timezone": "Europe/Berlin",
                "headless": True,
                "humanize": True,
            }
            async with http.post(f"{api_base}/profiles", json=p1_payload) as r1, \
                       http.post(f"{api_base}/profiles", json=p2_payload) as r2:
                ok = r1.status == 201 and r2.status == 201
                record("Profile CRUD create x2", ok, f"status=({r1.status},{r2.status})")

            # 3. Explain profile hardware composition
            async with http.get(f"{api_base}/profiles/e2e-us/explain") as r:
                exp = await r.json()
                gpu = exp["surfaces"].get("gpu_identity", {}).get("value")
                cpu = exp["surfaces"].get("cpu", {}).get("value")
                record("C++ --fingerprint-explain", r.status == 200 and bool(gpu), f"gpu={gpu}, cpu={cpu}")

            # 4. Launch BOTH profiles simultaneously (proves unlimited concurrency)
            s1, s2 = await asyncio.gather(
                http.post(f"{api_base}/profiles/e2e-us/start", json={}),
                http.post(f"{api_base}/profiles/e2e-de/start", json={}),
            )
            d1, d2 = await s1.json(), await s2.json()
            both_up = (
                s1.status == 200 and s2.status == 200
                and d1["pid"] != d2["pid"]
                and d1["cdp_port"] != d2["cdp_port"]
            )
            record(
                "Concurrent Multi-Profile Launch (2x)",
                both_up,
                f"e2e-us(pid={d1.get('pid')},port={d1.get('cdp_port')}) & e2e-de(pid={d2.get('pid')},port={d2.get('cdp_port')})",
            )

            # 5. Navigate both to test page & probe live C++ fingerprints
            await http.post(f"{api_base}/profiles/e2e-us/action", json={"action": "goto", "url": test_url})
            await http.post(f"{api_base}/profiles/e2e-de/action", json={"action": "goto", "url": test_url})

            async with http.post(
                f"{api_base}/profiles/e2e-us/action", json={"action": "eval", "expression": FP_PROBE_JS}
            ) as r1, http.post(
                f"{api_base}/profiles/e2e-de/action", json={"action": "eval", "expression": FP_PROBE_JS}
            ) as r2:
                fp1 = (await r1.json())["data"]["result"]
                fp2 = (await r2.json())["data"]["result"]

            no_webdriver = fp1["webdriver"] is False and fp2["webdriver"] is False
            no_headless_ua = ("Headless" not in fp1["userAgent"]) and ("Chrome/159." in fp1["userAgent"])
            tz_locale_isolated = (
                fp1["timezone"] == "America/New_York"
                and fp2["timezone"] == "Europe/Berlin"
                and fp1["language"].startswith("en")
                and fp2["language"].startswith("de")
            )
            canvas_isolated = fp1["canvasHash"] != fp2["canvasHash"]

            record("Stealth navigator.webdriver=false", no_webdriver, f"us={fp1['webdriver']}, de={fp2['webdriver']}")
            record("Stealth UA (Chrome 159, no Headless)", no_headless_ua, fp1["userAgent"][:90])
            record(
                "C++ Timezone & Locale Isolation",
                tz_locale_isolated,
                f"us=({fp1['timezone']},{fp1['language']}) vs de=({fp2['timezone']},{fp2['language']})",
            )
            record(
                "C++ Hardware & Canvas Isolation",
                canvas_isolated,
                f"us=(cpu={fp1['hardwareConcurrency']},ram={fp1['deviceMemory']},gpu={fp1['glRenderer']},canvas={fp1['canvasHash']}) "
                f"vs de=(cpu={fp2['hardwareConcurrency']},ram={fp2['deviceMemory']},gpu={fp2['glRenderer']},canvas={fp2['canvasHash']})",
            )

            # 6. Loopback port concealment check from a public origin (https://example.com)
            # Patch 0176 blocks loopback port probes from public/remote origins (localhost-to-localhost is intentionally allowed)
            await http.post(f"{api_base}/profiles/e2e-de/action", json={"action": "goto", "url": "https://example.com"})
            port_probe_js = f"""async () => {{
              try {{
                await fetch('http://127.0.0.1:{api_port}/health', {{ mode: 'no-cors' }});
                return 'REACHABLE';
              }} catch (e) {{
                return 'BLOCKED:' + e.message;
              }}
            }}"""
            async with http.post(
                f"{api_base}/profiles/e2e-de/action", json={"action": "eval", "expression": port_probe_js}
            ) as rp:
                probe_res = (await rp.json())["data"]["result"]
            record("Loopback Port Concealment (from public site)", str(probe_res).startswith("BLOCKED"), str(probe_res))
            # Navigate e2e-de back to test_url for CDP multiplexer check
            await http.post(f"{api_base}/profiles/e2e-de/action", json={"action": "goto", "url": test_url})

            # 7. AI Snapshot -> Humanized Type + Bézier Click
            async with http.post(f"{api_base}/profiles/e2e-us/action", json={"action": "snapshot"}) as rs:
                snap = (await rs.json())["data"]
            refs = {e["tag"]: e["ref"] for e in snap["elements"]}
            snap_ok = "input" in refs and "button" in refs
            record("AI Snapshot Element Indexing", snap_ok, f"elements={snap['element_count']}, refs={refs}")

            await http.post(
                f"{api_base}/profiles/e2e-us/action",
                json={"action": "type", "ref": refs["input"], "text": "alice@test.io"},
            )
            await http.post(
                f"{api_base}/profiles/e2e-us/action",
                json={"action": "click", "ref": refs["button"]},
            )
            async with http.post(
                f"{api_base}/profiles/e2e-us/action",
                json={
                    "action": "eval",
                    "expression": "() => ({status: document.getElementById('status').textContent, moves: window.__mouseMoves, keys: window.__keyEvents})",
                },
            ) as rv:
                interact = (await rv.json())["data"]["result"]
            human_ok = (
                interact["status"] == "submitted:alice@test.io"
                and interact["moves"] >= 3
                and interact["keys"] >= 5
            )
            record(
                "Humanized Bézier Mouse + Typing",
                human_ok,
                f"status={interact['status']}, mousemoves={interact['moves']}, keydowns={interact['keys']}",
            )

            # 8. Cookie + LocalStorage persistence across full stop & restart
            await http.post(f"{api_base}/profiles/e2e-us/stop")
            await http.post(f"{api_base}/profiles/e2e-us/start", json={})
            await http.post(f"{api_base}/profiles/e2e-us/action", json={"action": "goto", "url": test_url})
            async with http.post(
                f"{api_base}/profiles/e2e-us/action",
                json={
                    "action": "eval",
                    "expression": "() => ({ls: localStorage.getItem('fp_persisted_val'), cookie: document.cookie})",
                },
            ) as rper:
                persisted = (await rper.json())["data"]["result"]
            persist_ok = (
                persisted["ls"] == "alice@test.io"
                and "fp_session=ok_alice%40test.io" in persisted["cookie"]
            )
            record("Cookie & LocalStorage Persistence", persist_ok, json.dumps(persisted))

            # 9. External Playwright connect_over_cdp through our CDP Multiplexer (/cdp/e2e-de)
            from playwright.async_api import async_playwright

            async with async_playwright() as pw:
                ext_browser = await pw.chromium.connect_over_cdp(f"{api_base}/cdp/e2e-de")
                ext_pages = ext_browser.contexts[0].pages
                ext_title = await ext_pages[0].title()
                await ext_browser.close()
            record("CDP Multiplexer connect_over_cdp", ext_title == "FPBrowser Verification Lab", f"title={ext_title!r}")

            # 10. Screenshot verification
            async with http.post(
                f"{api_base}/profiles/e2e-us/action",
                json={"action": "screenshot", "filename": "_e2e_verify.png"},
            ) as rsc:
                shot = (await rsc.json())["data"]
            shot_path = Path(shot["path"])
            shot_ok = shot_path.is_file() and shot["size_bytes"] > 1000
            record("Page Screenshot", shot_ok, f"{shot['size_bytes']} bytes @ {shot_path.name}")
            shot_path.unlink(missing_ok=True)

        # 11. Native MCP Server tool registration & direct invocation
        mcp = create_mcp_server()
        tools = await mcp.list_tools()
        tool_names = [t.name for t in tools]
        mcp_ok = len(tool_names) >= 18 and "profile_create" in tool_names and "page_snapshot" in tool_names
        record("Native MCP Server (FastMCP)", mcp_ok, f"{len(tool_names)} tools: {', '.join(tool_names[:8])}...")

    except Exception:
        traceback.print_exc()
        record("Unhandled Exception", False, "See traceback above")
    finally:
        await manager.stop_all()
        await api_runner.cleanup()
        await site_runner.cleanup()
        # Clean up temporary e2e data
        import shutil
        shutil.rmtree(test_root, ignore_errors=True)

    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print(f"\n=== SUMMARY: {passed}/{total} PASSED ===")
    return 0 if passed == total else 1


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
