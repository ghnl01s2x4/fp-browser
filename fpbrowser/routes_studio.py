"""Studio recording, fast replay and selected-window operations."""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

from aiohttp import web

from . import context as ctx
from .profile_tags import TagConflictError, batch_update_profile_tags, validate_profile_ids
from .profiles import SAFE_ID_RE
from .routes_sync_rpa import RPA_STORE_KEY, _api_handler
from .rpa import RPAStore
from .server import _json_body, _record_api_audit

if TYPE_CHECKING:
    from .workflow_recorder import FastCDPWorkflowRunner, WorkflowMacroRecorder

logger = logging.getLogger(__name__)

RECORDER_KEY: web.AppKey[WorkflowMacroRecorder] = web.AppKey("studio_recorder")
RUNNER_KEY: web.AppKey[FastCDPWorkflowRunner] = web.AppKey("studio_runner")


@dataclass
class _Studio:
    """Lazy services live here so requests never mutate a frozen application."""

    recorder: WorkflowMacroRecorder | None = None
    runner: FastCDPWorkflowRunner | None = None
    store: RPAStore | None = None
    store_lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    tab_slots: asyncio.Semaphore = field(default_factory=lambda: asyncio.Semaphore(16))


_STUDIO_KEY = web.AppKey("studio", _Studio)


def _engine_types():
    try:
        from .workflow_recorder import FastCDPWorkflowRunner, WorkflowMacroRecorder
    except ImportError as exc:
        raise web.HTTPServiceUnavailable(
            text=json.dumps({"error": "示教引擎模块未就绪"}, ensure_ascii=False),
            content_type="application/json",
        ) from exc
    return WorkflowMacroRecorder, FastCDPWorkflowRunner


def _recorder(app: web.Application) -> WorkflowMacroRecorder:
    state = app[_STUDIO_KEY]
    if RECORDER_KEY in app:
        return app[RECORDER_KEY]
    if state.recorder is None:
        recorder_type, _ = _engine_types()
        state.recorder = recorder_type()
    return state.recorder


async def _store(app: web.Application) -> RPAStore:
    explicit = ctx.lookup(app, RPA_STORE_KEY, "rpa_store")
    if explicit is not None:
        return explicit
    state = app[_STUDIO_KEY]
    async with state.store_lock:
        if state.store is None:
            storage = ctx.get_manager(app).store.storage
            state.store = await asyncio.to_thread(RPAStore, storage=storage)
        return state.store


async def _runner(app: web.Application) -> FastCDPWorkflowRunner:
    if RUNNER_KEY in app:
        return app[RUNNER_KEY]
    state = app[_STUDIO_KEY]
    if state.runner is None:
        _, runner_type = _engine_types()
        store = await _store(app)
        # Another request may have initialized the runner while the store opened.
        if state.runner is None:
            state.runner = runner_type(ctx.get_manager(app), store)
    return state.runner


def _boolean(body: dict[str, Any], key: str, default: bool = False) -> bool:
    value = body.get(key, default)
    if not isinstance(value, bool):
        raise ValueError(f"{key} must be a boolean")
    return value


async def _command_body(request: web.Request) -> dict[str, Any]:
    # Stop and cancel have no required fields, but must receive an explicit object.
    body = await _json_body(request)
    if not body and not (await request.read()).strip():
        raise ValueError("Send a JSON object ({} for defaults)")
    return body


