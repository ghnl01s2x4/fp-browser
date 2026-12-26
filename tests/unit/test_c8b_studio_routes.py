"""Studio HTTP contracts against a disposable SQLite home; no real browsers."""

import asyncio
import sqlite3
import sys
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock, call

import pytest
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from fpbrowser import context as ctx
from fpbrowser.plugin_routes import DEFAULT_PLUGIN_MODULES
from fpbrowser.profile_tags import batch_update_profile_tags
from fpbrowser.routes_studio import RECORDER_KEY, RUNNER_KEY
from fpbrowser.routes_sync_rpa import DISABLE_SCHEDULER_KEY, RPA_STORE_KEY
from fpbrowser.rpa import RPAStore
from fpbrowser.server import create_app

TAGS = "/studio/profile-tags"
OPEN = "/studio/batch-open-url"
STATUS = "/studio/recorder/status"
START = "/studio/recorder/start"
STOP = "/studio/recorder/stop"
REPLAY = "/studio/fast-replay"
CANCEL = "/studio/runs/run-1/cancel"
POSTS = (TAGS, OPEN, START, STOP, REPLAY, CANCEL)
STEPS = [{"type": "wait", "ms": 1}]


@pytest.fixture
def app(tmp_fp_home):
    app = create_app(api_token="")
    app[DISABLE_SCHEDULER_KEY] = True
    mgr = ctx.get_manager(app)
    mgr.start = AsyncMock(side_effect=AssertionError("unexpected browser start"))
    mgr.get_running = Mock(return_value=None)
    mgr.open_tab_stealth = AsyncMock()
    return app


def test_studio_discovery_and_idle_status(app):
    assert "fpbrowser.routes_studio" in DEFAULT_PLUGIN_MODULES

    async def run():
        for path in (*POSTS, STATUS):
            method = "GET" if path == STATUS else "POST"
            match = await app.router.resolve(make_mocked_request(method, path, app=app))
            assert match.http_exception is None and match.route.method == method
        async with TestClient(TestServer(app)) as client:
            response = await client.get(STATUS)
            assert response.status == 200
            assert await response.json() == {
                "recording": False, "profile_id": None, "started_at": None,
                "target_url": None, "step_count": 0, "steps": [],
            }

    asyncio.run(run())


@pytest.mark.parametrize("path", POSTS)
def test_post_requires_json_object(app, path):
    async def run():
        async with TestClient(TestServer(app)) as client:
            for raw in (b"", b" \n", b"{", b"[]", b"null", b"false", b'"text"', b"1", b"\xff"):
                response = await client.post(path, data=raw, headers={"Content-Type": "application/json"})
                assert response.status == 400, (path, raw, await response.text())
                assert (await response.json())["error"]

    asyncio.run(run())


def test_atomic_tags_preserve_order_and_unchanged_timestamp(app):
    store = ctx.get_manager(app).store
    store.create(profile_id="p1", tags=["keep", "QA", "qa", "蓝"])
    store.create(profile_id="p2", tags=["first", "old", "keep", "QA"])
    with store.storage.write_transaction() as conn:
        conn.execute("UPDATE profiles SET updated_at = 'before'")

    async def run():
        async with TestClient(TestServer(app)) as client:
            response = await client.post(TAGS, json={
                "profile_ids": ["p2", "p1"], "add": [" QA ", "qa", "蓝", "qa"], "remove": [" old "],
                "expected": {"p2": ["first", "old", "keep", "QA"]},
            })
            assert response.status == 200
            assert await response.json() == {
                "ok": True, "changed": 1, "unchanged": 1,
                "items": [
                    {"id": "p2", "tags": ["first", "keep", "QA", "qa", "蓝"]},
                    {"id": "p1", "tags": ["keep", "QA", "qa", "蓝"]},
                ],
            }
            assert store.get("p1").updated_at == "before"
            assert store.get("p2").updated_at != "before"
            assert store.get("p2").tags == ["first", "keep", "QA", "qa", "蓝"]
            audit = app[ctx.AUDIT_KEY].list(action="profile.batch_tags")
            assert len(audit) == 1 and audit[0]["detail"] == {"changed": 1, "unchanged": 1}
            response = await client.post(TAGS, json={
                "items": [{"id": "p1", "expected": ["keep", "QA", "qa", "蓝"]}], "remove": ["qa"],
            })
            assert response.status == 200
            assert store.get("p1").tags == ["keep", "QA", "蓝"]

    asyncio.run(run())


