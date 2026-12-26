"""Commerce routes against temporary SQLite homes, local pages and a local AI stub."""

import asyncio
import csv
import io
import json
import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import context as ctx
from fpbrowser.commerce_matrix import CommerceMatrixStore
from fpbrowser.manager import BrowserManager
from fpbrowser.plugin_routes import DEFAULT_PLUGIN_MODULES, RouteRegistrar
from fpbrowser.routes_sync_rpa import DISABLE_SCHEDULER_KEY
from fpbrowser.server import create_app

URL = "https://shop.example.test/catalog"
COLLECT = "/commerce/collect"
ITEMS = "/commerce/items"
PERSONAS = "/commerce/personas"
REQUEST = {"profile_ids": ["one"], "mode": "product_radar", "target_url": URL}
CARD = {"title": "旅行水杯", "item_url": URL + "/1?tracking=ignore", "price_text": "$25.00",
        "content_snippet": "轻巧水杯", "author_or_shop": "Shop"}
REVIEW = {"title": "水杯", "content_snippet": "想买水杯，多少钱？有链接吗？", "author_or_shop": "Visitor"}


@pytest.fixture(autouse=True)
def no_external_ai(monkeypatch):
    for key in ("API_BASE", "API_KEY", "MODEL"):
        monkeypatch.delenv("FPBROWSER_AI_" + key, raising=False)


@pytest.fixture()
def manager(profile_store):
    for pid in ("one", "two"):
        profile_store.create(profile_id=pid, name=pid)
    active = {}

    async def start(pid, **kwargs):
        active[pid] = object()
        return {"already_running": False}

    async def stop(pid):
        active.pop(pid)

    return SimpleNamespace(
        store=profile_store, settings={}, get_running=Mock(side_effect=active.get),
        start=AsyncMock(side_effect=start), stop=AsyncMock(side_effect=stop),
        goto=AsyncMock(return_value={"url": URL, "title": "Shop", "status": 200}),
        evaluate=AsyncMock(return_value={"url": URL, "rows": [CARD, CARD]}),
    )


def _client(manager):
    app = web.Application()
    app[ctx.MANAGER_KEY] = manager
    RouteRegistrar(app).register_module("routes_commerce", strict=True)
    return TestClient(TestServer(app))


async def _json(response, status=200):
    data = await response.json()
    assert response.status == status, data
    assert data["ok"] == (status == 200)
    return data


def test_discovery_lazy_storage_and_personas(tmp_fp_home):
    assert "fpbrowser.routes_commerce" in DEFAULT_PLUGIN_MODULES
    app = create_app(port=0, api_token="")
    app[DISABLE_SCHEDULER_KEY] = True
    storage = ctx.get_manager(app).store.storage
    with storage.read_connection() as db:
        assert not db.execute("SELECT name FROM sqlite_master WHERE name LIKE 'commerce_%'").fetchall()

    async def run():
        async with TestClient(TestServer(app)) as client:
            overview = await _json(await client.get("/commerce/overview"))
            assert overview["total"] == overview["today_actions"] == 0
            personas = (await _json(await client.get(PERSONAS)))["personas"]
            assert {p["id"] for p in personas} == {
                "persona-ecom-analyst", "persona-social-closer", "persona-store-cs", "persona-b2b-outreach",
            }
            form = {"name": "采购顾问", "system_prompt": "询问交期"}
            saved = (await _json(await client.post(PERSONAS, json=form)))["persona"]
            assert not saved["builtin"]
            form.update(id=saved["id"], name="采购客服")
            updated = (await _json(await client.post(PERSONAS, json=form)))["persona"]
            assert updated["name"] == form["name"]
            assert len(CommerceMatrixStore(storage=storage).list_personas()) == 5
            await _json(await client.delete(PERSONAS + "/persona-store-cs"), 400)
            await _json(await client.delete(PERSONAS + "/" + saved["id"]))
            await _json(await client.delete(PERSONAS + "/" + saved["id"]), 404)
            await _json(await client.post(PERSONAS, json={"name": "missing prompt"}), 400)
            assert len((await _json(await client.get(PERSONAS)))["personas"]) == 4

    asyncio.run(run())


