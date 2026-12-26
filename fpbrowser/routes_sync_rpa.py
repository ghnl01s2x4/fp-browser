"""aiohttp sub-route plugin exposing `/sync/*`, `/window-layout/*`, and `/rpa/*`.

Auto-discovered by ``fpbrowser.plugin_routes.discover_and_register_routes(app)``
via the standard ``register_routes(app: aiohttp.web.Application) -> None`` hook.
"""

from __future__ import annotations

import asyncio
import csv
import functools
import io
import json
import logging
import re
import sys
from contextlib import suppress
from typing import Any, Awaitable, Callable

from aiohttp import web

from . import context as ctx
from .profiles import SAFE_ID_RE
from .rpa import (
    BATCH_SIGNUP_PRESETS,
    RPAEngine,
    RPAScheduler,
    RPAStore,
    compile_signup_steps,
    extract_profile_email,
    generate_strong_password,
)
from .server import _int_param, _json_body
from .syncer import WindowSyncer
from .window_layout import arrange_windows_by_pids, control_windows_by_pids, list_monitors

logger = logging.getLogger("fpbrowser.routes_sync_rpa")


def _api_handler(
    fn: Callable[[web.Request], Awaitable[web.StreamResponse]],
) -> Callable[[web.Request], Awaitable[web.StreamResponse]]:
    @functools.wraps(fn)
    async def _wrapped(request: web.Request) -> web.StreamResponse:
        try:
            return await fn(request)
        except KeyError as exc:
            return web.json_response({"error": str(exc).strip("'")}, status=404)
        except ValueError as exc:
            return web.json_response({"error": str(exc)}, status=400)
        except web.HTTPException:
            raise

    return _wrapped


SYNCER_KEY = ctx.SYNCER_KEY  # Public alias retained for existing plugins.
RPA_STORE_KEY: web.AppKey[RPAStore] = web.AppKey("fpbrowser_rpa_store", RPAStore)
RPA_ENGINE_KEY: web.AppKey[RPAEngine] = web.AppKey("fpbrowser_rpa_engine", RPAEngine)
RPA_SCHEDULER_KEY: web.AppKey[RPAScheduler] = web.AppKey("fpbrowser_rpa_scheduler", RPAScheduler)
DISABLE_SCHEDULER_KEY: web.AppKey[bool] = web.AppKey("fpbrowser_disable_rpa_scheduler", bool)
_RUNTIME_STATE_KEY: web.AppKey[dict[str, Any]] = web.AppKey("fpbrowser_sync_rpa_state", dict)


def _get_services(app: web.Application) -> tuple[Any, WindowSyncer, RPAStore, RPAEngine, RPAScheduler]:
    mgr = ctx.lookup(app, ctx.MANAGER_KEY, "manager")
    state = app.get(_RUNTIME_STATE_KEY)
    if state is None:
        state = {}

    syncer: WindowSyncer | None = state.get("syncer") or ctx.lookup(app, SYNCER_KEY, "syncer")
    if syncer is None:
        syncer = WindowSyncer(mgr)
    state["syncer"] = syncer

    rpa_store: RPAStore | None = state.get("rpa_store") or ctx.lookup(app, RPA_STORE_KEY, "rpa_store")
    if rpa_store is None:
        db_path = getattr(getattr(mgr, "store", None), "db_path", None)
        rpa_store = RPAStore(db_path=db_path)
    state["rpa_store"] = rpa_store

    rpa_engine: RPAEngine | None = state.get("rpa_engine") or ctx.lookup(app, RPA_ENGINE_KEY, "rpa_engine")
    if rpa_engine is None:
        rpa_engine = RPAEngine(mgr, rpa_store)
    state["rpa_engine"] = rpa_engine

    rpa_scheduler: RPAScheduler | None = (
        state.get("rpa_scheduler") or ctx.lookup(app, RPA_SCHEDULER_KEY, "rpa_scheduler")
    )
    if rpa_scheduler is None:
        rpa_scheduler = RPAScheduler(rpa_store, rpa_engine)
    state["rpa_scheduler"] = rpa_scheduler

    return mgr, syncer, rpa_store, rpa_engine, rpa_scheduler


def _resolve_target_pids(mgr: Any, body: dict[str, Any]) -> list[int]:
    """Resolve explicit `pids` or `profile_ids` (defaulting to all running profiles)."""
    if body.get("pids") is not None:
        raw_pids = body["pids"]
        if not isinstance(raw_pids, list):
            raise ValueError("`pids` must be a list of integers")
        return [_int_param(p, "pids[]", min_value=1, max_value=2**32 - 1) for p in raw_pids]

    if mgr is None or not hasattr(mgr, "list_running"):
        return []

    running = mgr.list_running()
    pid_by_profile = {
        str(r["profile_id"]): int(r["pid"])
        for r in running
        if r.get("profile_id") and r.get("pid")
    }

    profile_ids = body.get("profile_ids")
    if profile_ids is not None:
        if not isinstance(profile_ids, list):
            raise ValueError("`profile_ids` must be a list of profile IDs")
        return [pid_by_profile[str(pid)] for pid in profile_ids if str(pid) in pid_by_profile]

    return [int(r["pid"]) for r in running if r.get("pid")]