def test_tag_conflict_missing_or_recycled_rolls_back_batch(app):
    store = ctx.get_manager(app).store
    store.create(profile_id="one", tags=["old"])
    store.create(profile_id="two", tags=["a", "b"])
    store.create(profile_id="recycled", tags=[])
    store.soft_delete("recycled")

    async def run():
        async with TestClient(TestServer(app)) as client:
            response = await client.post(TAGS, json={
                "items": [{"id": "one", "expected": ["old"]}, {"id": "two", "expected": ["b", "a"]}],
                "remove": ["old"], "add": ["new"],
            })
            assert response.status == 409
            assert await response.json() == {"error": "标签已变化，请刷新后重试", "code": "tags_changed"}
            assert store.get("one").tags == ["old"] and store.get("two").tags == ["a", "b"]
            for pid in ("missing", "recycled"):
                response = await client.post(TAGS, json={"profile_ids": ["one", pid], "add": ["new"]})
                assert response.status == 404
                assert await response.json() == {"error": f"Profile {pid} not found"}
                assert store.get("one").tags == ["old"]
            assert not app[ctx.AUDIT_KEY].count(action="profile.batch_tags")

    asyncio.run(run())


def test_sql_failure_on_second_write_undoes_first(profile_store):
    for pid in ("one", "two"):
        profile_store.create(profile_id=pid, tags=["old"])
    with profile_store.storage.write_transaction() as conn:
        conn.execute("""
            CREATE TRIGGER stop_second BEFORE UPDATE OF tags_json ON profiles
            WHEN OLD.id = 'two' BEGIN SELECT RAISE(ABORT, 'second write failed'); END
        """)
    with pytest.raises(sqlite3.IntegrityError, match="second write failed"):
        batch_update_profile_tags(profile_store.storage, profile_ids=["one", "two"], add=["new"])
    assert [profile_store.get(pid).tags for pid in ("one", "two")] == [["old"], ["old"]]


def test_tag_input_validation(app):
    store = ctx.get_manager(app).store
    store.create(profile_id="p")
    valid = {"profile_ids": ["p"], "add": ["new"]}
    invalid = [
        {"add": []}, {"add": "x"}, {"add": [1]}, {"add": ["x"] * 21},
        {"remove": None}, {"remove": [" new "]}, {"expected": []},
        {"expected": {"other": []}}, {"expected": {"p": [1]}}, {"expected": {"p": "x"}},
        {"items": []}, {"profile_ids": [1]}, {"profile_ids": "p"}, {"profile_ids": []},
        {"profile_ids": ["p", "p"]}, {"profile_ids": ["../p"]},
        {"profile_ids": [f"p{i}" for i in range(201)]},
    ]
    invalid.extend({"add": [tag]} for tag in ("", "  ", "a,b", "a\x00b", "a\t", "\nb", "a" * 41))

    async def run():
        async with TestClient(TestServer(app)) as client:
            for changes in invalid:
                response = await client.post(TAGS, json={**valid, **changes})
                assert response.status == 400 and (await response.json())["error"], changes
            for items in (None, ["p"], [{}], [{"id": []}], [{"id": "p", "expected": None}]):
                response = await client.post(TAGS, json={"items": items, "add": ["a"]})
                assert response.status == 400
            assert store.get("p").tags == []

    asyncio.run(run())


