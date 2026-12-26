"""AI desk contracts using disposable SQLite, loopback HTTP and a CDP page socket."""

import asyncio
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import ai_agent as ai
from fpbrowser import context, rpa, vault, workflow_recorder
from fpbrowser.manager import RunningBrowser
from fpbrowser.routes_sync_rpa import DISABLE_SCHEDULER_KEY
from fpbrowser.server import create_app

SITE = "https://desk.example.invalid/"
PROFILE = "pioneer"
USER = "demo-user"
TOKEN = "local-test-only"
EXPLORE = "/ai/explore-and-solidify"
RUNS = "/ai/explorations"
GOAL = {"profile_id": PROFILE, "goal": "Fill in the display name and continue"}
FAILED = {"type": "click", "selector": "#old-continue"}


class Desk:
    """Scripted provider and CDP peer. All browser side effects are intercepted."""

    def __init__(self):
        self.app = create_app(api_token="")
        self.app[DISABLE_SCHEDULER_KEY] = True
        mgr = self.mgr = context.get_manager(self.app)
        mgr.store.create("Demo", profile_id=PROFILE, site_url=SITE, account_user=USER)
        mgr.get_running = Mock(return_value=None)
        mgr.goto = AsyncMock(return_value={"url": SITE})
        mgr.click = AsyncMock(return_value={})
        mgr.type_text = AsyncMock(return_value={})
        mgr.eval_js = AsyncMock(side_effect=AssertionError("expected direct CDP snapshot"))
        self.page = {
            "url": SITE, "title": "Demo", "text_excerpt": "Ready", "challenge_iframes": [],
            "elements": [
                {"index": 0, "tag": "input", "type": "text", "selector": "#display"},
                {"index": 1, "tag": "button", "text": "Continue", "selector": "#continue"},
            ],
        }
        self.starts, self.cdp, self.requests, self.replies = [], [], [], []

    async def start(self, profile_id, *, silent=None, actor=None):
        self.starts.append((profile_id, silent, actor))
        self.mgr.get_running.return_value = self.running
        return {"id": profile_id}

    async def completions(self, request):
        self.requests.append((request.headers.get("Authorization"), await request.json()))
        reply = self.replies.pop(0)
        if callable(reply):
            reply = await reply()
        if isinstance(reply, web.Response):
            return reply
        content = reply if isinstance(reply, str) else json.dumps(reply)
        return web.json_response({
            "choices": [{"message": {"role": "assistant", "content": content}}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 2, "total_tokens": 6},
        })

    async def targets(self, request):
        return web.json_response([
            {"id": tab, "type": "page", "url": url,
             "webSocketDebuggerUrl": f"ws://{request.host}/devtools/page/{tab}"}
            for tab, url in [("ignored", "file:///demo/fp_workbench.html"), ("active", SITE)]
        ])

    async def snapshot(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        async for message in ws:
            command = message.json()
            if command["method"] == "Runtime.disable":
                await ws.send_json({"id": command["id"], "result": {}})
                continue
            self.cdp.append(command)
            if command["method"] == "Input.dispatchMouseEvent":
                await ws.send_json({"id": command["id"], "result": {}})
                continue
            await ws.send_json({"method": "Page.frameNavigated", "params": {}})
            expression = command["params"]["expression"]
            value = {"x": 80, "y": 40} if workflow_recorder._FIND_JS in expression else self.page
            await ws.send_json({
                "id": command["id"], "result": {"result": {"type": "object", "value": value}},
            })
        return ws

    @asynccontextmanager
    async def open(self, *replies):
        self.replies.extend(replies)
        upstream = web.Application()
        upstream.router.add_post("/v1/chat/completions", self.completions)
        upstream.router.add_get("/json/list", self.targets)
        upstream.router.add_get("/devtools/page/active", self.snapshot)
        async with TestServer(upstream) as server:
            self.port = server.port
            self.base = str(server.make_url("/v1"))
            self.running = SimpleNamespace(cdp_url=str(server.make_url("/")).rstrip("/"))
            self.mgr.start = self.start
            self.mgr.settings.update(
                ai_api_base=self.base, ai_api_key=vault.encrypt_secret(TOKEN), ai_model="local",
            )
            async with TestClient(TestServer(self.app)) as client:
                yield client

    def saved_steps(self, workflow_id):
        return rpa.RPAStore(storage=self.mgr.store.storage).get_workflow(workflow_id)["steps"]


@pytest.fixture
def desk(tmp_fp_home, monkeypatch):
    for name in ("API_BASE", "API_KEY", "MODEL"):
        monkeypatch.delenv("FPBROWSER_AI_" + name, raising=False)
    return Desk()


def test_environment_fallback_without_ai_settings(monkeypatch):
    monkeypatch.setenv("FPBROWSER_AI_API_BASE", "http://localhost:11434/v1")
    monkeypatch.setenv("FPBROWSER_AI_API_KEY", TOKEN)
    monkeypatch.setenv("FPBROWSER_AI_MODEL", "example-model")
    mgr = SimpleNamespace(settings={})
    config = ai.resolve_ai_config(mgr)
    assert config.api_base == "http://localhost:11434/v1" and config.api_key == TOKEN
    assert config.model == "example-model" and config.self_heal_enabled
    preview = ai.resolve_ai_config(mgr, {"api_base": "http://localhost:9000/v1"})
    assert not preview.api_key


def test_bounded_snapshot_with_and_without_cdp(desk):
    async def run():
        desk.page["text_excerpt"] = "a" * 2000
        async with desk.open():
            desk.mgr.get_running.return_value = desk.running
            live = await ai.collect_durable_page_elements(desk.mgr, PROFILE, max_elements=1)
            assert live["elements"] == desk.page["elements"][:1] and len(live["text_excerpt"]) == 1500
            desk.mgr.eval_js.assert_not_awaited()
            desk.mgr.get_running.return_value = SimpleNamespace()
            desk.mgr.eval_js = AsyncMock(return_value=desk.page)
            fallback = await ai.collect_durable_page_elements(desk.mgr, PROFILE, max_elements=1)
            assert fallback == live
            desk.mgr.eval_js.assert_awaited_once_with(PROFILE, desk.cdp[0]["params"]["expression"])

    asyncio.run(run())


def test_json_mode_retry_usage_and_connection_preview(desk):
    async def run():
        unsupported = web.json_response({"error": {"message": "Unsupported parameter: response_format"}}, status=400)
        async with desk.open(unsupported, '```json\n{"answer":42}\n```', 'Here: {"ok":true} done.') as client:
            config = ai.AIConfig(api_base=desk.base + "/", api_key=TOKEN, model="local")
            provider = ai.OpenAICompatibleClient(config)
            out = await provider.chat_json([{"role": "user", "content": "Reply in JSON"}])
            assert out["answer"] == 42
            assert out["_usage"]["total_tokens"] == 6 and out["_usage"]["latency_ms"] >= 0
            (_, first), (_, second) = desk.requests
            assert first == {**second, "response_format": {"type": "json_object"}}
            assert "response_format" not in second
            response = await client.post("/ai/test-connection", json={
                "api_base": desk.base, "api_key": "preview-only", "model": "preview",
            })
            data = await response.json()
            assert response.status == 200 and data["ok"] and data["model"] == "preview"
            assert data["latency_ms"] >= 0 and desk.requests[-1][0] == "Bearer preview-only"
            status = await (await client.get("/ai/status")).json()
            assert status["configured"] and status["model"] == "local" and status["api_base"] == desk.base
            assert status["self_heal_enabled"] and status["active_explorations"] == 0
            assert "api_key" not in status and TOKEN not in json.dumps(status)
            for base in ("file:///tmp", "http://user:pw@127.0.0.1:1"):
                error = await client.post("/ai/test-connection", json={"api_base": base})
                assert error.status == 400 and (await error.json())["ok"] is False
            assert len(desk.requests) == 3

    asyncio.run(run())


def test_provider_error_is_redacted_and_not_retried(desk):
    async def run():
        error = web.json_response({"error": {"message": f"Unknown model {TOKEN}"}}, status=400)
        async with desk.open(error) as client:
            result = await client.post("/ai/test-connection", json={})
            data = await result.json()
            assert result.status in (400, 502) and data["ok"] is False and data["error"]
            assert TOKEN not in json.dumps(data) and len(desk.requests) == 1

    asyncio.run(run())


@pytest.mark.parametrize("extensions", [(), ("fetch_email_code", "assert")], ids=["standalone", "c18a-schema"])
def test_plan_filters_code_and_saves_only_supported_steps(desk, monkeypatch, extensions):
    # Exercise both store contracts with the real validator and SQLite writes.
    base = tuple(s for s in rpa.VALID_STEP_TYPES if s not in {"fetch_email_code", "assert"})
    monkeypatch.setattr(rpa, "VALID_STEP_TYPES", base + extensions)

    async def run():
        plan = {"name": "Profile form", "description": "Demo", "notes": "", "steps": [
            {"type": "eval_js", "expression": "window.untrusted = true"},
            {"type": "type", "text": "{{profile.account_user}}", "selector": "#display"},
            {"type": "fetch_email_code", "mode": "otp", "save_as": "email_code"},
            {"type": "assert", "kind": "text_contains", "expected": "Ready"},
        ]}
        async with desk.open(plan) as client:
            desk.mgr.get_running.return_value = desk.running
            result = await client.post("/ai/plan-workflow", json={
                **GOAL, "save_workflow": True, "name": "Reusable", "use_live_snapshot": True,
            })
            data = await result.json()
            assert result.status == 200 and data["ok"] and data["usage"]["total_tokens"] == 6
            assert desk.requests[0][0] == f"Bearer {TOKEN}"
            assert desk.cdp and "#display" in json.dumps(desk.requests[0][1]["messages"])
            steps = data["workflow"]["steps"]
            assert [s["type"] for s in steps] == ["type", "fetch_email_code", "assert"]
            assert steps[0]["text"] == "{{profile.account_user}}" and "untrusted" not in json.dumps(steps)
            saved = data["saved_workflow"]
            assert saved["name"] == "Reusable"
            assert desk.saved_steps(saved["id"]) == [s for s in steps if s["type"] in rpa.VALID_STEP_TYPES]
            desk.mgr.eval_js.assert_not_awaited()
            desk.mgr.type_text.assert_not_awaited()

    asyncio.run(run())


def test_explore_and_persist_parameterized_steps(desk):
    async def run():
        async with desk.open(
            {"action": "type", "selector": "#display", "text": USER},
            {"action": "click", "selector": "#continue"},
            {"action": "done", "assert_text": "Ready"},
        ) as client:
            result = await client.post(EXPLORE, json={**GOAL, "target_url": SITE, "wait": True})
            state = await result.json()
            assert result.status == 200 and state["status"] == "succeeded", state
            assert desk.starts == [(PROFILE, True, "ai")]
            desk.mgr.goto.assert_awaited_once_with(PROFILE, SITE)
            assert desk.mgr.type_text.await_args.args == (PROFILE, USER)
            assert desk.mgr.type_text.await_args.kwargs["selector"] == "#display"
            desk.mgr.click.assert_awaited_once_with(PROFILE, selector="#continue")
            desk.mgr.eval_js.assert_not_awaited()
            assert desk.cdp and all(c["method"] == "Runtime.evaluate" and c["params"]["returnByValue"]
                                    for c in desk.cdp)
            steps = state["solidified_steps"]
            assert [s["type"] for s in steps] == ["goto", "type", "click", "assert"]
            assert steps[0]["url"] == "{{profile.site_url}}" and steps[1]["text"] == "{{profile.account_user}}"
            assert steps[3]["expected"] == "Ready"
            assert desk.saved_steps(state["saved_workflow_id"]) == [
                s for s in steps if s["type"] in rpa.VALID_STEP_TYPES
            ]
            assert state["usage"]["total_tokens"] == 18 and len(state["trace"]) >= 3
            detail = await (await client.get(f"{RUNS}/{state['id']}")).json()
            assert detail["solidified_steps"] == steps
            assert (await (await client.get(RUNS)).json())["explorations"][0]["id"] == state["id"]

    asyncio.run(run())


def test_running_browser_click_uses_raw_page_socket(desk, tmp_fp_home):
    async def run():
        async with desk.open({"action": "click", "selector": "#continue"}, {"action": "done"}) as client:
            desk.mgr.get_running.return_value = RunningBrowser(
                PROFILE, desk.mgr.store.get(PROFILE), Mock(poll=Mock(return_value=None)), desk.port, tmp_fp_home,
            )
            result = await client.post(EXPLORE, json={**GOAL, "wait": True, "save_workflow": False})
            state = await result.json()
            assert result.status == 200 and state["status"] == "succeeded", state
            assert not desk.starts and not state["saved_workflow_id"]
            desk.mgr.click.assert_not_awaited()
            desk.mgr.eval_js.assert_not_awaited()
            mouse = [c["params"] for c in desk.cdp if c["method"] == "Input.dispatchMouseEvent"]
            assert [m["type"] for m in mouse] == ["mouseMoved", "mousePressed", "mouseReleased"]
            assert all((m["x"], m["y"]) == (80, 40) for m in mouse)

    asyncio.run(run())


@pytest.mark.parametrize("marker", ["cf-turnstile", "g-recaptcha"])
def test_challenge_never_calls_provider_or_clicks(desk, marker):
    async def run():
        async with desk.open({"action": "click", "selector": "#continue"}) as client:
            desk.page["elements"].append({"tag": "div", "class": marker})
            result = await client.post(EXPLORE, json={**GOAL, "wait": True})
            state = await result.json()
            assert state["status"] == "needs_review" and state["stop_reason"]
            assert not state["saved_workflow_id"]
            assert await ai.try_self_heal_selector(desk.mgr, PROFILE, FAILED) is None
            assert not desk.requests
            desk.mgr.click.assert_not_awaited()

    asyncio.run(run())


def test_gate_appearing_during_provider_call_preserves_prior_steps(desk):
    async def late_gate():
        desk.page["challenge_iframes"] = [{"src": "https://challenges.cloudflare.com/turnstile/"}]
        return {"action": "click", "selector": "#continue"}

    async def run():
        async with desk.open(late_gate) as client:
            result = await client.post(EXPLORE, json={**GOAL, "target_url": SITE, "wait": True})
            state = await result.json()
            assert state["status"] == "needs_review" and state["stop_reason"]
            assert [s["type"] for s in state["solidified_steps"]] == ["goto"]
            desk.mgr.click.assert_not_awaited()
            assert len(desk.requests) == 1

    asyncio.run(run())


def test_heal_rechecks_for_gate_and_live_planner_stops_before_chat(desk):
    async def late_gate():
        desk.page["title"] = "Verify you are human"
        return {"index": 1, "selector": "#continue", "confidence": 1}

    async def run():
        async with desk.open(late_gate) as client:
            desk.mgr.get_running.return_value = desk.running
            assert await ai.try_self_heal_selector(desk.mgr, PROFILE, FAILED) is None
            candidates = desk.page["elements"]
            assert await ai.try_self_heal_selector(desk.mgr, PROFILE, FAILED, candidates=candidates) is None
            response = await client.post("/ai/plan-workflow", json={**GOAL, "use_live_snapshot": True})
            assert response.status == 400 and not (await response.json())["ok"]
            assert len(desk.requests) == 1
            desk.mgr.click.assert_not_awaited()

    asyncio.run(run())


def test_step_limits_keep_only_executed_declarative_fields(desk):
    async def run():
        async with desk.open(
            {"action": "click", "selector": "#continue", "x": 9, "y": 10, "expression": "unsafe"},
            {"action": "needs_human"},
        ) as client:
            result = await client.post(EXPLORE, json={**GOAL, "max_steps": 0, "wait": True})
            first = await result.json()
            assert first["max_steps"] == 1 and first["status"] == "needs_review"
            assert first["solidified_steps"] == [{"type": "click", "selector": "#continue"}]
            assert first["saved_workflow_id"] is None
            result = await client.post(EXPLORE, json={**GOAL, "max_steps": 99, "wait": True})
            second = await result.json()
            assert second["max_steps"] == 18 and second["status"] == "needs_review"
            assert len(desk.starts) == 1 and len(desk.requests) == 2
            desk.mgr.click.assert_awaited_once_with(PROFILE, selector="#continue")

    asyncio.run(run())


@pytest.mark.parametrize("invalid", [
    {"action": "click", "selector": "#missing"},
    {"action": "eval_js", "expression": "window.untrusted = true"},
])
def test_explorer_rejects_unobserved_selector_and_code(desk, invalid):
    async def run():
        async with desk.open(invalid) as client:
            result = await client.post(EXPLORE, json={**GOAL, "wait": True, "max_steps": 1})
            state = await result.json()
            assert state["status"] in {"needs_review", "failed"} and not state["solidified_steps"]
            assert not state["saved_workflow_id"]
            assert len(desk.requests) == 1 and all("untrusted" not in str(cmd) for cmd in desk.cdp)
            desk.mgr.click.assert_not_awaited()
            desk.mgr.eval_js.assert_not_awaited()

    asyncio.run(run())


@pytest.mark.parametrize("state", [
    {"title": "Just a moment..."}, {"text_excerpt": "Verify you are human"},
    {"challenge_iframes": [{"src": "https://hcaptcha.com/frame"}]},
    {"url": "https://www.google.com/recaptcha/api2/anchor"},
    {"elements": [{"class": "arkose-funcaptcha"}]}, {"title": "请完成滑块验证"},
    {"challenge_markers": ["slider-verify"]}, {"title": "请完成人机验证"},
])
def test_challenge_markers(state):
    assert ai.detect_challenge_gate(state)


def test_healer_uses_real_candidates_and_honors_confidence_and_opt_out(desk):
    async def run():
        match = {"index": 1, "confidence": 0.65}
        async with desk.open(match, {**match, "confidence": 0.64},
                             {**match, "selector": "#made-up"}, {"index": 99, "confidence": 1}) as client:
            desk.mgr.get_running.return_value = desk.running
            result = await client.post("/ai/heal-selector", json={"profile_id": PROFILE, "failed_step": FAILED})
            assert result.status == 200 and (await result.json())["selector"] == "#continue"
            assert desk.cdp
            candidates = desk.page["elements"]
            for _ in range(3):
                assert await ai.try_self_heal_selector(desk.mgr, PROFILE, FAILED, candidates=candidates) is None
            assert len(desk.requests) == 4
            assert await ai.try_self_heal_selector(desk.mgr, PROFILE, {"type": "wait"}) is None
            desk.mgr.settings.set("ai_self_heal_enabled", False)
            assert await ai.try_self_heal_selector(desk.mgr, PROFILE, FAILED) is None
            desk.mgr.settings.update(ai_self_heal_enabled=True, ai_api_key="")
            assert await ai.try_self_heal_selector(desk.mgr, PROFILE, FAILED) is None
            assert len(desk.requests) == 4

    asyncio.run(run())


def test_background_cancel_while_waiting_for_provider(desk):
    async def run():
        requested, release = asyncio.Event(), asyncio.Event()

        async def pause():
            requested.set()
            await release.wait()
            return {"action": "click", "selector": "#continue"}

        async with desk.open(pause) as client:
            try:
                result = await client.post(EXPLORE, json=GOAL)
                state = await result.json()
                assert result.status == 202 and state["status"] == "running"
                await asyncio.wait_for(requested.wait(), 5)
                assert (await (await client.get("/ai/status")).json())["active_explorations"] == 1
                path = f"{RUNS}/{state['id']}"
                cancelled = await asyncio.wait_for(client.post(path + "/cancel", json={}), 5)
                assert cancelled.status == 200
                assert (await (await client.get(path)).json())["status"] == "cancelled"
                assert (await (await client.get("/ai/status")).json())["active_explorations"] == 0
            finally:
                release.set()
        desk.mgr.click.assert_not_awaited()

    asyncio.run(run())
