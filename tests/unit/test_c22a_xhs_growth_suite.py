"""C22A backend & adversarial contract tests for the Xiaohongshu & AI E-Commerce Growth Suite."""

from __future__ import annotations

import asyncio
import io
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer
from PIL import Image

from fpbrowser import context as ctx
from fpbrowser.plugin_routes import RouteRegistrar
from fpbrowser.xhs_growth import check_xhs_compliance, diagnose_note_funnel, parse_cn_count


@pytest.fixture(autouse=True)
def clear_ai_env(monkeypatch):
    for key in ("API_BASE", "API_KEY", "MODEL"):
        monkeypatch.delenv("FPBROWSER_AI_" + key, raising=False)


def _make_client(manager):
    app = web.Application()
    app[ctx.MANAGER_KEY] = manager
    RouteRegistrar(app).register_module("routes_commerce", strict=True)
    return TestClient(TestServer(app))


@pytest.mark.parametrize(
    ("raw", "expected"),
    [("1.2万", 12000), ("3.5w", 35000), ("10万+", 100000), ("2.4千", 2400), ("999+", 999), ("赞", 0), ("", 0)],
)
def test_parse_cn_social_counts(raw, expected):
    assert parse_cn_count(raw) == expected


def test_three_tier_compliance_blocks_obfuscation_without_tech_false_positives():
    # Benign technical & factual copy recommended by GPT-6.3 adversarial matrix
    for clean_text in (
        "第一次使用这套配置，第一步先开启 AVX2 与 VXLAN 硬件加速，最高支持 4K 输出。",
        "实测打开 QQ音乐 和 https://shop.example.test/qq?vx=0xFF 播放流畅，最后一步保存参数即可。",
    ):
        rep = check_xhs_compliance(clean_text, title="3步实测桌面配置清单", tags=["#实测干货", "#数码测评"])
        assert rep["clean"] is True and rep["status"] == "pass", (clean_text, rep)

    # Tier 1 obfuscated diversion
    for diversion in ("有需要的宝子 加 薇 信 聊", "评论区留不了，v.x 私发你", "进粉丝群看二维码", "+v 发你"):
        rep = check_xhs_compliance(diversion)
        assert rep["clean"] is False and rep["status"] == "blocked", (diversion, rep)
        assert any(v["tier"] == "traffic_diversion" for v in rep["violations"])

    # Tier 2 ad-law absolutist claims
    for claim in ("这款是全网最低价，绝对行业第一！", "照着做稳赚不赔，100%有效"):
        rep = check_xhs_compliance(claim)
        assert rep["clean"] is False and rep["status"] == "blocked", (claim, rep)
        assert any(v["tier"] == "absolutist_claim" for v in rep["violations"])

    # Tier 3 after-sales dispute -> mandatory human handoff
    dispute = check_xhs_compliance("用了之后过敏，我要投诉并申请退款！")
    assert dispute["status"] == "hold_human" and dispute["requires_human"] is True


def test_five_stage_funnel_single_variable_decision_tree():
    assert diagnose_note_funnel({"impressions": 0, "views": 0})["bottleneck"] == "indexing_pending"
    assert diagnose_note_funnel({"impressions": 1000, "ctr_pct": 3.2, "views": 32})["bottleneck"] == "low_cover_ctr"
    assert diagnose_note_funnel({"impressions": 800, "ctr_pct": 9.5, "views": 76, "likes": 0, "collects": 0, "comments": 0})[
        "bottleneck"
    ] == "weak_first_screen"
    assert diagnose_note_funnel(
        {"impressions": 2000, "ctr_pct": 10.0, "views": 200, "likes": 25, "collects": 2, "comments": 1, "profile_visits": 1}
    )["bottleneck"] == "low_save_value"
    assert diagnose_note_funnel(
        {"impressions": 3000, "ctr_pct": 12.0, "views": 360, "likes": 30, "collects": 28, "comments": 6, "profile_visits": 18, "new_followers": 0}
    )["bottleneck"] == "missing_follow_reason"
    assert diagnose_note_funnel(
        {"impressions": 3000, "ctr_pct": 12.0, "views": 360, "likes": 30, "collects": 28, "comments": 6, "profile_visits": 18, "new_followers": 5}
    )["bottleneck"] == "healthy_compound"


