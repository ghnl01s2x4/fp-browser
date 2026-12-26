"""Local AI task desk. The application owns its exploration tasks and RPA store."""

from __future__ import annotations

import asyncio
from functools import wraps
from typing import Any

from aiohttp import web

from . import ai_agent as ai
from . import context as ctx
from .profiles import SAFE_ID_RE
from .routes_studio import _boolean
from .routes_sync_rpa import RPA_STORE_KEY, _get_services
from .rpa import RPAStore
from .server import _json_body


def _store(app: web.Application) -> RPAStore:
    explicit = app.get(RPA_STORE_KEY)
    return explicit if explicit is not None else _get_services(app)[2]


def _handler(fn):
    @wraps(fn)
    async def wrapped(request: web.Request) -> web.Response:
        try:
            return await fn(request)
        except ai.AIProviderError as exc:
            status, error = 502, str(exc)
        except ValueError as exc:
            status, error = 400, str(exc)
        except KeyError:
            status, error = 404, "Profile or exploration not found"
        except web.HTTPException:
            raise
        except Exception:
            # Never echo upstream responses, request headers or browser details.
            status, error = 502, "AI operation failed; check the provider and browser"
        return web.json_response({"ok": False, "error": error}, status=status)

    return wrapped


def _profile_id(body: dict[str, Any]) -> str:
    pid = body.get("profile_id")
    if not isinstance(pid, str) or not SAFE_ID_RE.fullmatch(pid):
        raise ValueError("Invalid profile_id")
    return pid


def _goal(body: dict[str, Any]) -> str:
    goal = body.get("goal")
    if not isinstance(goal, str) or not goal.strip():
        raise ValueError("goal must be a non-empty string")
    for key in ("name", "target_url"):
        if body.get(key) is not None and not isinstance(body[key], str):
            raise ValueError(f"{key} must be a string")
    return goal.strip()


async def handle_test_connection(request: web.Request) -> web.Response:
    preview = await _json_body(request)
    if any(key not in {"api_base", "api_key", "model"} or not isinstance(value, str)
           for key, value in preview.items()):
        raise ValueError("Only api_base, api_key and model strings are supported")
    config = ai.resolve_ai_config(ctx.get_manager(request.app), preview)
    return web.json_response(await ai.OpenAICompatibleClient(config).test_connection())


async def handle_plan(request: web.Request) -> web.Response:
    body = await _json_body(request)
    save = _boolean(body, "save_workflow")
    workflow = await ai.plan_workflow_from_goal(
        ctx.get_manager(request.app), _goal(body),
        profile_id=_profile_id(body) if body.get("profile_id") is not None else None,
        target_url=body.get("target_url"),
        use_live_snapshot=_boolean(body, "use_live_snapshot"),
    )
    usage = workflow.pop("_usage", {})
    name = (body.get("name") or "").strip()
    if name:
        workflow["name"] = name
    result = {"ok": True, "workflow": workflow, "usage": usage}
    if save:
        result["saved_workflow"] = await asyncio.to_thread(ai.save_workflow, _store(request.app), workflow)
    return web.json_response(result)


async def handle_heal(request: web.Request) -> web.Response:
    body = await _json_body(request)
    step = body.get("failed_step")
    if not isinstance(step, dict):
        raise ValueError("failed_step must be an object")
    selector = await ai.try_self_heal_selector(ctx.get_manager(request.app), _profile_id(body), step)
    return web.json_response({"ok": True, "selector": selector})


def register_routes(app: web.Application) -> None:
    # Do not open a database or require a manager merely to register the plugin.
    explorer: ai.AIExplorationManager | None = None

    async def status(request: web.Request) -> web.Response:
        config = ai.resolve_ai_config(ctx.get_manager(request.app))
        return web.json_response({
            "ok": True, "configured": config.configured, "api_base": config.api_base,
            "model": config.model, "self_heal_enabled": config.self_heal_enabled,
            "active_explorations": explorer.active_count if explorer else 0,
        })

    async def explore(request: web.Request) -> web.Response:
        nonlocal explorer
        body = await _json_body(request)
        pid, goal = _profile_id(body), _goal(body)
        wait = _boolean(body, "wait")
        save = _boolean(body, "save_workflow", True)
        limit = body.get("max_steps", 8)
        if type(limit) is not int:
            raise ValueError("max_steps must be an integer")
        if explorer is None:
            explorer = ai.AIExplorationManager(ctx.get_manager(app), _store(app))
        run = await explorer.start_exploration(
            pid, goal, target_url=body.get("target_url"), max_steps=limit,
            save_workflow=save, wait=wait, name=body.get("name"),
        )
        return web.json_response({"ok": True, **run}, status=200 if wait else 202)

    async def list_runs(request: web.Request) -> web.Response:
        return web.json_response({"ok": True, "explorations": explorer.list_explorations() if explorer else []})

    async def get_run(request: web.Request) -> web.Response:
        run = explorer.get_exploration(request.match_info["id"]) if explorer else None
        if run is None:
            raise KeyError("exploration")
        return web.json_response({"ok": True, **run})

    async def cancel(request: web.Request) -> web.Response:
        await _json_body(request)
        run = await explorer.cancel_exploration(request.match_info["id"]) if explorer else None
        if run is None:
            raise KeyError("exploration")
        return web.json_response({"ok": True, **run})

    async def shutdown(application: web.Application) -> None:
        if explorer is not None:
            await explorer.shutdown()

    app.router.add_get("/ai/status", _handler(status))
    app.router.add_post("/ai/test-connection", _handler(handle_test_connection))
    app.router.add_post("/ai/plan-workflow", _handler(handle_plan))
    app.router.add_post("/ai/explore-and-solidify", _handler(explore))
    app.router.add_get("/ai/explorations", _handler(list_runs))
    app.router.add_get("/ai/explorations/{id}", _handler(get_run))
    app.router.add_post("/ai/explorations/{id}/cancel", _handler(cancel))
    app.router.add_post("/ai/heal-selector", _handler(handle_heal))
    app.on_shutdown.append(shutdown)