@_api_handler
async def handle_profile_tags(request: web.Request) -> web.Response:
    body = await _json_body(request)
    ids = body.get("profile_ids")
    expected = body.get("expected")
    if "items" in body:
        if "profile_ids" in body or "expected" in body:
            raise ValueError("Use either items or profile_ids with optional expected")
        items = body["items"]
        if not isinstance(items, list) or not all(isinstance(item, dict) for item in items):
            raise ValueError("items must be a list of profile objects")
        ids = validate_profile_ids([item.get("id") for item in items])
        expected = {item["id"]: item["expected"] for item in items if "expected" in item}

    mgr = ctx.get_manager(request.app)
    try:
        result = await asyncio.to_thread(
            batch_update_profile_tags, mgr.store.storage, profile_ids=ids,
            add=body.get("add", []), remove=body.get("remove", []), expected=expected,
        )
    except TagConflictError as exc:
        return web.json_response({"error": str(exc), "code": "tags_changed"}, status=409)
    await asyncio.to_thread(
        _record_api_audit, request.app, "profile.batch_tags", target_type="profile",
        detail={"changed": result["changed"], "unchanged": result["unchanged"]},
    )
    return web.json_response(result)


@_api_handler
async def handle_batch_open_url(request: web.Request) -> web.Response:
    body = await _json_body(request)
    ids = validate_profile_ids(body.get("profile_ids"))
    url = body.get("url")
    if (not isinstance(url, str) or len(url) > 2048 or not url.startswith(("http://", "https://"))
            or any(ord(c) < 32 for c in url) or not urlsplit(url).hostname):
        raise ValueError("url must be an HTTP(S) URL of at most 2048 characters")
    mgr = ctx.get_manager(request.app)
    slots = request.app[_STUDIO_KEY].tab_slots

    async def open_one(pid: str) -> bool:
        async with slots:
            if mgr.get_running(pid) is None:
                return False
            await mgr.open_tab_stealth(pid, url)
            return True

    results = await asyncio.gather(*(open_one(pid) for pid in ids), return_exceptions=True)
    opened, skipped_stopped, failed = [], [], []
    for pid, result in zip(ids, results):
        if isinstance(result, BaseException):
            failed.append({"profile_id": pid, "error": str(result)})
        elif result:
            opened.append(pid)
        else:
            skipped_stopped.append(pid)
    return web.json_response({
        "ok": True, "opened_count": len(opened), "skipped_stopped": skipped_stopped,
        "failed": failed, "opened": opened,
    })


@_api_handler
async def handle_recorder_status(request: web.Request) -> web.Response:
    recorder = request.app.get(RECORDER_KEY, request.app[_STUDIO_KEY].recorder)
    if recorder is None:
        return web.json_response({
            "recording": False, "profile_id": None, "started_at": None,
            "target_url": None, "step_count": 0, "steps": [],
        })
    return web.json_response(recorder.status())


@_api_handler
async def handle_recorder_start(request: web.Request) -> web.Response:
    body = await _json_body(request)
    pid = body.get("profile_id")
    if not isinstance(pid, str) or not SAFE_ID_RE.fullmatch(pid):
        raise ValueError("Invalid profile_id")
    auto_start = _boolean(body, "auto_start", True)
    parameterize = _boolean(body, "parameterize", True)
    mgr = ctx.get_manager(request.app)
    prof = await asyncio.to_thread(mgr.store.get, pid)
    if prof is None:
        raise KeyError(f"Profile {pid} not found")
    rb = mgr.get_running(pid)
    if rb is None and not auto_start:
        raise ValueError("所选示教窗口尚未启动，请先启动或勾选自动启动")
    recorder = _recorder(request.app)
    if rb is None:
        await mgr.start(pid)
        rb = mgr.get_running(pid)
        if rb is None:
            return web.json_response({"error": "示教窗口启动失败"}, status=409)
    meta = {"id": prof.id, "name": prof.name, "account_user": prof.account_user, "site_url": prof.site_url}
    if not prof.site_url:
        from .engine import resolve_profile_startup_urls

        startup_urls, _ = resolve_profile_startup_urls(prof)
        if startup_urls:
            meta["open_url"] = startup_urls[0]
    status = await recorder.start_recording(
        rb.cdp_url, profile_id=pid, profile_meta=meta, parameterize=parameterize,
    )
    return web.json_response({"ok": True, **status})