def test_viral_pool_draft_card_studio_creator_staging_and_inbound_guard(profile_store, tmp_fp_home):
    profile_store.create(profile_id="xhs-01", name="XHS Main")
    active = {}

    async def start(pid, **kwargs):
        active[pid] = object()
        return {"already_running": False}

    async def stop(pid):
        active.pop(pid, None)

    mgr = SimpleNamespace(
        store=profile_store,
        settings={},
        get_running=Mock(side_effect=active.get),
        start=AsyncMock(side_effect=start),
        stop=AsyncMock(side_effect=stop),
        goto=AsyncMock(return_value={"url": "https://shop.example.test/xhs", "title": "Explore", "status": 200}),
        evaluate=AsyncMock(
            return_value={
                "url": "https://shop.example.test/xhs",
                "rows": [
                    {
                        "title": "后悔没早知道！3步选对家用咖啡机清单",
                        "item_url": "https://shop.example.test/explore/note1",
                        "price_text": "¥1299",
                        "metrics_text": "1.2万",
                        "author_or_shop": "测评君",
                        "content_snippet": "手把手整理3步选购避坑清单",
                    }
                ],
            }
        ),
    )

    async def run():
        async with _make_client(mgr) as client:
            # 1. Collect item and promote to Viral Deconstruction Pool
            col = await (
                await client.post(
                    "/commerce/collect",
                    json={"profile_ids": ["xhs-01"], "mode": "product_radar", "target_url": "https://shop.example.test/xhs", "platform": "小红书"},
                )
            ).json()
            assert col["ok"] and col["inserted_count"] == 1
            item_id = col["items"][0]["id"]

            promoted = await (
                await client.post(
                    "/commerce/xhs/viral-notes",
                    json={"item_id": item_id, "keyword": "咖啡机", "collects": "8000", "comments": 120},
                )
            ).json()
            assert promoted["ok"]
            note = promoted["note"]
            # viral_score = 12000 + 8000*2 + 120*3 = 28360
            assert note["viral_score"] == 28360
            assert note["save_like_ratio"] == 0.67
            assert "钩子" in note["hook_type"] or "清单" in note["hook_type"]

            listed = await (await client.get("/commerce/xhs/viral-notes?keyword=咖啡机")).json()
            assert listed["total"] == 1

            # 2. Generate Original Draft + Render 1242x1656 3:4 PNG Cards
            gen = await (
                await client.post(
                    "/commerce/xhs/drafts/generate",
                    json={"topic": "新手家用咖啡机避坑", "profile_id": "xhs-01", "reference_hook": note["hook_type"]},
                )
            ).json()
            assert gen["ok"] and gen["draft"]["compliance"]["clean"] is True
            draft_id = gen["draft"]["id"]

            rendered = await (await client.post(f"/commerce/xhs/drafts/{draft_id}/render-cards", json={})).json()
            assert rendered["ok"] and len(rendered["card_urls"]) >= 3

            card_resp = await client.get(rendered["card_urls"][0])
            assert card_resp.status == 200 and card_resp.content_type == "image/png"
            im = Image.open(io.BytesIO(await card_resp.read()))
            assert im.size == (1242, 1656)

            # 3. Staging blocks non-compliant edits, then stages draft safely with hard_stop_at_draft=True
            bad_patch = await (
                await client.patch(f"/commerce/xhs/drafts/{draft_id}", json={"body": "有问题加薇信私聊领取全网最低价"})
            ).json()
            assert bad_patch["draft"]["compliance"]["clean"] is False

            blocked_stage = await client.post(
                f"/commerce/xhs/drafts/{draft_id}/stage-to-creator",
                json={"profile_id": "xhs-01"},
            )
            assert blocked_stage.status == 400

            # Restore clean body and test login_required + draft_saved
            await client.patch(f"/commerce/xhs/drafts/{draft_id}", json={"body": gen["draft"]["body"]})
            mgr.goto.return_value = {"url": "https://creator.xiaohongshu.com/login", "title": "登录", "status": 200}
            mgr.evaluate.return_value = {"status": "login_required", "hard_stop_at_draft": True}
            st_login = await (
                await client.post(f"/commerce/xhs/drafts/{draft_id}/stage-to-creator", json={"profile_id": "xhs-01"})
            ).json()
            assert st_login["ok"] and st_login["staged"] is False and st_login["status"] == "login_required"
            assert profile_store.get("xhs-01").health_status == "needs_login"

            mgr.goto.return_value = {"url": "https://creator.xiaohongshu.com/publish/publish", "title": "发布笔记", "status": 200}
            mgr.evaluate.return_value = {
                "status": "draft_saved",
                "title_filled": True,
                "body_filled": True,
                "draft_button_clicked": True,
                "hard_stop_at_draft": True,
            }
            st_ok = await (
                await client.post(f"/commerce/xhs/drafts/{draft_id}/stage-to-creator", json={"profile_id": "xhs-01"})
            ).json()
            assert st_ok["ok"] and st_ok["staged"] is True and st_ok["hard_stop_at_draft"] is True

            # 4. Funnel Diagnosis Ledger
            f_res = await (
                await client.post(
                    "/commerce/xhs/funnel/diagnose",
                    json={"profile_id": "xhs-01", "note_title": gen["draft"]["title"], "impressions": "2500", "ctr_pct": 4.2, "views": 105},
                )
            ).json()
            assert f_res["ok"] and f_res["snapshot"]["bottleneck"] == "low_cover_ctr"

            # 5. Smart Inbound Comment Guard: reply + variant rotation + per-nick dedupe + dispute hold
            r1 = await (
                await client.post(
                    "/commerce/xhs/reply-decide",
                    json={"profile_id": "xhs-01", "nickname": "小薯A", "comment_text": "请问我家里买这款多少钱？"},
                )
            ).json()
            assert r1["decision"]["action"] == "reply_draft" and r1["decision"]["intent"] == "price"
            assert check_xhs_compliance(r1["decision"]["reply_draft"])["clean"] is True

            # Same nickname on the same day -> hold_human dedupe
            r_dup = await (
                await client.post(
                    "/commerce/xhs/reply-decide",
                    json={"profile_id": "xhs-01", "nickname": "小薯A", "comment_text": "怎么操作求教程"},
                )
            ).json()
            assert r_dup["decision"]["action"] == "hold_human" and "今日已生成" in r_dup["decision"]["reason"]

            # Different nickname with same intent gets a rotated distinct variant!
            r2 = await (
                await client.post(
                    "/commerce/xhs/reply-decide",
                    json={"profile_id": "xhs-01", "nickname": "小薯B", "comment_text": "自己急用，这款现在什么价格？"},
                )
            ).json()
            assert r2["decision"]["action"] == "reply_draft"
            assert r2["decision"]["reply_draft"] != r1["decision"]["reply_draft"]

            # Dispute comment -> mandatory hold_human
            r_disp = await (
                await client.post(
                    "/commerce/xhs/reply-decide",
                    json={"profile_id": "xhs-01", "nickname": "小薯C", "comment_text": "买到假货了我要投诉退款"},
                )
            ).json()
            assert r_disp["decision"]["action"] == "hold_human" and r_disp["decision"]["intent"] == "dispute"

            logs = await (await client.get("/commerce/xhs/reply-logs?profile_id=xhs-01")).json()
            assert logs["total"] == 4

    asyncio.run(run())
