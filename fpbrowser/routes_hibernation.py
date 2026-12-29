"""HTTP routes for LRU Window Hibernation, Wave Leases, Runtime Flags, and Anti-Association Preflight."""

from __future__ import annotations

import asyncio
from functools import wraps

from aiohttp import web

from . import context as ctx
from .hibernation import HibernationCoordinator, get_hibernation_coordinator
from .preflight import run_profile_preflight
from .server import _int_param, _json_body, _record_api_audit


def register_routes(app: web.Application) -> None:
    def _coord() -> HibernationCoordinator:
        return get_hibernation_coordinator(ctx.get_manager(app))

    def handler(fn):
        @wraps(fn)
        async def wrapped(request: web.Request) -> web.Response:
            try:
                coord = _coord()
                result = await fn(request, coord)
                if isinstance(result, web.Response):
                    return result
                return web.json_response({"ok": True, **result})
            except web.HTTPException:
                raise
            except KeyError as exc:
                return web.json_response({"ok": False, "error": str(exc).strip("'")}, status=404)
            except ValueError as exc:
                return web.json_response({"ok": False, "error": str(exc)}, status=400)
            except Exception as exc:
                return web.json_response({"ok": False, "error": str(exc) or "Hibernation operation failed"}, status=500)

        return wrapped

    async def status(_request: web.Request, coord: HibernationCoordinator):
        return await coord.status_summary()

    async def hibernate_one(request: web.Request, coord: HibernationCoordinator):
        body = await _json_body(request)
        pid = request.match_info["id"]
        reason = str(body.get("reason") or "manual").strip() or "manual"
        force = bool(body.get("force", False))
        res = await coord.hibernate_profile(pid, reason=reason, force=force)
        return res

    async def wake_one(request: web.Request, coord: HibernationCoordinator):
        body = await _json_body(request)
        pid = request.match_info["id"]
        silent = body.get("silent")
        if silent is not None and not isinstance(silent, bool):
            raise ValueError("silent must be a boolean")
        res = await coord.wake_profile(pid, silent=silent, actor="user")
        _record_api_audit(app, "profile.wake", target_type="profile", target_id=pid, detail={"woken": res.get("woken")})
        return res

    async def update_runtime_flags(request: web.Request, coord: HibernationCoordinator):
        body = await _json_body(request)
        pid = request.match_info["id"]
        prof = await asyncio.to_thread(coord.manager.store.get, pid)
        if prof is None:
            raise KeyError(f"Profile {pid!r} not found")
        pinned = body.get("pinned_resident")
        if pinned is not None and not isinstance(pinned, bool):
            raise ValueError("pinned_resident must be a boolean")
        guard = body.get("store_guard_enabled")
        if guard is not None and not isinstance(guard, bool):
            raise ValueError("store_guard_enabled must be a boolean")
        bound_ip = body.get("bound_exit_ip")
        if bound_ip is not None and not isinstance(bound_ip, str):
            raise ValueError("bound_exit_ip must be a string")
        flags = await asyncio.to_thread(
            coord.store.set_flags,
            pid,
            pinned_resident=pinned,
            bound_exit_ip=bound_ip,
            store_guard_enabled=guard,
        )
        return {"flags": flags}

    async def reclaim(request: web.Request, coord: HibernationCoordinator):
        body = await _json_body(request)
        max_res = body.get("max_resident")
        if max_res is not None:
            max_res = _int_param(max_res, "max_resident", min_value=1, max_value=200)
        idle_min = body.get("idle_minutes")
        if idle_min is not None:
            try:
                idle_min = float(idle_min)
            except (TypeError, ValueError) as exc:
                raise ValueError("idle_minutes must be numeric") from exc
        force_over_cap = bool(body.get("force_over_cap", True))
        res = await coord.reclaim_idle_windows(
            max_resident=max_res,
            idle_minutes=idle_min,
            force_over_cap=force_over_cap,
        )
        _record_api_audit(app, "hibernation.reclaim", detail={"count": res["hibernated_count"], "freed_rss_mb": res["freed_rss_mb"]})
        return res

    async def acquire_lease(request: web.Request, coord: HibernationCoordinator):
        body = await _json_body(request)
        pid = str(body.get("profile_id") or "").strip()
        owner = str(body.get("owner") or "api_client").strip()
        ttl_sec = float(body.get("ttl_sec", 180.0))
        lease = coord.acquire_lease(pid, owner=owner, ttl_sec=ttl_sec)
        return {"lease": lease}

    async def release_lease(request: web.Request, coord: HibernationCoordinator):
        body = await _json_body(request)
        lid = str(body.get("lease_id") or "").strip()
        if not lid:
            raise ValueError("lease_id is required")
        return {"released": coord.release_lease(lid)}

    async def preflight_get(request: web.Request, coord: HibernationCoordinator):
        pid = request.match_info["id"]
        max_per_ip = _int_param(request.query.get("max_per_ip", 3), "max_per_ip", min_value=1, max_value=50)
        probe = request.query.get("probe_live_ip", "").lower() in ("1", "true", "yes")
        report = await run_profile_preflight(
            coord.manager,
            coord.store,
            pid,
            max_per_ip=max_per_ip,
            probe_live_ip=probe,
        )
        return {"report": report}

    async def preflight_post(request: web.Request, coord: HibernationCoordinator):
        body = await _json_body(request)
        pid = request.match_info.get("id") or str(body.get("profile_id") or "").strip()
        if not pid:
            raise ValueError("profile_id is required")
        lock_ip = bool(body.get("lock_current_ip", False))
        probe = bool(body.get("probe_live_ip", False))
        max_per_ip = _int_param(body.get("max_per_ip", 3), "max_per_ip", min_value=1, max_value=50)
        report = await run_profile_preflight(
            coord.manager,
            coord.store,
            pid,
            lock_current_ip=lock_ip,
            max_per_ip=max_per_ip,
            probe_live_ip=probe,
        )
        return {"report": report}

    app.router.add_get("/hibernation/status", handler(status))
    app.router.add_post("/hibernation/reclaim", handler(reclaim))
    app.router.add_post("/hibernation/leases/acquire", handler(acquire_lease))
    app.router.add_post("/hibernation/leases/release", handler(release_lease))
    app.router.add_post("/profiles/{id}/hibernate", handler(hibernate_one))
    app.router.add_post("/profiles/{id}/wake", handler(wake_one))
    app.router.add_post("/profiles/{id}/runtime-flags", handler(update_runtime_flags))
    app.router.add_get("/profiles/{id}/preflight", handler(preflight_get))
    app.router.add_post("/profiles/{id}/preflight", handler(preflight_post))
    app.router.add_post("/commerce/preflight", handler(preflight_post))