# ---------------------------------------------------------------------------
# Master-Slave Window Synchronizer Routes (/sync/*)
# ---------------------------------------------------------------------------

@_api_handler
async def handle_sync_status(request: web.Request) -> web.Response:
    _, syncer, _, _, _ = _get_services(request.app)
    return web.json_response(syncer.status())


@_api_handler
async def handle_sync_start(request: web.Request) -> web.Response:
    _, syncer, _, _, _ = _get_services(request.app)
    body = await _json_body(request)
    master_id = str(body.get("master_id") or "").strip()
    slave_ids = body.get("slave_ids") or []
    if not isinstance(slave_ids, list):
        raise ValueError("`slave_ids` must be a list of profile IDs")
    try:
        status = await syncer.start(
            master_id,
            slave_ids,
            jitter_ms=_int_param(body.get("jitter_ms", 0), "jitter_ms"),
            sync_mouse_move=bool(body.get("sync_mouse_move", True)),
            sync_scroll=bool(body.get("sync_scroll", True)),
            sync_keyboard=bool(body.get("sync_keyboard", True)),
            sync_navigation=bool(body.get("sync_navigation", False)),
            stale_mousemove_ms=_int_param(body.get("stale_mousemove_ms", 120), "stale_mousemove_ms"),
        )
    except (RuntimeError, ConnectionError, TimeoutError) as exc:
        return web.json_response({"error": str(exc)}, status=409)
    return web.json_response(status)


@_api_handler
async def handle_sync_pause(request: web.Request) -> web.Response:
    await _json_body(request)
    _, syncer, _, _, _ = _get_services(request.app)
    return web.json_response(syncer.pause())


@_api_handler
async def handle_sync_resume(request: web.Request) -> web.Response:
    await _json_body(request)
    _, syncer, _, _, _ = _get_services(request.app)
    return web.json_response(syncer.resume())


@_api_handler
async def handle_sync_stop(request: web.Request) -> web.Response:
    await _json_body(request)
    _, syncer, _, _, _ = _get_services(request.app)
    return web.json_response(await syncer.stop())


# ---------------------------------------------------------------------------
# Multi-Monitor Window Layout & Control Routes (/window-layout/*)
# ---------------------------------------------------------------------------

@_api_handler
async def handle_list_monitors(_request: web.Request) -> web.Response:
    monitors = await asyncio.to_thread(list_monitors)
    return web.json_response({
        "supported": sys.platform == "win32",
        "count": len(monitors),
        "monitors": monitors,
    })


@_api_handler
async def handle_window_layout_arrange(request: web.Request) -> web.Response:
    mgr, _, _, _, _ = _get_services(request.app)
    body = await _json_body(request)
    pids = _resolve_target_pids(mgr, body)

    def _opt_int(key: str) -> int | None:
        v = body.get(key)
        if v is None or v == "":
            return None
        # Origin coordinates can be negative on a secondary monitor.
        return _int_param(v, key, min_value=-(2**31) if key in ("start_x", "start_y") else 0)

    res = await asyncio.to_thread(
        arrange_windows_by_pids,
        pids,
        mode=str(body.get("mode") or "grid"),
        monitor_index=_int_param(body.get("monitor_index", 0), "monitor_index"),
        cols=_opt_int("cols"),
        rows=_opt_int("rows"),
        start_x=_opt_int("start_x"),
        start_y=_opt_int("start_y"),
        cell_w=_opt_int("cell_w"),
        cell_h=_opt_int("cell_h"),
        gap_x=_int_param(body.get("gap_x", 0), "gap_x"),
        gap_y=_int_param(body.get("gap_y", 0), "gap_y"),
    )
    if res.get("arranged", 0) > 0 and mgr is not None and hasattr(mgr, "note_windows_arranged"):
        mgr.note_windows_arranged()
    return web.json_response({"pids": pids, **res})


@_api_handler
async def handle_window_layout_control(request: web.Request) -> web.Response:
    mgr, _, _, _, _ = _get_services(request.app)
    body = await _json_body(request)
    action = str(body.get("action") or "").strip().lower()
    if not action:
        raise ValueError("`action` is required (minimize|restore|bring_to_front|topmost|notopmost)")
    pids = _resolve_target_pids(mgr, body)
    res = await asyncio.to_thread(control_windows_by_pids, pids, action)
    return web.json_response(res)


# ---------------------------------------------------------------------------
# RPA Workflow & Runs Routes (/rpa/*)
# ---------------------------------------------------------------------------

@_api_handler
async def handle_rpa_list_workflows(request: web.Request) -> web.Response:
    _, _, store, _, _ = _get_services(request.app)
    workflows = await asyncio.to_thread(store.list_workflows)
    return web.json_response({"workflows": workflows, "total": len(workflows)})


