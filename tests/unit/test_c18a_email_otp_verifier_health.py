"""Offline checks for C18A. Only disposable databases, local HTTP and fake pages."""

import asyncio
import csv
import io
import json
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser import context as ctx, workflow_recorder as studio
from fpbrowser.compat_bitbrowser import get_port_mirror
from fpbrowser.email_code import resolve_profile_email_api_url, validate_email_api_url
from fpbrowser.profiles import ProfileStore
from fpbrowser.routes_sync_rpa import DISABLE_SCHEDULER_KEY
from fpbrowser.rpa import RPAEngine, RPAStore, render_template, validate_steps
from fpbrowser.server import create_app
from fpbrowser.settings import DEFAULT_SETTINGS, SettingsStore, mask_api_key
from fpbrowser.vault import decrypt_secret


ENDPOINT = "https://mail.example.invalid/inbox?key=test-only"
PROVIDER_KEY = "demo-provider-value"


def _app():
    app = create_app(api_token="")
    app[DISABLE_SCHEDULER_KEY] = True
    return app


def test_profile_upgrade_and_vault_roundtrip(profile_store, settings_store):
    original = profile_store.create(name="Before", notes="unchanged")
    with profile_store.storage.write_transaction() as db:
        for column in ("email_api_url", "health_status", "health_note", "last_automated_at"):
            db.execute(f"ALTER TABLE profiles DROP COLUMN {column}")
    store = ProfileStore()
    old = store.get(original.id)
    assert old.notes == "unchanged"
    assert (old.email_api_url, old.health_status, old.health_note, old.last_automated_at) == (
        "", "healthy", "", None,
    )
    store.update(old.id, email_api_url=ENDPOINT)
    store.update(old.id, name="After")
    assert store.get(old.id).email_api_url == ENDPOINT
    assert ENDPOINT not in repr(store.get(old.id))
    assert "email_api_url" not in store.get(old.id).to_dict()
    assert settings_store.get_all() == DEFAULT_SETTINGS
    settings_store.update(ai_api_key=PROVIDER_KEY, ai_api_base=" https://example.invalid ", ai_model=" m ")
    assert SettingsStore().get("ai_api_key") == settings_store.get_all()["ai_api_key"] == PROVIDER_KEY
    assert settings_store.get("ai_api_base") == "https://example.invalid"
    assert settings_store.get("ai_model") == "m"
    with store.storage.read_connection() as db:
        url = db.execute("SELECT email_api_url FROM profiles WHERE id=?", (old.id,)).fetchone()[0]
        key = json.loads(db.execute("SELECT value_json FROM settings WHERE key='ai_api_key'").fetchone()[0])
    for encrypted, plain in ((url, ENDPOINT), (key, PROVIDER_KEY)):
        assert encrypted.startswith("dpapi:" if sys.platform == "win32" else "plain:")
        assert plain not in encrypted and decrypt_secret(encrypted) == plain
    for raw in ("plain:provider-value", "dpapi:provider-value", "\0literal"):
        settings_store.update(ai_api_key=raw)
        assert settings_store.get("ai_api_key") == raw
    store.update(old.id, email_api_url="")
    assert store.get(old.id).email_api_url == ""


def test_json_migration_and_health_updates(tmp_fp_home):
    data = {
        "legacy": {"name": "Existing", "notes": "keep"},
        "newer": {
            "name": "Newer", "health_status": "cooldown", "health_note": "pause",
            "email_api_url": ENDPOINT, "last_automated_at": "2025-06-02T01:02:03Z",
        },
    }
    (tmp_fp_home / "data" / "profiles.json").write_text(json.dumps(data), encoding="utf-8")
    store = ProfileStore()
    assert store.get("legacy").health_status == "healthy"
    p = store.get("newer")
    assert p.email_api_url == ENDPOINT and p.health_note == "pause"
    assert p.last_automated_at == data["newer"]["last_automated_at"]
    assert store.count(health_status="cooldown", search="Newer") == 1
    with store.storage.read_connection() as db:
        assert ENDPOINT not in db.execute("SELECT email_api_url FROM profiles WHERE id='newer'").fetchone()[0]
    with pytest.raises(ValueError):
        store.create(name="invalid", health_status="bad")
    with pytest.raises(ValueError):
        store.update("newer", health_status=None)
    with pytest.raises(ValueError):
        store.batch_set_health(["legacy"], "bad")
    store.soft_delete("newer")
    ids = ["legacy", "newer", *[f"missing-{i}" for i in range(1000)], "legacy"]
    assert store.batch_set_health(ids, "restricted", "review") == 1
    assert store.get("newer", include_deleted=True).health_status == "cooldown"
    assert [p.id for p in store.list(health_status="restricted")] == ["legacy"]


