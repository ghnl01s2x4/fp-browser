"""aiohttp plugin route module for Multi-Kernel, Proxy Services, and System Resources.

Exposes ``register_routes(app: aiohttp.web.Application) -> None`` for automatic
discovery by :mod:`fpbrowser.plugin_routes` without modifying ``server.py``.

Routes:
- ``GET  /kernels``
- ``POST /kernels/register``
- ``POST /kernels/default``
- ``DELETE /kernels/{id}``
- ``POST /kernels/install``
- ``GET  /kernels/install-progress``
- ``POST /proxies/batch-check``
- ``POST /proxies/batch-delete``
- ``GET  /proxies/conflicts``
- ``POST /proxies/extract-preview``
- ``GET  /system/resources``
"""

from __future__ import annotations

import asyncio
import logging
from typing import Any

import httpx
from aiohttp import web

from . import context as ctx
from .installer import DEFAULT_KERNEL_ID
from .kernels import BUILTIN_KERNELS, KernelManager
from .process_guard import ProfileProcessGuard, get_process_tree_stats
from .proxy_service import (
    DEFAULT_BATCH_CONCURRENCY,
    async_extract_dynamic_proxy,
    check_proxies_batch,
    check_proxies_purity,
    detect_proxy_conflicts,
    optimize_clean_proxies,
)
from .server import _int_param, _json_body, _nonnegative_float
from .settings import SettingsStore

logger = logging.getLogger("fpbrowser.routes_network_kernel")

_STATE_KEY: web.AppKey[dict[str, Any]] = web.AppKey(
    "fpbrowser_network_kernel_state",
    dict,
)


def _state(app: web.Application) -> dict[str, Any]:
    if _STATE_KEY in app:
        return app[_STATE_KEY]
    # Fallback if handlers are invoked without register_routes()
    state: dict[str, Any] = {}
    return state


def _get_settings(app: web.Application) -> SettingsStore:
    existing = ctx.lookup(app, ctx.SETTINGS_KEY, "settings")
    if isinstance(existing, SettingsStore):
        return existing
    st = _state(app)
    cached = st.get("settings")
    if isinstance(cached, SettingsStore):
        return cached
    mgr = ctx.lookup(app, ctx.MANAGER_KEY, "manager")
    db_path = None
    if mgr is not None and hasattr(mgr, "store") and hasattr(mgr.store, "db_path"):
        db_path = mgr.store.db_path
    store = SettingsStore(db_path=db_path)
    st["settings"] = store
    return store


def _get_kernel_manager(app: web.Application) -> KernelManager:
    existing = ctx.lookup(app, ctx.KERNELS_KEY, "kernels")
    if isinstance(existing, KernelManager):
        return existing
    st = _state(app)
    cached = st.get("kernels")
    if isinstance(cached, KernelManager):
        return cached
    km = KernelManager(settings=_get_settings(app))
    st["kernels"] = km
    return km


def _get_process_guard(app: web.Application) -> ProfileProcessGuard:
    existing = ctx.lookup(app, ctx.PROCESS_GUARD_KEY, "process_guard")
    if isinstance(existing, ProfileProcessGuard):
        return existing
    st = _state(app)
    cached = st.get("process_guard")
    if isinstance(cached, ProfileProcessGuard):
        return cached
    settings = _get_settings(app)
    limit = int(settings.get("max_concurrent_launches", 6) or 6)
    guard = ProfileProcessGuard(max_concurrent_launches=limit)
    st["process_guard"] = guard
    return guard


def get_install_task(app: web.Application) -> asyncio.Task[Any] | None:
    """Return the active/last background kernel installation task, if any."""
    task = _state(app).get("install_task")
    return task if isinstance(task, asyncio.Task) else None


# ---------------------------------------------------------------------------
# Kernel Management Routes (/kernels/*)
# ---------------------------------------------------------------------------

async def handle_list_kernels(request: web.Request) -> web.Response:
    km = _get_kernel_manager(request.app)
    return web.json_response({
        "kernels": km.list_kernels(),
        "default_kernel_id": km.get_default_kernel_id(),
        "install_progress": km.progress.snapshot(),
    })