def test_batch_open_limits_concurrency_and_isolates_failures(app):
    mgr = ctx.get_manager(app)
    mgr.get_running.side_effect = lambda pid: None if pid == "stopped" else object()
    url = "https://example.invalid/page"
    ids = [f"p{i}" for i in range(20)]
    active = peak = 0

    async def open_one(pid, target):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        if pid == "failed":
            raise RuntimeError("tab closed")

    mgr.open_tab_stealth.side_effect = open_one

    async def run():
        async with TestClient(TestServer(app)) as client:
            for bad in ("javascript:alert(1)", "file:///local", "http://", "", None, url + "x" * 2048):
                assert (await client.post(OPEN, json={"profile_ids": ids, "url": bad})).status == 400
            for bad in ([], ["../p"], [None], [f"p{i}" for i in range(201)]):
                assert (await client.post(OPEN, json={"profile_ids": bad, "url": url})).status == 400
            mgr.open_tab_stealth.assert_not_awaited()
            response = await client.post(OPEN, json={"profile_ids": [*ids, "stopped", "failed"], "url": url})
            assert response.status == 200
            assert await response.json() == {
                "ok": True, "opened_count": len(ids), "opened": ids, "skipped_stopped": ["stopped"],
                "failed": [{"profile_id": "failed", "error": "tab closed"}],
            }
            assert peak == 16
            assert mgr.open_tab_stealth.await_args_list == [call(pid, url) for pid in [*ids, "failed"]]
            mgr.start.assert_not_awaited()

    asyncio.run(run())


def test_recorder_auto_start_status_and_persistent_save(app):
    mgr = ctx.get_manager(app)
    profile = mgr.store.create("Demo", profile_id="p", account_user="fixture", site_url="https://example.invalid")
    rb = SimpleNamespace(cdp_url="http://127.0.0.1:1")
    mgr.start = AsyncMock(side_effect=lambda pid: setattr(mgr.get_running, "return_value", rb))
    recorder = app[RECORDER_KEY] = Mock()
    recorder.start_recording = AsyncMock(return_value={"recording": True})
    recorder.status.return_value = {"recording": True, "step_count": 1}
    recorder.stop_recording = AsyncMock(return_value={"recording": False, "steps": STEPS})

    async def run():
        async with TestClient(TestServer(app)) as client:
            assert (await client.post(START, json={"profile_id": "missing"})).status == 404
            for bad in ({"profile_id": "../p"}, {"auto_start": False}, {"parameterize": 1}, {"auto_start": "true"}):
                assert (await client.post(START, json={"profile_id": "p", **bad})).status == 400
            mgr.start.assert_not_awaited()
            response = await client.post(START, json={"profile_id": "p"})
            assert response.status == 200 and await response.json() == {"ok": True, "recording": True}
            mgr.start.assert_awaited_once_with("p")
            recorder.start_recording.assert_awaited_once_with(
                rb.cdp_url, profile_id="p", parameterize=True,
                profile_meta={"id": "p", "name": "Demo", "account_user": "fixture", "site_url": profile.site_url},
            )
            assert await (await client.get(STATUS)).json() == recorder.status.return_value
            assert (await client.post(STOP, json={"save_workflow": 1})).status == 400
            recorder.stop_recording.assert_not_awaited()
            response = await client.post(STOP, json={"save_workflow": True, "name": "Test", "description": "demo"})
            assert response.status == 200
            workflow = (await response.json())["workflow"]
            assert workflow["name"] == "Test" and workflow["description"] == "demo" and workflow["steps"] == STEPS
            assert RPAStore(storage=mgr.store.storage).get_workflow(workflow["id"]) == workflow
            assert await (await client.get("/rpa/workflows/" + workflow["id"])).json() == workflow
            recorder.status.return_value = {"recording": False}
        recorder.stop_recording.assert_awaited_once_with()

    asyncio.run(run())


