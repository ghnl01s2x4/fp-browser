"""Unit tests for Wave C23: 7/14-Day Escalating Account Warmup State Machine, Cold-Start Gate,
HTTP Routes (`/hibernation/*`, `/commerce/xhs/warmup/*`, `/commerce/adapters`), and Web Console UI Contract.
"""

from __future__ import annotations

import asyncio
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import context as ctx
from fpbrowser.plugin_routes import RouteRegistrar
from fpbrowser.profiles import ProfileStore
from fpbrowser.settings import SettingsStore
from fpbrowser.storage_sqlite import SQLiteStorage
from fpbrowser.xhs_growth import XhsGrowthStore, stage_draft_to_xhs_creator

WEB_DIR = Path(__file__).resolve().parents[2] / "fpbrowser" / "web"


def test_warmup_state_machine_cold_start_gate_and_routes(tmp_fp_home: Path):
    db_file = tmp_fp_home / "data" / "fpbrowser.db"
    storage = SQLiteStorage(db_file)
    pstore = ProfileStore(db_file)
    settings = SettingsStore(storage=storage)
    xstore = XhsGrowthStore(storage=storage)

    prof = pstore.create(
        profile_id="xhs-new-01",
        name="XHS-New-01",
        proxy="socks5://127.0.0.1:1080",
        geoip=True,
    )
    running: dict[str, Any] = {}

    async def start(pid: str, **kwargs):
        running[pid] = SimpleNamespace(
            profile_id=pid,
            cdp_url="",
            rss_mb=210.0,
            commit_mb=250.0,
            active_actions=0,
            active_cdp_clients=0,
            pw_browser=None,
            foreground=False,
            process=SimpleNamespace(pid=45678),
            tree_pids=[],
            last_foreground_at=0.0,
        )
        return {"profile_id": pid, "already_running": False}

    async def stop(pid: str):
        return running.pop(pid, None) is not None

    mgr = SimpleNamespace(
        store=pstore,
        proxies=None,
        settings=settings,
        audit=None,
        syncer=None,
        get_running=lambda pid: running.get(pid),
        list_running=lambda: [{"profile_id": pid} for pid in running],
        start=AsyncMock(side_effect=start),
        stop=AsyncMock(side_effect=stop),
        goto=AsyncMock(return_value={"url": "https://www.xiaohongshu.com/search_result?keyword=test", "status": 200}),
        evaluate=AsyncMock(return_value={"gated": "", "title": "小红书搜索", "cards": 14}),
    )

    app = web.Application()
    app[ctx.MANAGER_KEY] = mgr
    reg = RouteRegistrar(app)
    reg.register_module("routes_commerce", strict=True)
    reg.register_module("routes_hibernation", strict=True)

    async def run():
        async with TestClient(TestServer(app)) as client:
            # 1. List playbooks & site adapters
            pbs = await (await client.get("/commerce/xhs/warmup/playbooks")).json()
            assert pbs["ok"] and {p["id"] for p in pbs["playbooks"]} >= {"xhs_7d", "xhs_14d", "tiktok_7d", "ecom_buyer_7d"}

            adp = await (await client.get("/commerce/adapters")).json()
            assert adp["ok"] and any(a["id"] == "xiaohongshu" for a in adp["adapters"])

            # 2. Create 7-day XHS warmup plan (Day 1 <= cold_start_days=3 -> in_cold_start=True)
            created = await (await client.post("/commerce/xhs/warmup/plans", json={
                "profile_id": prof.id,
                "playbook_id": "xhs_7d",
                "niche_keywords": "桌面改造, 效率神器",
            })).json()
            assert created["ok"]
            plan = created["plan"]
            assert plan["in_cold_start"] is True
            assert plan["trust_score"] == 25

            # 3. Cold-start gate check on stage_draft_to_xhs_creator when enforce_warmup_gate=True
            draft = xstore.save_draft({
                "profile_id": prof.id,
                "topic": "效率桌面实测",
                "title": "实测3件桌面好物避坑清单",
                "body": "第一步核对桌面尺寸，第二步对比线材收纳，完整清单建议收藏。",
                "tags": ["#桌面改造", "#实测干货"],
            })
            blocked_stage = await client.post(
                f"/commerce/xhs/drafts/{draft['id']}/stage-to-creator",
                json={"profile_id": prof.id, "enforce_warmup_gate": True},
            )
            assert blocked_stage.status == 400
            err_json = await blocked_stage.json()
            assert "冷启动期" in err_json["error"]

            # 4. Run warmup slice -> acquires WindowLease, wakes profile, browses, advances trust, auto-hibernates!
            sl = await (await client.post(
                f"/commerce/xhs/warmup/plans/{plan['id']}/run-slice",
                json={"silent": True, "hibernate_after": True, "dwell_rounds": 2},
            )).json()
            assert sl["ok"]
            assert sl["slice_status"] == "completed_slice"
            assert sl["hibernated_after"] is True
            assert sl["plan"]["trust_score"] == 36
            assert sl["plan"]["slices_completed"] == 1
            assert prof.id not in running  # Auto-hibernated to 0 MB RAM!

            # Check /hibernation/status reflects the hibernated profile
            hst = await (await client.get("/hibernation/status")).json()
            assert hst["ok"] and hst["hibernated_count"] == 1

            # 5. Challenge detection during warmup slice stops immediately without bypass
            mgr.evaluate = AsyncMock(return_value={"gated": "challenge_detected", "title": "安全验证", "cards": 0})
            sl_gate = await (await client.post(
                f"/commerce/xhs/warmup/plans/{plan['id']}/run-slice",
                json={"silent": True, "hibernate_after": True, "dwell_rounds": 2},
            )).json()
            assert sl_gate["ok"]
            assert sl_gate["slice_status"] == "challenge_detected"
            assert sl_gate["plan"]["status"] == "needs_review"

            # 6. Preflight route check
            pf_resp = await (await client.get(f"/profiles/{prof.id}/preflight")).json()
            assert pf_resp["ok"] and pf_resp["report"]["verdict"] in ("safe", "warn")

            # 7. Delete warmup plan
            del_resp = await (await client.delete(f"/commerce/xhs/warmup/plans/{plan['id']}")).json()
            assert del_resp["ok"] and del_resp["deleted"] is True

    asyncio.run(run())