def test_settings_http_mask_preserve_clear_and_conflict(tmp_fp_home, monkeypatch):
    async def run():
        app = _app()
        settings = ctx.get_settings(app)
        assert mask_api_key("") == "" and mask_api_key("12345678") == "••••••••"
        async with TestClient(TestServer(app)) as client:
            first = await client.patch("/settings", json={"ai_api_key": PROVIDER_KEY})
            assert first.status == 200 and PROVIDER_KEY not in await first.text()
            visible = (await (await client.get("/settings")).json())["settings"]
            assert visible["ai_api_key"] == "••••alue" and visible["ai_api_key_configured"] is True
            patch = {"ai_api_key": visible["ai_api_key"], "ai_api_key_configured": False, "ai_model": " v2 "}
            saved = await client.patch("/settings", json=patch)
            assert saved.status == 200 and PROVIDER_KEY not in await saved.text()
            assert settings.get("ai_api_key") == PROVIDER_KEY and settings.get("ai_model") == "v2"
            assert "ai_api_key_configured" not in settings.get_all()
            monkeypatch.setattr(get_port_mirror(app), "toggle", AsyncMock(side_effect=OSError("busy")))
            conflict = await client.patch("/settings", json={"bitbrowser_compat_port": 54346})
            assert conflict.status == 409 and PROVIDER_KEY not in await conflict.text()
            for invalid in (True, -1, 60001, 1.5, "2000", None):
                assert (await client.patch("/settings", json={"same_ip_stagger_ms": invalid})).status == 400
            for valid in (0, 60000):
                assert (await client.patch("/settings", json={"same_ip_stagger_ms": valid})).status == 200
            for key in ("ai_api_key", "ai_api_base", "ai_model", "ai_self_heal_enabled"):
                assert (await client.patch("/settings", json={key: []})).status == 400
            cleared = await client.patch("/settings", json={"ai_api_key": "", "ai_self_heal_enabled": "off"})
            assert not (await cleared.json())["settings"]["ai_api_key_configured"]
            assert settings.get("ai_api_key") == "" and settings.get("ai_self_heal_enabled") is False

    asyncio.run(run())


@pytest.mark.parametrize("host", [
    "localhost.", "127.0.0.7", "0.0.0.0", "169.254.1.2", "[::]", "[::1]", "[::ffff:127.0.0.1]", "[fe80::1]",
])
def test_mailbox_url_literal_guard(host):
    url = f"http://{host}:9001/"
    with pytest.raises(ValueError, match="loopback or link-local"):
        validate_email_api_url(url)
    assert validate_email_api_url(url, allow_loopback=True) == url


def test_explicit_endpoint_only():
    profile = SimpleNamespace(notes=ENDPOINT, site_url=ENDPOINT, startup_urls=[ENDPOINT])
    assert resolve_profile_email_api_url(profile) == ""
    profile.email_api_url = f" {ENDPOINT} "
    assert resolve_profile_email_api_url(profile, " ") == ENDPOINT
    assert resolve_profile_email_api_url(profile, "https://override.invalid") == "https://override.invalid"
    assert validate_email_api_url(ENDPOINT) == ENDPOINT
    for url in ("", "file:///local", "https://", "https://user@host", "http://127.1", "http://host:99999",
                "http://0x7f000001", "https://bad name", "http://2130706433"):
        with pytest.raises(ValueError):
            validate_email_api_url(url)


def test_http_health_validation_and_sparse_index(tmp_fp_home):
    async def run():
        app = _app()
        store = ctx.get_manager(app).store
        other = store.create(name="Unrelated")
        async with TestClient(TestServer(app)) as client:
            created = await client.post("/profiles", json={"name": "A", "email_api_url": ENDPOINT})
            assert created.status == 201 and ENDPOINT not in await created.text()
            pid = (await created.json())["id"]
            for bad in ({"health_status": "bad"}, {"health_note": False}, {"email_api_url": []},
                        {"email_api_url": "http://localhost/"}, {"health_status": None}):
                assert (await client.patch(f"/profiles/{pid}", json=bad)).status == 400
            for bad in ({}, {"ids": [pid]}, {"ids": [pid], "health_status": "healthy", "health_note": 1}):
                assert (await client.post("/profiles/batch/health", json=bad)).status == 400
            batch = {"ids": [pid, pid, "absent"], "health_status": "needs_login", "health_note": "review"}
            updated = await client.post("/profiles/batch/health", json=batch)
            assert updated.status == 200 and (await updated.json())["updated"] == 1
            response = await client.get("/profiles?health=needs_login&include_index=1")
            assert ENDPOINT not in await response.text()
            result = await response.json()
            assert result["total"] == 1 and result["profiles"][0]["id"] == pid
            assert result["profiles"][0]["health_note"] == "review"
            assert result["profiles"][0]["last_automated_at"] is None
            index = {row["id"]: row for row in result["index"]}
            assert index[pid]["health_status"] == "needs_login" and index[pid]["has_email_api"]
            assert not index[other.id]["has_email_api"]
            assert not {"email_api_url", "health_note", "last_automated_at"}.intersection(index[pid])
            assert (await client.get("/profiles?health=bad")).status == 400

    asyncio.run(run())