@_api_handler
async def handle_rpa_get_workflow(request: web.Request) -> web.Response:
    _, _, store, _, _ = _get_services(request.app)
    wid = request.match_info["id"]
    wf = await asyncio.to_thread(store.get_workflow, wid)
    if wf is None:
        raise KeyError(f"Workflow {wid} not found")
    return web.json_response(wf)


@_api_handler
async def handle_rpa_create_workflow(request: web.Request) -> web.Response:
    _, _, store, _, _ = _get_services(request.app)
    body = await _json_body(request)
    wf = await asyncio.to_thread(
        store.create_workflow,
        body.get("name", ""),
        body.get("steps", []),
        description=body.get("description", ""),
        variables=body.get("variables"),
        schedule=body.get("schedule"),
        enabled=bool(body.get("enabled", True)),
        is_template=bool(body.get("is_template", False)),
        workflow_id=body.get("id") or body.get("workflow_id"),
    )
    return web.json_response(wf, status=201)


@_api_handler
async def handle_rpa_update_workflow(request: web.Request) -> web.Response:
    _, _, store, _, _ = _get_services(request.app)
    wid = request.match_info["id"]
    body = await _json_body(request)
    wf = await asyncio.to_thread(store.update_workflow, wid, **body)
    return web.json_response(wf)


@_api_handler
async def handle_rpa_delete_workflow(request: web.Request) -> web.Response:
    _, _, store, _, _ = _get_services(request.app)
    wid = request.match_info["id"]
    ok = await asyncio.to_thread(store.delete_workflow, wid)
    if not ok:
        raise KeyError(f"Workflow {wid} not found")
    return web.json_response({"deleted": wid})


@_api_handler
async def handle_rpa_run_workflow(request: web.Request) -> web.Response:
    _, _, _, engine, _ = _get_services(request.app)
    wid = request.match_info["id"]
    body = await _json_body(request)
    profile_ids = body.get("profile_ids") or []
    if not isinstance(profile_ids, list):
        raise ValueError("`profile_ids` must be a list of profile IDs")
    concurrency = _int_param(body.get("concurrency", 3), "concurrency", min_value=1)
    variables = body.get("variables")
    if variables is not None and not isinstance(variables, dict):
        raise ValueError("variables must be a JSON object")
    wait = bool(body.get("wait", False))
    run = await engine.start_run(
        wid,
        profile_ids,
        concurrency=concurrency,
        variables=variables if isinstance(variables, dict) else None,
        trigger="manual",
        wait=wait,
    )
    return web.json_response(run, status=200 if wait else 202)


@_api_handler
async def handle_rpa_list_runs(request: web.Request) -> web.Response:
    _, _, store, _, _ = _get_services(request.app)
    workflow_id = request.query.get("workflow_id") or None
    status_filter = request.query.get("status") or None
    limit = _int_param(request.query.get("limit", "50"), "limit")
    offset = _int_param(request.query.get("offset", "0"), "offset")
    runs = await asyncio.to_thread(
        store.list_runs,
        workflow_id=workflow_id,
        status=status_filter,
        limit=limit,
        offset=offset,
    )
    total = await asyncio.to_thread(
        store.count_runs,
        workflow_id=workflow_id,
        status=status_filter,
    )
    return web.json_response({"runs": runs, "total": total})


@_api_handler
async def handle_rpa_get_run(request: web.Request) -> web.Response:
    _, _, store, _, _ = _get_services(request.app)
    run_id = request.match_info["run_id"]
    run = await asyncio.to_thread(store.get_run, run_id)
    if run is None:
        raise KeyError(f"RPA run {run_id} not found")
    return web.json_response(run)


_RUN_COLUMNS = (
    "seq_no", "profile_id", "profile_name", "account_user", "status",
    "verification_status", "ignored_errors", "assertions_passed", "error",
)
_PRIVATE_KEYS = {
    "account_pass", "password", "totp_secret", "otp", "email_code", "email_api_url",
    "ai_api_key", "api_key", "access_token", "refresh_token", "authorization", "cookie",
}


def _export_value(key: str, value: Any) -> Any:
    if key.strip().lower().split(".")[-1] in _PRIVATE_KEYS:
        return "[redacted]"
    if isinstance(value, dict):
        return {k: _export_value(k, v) for k, v in value.items()}
    if isinstance(value, list):
        return [_export_value("", v) for v in value]
    return value


def _csv_cell(value: Any) -> Any:
    if isinstance(value, (dict, list)):
        return json.dumps(value, ensure_ascii=False)
    # Both column names and extracted data may come from untrusted pages.
    if isinstance(value, str) and value.lstrip().startswith(("=", "+", "-", "@")):
        return "'" + value
    return value