def test_fast_replay_validation_wait_cancel_and_shutdown(app):
    recorder = app[RECORDER_KEY] = Mock()
    recorder.status.return_value = {"recording": True}
    recorder.stop_recording = AsyncMock()
    runner = app[RUNNER_KEY] = AsyncMock()
    runner.start_fast_run.return_value = {"id": "run-1"}
    runner.cancel_run.return_value = {"id": "run-1", "status": "cancelled"}
    base = {"profile_ids": ["p"], "workflow_id": "wf-1"}

    async def run():
        async with TestClient(TestServer(app)) as client:
            for changes in (
                {"profile_ids": []}, {"profile_ids": "p"}, {"profile_ids": ["../p"]}, {"profile_ids": [1]},
                {"workflow_id": None}, {"workflow_id": 1}, {"workflow_id": None, "steps": []},
                {"steps": {}}, {"steps": [1]}, {"concurrency": 0}, {"concurrency": 31},
                {"concurrency": True}, {"concurrency": "8"}, {"auto_start": 1}, {"auto_stop": "true"},
                {"wait": None}, {"variables": []}, {"name": {}},
            ):
                response = await client.post(REPLAY, json={**base, **changes})
                assert response.status == 400 and (await response.json())["error"], changes
            runner.start_fast_run.assert_not_awaited()
            response = await client.post(REPLAY, json=base)
            assert response.status == 202 and await response.json() == {"ok": True, "run": {"id": "run-1"}}
            runner.start_fast_run.assert_awaited_once_with(
                **base, steps=None, name=None, concurrency=8, auto_start=False, auto_stop=False,
                variables=None, wait=False,
            )
            inline = dict(profile_ids=["p"], steps=STEPS, name="Preview", concurrency=30, auto_start=True,
                          auto_stop=True, variables={"label": "fixture"}, wait=True)
            response = await client.post(REPLAY, json=inline)
            assert response.status == 200 and (await response.json())["run"]["id"] == "run-1"
            runner.start_fast_run.assert_awaited_with(**inline, workflow_id=None)
            response = await client.post(CANCEL, json={})
            assert response.status == 200 and await response.json() == {"ok": True, "run": runner.cancel_run.return_value}
            runner.cancel_run.assert_awaited_once_with("run-1")
        recorder.stop_recording.assert_awaited_once_with()
        runner.shutdown.assert_awaited_once_with()

    asyncio.run(run())


def test_missing_engine_returns_503_without_starting_a_browser(app, monkeypatch):
    monkeypatch.setitem(sys.modules, "fpbrowser.workflow_recorder", None)
    mgr = ctx.get_manager(app)
    mgr.store.create(profile_id="p")

    async def run():
        async with TestClient(TestServer(app)) as client:
            for path, body in ((START, {"profile_id": "p"}), (STOP, {}), (CANCEL, {}),
                               (REPLAY, {"steps": STEPS, "profile_ids": ["p"]})):
                response = await client.post(path, json=body)
                assert response.status == 503 and await response.json() == {"error": "示教引擎模块未就绪"}
            mgr.start.assert_not_awaited()

    asyncio.run(run())


def test_lazy_services_are_reused_with_the_injected_rpa_store(app, monkeypatch):
    mgr = ctx.get_manager(app)
    mgr.store.create(profile_id="p")
    mgr.get_running.return_value = SimpleNamespace(cdp_url="http://127.0.0.1:1")
    store = app[RPA_STORE_KEY] = RPAStore(storage=mgr.store.storage)
    recorder = Mock(start_recording=AsyncMock(return_value={}), stop_recording=AsyncMock(return_value={"steps": []}))
    recorder.status.return_value = {"recording": False}
    runner = AsyncMock()
    runner.start_fast_run.return_value = runner.cancel_run.return_value = {"id": "run-1"}
    module = SimpleNamespace(WorkflowMacroRecorder=Mock(return_value=recorder),
                             FastCDPWorkflowRunner=Mock(return_value=runner))
    monkeypatch.setitem(sys.modules, "fpbrowser.workflow_recorder", module)

    async def run():
        async with TestClient(TestServer(app)) as client:
            assert (await client.get(STATUS)).status == 200
            module.WorkflowMacroRecorder.assert_not_called()
            assert (await client.post(START, json={"profile_id": "p", "parameterize": False})).status == 200
            assert recorder.start_recording.await_args.kwargs["parameterize"] is False
            assert "workflow" not in await (await client.post(STOP, json={"save_workflow": True})).json()
            assert (await client.post(REPLAY, json={"steps": STEPS, "profile_ids": ["p"]})).status == 202
            assert (await client.post(CANCEL, json={})).status == 200
        module.WorkflowMacroRecorder.assert_called_once_with()
        module.FastCDPWorkflowRunner.assert_called_once_with(mgr, store)
        runner.shutdown.assert_awaited_once_with()

    asyncio.run(run())