def test_assert_validation_and_variable_aliases():
    assert render_template("{{item}}/{{var.item}}", {"item": "ok"}) == "ok/ok"
    assert render_template("{{var.item}}", {"item": 1, "var": {"item": 2}}) == "2"
    for fields in ({}, {"kind": "custom"}, {"kind": "text_contains", "expected": 3},
                   {"kind": "url_contains", "value": " "}, {"kind": "selector_exists"},
                   {"kind": "selector_not_exists", "selector": False}, {"kind": "extracted_nonempty"}):
        with pytest.raises(ValueError):
            validate_steps([{"type": "assert", **fields}])


@pytest.fixture(params=["rpa", "fast"])
def runner(request, monkeypatch, profile_store):
    """Use the real per-profile runner and store with an offline page adapter."""
    pid = profile_store.create(name="Reports", health_status="needs_review").id
    runs = RPAStore(storage=profile_store.storage, seed_templates=False)
    manager = SimpleNamespace(store=profile_store, settings={}, get_running=lambda _: {"cdp_port": 9000})
    attempts = []

    async def evaluate(expr):
        if "location.href" in expr:
            return "https://example.invalid/finished"
        if "document.body" in expr:
            return "Report saved"
        if studio._FIND_JS in expr:
            await perform("#broken" if "#broken" in expr else "#fixed")
            return {"x": 2, "y": 3}
        if "Boolean(document.querySelector" in expr:
            return "#done" in expr
        if "document.querySelector" in expr:
            if "#denied" in expr:
                raise RuntimeError("401 Unauthorized")
            return "Report" if "#title" in expr else None

    async def perform(selector):
        attempts.append(selector)
        if selector == "#broken":
            raise RuntimeError("selector not found")

    async def action(_pid, *args, selector, **kwargs):
        await perform(selector)

    manager.eval_js = lambda _pid, expr: evaluate(expr)
    manager.click = manager.type_text = action
    page = SimpleNamespace(connect=AsyncMock(), close=AsyncMock(), send=AsyncMock(), evaluate=evaluate)
    monkeypatch.setattr(studio, "_page_target", AsyncMock(return_value=("ws://localhost", "")))
    monkeypatch.setattr(studio, "_Page", lambda _: page)

    async def execute(steps):
        wf = runs.create_workflow("Verify", steps)
        if request.param == "fast":
            engine = studio.FastCDPWorkflowRunner(manager, runs)
            run = await engine.start_fast_run(workflow_id=wf["id"], profile_ids=[pid], wait=True)
        else:
            run = await RPAEngine(manager, runs).start_run(wf["id"], [pid], wait=True)
        assert run == runs.get_run(run["id"])
        return run["results"][pid]

    return SimpleNamespace(execute=execute, manager=manager, attempts=attempts, profile=lambda: profile_store.get(pid))


def test_verified_outcome_and_health(runner):
    result = asyncio.run(runner.execute([
        {"type": "extract", "selector": "#title", "save_as": "title"},
        {"type": "assert", "kind": "extracted_nonempty", "key": "title"},
        {"type": "assert", "kind": "text_contains", "expected": "{{var.title}} saved"},
        {"type": "assert", "kind": "url_contains", "value": "/finished"},
        {"type": "assert", "kind": "selector_exists", "selector": "#done"},
        {"type": "assert", "kind": "selector_not_exists", "selector": "#pending"},
    ]))
    assert result["status"] == "succeeded" and result["verification_status"] == "verified"
    assert result["assertions_passed"] == 5 and result["ignored_errors"] == 0
    assert runner.profile().health_status == "healthy" and runner.profile().last_automated_at