def _run_metadata(store: Any, ids: list[str]) -> dict[str, dict]:
    if hasattr(store, "export_metadata"):
        return store.export_metadata(ids)
    # Integrations can provide a minimal store with get() only.
    metadata = {}
    if hasattr(store, "get"):
        for pid in ids:
            profile = store.get(pid)
            if profile is not None:
                metadata[pid] = profile if isinstance(profile, dict) else vars(profile)
    return metadata


@_api_handler
async def handle_rpa_export_run(request: web.Request) -> web.Response:
    mgr, _, store, _, _ = _get_services(request.app)
    run_id = request.match_info["run_id"]
    run = await asyncio.to_thread(store.get_run, run_id)
    if run is None:
        raise KeyError(f"RPA run {run_id} not found")
    fmt = request.query.get("format", "csv").lower()
    if fmt not in ("csv", "json"):
        raise ValueError("format must be csv or json")

    results = run["results"]
    metadata = await asyncio.to_thread(_run_metadata, getattr(mgr, "store", None), list(results))
    keys = {k for result in results.values() for k in (result.get("extracted") or {})}
    # A workflow's save_as must never replace the actual outcome or profile ID.
    extras = {}
    used = set(_RUN_COLUMNS)
    for key in sorted(keys):
        column = key
        while column in used:
            column = f"extracted.{column}"
        used.add(column)
        extras[key] = column

    rows = []
    summary = {"verified": 0, "needs_review": 0, "failed": 0, "cancelled": 0}
    for pid, result in results.items():
        profile = metadata.get(pid, {})
        status = result.get("status", "")
        # Legacy successes predate independent verification.
        verification = result.get("verification_status") or (
            "unverified" if status in ("succeeded", "completed") else status
        )
        summary[verification] = summary.get(verification, 0) + 1
        row = {
            "seq_no": profile.get("seq_no", ""),
            "profile_id": pid,
            "profile_name": profile.get("name", ""),
            "account_user": profile.get("account_user", ""),
            "status": status,
            "verification_status": verification,
            "ignored_errors": result.get("ignored_errors", 0),
            "assertions_passed": result.get("assertions_passed", 0),
            "error": result.get("error") or "",
        }
        data = result.get("extracted") or {}
        row.update({column: _export_value(key, data[key]) if key in data else ""
                    for key, column in extras.items()})
        rows.append(row)
    summary["total"] = len(rows)
    if fmt == "json":
        return web.json_response({"run_id": run_id, "rows": rows, "summary": summary})

    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    columns = [*_RUN_COLUMNS, *extras.values()]
    writer.writerow(map(_csv_cell, columns))
    for row in rows:
        writer.writerow(_csv_cell(row[k]) for k in columns)
    filename_id = re.sub(r"[^A-Za-z0-9_.-]", "_", run_id)
    return web.Response(
        text="\ufeff" + buf.getvalue(), content_type="text/csv", charset="utf-8",
        headers={"Content-Disposition": f'attachment; filename="rpa_run_{filename_id}.csv"'},
    )


@_api_handler
async def handle_rpa_cancel_run(request: web.Request) -> web.Response:
    await _json_body(request)
    _, _, _, engine, _ = _get_services(request.app)
    run_id = request.match_info["run_id"]
    run = await engine.cancel_run(run_id)
    return web.json_response(run)


def _require_bool(body: dict[str, Any], key: str, default: bool) -> bool:
    if key not in body or body[key] is None:
        return default
    val = body[key]
    if not isinstance(val, bool):
        raise ValueError(f"{key} must be a boolean")
    return val


def _validate_profile_id_list(raw: Any, *, max_items: int = 200) -> list[str]:
    if not isinstance(raw, list) or not raw:
        raise ValueError("profile_ids must be a non-empty list")
    if len(raw) > max_items:
        raise ValueError(f"profile_ids exceeds limit ({max_items})")
    out: list[str] = []
    seen: set[str] = set()
    for item in raw:
        if not isinstance(item, str) or not SAFE_ID_RE.fullmatch(item.strip()):
            raise ValueError(f"Invalid profile_id: {item!r}")
        pid = item.strip()
        if pid not in seen:
            seen.add(pid)
            out.append(pid)
    return out