def test_recollection_keeps_crm_state_and_export_is_safe(manager):
    async def run():
        async with _client(manager) as client:
            first = await _json(await client.post(COLLECT, json={**REQUEST, "auto_stop": True}))
            assert first["collected_count"] == first["inserted_count"] == 1
            manager.start.assert_awaited_once_with("one", actor="ai", silent=True, rotate_fingerprint=False)
            manager.stop.assert_awaited_once_with("one")
            item = first["items"][0]
            assert item["item_url"] == URL + "/1" and item["kind"] == "product"
            path = ITEMS + "/" + item["id"]
            patch = {"status": "qualified", "ai_outreach_draft": "  =BAD()", "contact_hint": "@review"}
            await _json(await client.patch(path, json=patch))
            await _json(await client.patch(path, json={"status": "bogus"}), 400)
            await _json(await client.patch(path, json={"dedupe_hash": "change"}), 400)
            manager.evaluate.return_value = {"url": URL, "rows": [{**CARD, "price_text": "$22.00"}]}
            again = await _json(await client.post(COLLECT, json=REQUEST))
            assert again["updated_count"] == 1 and again["inserted_count"] == 0
            assert again["items"][0]["id"] == item["id"]
            assert again["items"][0]["price_text"] == "$22.00"
            assert again["items"][0]["status"] == "qualified"
            resp = await client.get(ITEMS + "/export?format=csv&kind=product")
            assert resp.content_type == "text/csv" and resp.charset == "utf-8"
            rows = list(csv.DictReader(io.StringIO(await resp.text())))
            assert len(rows) == 1 and rows[0]["title"] == "旅行水杯"
            assert rows[0]["ai_outreach_draft"] == "'=BAD()" and rows[0]["contact_hint"] == "'@review"
            assert (await _json(await client.get(ITEMS + "?status=qualified&limit=1")))["total"] == 1
            await _json(await client.get(ITEMS + "?limit=-1"), 400)
            await _json(await client.get(ITEMS + "/export?format=xlsx"), 400)
            await _json(await client.get(ITEMS + "?kind=fake"), 400)
            await _json(await client.post(ITEMS + "/batch-delete", json={"ids": []}), 400)
            deleted = await _json(await client.post(ITEMS + "/batch-delete", json={"ids": [item["id"]]}))
            assert deleted["deleted_count"] == 1
            await _json(await client.patch(path, json=patch), 404)
            assert (await _json(await client.get(ITEMS)))["total"] == 0

    asyncio.run(run())


def test_intent_filters_throttle_and_offline_draft(manager):
    async def run():
        await manager.start("one")
        manager.evaluate.return_value = {"url": URL, "rows": [
            REVIEW, {"title": "unrelated"}, {"title": "水杯"}, {"title": "水杯价格"},
        ]}
        async with _client(manager) as client:
            body = {**REQUEST, "mode": "social_leads", "intent_keywords": ["水杯"], "daily_limit": 1,
                    "auto_stop": True, "ai_qualify": True}
            first = await _json(await client.post(COLLECT, json=body))
            assert first["ai_error"] and first["ai_qualified_count"] == 0
            assert [i["intent_tier"] for i in first["items"]] == ["high", "low", "medium"]
            assert first["items"][0]["matched_keywords"] == ["水杯"]
            body.update(profile_ids=["one", "two"], daily_limit=40)
            second = await _json(await client.post(COLLECT, json=body))
            assert second["throttled_profiles"] == ["one"] and second["inserted_count"] == 0
            assert manager.goto.await_count == 2
            manager.stop.assert_awaited_once_with("two")
            assert manager.get_running("one") is not None
            overview = await _json(await client.get("/commerce/overview"))
            assert overview["leads"] == 3 and overview["today_actions"] == 2
            export = await _json(await client.get(ITEMS + "/export?format=json&kind=lead&intent_tier=high"))
            assert export["total"] == 1
            path = f"{ITEMS}/{export['items'][0]['id']}/generate-outreach"
            await _json(await client.post(path, json={}), 502)
            await _json(await client.post(path, json={"persona_id": "missing"}), 404)
            draft = await _json(await client.post(path, json={"offline_template_fallback": True}))
            assert draft["offline"] and "水杯" in draft["item"]["ai_outreach_draft"]
            assert draft["item"]["status"] == "new"

    asyncio.run(run())


def test_reservation_atomic_across_stores(sqlite_storage):
    stores = [CommerceMatrixStore(storage=sqlite_storage) for _ in range(2)]
    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(lambda i: stores[i % 2].reserve_action("one", 3), range(20)))
    assert sum(outcomes) == stores[0].overview()["today_actions"] == 3
    assert not stores[1].reserve_action("one", 500)


@pytest.mark.parametrize("marker", ["Verify you are human", "CAPTCHA", "cf-turnstile",
                                   "Access is temporarily restricted"])
def test_gate_stops_before_extraction_or_other_profiles(manager, marker):
    async def run():
        manager.goto.return_value["title"] = marker
        async with _client(manager) as client:
            data = await _json(await client.post(COLLECT, json={**REQUEST, "profile_ids": ["one", "two"]}))
            assert data["blocked_profiles"] == ["one"] and data["collected_count"] == 0
            assert data["results"][0]["blocked_reason"] == "challenge_detected"
            assert data["results"][1]["status"] == "skipped"
            assert manager.store.get("one").health_status == "restricted"
            assert manager.store.get("two").health_status == "healthy"
            await _json(await client.post(COLLECT, json=REQUEST))
            manager.evaluate.assert_not_awaited()
            manager.goto.assert_awaited_once()
            manager.stop.assert_awaited_once_with("one")

    asyncio.run(run())