def test_ignored_failure_is_not_verification(runner):
    result = asyncio.run(runner.execute([
        {"type": "click", "selector": "#broken", "on_error": "continue"},
        {"type": "assert", "kind": "text_contains", "value": "saved"},
    ]))
    assert result["status"] == "succeeded" and result["verification_status"] == "needs_review"
    assert result["ignored_errors"] == result["assertions_passed"] == 1
    assert runner.profile().health_status == "needs_review" and runner.profile().last_automated_at


def test_failure_precedence_and_needs_login(runner):
    result = asyncio.run(runner.execute([
        {"type": "assert", "kind": "extracted_nonempty", "key": "missing", "on_error": "continue"},
        {"type": "assert", "kind": "text_contains", "value": "not present"},
    ]))
    assert result["status"] == result["verification_status"] == "failed"
    assert "text_contains" in result["error"] and "Report saved" not in result["error"]
    assert result["ignored_errors"] == 1 and result["assertions_passed"] == 0
    denied = asyncio.run(runner.execute([{"type": "extract", "selector": "#denied"}]))
    assert denied["verification_status"] == "failed" and runner.profile().health_status == "needs_login"
    asyncio.run(runner.execute([{"type": "wait", "ms": 1}]))
    assert runner.profile().health_status == "needs_login"


@pytest.mark.parametrize("action", ["click", "type"])
def test_selector_retry_once_without_input_values(runner, monkeypatch, action):
    heal = AsyncMock(return_value="#fixed")
    monkeypatch.setitem(sys.modules, "fpbrowser.ai_agent", SimpleNamespace(try_self_heal_selector=heal))
    step = {"type": action, "selector": "#broken", "text": "Report title"}
    assert asyncio.run(runner.execute([step]))["status"] == "failed"
    heal.assert_not_awaited()
    runner.manager.settings.update(ai_api_key=PROVIDER_KEY, ai_self_heal_enabled=True)
    assert asyncio.run(runner.execute([{**step, "sensitive": True}]))["status"] == "failed"
    heal.assert_not_awaited()
    runner.manager.settings["ai_self_heal_enabled"] = False
    assert asyncio.run(runner.execute([step]))["status"] == "failed"
    heal.assert_not_awaited()
    runner.manager.settings["ai_self_heal_enabled"] = True
    runner.attempts.clear()
    result = asyncio.run(runner.execute([step]))
    assert heal.await_count == 1 and "text" not in heal.await_args.args[-1]
    assert runner.attempts == ["#broken", "#fixed"]
    assert result["steps"][0]["healed_selector"] == "#fixed" and result["ignored_errors"] == 0
    assert result["status"] == "succeeded" and step["selector"] == "#broken"
    heal.return_value = "#broken"
    assert asyncio.run(runner.execute([step]))["status"] == "failed"
    assert runner.attempts == ["#broken", "#fixed", "#broken"]
    heal.return_value = "{{profile.name}}"
    assert asyncio.run(runner.execute([step]))["status"] == "failed"
    assert runner.attempts[-2:] == ["#broken", "#broken"]


def test_nested_outcomes_and_cancellation(profile_store):
    async def run():
        runs = RPAStore(storage=profile_store.storage)
        manager = SimpleNamespace(store=profile_store, eval_js=AsyncMock(return_value="OK"))
        engine = RPAEngine(manager, runs)
        pid = profile_store.create().id
        loop = runs.create_workflow("Loop", [{"type": "loop", "count": 3, "steps": [
            {"type": "assert", "kind": "text_contains", "expected": "OK"},
            {"type": "assert", "kind": "extracted_nonempty", "key": "absent", "on_error": "continue"},
        ]}])
        result = (await engine.start_run(loop["id"], [pid], wait=True))["results"][pid]
        assert result["ignored_errors"] == result["assertions_passed"] == 3
        assert result["verification_status"] == "needs_review"
        slow = runs.create_workflow("Wait", [{"type": "wait", "ms": 10000}])
        for method in ("rpa", "fast"):
            if method == "fast":
                runner = studio.FastCDPWorkflowRunner(manager, runs)
                started = await runner.start_fast_run(workflow_id=slow["id"], profile_ids=[pid])
            else:
                runner = engine
                started = await runner.start_run(slow["id"], [pid])
            final = await runner.cancel_run(started["id"])
            assert final["results"][pid]["verification_status"] == "cancelled"

    asyncio.run(run())