def _assign_clean_proxies_to_profiles(
    mgr: Any,
    target_profiles: list[Any],
    *,
    running_ids: set[str],
    max_per_ip: int = 3,
    force_swap: bool = False,
) -> list[dict[str, Any]]:
    """Bind clean_isp (or healthy non-flagged) proxies onto stopped target profiles respecting max_per_ip."""
    profile_store = getattr(mgr, "store", None)
    proxy_store = getattr(mgr, "proxies", None)
    if profile_store is None or proxy_store is None:
        return []
    settings_obj = getattr(mgr, "settings", None)
    purity_map = (settings_obj.get("proxy_purity_map") if settings_obj and hasattr(settings_obj, "get") else None) or {}
    if not isinstance(purity_map, dict):
        purity_map = {}

    proxies = list(proxy_store.list())
    px_by_id = {px.id: px for px in proxies}

    def _ip_key(px: Any) -> str:
        meta = purity_map.get(px.id) or {}
        ip = str(meta.get("ip") or getattr(px, "last_exit_ip", "") or getattr(px, "host", "") or px.id).strip()
        return ip or px.id

    ip_usage: dict[str, int] = {}
    for prof in profile_store.list():
        if prof.proxy_id and prof.proxy_id in px_by_id:
            key = _ip_key(px_by_id[prof.proxy_id])
            ip_usage[key] = ip_usage.get(key, 0) + 1

    # Rank candidate proxies: clean_isp first, then unknown/healthy non-flagged
    candidates: list[Any] = []
    for preferred_tiers in (("clean_isp",), ("unknown", "")):
        for px in proxies:
            if getattr(px, "last_check_ok", None) is False:
                continue
            tier = str((purity_map.get(px.id) or {}).get("tier") or "")
            if tier in ("dead", "flagged_proxy", "datacenter"):
                continue
            if tier in preferred_tiers and px not in candidates:
                candidates.append(px)

    swapped: list[dict[str, Any]] = []
    for prof in target_profiles:
        if prof.id in running_ids:
            continue
        cur_px = px_by_id.get(prof.proxy_id or "")
        cur_tier = str((purity_map.get(prof.proxy_id or "") or {}).get("tier") or "")
        cur_bad = (
            cur_px is None
            or getattr(cur_px, "last_check_ok", None) is False
            or cur_tier in ("dead", "flagged_proxy", "datacenter")
        )
        if not force_swap and not cur_bad:
            continue
        old_key = _ip_key(cur_px) if cur_px is not None else None
        chosen = None
        for cand in candidates:
            if cand.id == prof.proxy_id and not cur_bad:
                continue
            if cand.id == prof.proxy_id and force_swap:
                continue
            ckey = _ip_key(cand)
            eff_used = ip_usage.get(ckey, 0) - (1 if ckey == old_key else 0)
            if eff_used < max_per_ip:
                chosen = cand
                break
        if chosen is None:
            continue
        if old_key is not None and ip_usage.get(old_key, 0) > 0:
            ip_usage[old_key] -= 1
        new_key = _ip_key(chosen)
        ip_usage[new_key] = ip_usage.get(new_key, 0) + 1
        updates: dict[str, Any] = {"proxy_id": chosen.id, "webrtc_ip": None}
        if getattr(prof, "geoip", True):
            updates["timezone"] = None
            updates["locale"] = None
        profile_store.update(prof.id, **updates)
        swapped.append({
            "profile_id": prof.id,
            "old_proxy_id": prof.proxy_id,
            "new_proxy_id": chosen.id,
            "exit_ip": new_key,
        })
    return swapped


@_api_handler
async def handle_rpa_signup_presets(_request: web.Request) -> web.Response:
    return web.json_response({"ok": True, "presets": list(BATCH_SIGNUP_PRESETS)})