def test_batch_validation_is_side_effect_free(manager):
    async def run():
        async with _client(manager) as client:
            for bad in (
                {"target_url": "file:///tmp"}, {"target_url": "https://user@shop.example.test"},
                {"target_url": "https://example.test:99999"}, {"mode": "send"}, {"profile_ids": []},
                {"profile_ids": ["one", "missing"]}, {"profile_ids": ["one", "one"]},
                {"profile_ids": [str(i) for i in range(31)]}, {"intent_keywords": "single"},
                {"intent_keywords": [None]}, {"max_items_per_page": 101}, {"max_items_per_page": True},
                {"daily_limit": 0}, {"daily_limit": 501}, {"silent": 1}, {"ai_qualify": "no"},
                {"auto_stop": 1}, {"persona_id": None}, {"api_base": "https://elsewhere.example.test"},
            ):
                await _json(await client.post(COLLECT, json={**REQUEST, **bad}), 400)
            manager.start.assert_not_awaited()
            assert (await _json(await client.get("/commerce/overview")))["today_actions"] == 0

    asyncio.run(run())


def test_provider_receives_only_public_evidence_and_ten_top_items(manager):
    async def run():
        calls = []

        async def provider(request):
            payload = await request.json()
            calls.append(json.loads(payload["messages"][1]["content"]))
            data = {"intent_score": 82, "ai_summary": "买家关注价格", "ai_outreach_draft": "需要什么规格？"}
            return web.json_response({"choices": [{"message": {"content": json.dumps(data)}}]})

        model = web.Application()
        model.router.add_post("/v1/chat/completions", provider)
        async with TestServer(model) as server, _client(manager) as client:
            manager.settings.update(ai_api_base=str(server.make_url("/v1")), ai_api_key="local-fixture")
            cards = [{"title": f"商品 {i}", "content_snippet": "询价 test@example.test"} for i in range(11)]
            manager.evaluate.return_value = {"url": URL, "rows": cards + [REVIEW]}
            result = await _json(await client.post(COLLECT, json={
                **REQUEST, "ai_qualify": True, "persona_id": "persona-store-cs", "mode": "social_leads",
            }))
            assert result["ai_qualified_count"] == len(calls) == 10
            assert "售后" in calls[0]["persona"] and calls[0]["evidence"]["title"] == "水杯"
            assert not any(key in str(calls) for key in ("profile_id", "local-fixture", "test@example.test", URL))
            item = result["items"][-1]
            assert item["intent_tier"] == "high" and item["intent_score"] == 82
            assert item["ai_summary"] == "买家关注价格" and item["ai_outreach_draft"] == "需要什么规格？"
            path = f"{ITEMS}/{item['id']}/generate-outreach"
            draft = await _json(await client.post(path, json={"persona_id": "persona-b2b-outreach"}))
            assert not draft["offline"] and "采购" in calls[-1]["persona"]

    asyncio.run(run())


def test_real_local_catalog_comments_and_challenge(profile_store):
    """Opt into the installed engine only; no remote resources or live service."""
    binary = os.environ.get("FPBROWSER_BINARY_PATH")
    if not binary or not Path(binary).is_file():
        pytest.skip("Set FPBROWSER_BINARY_PATH after running fpbrowser doctor for the local DOM test")

    async def run():
        pages = {
            "/catalog": """<article class="product-card"><h2>帆布包</h2><span class="shop">工坊</span>
                           <a href="/item/7">查看</a><span class="price">¥49.00</span></article>""",
            "/social": """<div class="comment"><b class="author">Reader</b>想买帆布包，多少钱？有链接吗？</div>
                          <article>无关话题</article>""",
            "/challenge": '<div class="cf-turnstile"></div><article>帆布包购买链接？</article>',
        }

        async def serve(request):
            return web.Response(text=pages[request.path], content_type="text/html")

        site = web.Application()
        for path in pages:
            site.router.add_get(path, serve)
        mgr = BrowserManager(profile_store, api_port=1, binary_override=binary)
        assert not mgr.list_running() and not profile_store.list()
        profile_store.create(profile_id="one", name="commerce-local", headless=True)
        try:
            async with TestServer(site) as server, _client(mgr) as client:
                async def collect(path, mode="social_leads"):
                    body = {**REQUEST, "target_url": str(server.make_url(path)), "mode": mode,
                            "intent_keywords": ["帆布包"]}
                    return await _json(await client.post(COLLECT, json=body))

                products = await collect("/catalog", "product_radar")
                assert products["inserted_count"] == 1, products
                product = products["items"][0]
                assert product["price_text"] == "¥49.00" and product["title"] == "帆布包"
                assert product["author_or_shop"] == "工坊" and product["item_url"].endswith("/item/7")
                assert (await collect("/catalog", "product_radar"))["inserted_count"] == 0
                leads = await collect("/social")
                assert leads["collected_count"] == 1 and leads["items"][0]["intent_tier"] == "high"
                assert (await collect("/challenge"))["blocked_profiles"] == ["one"]
                assert profile_store.get("one").health_status == "restricted"
                assert (await _json(await client.get(ITEMS)))["total"] == 2
        finally:
            await mgr.stop_all()
        assert not mgr.list_running()

    asyncio.run(run())