async def handle_register_kernel(request: web.Request) -> web.Response:
    km = _get_kernel_manager(request.app)
    try:
        body = await _json_body(request)
        kernel_id = str(body.get("id") or body.get("kernel_id") or "").strip()
        name = str(body.get("name") or "").strip()
        binary_path = body.get("binary_path")
        version = str(body.get("version") or "").strip()
        download_url = body.get("download_url")
        expected_sha256 = body.get("expected_sha256")
        entry = km.register_kernel(
            kernel_id=kernel_id,
            name=name,
            binary_path=binary_path,
            version=version,
            download_url=download_url,
            expected_sha256=expected_sha256,
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    return web.json_response(entry, status=201)


async def handle_set_default_kernel(request: web.Request) -> web.Response:
    km = _get_kernel_manager(request.app)
    try:
        body = await _json_body(request)
        kernel_id = str(body.get("kernel_id") or body.get("id") or "").strip()
        selected = km.set_default_kernel(kernel_id)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except KeyError as exc:
        return web.json_response({"error": str(exc).strip("'")}, status=404)

    return web.json_response({
        "ok": True,
        "default_kernel_id": selected,
        "kernel": km.get_kernel(selected),
    })


async def handle_delete_kernel(request: web.Request) -> web.Response:
    km = _get_kernel_manager(request.app)
    kid = request.match_info["id"]
    try:
        result = km.delete_kernel(kid)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except KeyError as exc:
        return web.json_response({"error": str(exc).strip("'")}, status=404)
    return web.json_response(result)


async def handle_install_progress(request: web.Request) -> web.Response:
    km = _get_kernel_manager(request.app)
    return web.json_response(km.progress.snapshot())


async def handle_list_kernel_presets(request: web.Request) -> web.Response:
    km = _get_kernel_manager(request.app)
    return web.json_response({"ok": True, "presets": km.list_kernel_presets()})


async def handle_register_kernel_preset(request: web.Request) -> web.Response:
    km = _get_kernel_manager(request.app)
    preset_id = request.match_info["id"]
    try:
        entry = km.register_preset_kernel(preset_id)
    except KeyError as exc:
        return web.json_response({"ok": False, "error": str(exc).strip("'")}, status=404)
    except ValueError as exc:
        # Already registered is idempotent
        existing = km.get_kernel(preset_id)
        if existing is not None:
            return web.json_response({"ok": True, "kernel": existing, "already_registered": True})
        return web.json_response({"ok": False, "error": str(exc)}, status=400)
    return web.json_response({"ok": True, "kernel": entry}, status=201)


async def handle_install_kernel(request: web.Request) -> web.Response:
    km = _get_kernel_manager(request.app)
    try:
        body = await _json_body(request)
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)

    target = str(body.get("target") or "chromium").strip().lower()
    if target not in ("chromium", "mihomo", "both"):
        return web.json_response(
            {"error": "target must be 'chromium', 'mihomo', or 'both'"},
            status=400,
        )

    kernel_id = str(body.get("kernel_id") or DEFAULT_KERNEL_ID).strip()
    force = bool(body.get("force", False))
    proxy = str(body.get("proxy") or "").strip() or None

    if target in ("chromium", "both"):
        custom = km._load_custom_records().get(kernel_id)
        if kernel_id not in BUILTIN_KERNELS and not (custom and custom.get("download_url")):
            return web.json_response(
                {"error": f"Downloadable kernel {kernel_id!r} not found"},
                status=404,
            )

    # Do not await between checking and claiming the install slot.
    if km.progress.is_running():
        return web.json_response(km.progress.snapshot(), status=409)
    initial_state = km.progress.update(
        status="running",
        target=target,
        percent=0.0,
        bytes_downloaded=0,
        total_bytes=0,
        speed_bps=0,
        message=f"Starting installation for {target}...",
    )

    async def _worker() -> None:
        try:
            await asyncio.to_thread(
                km.install_target,
                target=target,
                kernel_id=kernel_id,
                force=force,
                proxy=proxy,
            )
        except Exception as exc:
            logger.error("Background kernel install failed (%s): %s", target, exc)
            # km.install_target already records status='error'

    task = asyncio.create_task(_worker())
    _state(request.app)["install_task"] = task
    return web.json_response(initial_state, status=202)


# ---------------------------------------------------------------------------
# Proxy Batch Check, Conflicts & Dynamic Extraction Routes (/proxies/*)
# ---------------------------------------------------------------------------