@_api_handler
async def handle_rpa_signup_prepare(request: web.Request) -> web.Response:
    mgr, _, _, _, _ = _get_services(request.app)
    if mgr is None or getattr(mgr, "store", None) is None:
        raise ValueError("Profile manager unavailable")
    body = await _json_body(request)
    pids = _validate_profile_id_list(body.get("profile_ids"))
    apply_changes = _require_bool(body, "apply", True)
    auto_clean = _require_bool(body, "auto_bind_clean_proxy", True)
    gen_pass = _require_bool(body, "generate_missing_password", True)
    rotate_fp = _require_bool(body, "rotate_fingerprint", False)
    max_per_ip = _int_param(body.get("max_per_ip", 3), "max_per_ip", min_value=1, max_value=20)

    running_ids = {
        str(r.get("profile_id"))
        for r in (mgr.list_running() if hasattr(mgr, "list_running") else [])
    }

    def _prepare_sync() -> dict[str, Any]:
        store = mgr.store
        proxy_store = getattr(mgr, "proxies", None)
        px_by_id = {px.id: px for px in proxy_store.list()} if proxy_store else {}
        settings_obj = getattr(mgr, "settings", None)
        purity_map = (settings_obj.get("proxy_purity_map") if settings_obj and hasattr(settings_obj, "get") else None) or {}
        if not isinstance(purity_map, dict):
            purity_map = {}

        profiles = []
        for pid in pids:
            p = store.get(pid)
            if p is not None:
                profiles.append(p)
        if not profiles:
            raise KeyError("No matching profiles found")

        updated_ids: set[str] = set()
        proxies_bound = 0
        passwords_generated = 0
        fps_rotated = 0

        if apply_changes and auto_clean:
            swapped = _assign_clean_proxies_to_profiles(
                mgr, profiles, running_ids=running_ids, max_per_ip=max_per_ip, force_swap=False,
            )
            proxies_bound = len(swapped)
            updated_ids.update(s["profile_id"] for s in swapped)
            profiles = [store.get(p.id) or p for p in profiles]

        if apply_changes and gen_pass:
            for idx, p in enumerate(profiles):
                if not (getattr(p, "account_pass", "") or "").strip():
                    profiles[idx] = store.update(p.id, account_pass=generate_strong_password())
                    passwords_generated += 1
                    updated_ids.add(p.id)

        if apply_changes and rotate_fp and hasattr(store, "rotate_seed"):
            for idx, p in enumerate(profiles):
                if p.id not in running_ids:
                    profiles[idx] = store.rotate_seed(p.id)
                    fps_rotated += 1
                    updated_ids.add(p.id)

        has_email = has_email_api = clean_proxy = risky_or_missing = missing_pw = run_cnt = 0
        for p in profiles:
            if p.id in running_ids:
                run_cnt += 1
            if extract_profile_email(p):
                has_email += 1
            if (getattr(p, "email_api_url", "") or "").strip():
                has_email_api += 1
            if not (getattr(p, "account_pass", "") or "").strip():
                missing_pw += 1
            px = px_by_id.get(p.proxy_id or "")
            tier = str((purity_map.get(p.proxy_id or "") or {}).get("tier") or "")
            if px is not None and getattr(px, "last_check_ok", None) is not False and tier not in ("dead", "flagged_proxy", "datacenter"):
                clean_proxy += 1
            else:
                risky_or_missing += 1

        return {
            "ok": True,
            "applied": apply_changes,
            "summary": {
                "total": len(profiles),
                "has_email_count": has_email,
                "has_email_api_count": has_email_api,
                "clean_proxy_count": clean_proxy,
                "risky_or_missing_proxy_count": risky_or_missing,
                "missing_password_count": missing_pw,
                "running_count": run_cnt,
                "proxies_bound_count": proxies_bound,
                "passwords_generated_count": passwords_generated,
                "fingerprints_rotated_count": fps_rotated,
            },
            "updated_profile_ids": sorted(updated_ids),
        }

    report = await asyncio.to_thread(_prepare_sync)
    return web.json_response(report)


@_api_handler
async def handle_rpa_signup_compile(request: web.Request) -> web.Response:
    _, _, store, engine, _ = _get_services(request.app)
    body = await _json_body(request)
    save_wf = _require_bool(body, "save_workflow", True)
    run_now = _require_bool(body, "run_now", False)
    allow_loopback = _require_bool(body, "_allow_loopback_email", False)
    if run_now and not save_wf:
        save_wf = True

    steps = compile_signup_steps(body, allow_loopback_email=allow_loopback)
    wf_name = str(body.get("name") or "").strip() or "批量注册流水线"
    saved_wf = None
    if save_wf:
        saved_wf = await asyncio.to_thread(
            store.create_workflow,
            wf_name,
            steps,
            description=f"自动编排注册流程 ({body.get('flow_mode', 'otp')}) · {body.get('signup_url', '')}",
        )

    run_info = None
    if run_now and saved_wf is not None:
        pids = _validate_profile_id_list(body.get("profile_ids"))
        concurrency = _int_param(body.get("concurrency", 4), "concurrency", min_value=1, max_value=30)
        silent = _require_bool(body, "silent", True)
        auto_stop = _require_bool(body, "auto_stop", True)
        wait = _require_bool(body, "wait", False)
        run_info = await engine.start_run(
            saved_wf["id"],
            pids,
            concurrency=concurrency,
            trigger="batch_signup",
            silent=silent,
            auto_stop=auto_stop,
            wait=wait,
        )

    return web.json_response({
        "ok": True,
        "steps": steps,
        "workflow": saved_wf,
        "run": run_info,
    }, status=201 if (saved_wf and not run_now) else 200)