@_api_handler
async def handle_recorder_stop(request: web.Request) -> web.Response:
    body = await _command_body(request)
    save = _boolean(body, "save_workflow")
    name, description = body.get("name", ""), body.get("description", "")
    if not isinstance(name, str) or not isinstance(description, str):
        raise ValueError("name and description must be strings")
    result = await _recorder(request.app).stop_recording()
    if save and result.get("steps"):
        store = await _store(request.app)
        result["workflow"] = await asyncio.to_thread(
            store.create_workflow, name.strip() or "示教工作流", result["steps"], description=description,
        )
    return web.json_response({"ok": True, **result})


@_api_handler
async def handle_fast_replay(request: web.Request) -> web.Response:
    body = await _json_body(request)
    ids = body.get("profile_ids")
    if not isinstance(ids, list) or not ids or any(
        not isinstance(pid, str) or not SAFE_ID_RE.fullmatch(pid) for pid in ids
    ):
        raise ValueError("profile_ids must be a non-empty list of profile IDs")
    concurrency = body.get("concurrency", 8)
    if type(concurrency) is not int or not 1 <= concurrency <= 30:
        raise ValueError("concurrency must be an integer in 1..30")
    auto_start = _boolean(body, "auto_start")
    auto_stop = _boolean(body, "auto_stop")
    silent = body.get("silent")
    if silent is not None and not isinstance(silent, bool):
        raise ValueError("silent must be a boolean")
    wait = _boolean(body, "wait")
    workflow_id, steps = body.get("workflow_id"), body.get("steps")
    if workflow_id is not None and (not isinstance(workflow_id, str) or not workflow_id.strip()):
        raise ValueError("workflow_id must be a non-empty string")
    if steps is not None and (not isinstance(steps, list) or not all(isinstance(s, dict) for s in steps)):
        raise ValueError("steps must be a list of step objects")
    if not workflow_id and not steps:
        raise ValueError("workflow_id or non-empty steps is required")
    name, variables = body.get("name"), body.get("variables")
    if name is not None and not isinstance(name, str):
        raise ValueError("name must be a string")
    if variables is not None and not isinstance(variables, dict):
        raise ValueError("variables must be a JSON object")
    runner = await _runner(request.app)
    run = await runner.start_fast_run(
        workflow_id=workflow_id, steps=steps, name=name, profile_ids=ids, concurrency=concurrency,
        auto_start=auto_start, auto_stop=auto_stop, variables=variables, wait=wait,
        **({"silent": silent} if silent is not None else {}),
    )
    return web.json_response({"ok": True, "run": run}, status=200 if wait else 202)


@_api_handler
async def handle_cancel_run(request: web.Request) -> web.Response:
    await _command_body(request)
    runner = await _runner(request.app)
    run = await runner.cancel_run(request.match_info["run_id"])
    return web.json_response({"ok": True, "run": run})


async def _shutdown(app: web.Application) -> None:
    state = app[_STUDIO_KEY]
    recorder = app.get(RECORDER_KEY, state.recorder)
    runner = app.get(RUNNER_KEY, state.runner)
    try:
        if recorder is not None and recorder.status().get("recording"):
            await recorder.stop_recording()
    except Exception:
        logger.exception("Could not stop Studio recording during shutdown")
    if runner is not None:
        try:
            await runner.shutdown()
        except Exception:
            logger.exception("Could not shut down Studio runner")


def register_routes(app: web.Application) -> None:
    app[_STUDIO_KEY] = _Studio()
    app.router.add_post("/studio/profile-tags", handle_profile_tags)
    app.router.add_post("/studio/batch-open-url", handle_batch_open_url)
    app.router.add_get("/studio/recorder/status", handle_recorder_status)
    app.router.add_post("/studio/recorder/start", handle_recorder_start)
    app.router.add_post("/studio/recorder/stop", handle_recorder_stop)
    app.router.add_post("/studio/fast-replay", handle_fast_replay)
    app.router.add_post("/studio/runs/{run_id}/cancel", handle_cancel_run)
    app.on_shutdown.append(_shutdown)