async def handle_proxies_batch_check(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    try:
        body = await _json_body(request)
        proxy_ids = body.get("proxy_ids")
        if proxy_ids is not None and (not isinstance(proxy_ids, list)
                                      or not all(isinstance(pid, str) for pid in proxy_ids)):
            raise ValueError("proxy_ids must be a list of strings")
        timeout = _nonnegative_float(body.get("timeout", 10.0), "timeout")
        concurrency = _int_param(body.get("concurrency", DEFAULT_BATCH_CONCURRENCY), "concurrency", min_value=1)
    except (ValueError, TypeError) as exc:
        return web.json_response({"error": str(exc)}, status=400)

    checker = ctx.lookup(request.app, ctx.PROXY_CHECKER_KEY, "proxy_checker")
    report = await check_proxies_batch(
        mgr.proxies,
        proxy_ids=proxy_ids,
        timeout=timeout,
        concurrency=concurrency,
        checker=checker,
    )
    return web.json_response(report)


async def handle_proxies_batch_delete(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    settings = _get_settings(request.app)
    body = await _json_body(request)
    for key in ("proxy_ids", "tiers"):
        values = body.get(key, [])
        if not isinstance(values, list) or not all(isinstance(v, str) and v.strip() for v in values):
            raise ValueError(f"{key} must be a list of non-empty strings")
    targets = dict.fromkeys(body.get("proxy_ids", []))
    tiers = set(body.get("tiers", []))
    if not targets and not tiers:
        raise ValueError("Provide proxy_ids or tiers")
    unbind = body.get("unbind_stopped_profiles", True)
    if not isinstance(unbind, bool):
        raise ValueError("unbind_stopped_profiles must be a boolean")

    # Protect both the launch-time binding and any subsequent edits to the stored profile.
    running_ids = {item["profile_id"] for item in mgr.list_running()}
    running_proxy_ids = {
        rb.profile.proxy_id for pid in running_ids if (rb := mgr.get_running(pid)) is not None
    }
    running_ids.update(_get_process_guard(request.app).list_states())
    deleted, skipped_running = [], []
    unbound_count = 0
    # No await between sampling the runtime and committing the batch. All three stores
    # share the same SQLite transaction, including bindings in the recycle bin.
    with mgr.store.storage.write_transaction() as conn:
        purity = settings.get("proxy_purity_map")
        if not isinstance(purity, dict):
            purity = {}
        if tiers:
            for px_id, entry in purity.items():
                tier = entry.get("tier") if isinstance(entry, dict) else None
                if isinstance(tier, str) and tier in tiers:
                    targets[px_id] = None
            if "dead" in tiers:
                with mgr.proxies.storage.read_connection() as proxy_conn:
                    for row in proxy_conn.execute("SELECT id FROM proxies WHERE last_check_ok = 0"):
                        targets[row["id"]] = None
        for row in conn.execute("SELECT id, proxy_id FROM profiles WHERE proxy_id IS NOT NULL"):
            if row["id"] in running_ids:
                running_proxy_ids.add(row["proxy_id"])
        for px_id in targets:
            if px_id in running_proxy_ids:
                skipped_running.append(px_id)
            elif mgr.proxies.delete(px_id):
                if unbind:
                    unbound_count += conn.execute(
                        "UPDATE profiles SET proxy_id = NULL, updated_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') "
                        "WHERE proxy_id = ?", (px_id,),
                    ).rowcount
                deleted.append(px_id)
        if any(px_id in purity for px_id in deleted):
            for px_id in deleted:
                purity.pop(px_id, None)
            settings.set("proxy_purity_map", purity)
    return web.json_response({
        "ok": True, "deleted": deleted, "deleted_count": len(deleted),
        "skipped_running": skipped_running, "unbound_profiles": unbound_count,
    })


async def handle_proxies_conflicts(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    running = mgr.list_running() if hasattr(mgr, "list_running") else []
    report = detect_proxy_conflicts(
        mgr.store,
        mgr.proxies,
        running_profiles=running,
    )
    return web.json_response(report)


async def handle_proxies_extract_preview(request: web.Request) -> web.Response:
    try:
        body = await _json_body(request)
        extract_url = str(body.get("extract_url") or "").strip()
        default_type = str(body.get("default_type") or "socks5").strip().lower()
        timeout = _nonnegative_float(body.get("timeout", 10.0), "timeout")
        template_vars = body.get("template_vars")
        if template_vars is not None and not isinstance(template_vars, dict):
            raise ValueError("template_vars must be an object")
        result = await async_extract_dynamic_proxy(
            extract_url,
            default_type=default_type,
            timeout=timeout,
            template_vars=template_vars,
        )
    except ValueError as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except httpx.HTTPError as exc:
        return web.json_response({"error": f"Extraction request failed: {exc}"}, status=502)

    return web.json_response({"ok": True, **result})


async def handle_proxies_check_purity(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    settings = _get_settings(request.app)
    try:
        body = await _json_body(request)
        timeout = _nonnegative_float(body.get("timeout", 10.0), "timeout")
    except (ValueError, TypeError) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    report = await check_proxies_purity(mgr.proxies, settings, timeout=timeout)
    return web.json_response(report)


async def handle_proxies_optimize_clean(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    settings = _get_settings(request.app)
    body = await _json_body(request)
    rotate_seed = bool(body.get("rotate_seed", True))
    clear_cookies = bool(body.get("clear_cookies", True))

    purity_map = settings.get("proxy_purity_map")
    if not isinstance(purity_map, dict) or not purity_map:
        purity_rep = await check_proxies_purity(mgr.proxies, settings)
        purity_map = purity_rep["purity_map"]

    running_ids = {str(r.get("profile_id")) for r in (mgr.list_running() if hasattr(mgr, "list_running") else [])}
    report = await asyncio.to_thread(
        optimize_clean_proxies,
        mgr.store,
        mgr.proxies,
        purity_map,
        running_ids=running_ids,
        rotate_seed=rotate_seed,
        clear_cookies=clear_cookies,
    )
    return web.json_response(report)


# ---------------------------------------------------------------------------
# System Resource Monitoring Route (/system/resources)
# ---------------------------------------------------------------------------

async def handle_system_resources(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    _get_process_guard(request.app)
    running = mgr.list_running() if hasattr(mgr, "list_running") else []

    def _collect() -> dict[str, Any]:
        profiles_map: dict[str, dict[str, Any]] = {}
        total_rss = 0.0
        for item in running:
            prof_id = str(item.get("profile_id") or "")
            pid = item.get("pid")
            if not prof_id or not pid:
                continue
            stats = get_process_tree_stats(int(pid))
            rss_mb = round(float(stats.get("rss_mb", 0.0)), 2)
            proc_count = int(stats.get("proc_count", 0))
            profiles_map[prof_id] = {
                "pid": int(pid),
                "rss_mb": rss_mb,
                "proc_count": proc_count,
                "cpu_time_s": round(float(stats.get("cpu_time_s", 0.0)), 3),
            }
            total_rss += rss_mb
        return {
            "profiles": profiles_map,
            "total_rss_mb": round(total_rss, 2),
        }

    payload = await asyncio.to_thread(_collect)
    return web.json_response(payload)


# ---------------------------------------------------------------------------
# Plugin Entry Point
# ---------------------------------------------------------------------------

def register_routes(app: web.Application) -> None:
    """Register all network, kernel, and system resource routes onto *app*."""
    if _STATE_KEY not in app:
        app[_STATE_KEY] = {}

    # Static routes before parameterized routes
    app.router.add_get("/kernels", handle_list_kernels)
    app.router.add_get("/kernels/presets", handle_list_kernel_presets)
    app.router.add_post("/kernels/presets/{id}/register", handle_register_kernel_preset)
    app.router.add_get("/kernels/install-progress", handle_install_progress)
    app.router.add_post("/kernels/register", handle_register_kernel)
    app.router.add_post("/kernels/default", handle_set_default_kernel)
    app.router.add_post("/kernels/install", handle_install_kernel)
    app.router.add_delete("/kernels/{id}", handle_delete_kernel)

    app.router.add_post("/proxies/batch-check", handle_proxies_batch_check)
    app.router.add_post("/proxies/batch-delete", handle_proxies_batch_delete)
    app.router.add_post("/proxies/check-purity", handle_proxies_check_purity)
    app.router.add_post("/proxies/optimize-clean", handle_proxies_optimize_clean)
    app.router.add_get("/proxies/conflicts", handle_proxies_conflicts)
    app.router.add_post("/proxies/extract-preview", handle_proxies_extract_preview)

    app.router.add_get("/system/resources", handle_system_resources)