@_api_handler
async def handle_rpa_retry_failed_run(request: web.Request) -> web.Response:
    mgr, _, store, engine, _ = _get_services(request.app)
    run_id = request.match_info["run_id"]
    body = await _json_body(request)
    run = await asyncio.to_thread(store.get_run, run_id)
    if run is None:
        raise KeyError(f"RPA run {run_id} not found")

    results = run.get("results") or {}
    failed_ids: list[str] = []
    for pid in run.get("profile_ids") or list(results):
        res = results.get(pid) or {}
        st = res.get("status")
        ver = res.get("verification_status")
        if st != "succeeded" or ver in ("failed", "needs_review"):
            failed_ids.append(pid)

    if not failed_ids:
        return web.json_response({
            "ok": True,
            "failed_profile_ids": [],
            "swapped_proxies": 0,
            "retried_count": 0,
            "run": None,
        })

    wf_id = run.get("workflow_id") or ""
    wf = await asyncio.to_thread(store.get_workflow, wf_id) if wf_id else None
    if wf is None:
        override_steps = body.get("steps")
        if not isinstance(override_steps, list) or not override_steps:
            raise KeyError(f"Workflow {wf_id} for run {run_id} no longer exists")
        wf = await asyncio.to_thread(store.create_workflow, f"{run.get('workflow_name') or '重试流程'} (重试)", override_steps)

    swap_clean = _require_bool(body, "swap_clean_proxy", True)
    rotate_fp = _require_bool(body, "rotate_fingerprint", True)
    clear_cookies = _require_bool(body, "clear_cookies", True)
    stop_running = _require_bool(body, "stop_running", True)
    silent = _require_bool(body, "silent", True)
    auto_stop = _require_bool(body, "auto_stop", True)
    wait = _require_bool(body, "wait", False)
    max_per_ip = _int_param(body.get("max_per_ip", 3), "max_per_ip", min_value=1, max_value=20)
    concurrency = _int_param(body.get("concurrency", run.get("concurrency") or 3), "concurrency", min_value=1, max_value=30)

    if stop_running and mgr is not None and hasattr(mgr, "get_running") and hasattr(mgr, "stop"):
        for pid in failed_ids:
            if mgr.get_running(pid) is not None:
                with suppress(Exception):
                    await mgr.stop(pid)

    def _prep_retry_sync() -> int:
        if mgr is None or getattr(mgr, "store", None) is None:
            return 0
        pstore = mgr.store
        running_now = {
            str(r.get("profile_id"))
            for r in (mgr.list_running() if hasattr(mgr, "list_running") else [])
        }
        profs = [p for pid in failed_ids if (p := pstore.get(pid)) is not None]
        swapped_cnt = 0
        if swap_clean:
            swapped_cnt = len(
                _assign_clean_proxies_to_profiles(
                    mgr, profs, running_ids=running_now, max_per_ip=max_per_ip, force_swap=True,
                )
            )
        for p in profs:
            if p.id in running_now:
                continue
            if rotate_fp and hasattr(pstore, "rotate_seed"):
                pstore.rotate_seed(p.id)
            if clear_cookies and hasattr(pstore, "clear_cache"):
                with suppress(Exception):
                    pstore.clear_cache(p.id, ["cookies", "local_storage", "indexeddb", "cache"])
        return swapped_cnt

    swapped_count = await asyncio.to_thread(_prep_retry_sync)
    new_run = await engine.start_run(
        wf["id"],
        failed_ids,
        concurrency=concurrency,
        trigger="retry_failed",
        silent=silent,
        auto_stop=auto_stop,
        wait=wait,
    )
    return web.json_response({
        "ok": True,
        "failed_profile_ids": failed_ids,
        "swapped_proxies": swapped_count,
        "retried_count": len(failed_ids),
        "run": new_run,
    })


@_api_handler
async def handle_rpa_export_accounts(request: web.Request) -> web.Response:
    mgr, _, store, _, _ = _get_services(request.app)
    if mgr is None or getattr(mgr, "store", None) is None:
        raise ValueError("Profile store unavailable")
    body = await _json_body(request) if request.method == "POST" else {}
    fmt = str(body.get("format") or request.query.get("format") or "csv").strip().lower()
    if fmt not in ("csv", "json"):
        raise ValueError("format must be csv or json")

    run_id = str(body.get("run_id") or request.query.get("run_id") or "").strip()
    only_succeeded = (
        _require_bool(body, "only_succeeded", False)
        if "only_succeeded" in body
        else request.query.get("only_succeeded", "0").lower() in ("1", "true", "yes")
    )
    include_passwords = (
        _require_bool(body, "include_passwords", False)
        if "include_passwords" in body
        else request.query.get("include_passwords", "0").lower() in ("1", "true", "yes")
    )

    raw_ids = body.get("profile_ids")
    if raw_ids is None and request.query.get("profile_ids"):
        raw_ids = [s.strip() for s in request.query["profile_ids"].split(",") if s.strip()]
    selected_ids = _validate_profile_id_list(raw_ids, max_items=1000) if raw_ids is not None else None

    run = await asyncio.to_thread(store.get_run, run_id) if run_id else None
    if run_id and run is None:
        raise KeyError(f"RPA run {run_id} not found")

    def _collect_rows() -> list[dict[str, Any]]:
        pstore = mgr.store
        px_store = getattr(mgr, "proxies", None)
        px_by_id = {px.id: px for px in px_store.list()} if px_store else {}
        run_results = (run.get("results") or {}) if run else {}

        if selected_ids is not None:
            profs = [p for pid in selected_ids if (p := pstore.get(pid)) is not None]
        elif run is not None:
            profs = [p for pid in (run.get("profile_ids") or list(run_results)) if (p := pstore.get(pid)) is not None]
        else:
            profs = list(pstore.list())

        rows: list[dict[str, Any]] = []
        for p in profs:
            rres = run_results.get(p.id) or {}
            ver = rres.get("verification_status") or rres.get("status") or ""
            if only_succeeded and run is not None and rres.get("status") != "succeeded":
                continue
            px = px_by_id.get(p.proxy_id or "")
            proxy_addr = f"{px.proxy_type}://{px.host}:{px.port}" if px else (p.proxy or "")
            pw = p.account_pass if include_passwords else ("[saved]" if p.account_pass else "")
            rows.append({
                "seq_no": p.seq_no or "",
                "profile_id": p.id,
                "name": p.name,
                "site_url": p.site_url or "",
                "email": extract_profile_email(p),
                "account_user": p.account_user or "",
                "account_pass": pw,
                "proxy": proxy_addr,
                "health_status": p.health_status or "healthy",
                "verification_status": ver,
                "last_automated_at": p.last_automated_at or "",
            })
        return rows

    rows = await asyncio.to_thread(_collect_rows)
    if fmt == "json":
        return web.json_response({"ok": True, "count": len(rows), "accounts": rows})

    columns = (
        "seq_no", "profile_id", "name", "site_url", "email", "account_user",
        "account_pass", "proxy", "health_status", "verification_status", "last_automated_at",
    )
    buf = io.StringIO(newline="")
    writer = csv.writer(buf)
    writer.writerow(columns)
    for row in rows:
        writer.writerow(_csv_cell(row[col]) for col in columns)
    return web.Response(
        text="\ufeff" + buf.getvalue(),
        content_type="text/csv",
        charset="utf-8",
        headers={"Content-Disposition": 'attachment; filename="fpbrowser_accounts_ledger.csv"'},
    )


