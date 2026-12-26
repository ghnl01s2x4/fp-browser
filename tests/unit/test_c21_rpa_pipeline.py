"""Offline unit tests for the C21 RPA Batch Onboarding Pipeline & Retry/Export endpoints."""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

from fpbrowser.manager import BrowserManager
from fpbrowser.routes_sync_rpa import DISABLE_SCHEDULER_KEY
from fpbrowser.server import create_app


def test_batch_signup_prepare_compile_run_retry_and_export(tmp_fp_home):
    mgr = BrowserManager()
    clean_px_1 = mgr.proxies.create(name="Clean1", proxy_type="socks5", host="198.51.100.11", port=1080)
    clean_px_2 = mgr.proxies.create(name="Clean2", proxy_type="socks5", host="198.51.100.12", port=1080)
    bad_px = mgr.proxies.create(name="Flagged", proxy_type="socks5", host="198.51.100.99", port=1080)
    mgr.settings.set("proxy_purity_map", {
        clean_px_1.id: {"tier": "clean_isp", "ip": "198.51.100.11", "country": "Germany"},
        clean_px_2.id: {"tier": "clean_isp", "ip": "198.51.100.12", "country": "France"},
        bad_px.id: {"tier": "flagged_proxy", "ip": "198.51.100.99", "country": "United States"},
    })

    typed_records: dict[str, list[tuple[str, str]]] = {}
    running_state: set[str] = set()
    fail_second = True

    async def fake_start(pid, **kwargs):
        running_state.add(pid)
        return {"profile_id": pid, "silent": kwargs.get("silent", True)}

    async def fake_stop(pid):
        running_state.discard(pid)
        return True

    async def fake_goto(pid, url, **kwargs):
        return {"url": url, "status": 200}

    async def fake_type(pid, text, *, selector=None, **kwargs):
        typed_records.setdefault(pid, []).append((selector or "", text))
        return {"typed_into": selector, "chars": len(text)}

    async def fake_click(pid, *, selector=None, **kwargs):
        if fail_second and pid == p2.id and selector == "#submit":
            raise RuntimeError("transient upstream reset")
        return {"clicked": selector}

    async def fake_eval(pid, expr):
        if "Welcome" in expr or "innerText" in expr:
            return "Welcome onboard!"
        return True

    mgr.get_running = lambda pid: SimpleNamespace(cdp_port=19500) if pid in running_state else None
    mgr.start = AsyncMock(side_effect=fake_start)
    mgr.stop = AsyncMock(side_effect=fake_stop)
    mgr.goto = AsyncMock(side_effect=fake_goto)
    mgr.type_text = AsyncMock(side_effect=fake_type)
    mgr.click = AsyncMock(side_effect=fake_click)
    mgr.eval_js = AsyncMock(side_effect=fake_eval)

    async def inbox(_request):
        return web.json_response({"messages": [{"subject": "Code", "text": "Your verification code is 739184"}]})

    inbox_app = web.Application()
    inbox_app.router.add_get("/mail", inbox)

    async def run():
        nonlocal fail_second, p1, p2
        async with TestServer(inbox_app) as mail_srv:
            mail_url = str(mail_srv.make_url("/mail"))
            p1 = mgr.store.create(
                name="Acct-A",
                account_user="alice_demo@example.test",
                proxy_id=bad_px.id,
                email_api_url=mail_url,
                geoip=False,
            )
            p2 = mgr.store.create(
                name="Acct-B",
                account_user="bob_demo@example.test",
                proxy_id="",
                email_api_url=mail_url,
                geoip=False,
            )

            app = create_app(manager=mgr, api_token="")
            app[DISABLE_SCHEDULER_KEY] = True
            async with TestClient(TestServer(app)) as client:
                presets_res = await client.get("/rpa/batch-signup/presets")
                assert presets_res.status == 200
                presets = (await presets_res.json())["presets"]
                assert {p["flow_mode"] for p in presets} == {"otp", "link", "direct"}

                # Dry-run prepare first
                dry = await (await client.post("/rpa/batch-signup/prepare", json={
                    "profile_ids": [p1.id, p2.id],
                    "apply": False,
                })).json()
                assert dry["summary"]["risky_or_missing_proxy_count"] == 2
                assert dry["summary"]["missing_password_count"] == 2

                # Apply prepare: binds clean proxies & generates strong DPAPI passwords
                prepped = await (await client.post("/rpa/batch-signup/prepare", json={
                    "profile_ids": [p1.id, p2.id],
                    "apply": True,
                    "max_per_ip": 1,
                })).json()
                assert prepped["summary"]["proxies_bound_count"] == 2
                assert prepped["summary"]["passwords_generated_count"] == 2
                assert prepped["summary"]["clean_proxy_count"] == 2
                assert {mgr.store.get(p1.id).proxy_id, mgr.store.get(p2.id).proxy_id} == {clean_px_1.id, clean_px_2.id}
                assert len(mgr.store.get(p1.id).account_pass) >= 12

                # Compile & run OTP pipeline
                comp = await client.post("/rpa/batch-signup/compile", json={
                    "name": "Demo Signup",
                    "signup_url": "https://app.example.test/register",
                    "flow_mode": "otp",
                    "username_selector": "#user",
                    "email_selector": "#email",
                    "password_selector": "#pass",
                    "send_code_selector": "#send",
                    "otp_selector": "#otp",
                    "submit_selector": "#submit",
                    "success_text": "Welcome",
                    "_allow_loopback_email": True,
                    "run_now": True,
                    "wait": True,
                    "auto_stop": True,
                    "profile_ids": [p1.id, p2.id],
                })
                assert comp.status == 200
                comp_data = await comp.json()
                first_run = comp_data["run"]
                assert first_run["status"] == "partial"
                assert first_run["results"][p1.id]["status"] == "succeeded"
                assert first_run["results"][p2.id]["status"] == "failed"
                # auto_stop closed auto-started browsers
                assert not running_state
                assert ("#otp", "739184") in typed_records[p1.id]
                assert ("#email", "alice_demo@example.test") in typed_records[p1.id]

                # Retry ONLY failed profile p2 with clean proxy swap & seed rotation
                old_seed = mgr.store.get(p2.id).seed
                fail_second = False
                retried = await client.post(f"/rpa/runs/{first_run['id']}/retry-failed", json={
                    "swap_clean_proxy": True,
                    "rotate_fingerprint": True,
                    "wait": True,
                })
                assert retried.status == 200
                retry_data = await retried.json()
                assert retry_data["failed_profile_ids"] == [p2.id]
                assert retry_data["run"]["status"] == "succeeded"
                assert mgr.store.get(p2.id).seed != old_seed

                # Export accounts ledger (masked by default, plain when authorized)
                masked_json = await (await client.get(
                    f"/rpa/batch-signup/export-accounts?format=json&run_id={retry_data['run']['id']}&only_succeeded=1"
                )).json()
                assert masked_json["count"] == 1
                assert masked_json["accounts"][0]["account_pass"] == "[saved]"

                csv_resp = await client.post("/rpa/batch-signup/export-accounts", json={
                    "profile_ids": [p1.id, p2.id],
                    "include_passwords": True,
                    "format": "csv",
                })
                assert csv_resp.status == 200
                csv_text = await csv_resp.text()
                assert "alice_demo@example.test" in csv_text
                assert mgr.store.get(p1.id).account_pass in csv_text

    p1 = p2 = None
    asyncio.run(run())