def test_wave_c23_console_ui_integrity_and_no_forbidden_tokens():
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    js = (WEB_DIR / "app.js").read_text(encoding="utf-8")
    css = (WEB_DIR / "styles.css").read_text(encoding="utf-8")

    # 1. Required Wave C23 IDs must exist in index.html
    required_ids = [
        "btn-hibernate-reclaim",
        "xhs-tab-warmup",
        "xhs-stage-warmup",
        "comm-passive-net",
        "comm-enable-fallback",
        "xhs-pf-profile",
        "xhs-pf-max-ip",
        "btn-xhs-preflight-run",
        "btn-xhs-preflight-lock",
        "xhs-preflight-result",
        "xhs-preflight-checks",
        "xhs-wp-profile",
        "xhs-wp-playbook",
        "xhs-wp-keywords",
        "btn-xhs-wp-create",
        "btn-xhs-wp-refresh",
        "xhs-wp-tbody",
        "xhs-wp-empty",
        "set-auto-hibernate",
        "set-max-resident-windows",
        "set-idle-hibernate-min",
        "btn-add-moltskin-preset",
    ]
    for eid in required_ids:
        assert f'id="{eid}"' in html, f"Missing #{eid} in index.html"

    # 2. Android platform option exists
    assert '<option value="android">' in html

    # 3. Every static `#id` selector referenced in app.js must exist in index.html
    html_ids = set(re.findall(r'\bid="([^"]+)"', html))
    js_ids = set(re.findall(r'\$\(\s*["\']#([A-Za-z0-9_-]+)["\']\s*\)', js))
    missing = sorted(js_ids - html_ids)
    assert not missing, f"app.js references missing HTML IDs: {missing}"

    # 4. #view-ai must not contain inner <section> tags
    view_ai_inner = html.split('id="view-ai"', 1)[1].split("</section>", 1)[0]
    assert "<section" not in view_ai_inner

    # 5. Forbidden buzzwords / gradients / backdrop-filter must remain zero
    for bad in ("零内存", "极速复刻", "百窗", "Fast-CDP"):
        assert bad not in html, f"Forbidden token {bad!r} in index.html"
        assert bad not in js, f"Forbidden token {bad!r} in app.js"
    assert "gradient(" not in css.lower()
    assert "backdrop-filter" not in css.lower()