# ---------------------------------------------------------------------------
# Plugin Route Registration Entry Point
# ---------------------------------------------------------------------------

def register_routes(app: web.Application) -> None:
    """Mount `/sync/*`, `/window-layout/*`, and `/rpa/*` onto *app*."""
    if _RUNTIME_STATE_KEY not in app:
        app[_RUNTIME_STATE_KEY] = {}

    # Window Synchronizer
    app.router.add_get("/sync/status", handle_sync_status)
    app.router.add_post("/sync/start", handle_sync_start)
    app.router.add_post("/sync/pause", handle_sync_pause)
    app.router.add_post("/sync/resume", handle_sync_resume)
    app.router.add_post("/sync/stop", handle_sync_stop)

    # Multi-Monitor Window Layout & Control
    app.router.add_get("/window-layout/monitors", handle_list_monitors)
    app.router.add_post("/window-layout/arrange", handle_window_layout_arrange)
    app.router.add_post("/window-layout/control", handle_window_layout_control)

    # RPA Workflows & Runs
    app.router.add_get("/rpa/workflows", handle_rpa_list_workflows)
    app.router.add_post("/rpa/workflows", handle_rpa_create_workflow)
    app.router.add_get("/rpa/workflows/{id}", handle_rpa_get_workflow)
    app.router.add_patch("/rpa/workflows/{id}", handle_rpa_update_workflow)
    app.router.add_delete("/rpa/workflows/{id}", handle_rpa_delete_workflow)
    app.router.add_post("/rpa/workflows/{id}/run", handle_rpa_run_workflow)
    app.router.add_get("/rpa/runs", handle_rpa_list_runs)
    app.router.add_get("/rpa/runs/{run_id}", handle_rpa_get_run)
    app.router.add_get("/rpa/runs/{run_id}/export", handle_rpa_export_run)
    app.router.add_post("/rpa/runs/{run_id}/cancel", handle_rpa_cancel_run)
    app.router.add_post("/rpa/runs/{run_id}/retry-failed", handle_rpa_retry_failed_run)

    # Batch Signup & Onboarding Pipeline
    app.router.add_get("/rpa/batch-signup/presets", handle_rpa_signup_presets)
    app.router.add_post("/rpa/batch-signup/prepare", handle_rpa_signup_prepare)
    app.router.add_post("/rpa/batch-signup/compile", handle_rpa_signup_compile)
    app.router.add_get("/rpa/batch-signup/export-accounts", handle_rpa_export_accounts)
    app.router.add_post("/rpa/batch-signup/export-accounts", handle_rpa_export_accounts)

    async def _on_startup(application: web.Application) -> None:
        disabled = bool(ctx.lookup(application, DISABLE_SCHEDULER_KEY, "disable_rpa_scheduler"))
        if not disabled:
            _, _, _, _, sched = _get_services(application)
            sched.start()

    async def _on_shutdown(application: web.Application) -> None:
        state = application.get(_RUNTIME_STATE_KEY) or {}
        sched = state.get("rpa_scheduler") or ctx.lookup(application, RPA_SCHEDULER_KEY, "rpa_scheduler")
        if sched is not None:
            await sched.stop()
        engine = state.get("rpa_engine") or ctx.lookup(application, RPA_ENGINE_KEY, "rpa_engine")
        if engine is not None:
            await engine.shutdown()
        syncer = state.get("syncer") or ctx.lookup(application, SYNCER_KEY, "syncer")
        if syncer is not None:
            await syncer.stop()

    app.on_startup.append(_on_startup)
    app.on_shutdown.append(_on_shutdown)
