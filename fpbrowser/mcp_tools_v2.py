"""Composable v2 MCP tools for fp-browser AI agents.

Exposes ``register_v2_mcp_tools(mcp, get_manager)`` so new v2 capabilities
(TOTP 2FA, Extension Center, Bookmarks, Batch Proxy Checker, Window
Synchronizer, Window Layout Arrangement, RPA Workflows, and Audit Logs) can be
mounted cleanly onto any ``FastMCP`` instance without editing ``mcp_server.py``.

Optional sibling modules (``fpbrowser.totp``, ``fpbrowser.extensions``,
``fpbrowser.bookmarks``, ``fpbrowser.syncer``, ``fpbrowser.rpa``,
``fpbrowser.audit``) are imported lazily inside each tool so unit tests and
parallel worktree merges remain fully decoupled.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import hmac
import importlib
import inspect
import json
import struct
import time
from typing import Any, Callable

V2_TOOL_NAMES: tuple[str, ...] = (
    "totp_generate",
    "extension_list",
    "extension_import",
    "bookmark_apply",
    "proxy_batch_check",
    "window_sync_control",
    "window_layout_arrange",
    "rpa_workflow_manage",
    "audit_log_list",
)


def _dump(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False, default=str)


def resolve_visibility_ids(
    get_manager: Callable[[], Any], profile_ids: list[str] | None, seqs: list[int] | None,
) -> list[str] | None:
    """Only an omitted selection means all windows; an unmatched filter selects none."""
    if profile_ids or seqs is None:
        return profile_ids
    wanted = set(seqs)
    return [p.id for p in get_manager().store.list() if p.seq_no in wanted]


def _lazy_import(module_name: str) -> Any | None:
    try:
        return importlib.import_module(module_name)
    except ModuleNotFoundError as exc:
        missing = exc.name or ""
        if missing == module_name or module_name.startswith(missing + "."):
            return None
        raise


async def _maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


def _serialize_item(item: Any) -> Any:
    if hasattr(item, "to_dict") and callable(item.to_dict):
        return item.to_dict()
    return item


def _fallback_rfc6238_totp(
    secret: str,
    *,
    digits: int = 6,
    period: int = 30,
    now: float | None = None,
) -> dict[str, Any]:
    """Pure-stdlib RFC 6238 HMAC-SHA1 TOTP generator (fallback if fpbrowser.totp is absent)."""
    cleaned = "".join(ch for ch in secret.strip().upper() if ch not in (" ", "-"))
    if not cleaned:
        raise ValueError("TOTP secret is empty")
    pad = (-len(cleaned)) % 8
    try:
        key = base64.b32decode(cleaned + ("=" * pad), casefold=True)
    except Exception as exc:
        raise ValueError(f"Invalid Base32 TOTP secret: {exc}") from exc

    ts = time.time() if now is None else float(now)
    step = max(1, int(period))
    dig = max(4, min(int(digits), 10))
    counter = int(ts // step)
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = (struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF) % (10**dig)
    code = str(code_int).zfill(dig)
    remaining = step - int(ts % step)
    return {
        "ok": True,
        "code": code,
        "digits": dig,
        "period": step,
        "remaining_seconds": remaining,
    }


def _instantiate_store(store_cls: type[Any], mgr: Any) -> Any:
    """Instantiate a SQLite-backed store, sharing ``mgr.store.storage`` when supported."""
    storage = getattr(getattr(mgr, "store", None), "storage", None)
    if storage is not None:
        try:
            sig = inspect.signature(store_cls.__init__)
            if "storage" in sig.parameters:
                return store_cls(storage=storage)
            if "db_path" in sig.parameters:
                return store_cls(db_path=storage.db_path)
        except (TypeError, ValueError):
            pass
    return store_cls()


def register_v2_mcp_tools(mcp: Any, get_manager: Callable[[], Any]) -> list[str]:
    """Register all v2 MCP tools onto *mcp* using *get_manager* for lazy manager access."""

    @mcp.tool()
    async def totp_generate(
        secret: str | None = None,
        profile_id: str | None = None,
        digits: int = 6,
        period: int = 30,
    ) -> str:
        """Generate a current RFC 6238 TOTP 2FA code from a Base32 `secret` or a saved `profile_id`'s `totp_secret`."""
        mgr = get_manager()
        resolved_secret = (secret or "").strip()
        if not resolved_secret and profile_id:
            prof = mgr.store.get(profile_id)
            if prof is None:
                return _dump({"ok": False, "error": f"Profile {profile_id!r} not found"})
            resolved_secret = (prof.totp_secret or "").strip()
        if not resolved_secret:
            return _dump(
                {
                    "ok": False,
                    "error": "Provide either a Base32 'secret' or a 'profile_id' with totp_secret configured",
                }
            )

        mod = _lazy_import("fpbrowser.totp")
        if mod is not None:
            for fn_name in ("generate_totp", "totp_now", "generate_code"):
                fn = getattr(mod, fn_name, None)
                if callable(fn):
                    try:
                        sig = inspect.signature(fn)
                        call_kw: dict[str, Any] = {}
                        if "digits" in sig.parameters:
                            call_kw["digits"] = digits
                        if "period" in sig.parameters:
                            call_kw["period"] = period
                        elif "interval" in sig.parameters:
                            call_kw["interval"] = period
                        res = await _maybe_await(fn(resolved_secret, **call_kw))
                        if isinstance(res, dict):
                            merged = {"ok": True, "profile_id": profile_id, **res}
                            if "remaining_s" in merged and "remaining_seconds" not in merged:
                                merged["remaining_seconds"] = merged["remaining_s"]
                            elif "remaining_seconds" in merged and "remaining_s" not in merged:
                                merged["remaining_s"] = merged["remaining_seconds"]
                            return _dump(merged)
                        return _dump(
                            {
                                "ok": True,
                                "code": str(res),
                                "digits": digits,
                                "period": period,
                                "profile_id": profile_id,
                            }
                        )
                    except Exception as exc:
                        return _dump({"ok": False, "error": str(exc)})

        try:
            res = _fallback_rfc6238_totp(resolved_secret, digits=digits, period=period)
            res["profile_id"] = profile_id
            return _dump(res)
        except Exception as exc:
            return _dump({"ok": False, "error": str(exc)})

    @mcp.tool()
    async def extension_list(profile_id: str | None = None) -> str:
        """List browser extensions registered in the Extension Center (or bound to a specific `profile_id`)."""
        mgr = get_manager()
        ext_store = getattr(mgr, "extensions", None)
        mod = _lazy_import("fpbrowser.extensions")

        if ext_store is None and mod is not None:
            store_cls = getattr(mod, "ExtensionStore", None)
            if store_cls is not None:
                ext_store = _instantiate_store(store_cls, mgr)

        if ext_store is not None and hasattr(ext_store, "list"):
            items = await _maybe_await(ext_store.list())
            serialized = [_serialize_item(x) for x in items]
            if profile_id:
                prof = mgr.store.get(profile_id)
                if prof is None:
                    return _dump({"ok": False, "error": f"Profile {profile_id!r} not found"})
                return _dump(
                    {
                        "ok": True,
                        "profile_id": profile_id,
                        "profile_extensions": list(prof.extensions),
                        "extensions": serialized,
                        "count": len(serialized),
                    }
                )
            return _dump({"ok": True, "extensions": serialized, "count": len(serialized)})

        if mod is not None and callable(getattr(mod, "list_extensions", None)):
            items = await _maybe_await(mod.list_extensions())
            serialized = [_serialize_item(x) for x in items]
            return _dump({"ok": True, "extensions": serialized, "count": len(serialized)})

        if profile_id:
            prof = mgr.store.get(profile_id)
            if prof is None:
                return _dump({"ok": False, "error": f"Profile {profile_id!r} not found"})
            return _dump(
                {
                    "ok": True,
                    "profile_id": profile_id,
                    "extensions": list(prof.extensions),
                    "count": len(prof.extensions),
                }
            )
        return _dump(
            {
                "ok": True,
                "available": False,
                "extensions": [],
                "count": 0,
                "note": "Extension Center module (fpbrowser.extensions) is not installed",
            }
        )

    @mcp.tool()
    async def extension_import(
        source_path: str,
        name: str | None = None,
        profile_ids: list[str] | None = None,
        enabled: bool = True,
    ) -> str:
        """Import an unpacked extension directory, ZIP, or CRX into the Extension Center and optionally bind it to profiles."""
        mgr = get_manager()
        ext_store = getattr(mgr, "extensions", None)
        mod = _lazy_import("fpbrowser.extensions")

        if ext_store is None and mod is not None:
            store_cls = getattr(mod, "ExtensionStore", None)
            if store_cls is not None:
                ext_store = _instantiate_store(store_cls, mgr)

        fn = None
        if ext_store is not None:
            for meth in ("import_extension", "import_from_path", "add", "install"):
                cand = getattr(ext_store, meth, None)
                if callable(cand):
                    fn = cand
                    break
        if fn is None and mod is not None:
            for fname in ("import_extension", "install_extension"):
                cand = getattr(mod, fname, None)
                if callable(cand):
                    fn = cand
                    break

        if fn is None:
            return _dump(
                {
                    "ok": False,
                    "available": False,
                    "error": "Extension Center module (fpbrowser.extensions) is not installed",
                }
            )

        try:
            sig = inspect.signature(fn)
            kwargs: dict[str, Any] = {}
            if name is not None and "name" in sig.parameters:
                kwargs["name"] = name
            if "enabled" in sig.parameters:
                kwargs["enabled"] = enabled
            if profile_ids is not None and "profile_ids" in sig.parameters:
                kwargs["profile_ids"] = profile_ids
            res = await _maybe_await(fn(source_path, **kwargs))
            return _dump({"ok": True, "extension": _serialize_item(res)})
        except Exception as exc:
            return _dump({"ok": False, "error": str(exc)})

    @mcp.tool()
    async def bookmark_apply(
        profile_ids: list[str],
        bookmarks: list[dict[str, Any]] | None = None,
        preset_id: str | None = None,
        folder: str = "FPBrowser",
    ) -> str:
        """Apply a bookmark list or saved bookmark preset to one or more browser profiles."""
        mgr = get_manager()
        bm_store = getattr(mgr, "bookmarks", None)
        mod = _lazy_import("fpbrowser.bookmarks")

        if bm_store is None and mod is not None:
            store_cls = getattr(mod, "BookmarkStore", None)
            if store_cls is not None:
                bm_store = _instantiate_store(store_cls, mgr)

        fn = None
        if bm_store is not None:
            for meth in ("apply_to_profiles", "apply_bookmarks", "apply_preset", "apply"):
                cand = getattr(bm_store, meth, None)
                if callable(cand):
                    fn = cand
                    break
        if fn is None and mod is not None:
            for fname in ("apply_bookmarks", "apply_to_profiles", "write_profile_bookmarks"):
                cand = getattr(mod, fname, None)
                if callable(cand):
                    fn = cand
                    break

        # Native BookmarkStore.apply_to_profile / inject_bookmarks_to_profile_dir support
        if fn is None and (bm_store is not None or mod is not None):
            apply_one = getattr(bm_store, "apply_to_profile", None) if bm_store is not None else None
            inject_fn = getattr(mod, "inject_bookmarks_to_profile_dir", None) if mod is not None else None
            if callable(apply_one) or callable(inject_fn):
                try:
                    results: list[dict[str, Any]] = []
                    for pid in profile_ids:
                        prof = mgr.store.get(pid)
                        if prof is None:
                            results.append({"profile_id": pid, "ok": False, "error": f"Profile {pid!r} not found"})
                            continue
                        is_run = mgr.get_running(pid) is not None
                        ud = mgr.store.user_data_dir(pid)
                        if preset_id and callable(apply_one):
                            r = await asyncio.to_thread(apply_one, preset_id, ud, is_running=is_run, merge=True)
                            results.append({"profile_id": pid, "ok": True, **r})
                        elif bookmarks is not None and callable(inject_fn):
                            norm_items = [
                                {
                                    "title": b.get("title") or b.get("name") or b.get("url", ""),
                                    "url": b.get("url", ""),
                                    "folder": b.get("folder", folder),
                                }
                                for b in bookmarks
                            ]
                            r = await asyncio.to_thread(inject_fn, ud, norm_items, is_running=is_run, merge=True)
                            results.append({"profile_id": pid, "ok": True, **r})
                        else:
                            results.append(
                                {"profile_id": pid, "ok": False, "error": "Provide 'preset_id' or 'bookmarks'"}
                            )
                    return _dump({"ok": True, "applied": sum(1 for r in results if r.get("ok")), "results": results})
                except Exception as exc:
                    return _dump({"ok": False, "error": str(exc)})

        if fn is None:
            return _dump(
                {
                    "ok": False,
                    "available": False,
                    "error": "Bookmark module (fpbrowser.bookmarks) is not installed",
                }
            )

        try:
            sig = inspect.signature(fn)
            kwargs: dict[str, Any] = {}
            if "profile_ids" in sig.parameters:
                kwargs["profile_ids"] = profile_ids
            if "bookmarks" in sig.parameters and bookmarks is not None:
                kwargs["bookmarks"] = bookmarks
            if "preset_id" in sig.parameters and preset_id is not None:
                kwargs["preset_id"] = preset_id
            if "folder" in sig.parameters:
                kwargs["folder"] = folder
            if "profile_store" in sig.parameters:
                kwargs["profile_store"] = mgr.store
            elif "store" in sig.parameters:
                kwargs["store"] = mgr.store
            res = await _maybe_await(fn(**kwargs))
            return _dump({"ok": True, "result": _serialize_item(res)})
        except Exception as exc:
            return _dump({"ok": False, "error": str(exc)})

    @mcp.tool()
    async def proxy_batch_check(
        proxy_ids: list[str] | None = None,
        concurrency: int = 8,
        timeout_s: float = 12.0,
    ) -> str:
        """Concurrently test proxy connectivity, latency, exit IP, timezone, and locale across the proxy pool."""
        from .profiles import check_proxy_connectivity

        mgr = get_manager()
        if proxy_ids:
            targets = []
            missing: list[str] = []
            for pid in proxy_ids:
                item = mgr.proxies.get(pid)
                if item is None:
                    missing.append(pid)
                else:
                    targets.append(item)
        else:
            targets = mgr.proxies.list()
            missing = []

        # Delegate to optional dedicated batch checker module if present
        mod = _lazy_import("fpbrowser.proxy_checker")
        if mod is not None and callable(getattr(mod, "batch_check_proxies", None)):
            try:
                res = await _maybe_await(
                    mod.batch_check_proxies(
                        [t.id for t in targets],
                        proxy_store=mgr.proxies,
                        concurrency=concurrency,
                        timeout=timeout_s,
                    )
                )
                return _dump({"ok": True, "missing": missing, "results": res})
            except Exception as exc:
                return _dump({"ok": False, "error": str(exc)})

        sem = asyncio.Semaphore(max(1, min(int(concurrency), 64)))

        async def _probe_one(item: Any) -> dict[str, Any]:
            async with sem:
                res = await asyncio.to_thread(
                    check_proxy_connectivity,
                    item.to_url(),
                    timeout=float(timeout_s),
                )
                mgr.proxies.record_check(item.id, res)
                return {"proxy_id": item.id, "name": item.name, **res}

        results = list(await asyncio.gather(*(_probe_one(item) for item in targets))) if targets else []
        ok_count = sum(1 for r in results if r.get("ok"))
        return _dump(
            {
                "ok": True,
                "checked": len(results),
                "ok_count": ok_count,
                "failed_count": len(results) - ok_count,
                "missing": missing,
                "results": results,
            }
        )

    @mcp.tool()
    async def window_sync_control(
        action: str = "status",
        master_profile_id: str | None = None,
        slave_profile_ids: list[str] | None = None,
        options: dict[str, Any] | None = None,
    ) -> str:
        """Control the multi-window master/slave input synchronizer: action='status' | 'start' | 'stop' | 'update_slaves'."""
        mgr = get_manager()
        syncer = getattr(mgr, "syncer", None)
        mod = _lazy_import("fpbrowser.syncer")

        if syncer is None and mod is not None:
            getter = getattr(mod, "get_syncer", None)
            if callable(getter):
                syncer = getter(mgr)
            else:
                cls = getattr(mod, "WindowSyncer", None)
                if cls is not None:
                    syncer = cls(mgr)
                    try:
                        setattr(mgr, "syncer", syncer)
                    except Exception:
                        pass

        if syncer is None:
            return _dump(
                {
                    "ok": False,
                    "action": action,
                    "available": False,
                    "error": "Window Synchronizer module (fpbrowser.syncer) is not installed",
                }
            )

        act = (action or "status").strip().lower()
        try:
            if act == "status":
                st = await _maybe_await(syncer.status())
                return _dump({"ok": True, "action": act, "status": st})
            if act == "start":
                if not master_profile_id:
                    return _dump({"ok": False, "error": "master_profile_id is required to start window sync"})
                sig = inspect.signature(syncer.start)
                kwargs: dict[str, Any] = {}
                if options:
                    if "options" in sig.parameters:
                        kwargs["options"] = options
                    else:
                        for k, v in options.items():
                            if k in sig.parameters:
                                kwargs[k] = v
                res = await _maybe_await(syncer.start(master_profile_id, slave_profile_ids or [], **kwargs))
                return _dump({"ok": True, "action": act, "result": res})
            if act == "stop":
                res = await _maybe_await(syncer.stop())
                return _dump({"ok": True, "action": act, "result": res})
            if act in ("update_slaves", "set_slaves"):
                fn = getattr(syncer, "update_slaves", None) or getattr(syncer, "set_slaves", None)
                if not callable(fn):
                    return _dump({"ok": False, "error": "Syncer does not support updating slaves"})
                res = await _maybe_await(fn(slave_profile_ids or []))
                return _dump({"ok": True, "action": act, "result": res})
            return _dump({"ok": False, "error": f"Unknown window_sync_control action: {action!r}"})
        except Exception as exc:
            return _dump({"ok": False, "action": act, "error": str(exc)})

    @mcp.tool()
    async def window_layout_arrange(
        mode: str = "grid",
        profile_ids: list[str] | None = None,
        seqs: list[int] | None = None,
        action: str = "arrange",
    ) -> str:
        """Arrange running windows (grid/box or cascade/diagonal), hide or show them without restarting.

        Use action='hide_silent' for background operation or 'show_window' for human takeover.
        Select by profile_ids or seqs; omit both to target all running windows.
        """
        from .window_layout import arrange_windows_by_pids, control_windows_by_pids

        mgr = get_manager()
        act = action.strip().lower()
        if act in ("hide_silent", "show_window"):
            ids = resolve_visibility_ids(get_manager, profile_ids, seqs)
            show = act == "show_window"
            if hasattr(mgr, "batch_set_window_visibility"):
                return _dump(await mgr.batch_set_window_visibility(ids, visible=show, focus=show))
            pids = [
                int(r["pid"]) for r in mgr.list_running()
                if r.get("pid") and not r.get("headless") and (ids is None or r["profile_id"] in ids)
            ]
            res = await asyncio.to_thread(control_windows_by_pids, pids, act)
            return _dump({"ok": True, "pids": pids, **res})
        if act != "arrange":
            return _dump({"ok": False, "error": "Invalid window action"})

        raw_mode = (mode or "grid").strip().lower()
        if raw_mode in ("box", "grid"):
            norm_mode = "grid"
        elif raw_mode in ("diagonal", "cascade"):
            norm_mode = "cascade"
        else:
            return _dump({"ok": False, "error": f"Invalid layout mode {mode!r}; use 'grid' or 'cascade'"})

        running = mgr.list_running()
        if profile_ids:
            wanted_ids = set(profile_ids)
            pids = [int(r["pid"]) for r in running if r["profile_id"] in wanted_ids and r.get("pid")]
        elif seqs:
            wanted_seqs = {int(s) for s in seqs}
            id_to_seq = {p.id: p.seq_no for p in mgr.store.list(include_deleted=True)}
            pids = [
                int(r["pid"])
                for r in running
                if id_to_seq.get(r["profile_id"]) in wanted_seqs and r.get("pid")
            ]
        else:
            pids = [int(r["pid"]) for r in running if r.get("pid")]

        res = await asyncio.to_thread(arrange_windows_by_pids, pids, mode=norm_mode)
        return _dump({"ok": True, "pids": pids, **res})

    @mcp.tool()
    async def rpa_workflow_manage(
        action: str = "list",
        workflow_id: str | None = None,
        name: str | None = None,
        steps: list[dict[str, Any]] | None = None,
        profile_ids: list[str] | None = None,
        variables: dict[str, Any] | None = None,
    ) -> str:
        """Manage and execute RPA browser workflows: action='list' | 'get' | 'create' | 'delete' | 'run' | 'runs'."""
        mgr = get_manager()
        rpa_ctl = getattr(mgr, "rpa", None)
        rpa_store = getattr(mgr, "rpa_store", None)
        mod = _lazy_import("fpbrowser.rpa")

        if rpa_store is None and mod is not None:
            store_cls = getattr(mod, "RPAStore", None) or getattr(mod, "WorkflowStore", None)
            if store_cls is not None:
                try:
                    rpa_store = _instantiate_store(store_cls, mgr)
                except Exception:
                    rpa_store = None

        if rpa_ctl is None and mod is not None:
            engine_cls = getattr(mod, "RPAEngine", None)
            if engine_cls is not None:
                try:
                    sig = inspect.signature(engine_cls.__init__)
                    if "manager" in sig.parameters and "store" in sig.parameters and rpa_store is not None:
                        rpa_ctl = engine_cls(manager=mgr, store=rpa_store)
                    elif "manager" in sig.parameters:
                        rpa_ctl = engine_cls(manager=mgr)
                    else:
                        rpa_ctl = _instantiate_store(engine_cls, mgr)
                except Exception:
                    rpa_ctl = None
            if rpa_ctl is None and rpa_store is not None:
                rpa_ctl = rpa_store

        if rpa_ctl is None and rpa_store is None and mod is None:
            return _dump(
                {
                    "ok": False,
                    "action": action,
                    "available": False,
                    "error": "RPA workflow module (fpbrowser.rpa) is not installed",
                }
            )

        act = (action or "list").strip().lower()
        store_target = rpa_store or rpa_ctl or mod
        run_target = rpa_ctl or rpa_store or mod
        try:
            if act == "list":
                fn = (
                    getattr(store_target, "list_workflows", None)
                    or getattr(run_target, "list_workflows", None)
                    or getattr(store_target, "list", None)
                )
                items = await _maybe_await(fn()) if callable(fn) else []
                serialized = [_serialize_item(x) for x in items]
                return _dump({"ok": True, "workflows": serialized, "count": len(serialized)})
            if act == "get":
                if not workflow_id:
                    return _dump({"ok": False, "error": "workflow_id is required"})
                fn = (
                    getattr(store_target, "get_workflow", None)
                    or getattr(run_target, "get_workflow", None)
                    or getattr(store_target, "get", None)
                )
                item = await _maybe_await(fn(workflow_id)) if callable(fn) else None
                if item is None:
                    return _dump({"ok": False, "error": f"Workflow {workflow_id!r} not found"})
                return _dump({"ok": True, "workflow": _serialize_item(item)})
            if act == "create":
                fn = (
                    getattr(store_target, "create_workflow", None)
                    or getattr(run_target, "create_workflow", None)
                    or getattr(store_target, "create", None)
                )
                if not callable(fn):
                    return _dump({"ok": False, "error": "RPA module does not support create"})
                res = await _maybe_await(fn(name=name or "Untitled Workflow", steps=steps or []))
                return _dump({"ok": True, "workflow": _serialize_item(res)})
            if act == "delete":
                if not workflow_id:
                    return _dump({"ok": False, "error": "workflow_id is required"})
                fn = (
                    getattr(store_target, "delete_workflow", None)
                    or getattr(run_target, "delete_workflow", None)
                    or getattr(store_target, "delete", None)
                )
                ok = await _maybe_await(fn(workflow_id)) if callable(fn) else False
                return _dump({"ok": True, "workflow_id": workflow_id, "deleted": bool(ok)})
            if act == "run":
                if not workflow_id:
                    return _dump({"ok": False, "error": "workflow_id is required"})
                fn = (
                    getattr(run_target, "start_run", None)
                    or getattr(run_target, "run_workflow", None)
                    or getattr(run_target, "run", None)
                )
                if not callable(fn):
                    return _dump({"ok": False, "error": "RPA module does not support run"})
                sig = inspect.signature(fn)
                kwargs: dict[str, Any] = {}
                if "profile_ids" in sig.parameters:
                    kwargs["profile_ids"] = profile_ids or []
                if "variables" in sig.parameters and variables is not None:
                    kwargs["variables"] = variables
                if "manager" in sig.parameters:
                    kwargs["manager"] = mgr
                if "wait" in sig.parameters:
                    kwargs["wait"] = True
                res = await _maybe_await(fn(workflow_id, **kwargs))
                return _dump({"ok": True, "run": _serialize_item(res)})
            if act == "runs":
                fn = (
                    getattr(store_target, "list_runs", None)
                    or getattr(run_target, "list_runs", None)
                    or getattr(store_target, "runs", None)
                )
                items = await _maybe_await(fn(workflow_id=workflow_id)) if callable(fn) else []
                serialized = [_serialize_item(x) for x in items]
                return _dump({"ok": True, "runs": serialized, "count": len(serialized)})
            return _dump({"ok": False, "error": f"Unknown rpa_workflow_manage action: {action!r}"})
        except Exception as exc:
            return _dump({"ok": False, "action": act, "error": str(exc)})

    @mcp.tool()
    async def audit_log_list(
        limit: int = 50,
        offset: int = 0,
        action: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
        actor: str | None = None,
        search: str | None = None,
    ) -> str:
        """Query structured audit log entries recorded in fp-browser's SQLite store."""
        from .audit import AuditStore

        mgr = get_manager()
        audit_store = getattr(mgr, "audit", None)
        if audit_store is None:
            audit_store = _instantiate_store(AuditStore, mgr)

        entries = audit_store.list(
            limit=limit,
            offset=offset,
            action=action,
            target_type=target_type,
            target_id=target_id,
            actor=actor,
            search=search,
        )
        total = audit_store.count(
            action=action,
            target_type=target_type,
            target_id=target_id,
            actor=actor,
            search=search,
        )
        return _dump(
            {
                "ok": True,
                "total": total,
                "count": len(entries),
                "limit": limit,
                "offset": offset,
                "entries": entries,
            }
        )

    return list(V2_TOOL_NAMES)