def test_run_export_csv_json_and_legacy(tmp_fp_home):
    async def run():
        app = _app()
        profiles = ctx.get_manager(app).store
        p = profiles.create(name="列表, A", account_user="demo@example.invalid")
        runs = RPAStore(storage=profiles.storage)
        run = runs.create_run(workflow_id="report", workflow_name="Report", profile_ids=[p.id, "missing"],
                              concurrency=1)
        runs.update_run(run["id"], status="succeeded", results={
            p.id: {"status": "succeeded", "verification_status": "needs_review", "ignored_errors": 1,
                   "assertions_passed": 2, "extracted": {"total": 12, "status": "custom", "account_pass": "hidden"}},
            "missing": {"status": "succeeded", "extracted": {"note": "=1+2", "info": {"api_key": "hidden"}}},
        })
        url = f"/rpa/runs/{run['id']}/export"
        async with TestClient(TestServer(app)) as client:
            report = await client.get(url + "?format=json")
            assert report.status == 200 and "hidden" not in await report.text()
            data = await report.json()
            assert data["run_id"] == run["id"] and data["summary"]["total"] == 2
            assert data["summary"]["needs_review"] == 1 and data["summary"]["unverified"] == 1
            first, second = data["rows"]
            assert first["seq_no"] == p.seq_no and first["account_user"] == p.account_user
            assert first["status"] == "succeeded" and first["extracted.status"] == "custom"
            assert first["total"] == 12 and first["note"] == ""
            assert second["note"] == "=1+2" and second["profile_name"] == ""
            for suffix in ("", "?format=csv"):
                response = await client.get(url + suffix)
                assert response.content_type == "text/csv" and response.charset == "utf-8"
                assert response.headers["Content-Disposition"] == f'attachment; filename="rpa_run_{run["id"]}.csv"'
                raw = await response.read()
                assert raw.startswith(bytes.fromhex("efbbbf")) and b"hidden" not in raw
                rows = list(csv.DictReader(io.StringIO(raw.decode("utf-8-sig"))))
                assert rows[0]["profile_name"] == p.name and rows[0]["ignored_errors"] == "1"
                assert rows[1]["note"] == "'=1+2" and rows[1]["total"] == ""
            assert (await client.get(url + "?format=xml")).status == 400
            assert (await client.get("/rpa/runs/not-found/export")).status == 404

    asyncio.run(run())


def test_email_payload_otp_link_extraction_and_same_ip_stagger():
    from aiohttp import web
    from fpbrowser.email_code import extract_code_or_link_from_payload, fetch_profile_email_code
    from fpbrowser.rpa import SameIPStaggerGate

    payload = {
        "data": [
            {
                "subject": "您的登录安全通知 (2026)",
                "from": "noreply@example.test",
                "html": "<div style='color:#3b82f6;width:1200px'>账号 13800138000@example.test，您的验证码为：849206，5分钟内有效。"
                        "<a href='https://example.test/auth/confirm?token=abc&amp;ok=1'>确认</a></div>",
            }
        ]
    }
    otp = extract_code_or_link_from_payload(payload, mode="otp", ignore_values=["13800138000", "13800138000@example.test"])
    assert otp is not None and otp["value"] == "849206"
    link = extract_code_or_link_from_payload(payload, mode="link")
    assert link is not None and link["value"] == "https://example.test/auth/confirm?token=abc&ok=1"

    async def run():
        inbox = web.Application()
        inbox.router.add_get("/mail", lambda _: web.json_response(payload))
        async with TestServer(inbox) as srv:
            prof = SimpleNamespace(
                account_user="13800138000@example.test",
                email_api_url=str(srv.make_url("/mail")),
            )
            res = await fetch_profile_email_code(prof, mode="otp", timeout_ms=2000, allow_loopback=True)
            assert res["ok"] is True and res["value"] == "849206"

        profs = {
            "a1": SimpleNamespace(proxy="socks5://192.0.2.9:1080", proxy_id=None, clash_node=None),
            "a2": SimpleNamespace(proxy="socks5://192.0.2.9:1080", proxy_id=None, clash_node=None),
            "b1": SimpleNamespace(proxy="socks5://192.0.2.10:1080", proxy_id=None, clash_node=None),
        }
        mgr = SimpleNamespace(
            settings=SimpleNamespace(get=lambda k, d=0: 160 if k == "same_ip_stagger_ms" else d),
            store=SimpleNamespace(get=profs.get),
            proxies=None,
        )
        gate = SameIPStaggerGate(mgr)
        stamps: dict[str, float] = {}

        async def hit(pid: str):
            await gate.wait_turn(pid)
            stamps[pid] = asyncio.get_running_loop().time()

        await asyncio.gather(hit("a1"), hit("a2"), hit("b1"))
        assert abs(stamps["a1"] - stamps["b1"]) < 0.08
        assert abs(stamps["a2"] - stamps["a1"]) >= 0.14

    asyncio.run(run())

