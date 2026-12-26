"""Local REST API + Web Management Console + CDP Multiplexer for fpbrowser.

Provides:
- Built-in AdsPower/BitBrowser-grade Web Management Console at GET /
- Full Local REST API for Profiles, Groups, Proxy Pool (+ Checker), Batch Ops,
  Recycle Bin, Fingerprint Preview, Cookie Import/Export, Clash/Mihomo routing,
  and AI Browser Actions
- CDP HTTP & WebSocket reverse proxy (/cdp/{profile_id}/...)
- Origin allowlist on WebSocket upgrades + optional Bearer token auth (FPBROWSER_API_TOKEN)
"""

from __future__ import annotations

import asyncio
import hashlib
import ipaddress
import json
import logging
import math
import os
import re
import sqlite3
import sys
import zipfile
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlparse

import aiohttp
import httpx
import websockets
from aiohttp import web

from . import __version__
from . import context as ctx
from . import process_guard
from .audit import AuditStore
from .bookmarks import BookmarkStore
from .config import (
    DEFAULT_API_HOST,
    DEFAULT_API_PORT,
    get_engine_path,
    get_home_dir,
    get_mihomo_path,
    get_web_dir,
)
from .email_code import fetch_profile_email_code, resolve_profile_email_api_url, validate_email_api_url
from .engine import explain_profile
from .extensions import ExtensionStore
from .kernels import KernelManager
from .manager import (
    BrowserLaunchError,
    BrowserManager,
    LiveScreenshotUnavailableError,
    _is_context_destroyed_error,
    _is_target_closed_error,
    start_options,
)
from .plugin_routes import discover_and_register_routes
from .process_guard import ProfileProcessGuard
from .profiles import (
    BrowserProfile,
    DEFAULT_GROUP_ID,
    ProfileStore,
    ProxyStore,
    SAFE_ID_RE,
    VALID_HEALTH_STATUSES,
    check_proxy_connectivity,
)
from .security_http import loopback_csrf_middleware
from .settings import SettingsStore, mask_api_key
from .syncer import WindowSyncer
from .transfer import normalize_cookie_import
from .window_layout import arrange_windows_by_pids

logger = logging.getLogger("fpbrowser.server")

TRUSTED_WS_ORIGINS = {"devtools://devtools", "chrome-devtools://devtools"}
WS_HEARTBEAT_SECONDS = 30
WEB_DIR = get_web_dir()


def _code_stamp() -> str:
    """Hash the shared runtime contract, never an executable or checkout path."""
    # Only register core routes: no manager, storage or plugin imports during
    # module initialization (plugins themselves can import this module).
    template = web.Application()
    _register_core_routes(template)
    routes = sorted((r.method, r.resource.canonical) for r in template.router.routes())
    digest = hashlib.sha256(json.dumps([__version__, routes]).encode())
    for path in sorted(WEB_DIR.rglob("*"), key=lambda p: p.relative_to(WEB_DIR).as_posix()):
        if path.is_file():
            digest.update(path.relative_to(WEB_DIR).as_posix().encode() + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _is_loopback_host(hostname: str) -> bool:
    h = hostname.strip("[]").rstrip(".").lower()
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def _origin_is_allowed(origin: str | None, host: str | None) -> bool:
    if origin is None:
        return True
    origin = origin.strip()
    if not origin or origin.lower() == "null":
        return False
    if origin in TRUSTED_WS_ORIGINS:
        return True
    try:
        parsed = urlparse(origin)
        if parsed.scheme not in ("http", "https"):
            return False
        ohost = (parsed.hostname or "").lower()
        rhost = (urlparse(f"//{host or ''}").hostname or "").lower()
        return _is_loopback_host(ohost) and _is_loopback_host(rhost)
    except ValueError:
        return False


@web.middleware
async def auth_middleware(request: web.Request, handler):
    token = ctx.lookup(request.app, ctx.API_TOKEN_KEY, "api_token")
    public_paths = ("/", "/health", "/favicon.ico")
    if token and request.path not in public_paths and not request.path.startswith("/static/"):
        auth = request.headers.get("Authorization", "")
        if auth != f"Bearer {token}":
            return web.json_response({"error": "Unauthorized"}, status=401)
    try:
        return await handler(request)
    except web.HTTPException:
        raise
    except (KeyError, FileNotFoundError) as exc:
        return web.json_response({"error": str(exc).strip("'")}, status=404)
    except (ValueError, re.error, zipfile.BadZipFile, httpx.InvalidURL) as exc:
        return web.json_response({"error": str(exc)}, status=400)
    except httpx.HTTPError:
        # Upstream error messages can contain private subscription URLs.
        return web.json_response({"error": "Upstream request failed"}, status=502)
    except Exception as exc:
        if isinstance(exc, TimeoutError) or type(exc).__name__ == "TimeoutError":
            return web.json_response({"error": str(exc), "code": "action_timeout"}, status=408)
        if _is_target_closed_error(exc):
            return web.json_response({"error": str(exc), "code": "target_closed"}, status=409)
        if isinstance(exc, BrowserLaunchError):
            return web.json_response({"error": str(exc), "code": "browser_start_failed"}, status=503)
        if request.path.endswith("/action") and _is_context_destroyed_error(exc):
            return web.json_response({"error": str(exc), "code": "context_destroyed"}, status=409)
        if isinstance(exc, LiveScreenshotUnavailableError):
            return web.json_response(
                {"error": str(exc), "code": "frame_unavailable"},
                status=409,
                headers={"Cache-Control": "no-store"},
            )
        if isinstance(exc, RuntimeError) and str(exc).startswith("防黑屏虚拟内存保护"):
            return web.json_response({"error": str(exc), "code": "memory_guard"}, status=409)
        logger.exception("API error on %s %s", request.method, request.path)
        return web.json_response({"error": str(exc)}, status=500)


class RequestParameterError(ValueError):
    """Invalid numeric parameter in an otherwise valid request object."""


def _invalid_constant(value: str) -> None:
    raise ValueError(f"Invalid JSON number: {value}")


async def _json_body(request: web.Request) -> dict[str, Any]:
    if not request.can_read_body:
        return {}
    try:
        raw = await request.text()
        if not raw.strip():
            return {}
        body = json.loads(raw, parse_constant=_invalid_constant)
    except (ValueError, LookupError, RecursionError) as exc:
        raise ValueError("Invalid JSON body") from exc
    if not isinstance(body, dict):
        raise ValueError("JSON request body must be an object")
    return body


def _int_param(value: Any, name: str, *, min_value: int = 0, max_value: int = 2**63 - 1) -> int:
    """Accept decimal query strings and JSON integers, never bool or truncated floats."""
    if isinstance(value, str) and re.fullmatch(r"[+-]?[0-9]+", value.strip()):
        try:
            value = int(value)
        except ValueError:
            raise RequestParameterError(f"{name} is too large") from None
    if type(value) is not int:
        raise RequestParameterError(f"{name} must be an integer")
    if value < min_value:
        raise RequestParameterError(f"{name} must be >= {min_value}")
    if value > max_value:
        raise RequestParameterError(f"{name} must be <= {max_value}")
    return value


def _nonnegative_float(value: Any, name: str) -> float:
    try:
        if isinstance(value, bool):
            raise ValueError
        number = float(value)
        if math.isfinite(number) and number >= 0:
            return number
    except (ValueError, TypeError, OverflowError):
        pass
    raise RequestParameterError(f"{name} must be a finite non-negative number")


def _profile_ids(body: dict[str, Any]) -> list[str]:
    ids = body.get("ids", [])
    if not isinstance(ids, list) or any(
        not isinstance(pid, str) or not SAFE_ID_RE.fullmatch(pid) for pid in ids
    ):
        raise ValueError("ids must be an array of profile IDs")
    return list(dict.fromkeys(ids))


# ---------------------------------------------------------------------------
# Web Console Static UI (GET / & /static/...)
# ---------------------------------------------------------------------------

def _install_console_cache(app: web.Application, mgr: BrowserManager) -> None:
    # data_version is comparable only across reads on the SAME connection. A
    # dedicated observer also sees commits from SDK writers and the WAL.
    observers: dict[Path, sqlite3.Connection] = {}
    cached_key = cached_body = None

    def revision() -> tuple:
        for path in (mgr.store.db_path, mgr.proxies.db_path):
            if path not in observers:
                observers[path] = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=0)
        versions = tuple(db.execute("PRAGMA data_version").fetchone()[0] for db in observers.values())
        subscriptions = getattr(getattr(mgr.clash, "store", None), "_file", None)
        stamp = None
        if isinstance(subscriptions, Path):
            try:
                stat = subscriptions.stat()
                stamp = stat.st_mtime_ns, stat.st_size, stat.st_ino
            except FileNotFoundError:
                pass
        return versions, stamp, mgr.conflict_runtime_key()

    @web.middleware
    async def cache(request: web.Request, handler):
        nonlocal cached_key, cached_body
        if request.path == "/" or request.path.startswith("/static/"):
            response = await handler(request)
            response.headers["Cache-Control"] = "no-cache"
            return response
        if (request.path != "/proxies/conflicts" or request.method != "GET"
                or not isinstance(mgr, BrowserManager) or not isinstance(mgr.store, ProfileStore)
                or not isinstance(mgr.proxies, ProxyStore)):
            return await handler(request)
        try:
            key = revision()
        except (OSError, sqlite3.Error):
            return await handler(request)
        if cached_body is not None and key == cached_key:
            return web.Response(body=cached_body, content_type="application/json", charset="utf-8")
        response = await handler(request)
        if response.status == 200:
            cached_key, cached_body = key, response.body
        return response

    async def close(_app: web.Application) -> None:
        for db in observers.values():
            db.close()
        observers.clear()

    # Keep both origin and authorization checks outside the cache on every hit.
    app.middlewares.append(cache)
    app.on_cleanup.append(close)


async def handle_web_index(_request: web.Request) -> web.StreamResponse:
    idx = WEB_DIR / "index.html"
    if not idx.is_file():
        return web.Response(status=404, text="Web console assets missing")
    return web.FileResponse(idx)


async def handle_favicon(_request: web.Request) -> web.Response:
    return web.Response(status=204)


# ---------------------------------------------------------------------------
# Health & System Info
# ---------------------------------------------------------------------------

def _system_memory() -> dict[str, Any]:
    sys_mem_fn = getattr(process_guard, "get_system_memory_status", None)
    if callable(sys_mem_fn):
        return sys_mem_fn()
    return {
        "phys_total_mb": 0.0, "phys_avail_mb": 0.0, "phys_used_pct": 0.0,
        "commit_total_mb": 0.0, "commit_avail_mb": 0.0, "commit_used_pct": 0.0,
        "pressure": "normal",
    }


def _memory_summary(running: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "running_rss_mb": round(sum(float(r.get("rss_mb") or 0.0) for r in running), 1),
        "running_commit_mb": round(sum(float(r.get("commit_mb") or 0.0) for r in running), 1),
        "system_memory": _system_memory(),
    }


async def handle_system_memory(request: web.Request) -> web.Response:
    running = ctx.get_manager(request.app).list_running()
    return web.json_response({"ok": True, "running_count": len(running), **_memory_summary(running)})


async def handle_trim_memory(request: web.Request) -> web.Response:
    body = await _json_body(request)
    profile_id = body.get("profile_id")
    if profile_id is not None and (not isinstance(profile_id, str) or not SAFE_ID_RE.fullmatch(profile_id)):
        raise ValueError("Invalid profile_id")
    include_foreground = body.get("include_foreground", False)
    if not isinstance(include_foreground, bool):
        raise ValueError("include_foreground must be a boolean")

    trim = getattr(ctx.get_manager(request.app), "trim_memory", None)
    if callable(trim):
        res = await trim(profile_id=profile_id, include_foreground=include_foreground)
    else:
        res = {
            "trimmed_profiles": 0, "skipped_active": 0,
            "before_ws_mb": 0.0, "after_ws_mb": 0.0, "freed_ws_mb": 0.0,
            "system_memory": _system_memory(),
        }
    return web.json_response({"ok": True, **res})


def _count(store: Any, **filters: Any) -> int:
    # Legacy SDK managers may only implement list().
    if callable(getattr(store, "count", None)):
        return store.count(**filters)
    return len(store.list(**filters))


async def handle_health(request: web.Request) -> web.Response:
    # Desktop only needs liveness here. Don't enumerate processes and stores
    # twice (or mistake a busy daemon for a different application).
    if request.headers.get("X-FPBrowser-Probe") == "desktop":
        return web.json_response({"status": "ok"})
    mgr: BrowserManager = ctx.get_manager(request.app)
    running = mgr.list_running()
    try:
        engine = str(get_engine_path())
    except FileNotFoundError as exc:
        engine = f"MISSING: {exc}"
    try:
        mihomo = str(get_mihomo_path())
    except FileNotFoundError:
        mihomo = None
    return web.json_response({
        "status": "ok",
        "engine": engine,
        "mihomo": mihomo,
        "profiles_total": _count(mgr.store),
        "recycle_bin_count": _count(mgr.store, only_deleted=True),
        "groups_count": _count(mgr.groups),
        "proxies_count": _count(mgr.proxies),
        "clash_nodes_count": len(mgr.clash.list_nodes()),
        "running_count": len(running),
        "running": running,
        **_memory_summary(running),
    })


def _windowed_exe(path: Path) -> bool:
    """Do not recommend an old console-subsystem build left in dist/."""
    try:
        with path.open("rb") as exe:
            if exe.read(2) != b"MZ":
                return False
            exe.seek(0x3C)
            exe.seek(int.from_bytes(exe.read(4), "little"))
            if exe.read(4) != b"PE\0\0":
                return False
            exe.seek(20 + 68, 1)  # COFF header + Subsystem offset in PE32 and PE32+
            return exe.read(2) == b"\x02\x00"
    except OSError:
        return False


def _mcp_stdio_entry() -> dict[str, Any]:
    home = get_home_dir()
    entry = {"command": "python", "args": ["-m", "fpbrowser", "mcp"], "cwd": str(home)}
    if getattr(sys, "frozen", False):
        entry.update(command=sys.executable, args=["mcp"])
    elif sys.platform == "win32":
        root = Path(__file__).resolve().parents[1]
        desktop = root / "dist" / "FPBrowser" / "FPBrowser.exe"
        if _windowed_exe(desktop):
            entry.update(command=str(desktop), args=["mcp"])
        else:
            entry["command"] = str(Path(sys.executable).with_name("pythonw.exe"))
            if home != root:
                # cwd is also the daemon ownership marker. A separate data home
                # need not contain an installed copy of the source package.
                entry["args"] = [str(root / "fpbrowser" / "desktop_entry.py"), "mcp"]
    if "FPBROWSER_HOME" in os.environ:
        entry["env"] = {"FPBROWSER_HOME": str(home)}
    return entry


async def _primary_running_count() -> int:
    """Best-effort visibility hint only; never redirect requests or forward credentials."""
    try:
        async with aiohttp.ClientSession(
            trust_env=False, timeout=aiohttp.ClientTimeout(total=0.08),
        ) as session:
            async with session.get(
                f"http://127.0.0.1:{DEFAULT_API_PORT}/health", allow_redirects=False,
            ) as response:
                if response.status == 200:
                    data = await response.json()
                    if isinstance(data, dict) and data.get("status") == "ok":
                        return max(0, int(data.get("running_count") or 0))
    except (aiohttp.ClientError, OSError, ValueError, TypeError, OverflowError):
        pass
    return 0


async def handle_system_info(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    running = mgr.list_running()
    listen_port = int(request.url.port or mgr._api_port or DEFAULT_API_PORT)
    owner_count = await _primary_running_count() if not running and listen_port != DEFAULT_API_PORT else 0
    host = request.headers.get("Host") or f"127.0.0.1:{request.app[ctx.PORT_KEY]}"
    try:
        engine = str(get_engine_path())
    except FileNotFoundError:
        engine = None
    try:
        mihomo = str(get_mihomo_path())
    except FileNotFoundError:
        mihomo = None
    return web.json_response({
        "service": "fpbrowser",
        "code_stamp": CODE_STAMP,
        "listen_port": listen_port,
        "split_brain_owner_port": DEFAULT_API_PORT if owner_count else None,
        "split_brain_running_count": owner_count,
        "api_base": f"http://{host}",
        "desktop_mode": bool(request.app.get(ctx.DESKTOP_MODE_KEY, False)),
        "engine_ready": bool(engine),
        "mihomo_ready": bool(mihomo),
        "auth_enabled": bool(ctx.lookup(request.app, ctx.API_TOKEN_KEY, "api_token")),
        "install_state": request.app[ctx.INSTALL_STATE_KEY],
        **_memory_summary(running),
        "mcp_stdio_config": {"mcpServers": {"fpbrowser": _mcp_stdio_entry()}},
        "counts": {
            "profiles": _count(mgr.store),
            "running": len(running),
            "groups": _count(mgr.groups),
            "proxies": _count(mgr.proxies),
            "clash_subs": len(mgr.clash.store.list_subscriptions()),
            "clash_nodes": len(mgr.clash.list_nodes()),
            "recycle_bin": _count(mgr.store, only_deleted=True),
        },
    })


async def handle_show_window(request: web.Request) -> web.Response:
    await _json_body(request)
    cb = ctx.lookup(request.app, ctx.ON_SHOW_WINDOW_KEY, "on_show_window")
    if callable(cb):
        cb()
        return web.json_response({"ok": True})
    return web.json_response({"ok": False, "note": "Not running in desktop client mode"})


async def handle_open_folder(request: web.Request) -> web.Response:
    """Open a known directory, never an arbitrary shell target or file."""
    body = await _json_body(request)
    if not isinstance(body, dict) or not isinstance(body.get("dry_run", False), bool):
        raise ValueError("Expected an object with optional boolean dry_run")
    home = get_home_dir().resolve()
    data = home / "data"
    folders = {"home": home, "data": data, "logs": data / "logs", "extensions": data / "extensions"}
    target = body.get("target")
    if target == "profile":
        pid = body.get("profile_id")
        if not isinstance(pid, str) or not SAFE_ID_RE.fullmatch(pid) or pid.endswith(".") or Path(pid).is_reserved():
            raise ValueError("Invalid profile_id")
        base = (data / "profiles").resolve()
        path = (base / pid).resolve()
        if path.parent != base:
            raise ValueError("Invalid profile directory")
    elif isinstance(target, str) and target in folders:
        path = folders[target].resolve()
    else:
        raise ValueError("Unknown folder target")
    if not path.is_relative_to(home) or (path.exists() and not path.is_dir()):
        raise ValueError("Not a directory under FPBROWSER_HOME")
    if not body.get("dry_run", False):
        if os.name != "nt":
            raise web.HTTPNotImplemented(text="Opening folders requires Windows")
        if target == "profile" and not path.is_dir():
            raise KeyError("Profile directory not found")
        path.mkdir(parents=True, exist_ok=True)
        os.startfile(str(path), "explore")
    return web.json_response({"ok": True, "path": str(path)})


async def handle_install_status(request: web.Request) -> web.Response:
    return web.json_response(request.app[ctx.INSTALL_STATE_KEY])


async def handle_install_engine(request: web.Request) -> web.Response:
    from .installer import install_engine, install_mihomo

    body = await _json_body(request)
    state = request.app[ctx.INSTALL_STATE_KEY]
    if state.get("status") == "running":
        return web.json_response(state, status=409)

    target = body.get("target", "chromium")
    if not isinstance(target, str):
        raise ValueError("target must be a string")
    target = target.strip().lower()
    force = bool(body.get("force", False))
    if target not in ("chromium", "mihomo", "both"):
        raise ValueError("target must be 'chromium', 'mihomo', or 'both'")

    state.update({"status": "running", "target": target, "message": f"正在下载并校验 {target}..."})

    async def _worker() -> None:
        try:
            if target in ("chromium", "both"):
                state["message"] = "正在下载并校验 Chromium 159 内核 (~205MB)..."
                await asyncio.to_thread(install_engine, force=force)
            if target in ("mihomo", "both"):
                state["message"] = "正在下载并校验 Mihomo (Clash.Meta) 内核 (~21MB)..."
                await asyncio.to_thread(install_mihomo, force=force)
            state.update({"status": "done", "message": f"{target} 安装并校验完成！"})
        except Exception as exc:
            state.update({"status": "error", "message": str(exc)})

    asyncio.create_task(_worker())
    return web.json_response(state, status=202)


async def handle_arrange_windows(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    mode = body.get("mode", "grid")
    if not isinstance(mode, str):
        raise ValueError("mode must be a string")
    mode = mode.strip().lower()
    pids = [r["pid"] for r in mgr.list_running() if r.get("pid")]
    res = await asyncio.to_thread(arrange_windows_by_pids, pids, mode=mode)
    return web.json_response(res)


# ---------------------------------------------------------------------------
# System Settings & Audit Logs API (/settings, /audit-logs)
# ---------------------------------------------------------------------------

def _record_api_audit(
    app: web.Application,
    action: str,
    *,
    target_type: str = "system",
    target_id: str = "",
    actor: str = "api",
    detail: dict[str, Any] | str | None = None,
) -> None:
    audit: AuditStore | None = ctx.lookup(app, ctx.AUDIT_KEY, "audit")
    if audit is None:
        return
    try:
        audit.record(
            action,
            target_type=target_type,
            target_id=target_id,
            actor=actor,
            detail=detail,
        )
    except Exception as exc:
        logger.debug("Audit record skipped (%s): %s", action, exc)


def _public_settings(values: dict[str, Any]) -> dict[str, Any]:
    raw = str(values.get("ai_api_key") or "")
    return {**values, "ai_api_key": mask_api_key(raw), "ai_api_key_configured": bool(raw)}


async def handle_get_settings(request: web.Request) -> web.Response:
    settings: SettingsStore = ctx.get_settings(request.app)
    return web.json_response({"settings": _public_settings(settings.get_all())})


async def handle_patch_settings(request: web.Request) -> web.Response:
    settings: SettingsStore = ctx.get_settings(request.app)
    body = await _json_body(request)
    body.pop("ai_api_key_configured", None)
    if str(body.get("ai_api_key", "")).startswith(("••••", "????")):
        body.pop("ai_api_key")
    for key in ("max_concurrent_launches", "bitbrowser_compat_port"):
        if key in body:
            body[key] = _int_param(body[key], key, min_value=1)
    if "min_free_commit_mb" in body:
        body["min_free_commit_mb"] = _int_param(
            body["min_free_commit_mb"],
            "min_free_commit_mb",
            min_value=1800,
            max_value=65536,
        )
    if "dwm_guard_mb" in body:
        body["dwm_guard_mb"] = _int_param(body["dwm_guard_mb"], "dwm_guard_mb", min_value=900, max_value=16384)
    # Mask before either response path, including a failed port-mirror update.
    updated = _public_settings(settings.update(**body))

    if "max_concurrent_launches" in body:
        guard = ctx.lookup(request.app, ctx.PROCESS_GUARD_KEY, "process_guard")
        if guard is not None and hasattr(guard, "set_max_concurrent_launches"):
            guard.set_max_concurrent_launches(int(updated["max_concurrent_launches"]))

    if "bitbrowser_compat_port_enabled" in body or "bitbrowser_compat_port" in body:
        from .compat_bitbrowser import get_port_mirror

        mirror = get_port_mirror(request.app)
        enabled = bool(updated.get("bitbrowser_compat_port_enabled", False))
        port = int(updated.get("bitbrowser_compat_port", 54345) or 54345)
        try:
            state = await mirror.toggle(enabled, port=port)
        except OSError as exc:
            return web.json_response({"ok": False, "error": str(exc), "settings": updated}, status=409)
        mgr = ctx.lookup(request.app, ctx.MANAGER_KEY, "manager")
        if mgr is not None and hasattr(mgr, "_compat_port"):
            mgr._compat_port = state["port"] if state.get("running") else None

    _record_api_audit(
        request.app,
        "settings.update",
        target_type="settings",
        target_id="global",
        detail={"keys": sorted(body.keys())},
    )
    return web.json_response({"ok": True, "settings": updated})


async def handle_list_audit_logs(request: web.Request) -> web.Response:
    audit: AuditStore = request.app[ctx.AUDIT_KEY]
    limit = _int_param(request.query.get("limit", "50"), "limit")
    offset = _int_param(request.query.get("offset", "0"), "offset")
    action = request.query.get("action") or None
    target_type = request.query.get("target_type") or None
    target_id = request.query.get("target_id") or None
    actor = request.query.get("actor") or None
    search = request.query.get("search") or None

    entries = audit.list(
        limit=limit,
        offset=offset,
        action=action,
        target_type=target_type,
        target_id=target_id,
        actor=actor,
        search=search,
    )
    total = audit.count(
        action=action,
        target_type=target_type,
        target_id=target_id,
        actor=actor,
        search=search,
    )
    return web.json_response({
        "entries": entries,
        "total": total,
        "limit": limit,
        "offset": offset,
    })


# ---------------------------------------------------------------------------
# Groups API
# ---------------------------------------------------------------------------

async def handle_list_groups(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    profiles = mgr.store.list()
    counts: dict[str, int] = {}
    for p in profiles:
        counts[p.group_id] = counts.get(p.group_id, 0) + 1
    out = []
    for g in mgr.groups.list():
        d = g.to_dict()
        d["profile_count"] = counts.get(g.id, 0)
        out.append(d)
    return web.json_response({"groups": out})


async def handle_create_group(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    grp = mgr.groups.create(
        name=body.get("name", ""),
        group_id=body.get("group_id"),
        sort_order=_int_param(body.get("sort_order", 10), "sort_order"),
        remark=body.get("remark", ""),
    )
    return web.json_response(grp.to_dict(), status=201)


async def handle_update_group(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    gid = request.match_info["id"]
    body = await _json_body(request)
    if "sort_order" in body:
        body["sort_order"] = _int_param(body["sort_order"], "sort_order")
    grp = mgr.groups.update(gid, **body)
    return web.json_response(grp.to_dict())


async def handle_delete_group(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    gid = request.match_info["id"]
    with mgr.store.storage.write_transaction():
        if gid == DEFAULT_GROUP_ID:
            raise ValueError("Cannot delete the built-in default group")
        if not mgr.groups.get(gid):
            raise KeyError(f"Group {gid} not found")
        reassigned = mgr.store.reassign_group(gid, DEFAULT_GROUP_ID)
        mgr.groups.delete(gid)
    return web.json_response({"deleted": gid, "reassigned_profiles": reassigned})


# ---------------------------------------------------------------------------
# Proxy Pool & Connectivity Checker API
# ---------------------------------------------------------------------------

async def handle_list_proxies(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    profiles = mgr.store.list()
    usage: dict[str, int] = {}
    for p in profiles:
        if p.proxy_id:
            usage[p.proxy_id] = usage.get(p.proxy_id, 0) + 1
    items = []
    for px in mgr.proxies.list():
        d = px.to_dict()
        d["used_by_count"] = usage.get(px.id, 0)
        items.append(d)
    return web.json_response({"proxies": items})


async def handle_create_proxy(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    if "port" in body:
        body["port"] = _int_param(body["port"], "port", min_value=1, max_value=65535)
    item = mgr.proxies.create(**body)
    return web.json_response(item.to_dict(), status=201)


async def handle_batch_import_proxies(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    text = body.get("text") or ""
    default_type = body.get("default_type") or "socks5"
    created = mgr.proxies.batch_import(text, default_type=default_type)
    return web.json_response(
        {"imported": len(created), "proxies": [x.to_dict() for x in created]},
        status=201,
    )


async def handle_update_proxy(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    body = await _json_body(request)
    if "port" in body:
        body["port"] = _int_param(body["port"], "port", min_value=1, max_value=65535)
    item = mgr.proxies.update(pid, **body)
    return web.json_response(item.to_dict())


async def handle_delete_proxy(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    with mgr.store.storage.write_transaction() as conn:
        if not mgr.proxies.delete(pid):
            raise KeyError(f"Proxy {pid} not found")
        # Recycled profiles must not regain a dangling binding on restore.
        count = conn.execute(
            "UPDATE profiles SET proxy_id = NULL, updated_at = strftime('%Y-%m-%dT%H:%M:%SZ','now') "
            "WHERE proxy_id = ?", (pid,),
        ).rowcount
    return web.json_response({"deleted": pid, "unbound_profiles": count})


async def handle_check_proxy(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    proxy_id = body.get("proxy_id")
    proxy_url = body.get("proxy_url")
    if proxy_id:
        item = mgr.proxies.get(proxy_id)
        if not item:
            raise KeyError(f"Proxy {proxy_id} not found")
        proxy_url = item.to_url()
    if not proxy_url:
        raise ValueError("Provide either `proxy_id` or `proxy_url`")
    from .proxy_service import async_check_proxy_connectivity

    dialer_cfg = str(mgr.settings.get("proxy_chain_dialer", "auto") or "auto")
    res = await async_check_proxy_connectivity(proxy_url, dialer=dialer_cfg)
    if proxy_id:
        mgr.proxies.record_check(proxy_id, res)
    return web.json_response({"proxy_id": proxy_id, **res})


# ---------------------------------------------------------------------------
# Profiles CRUD, Batch Operations & Recycle Bin
# ---------------------------------------------------------------------------

def _profile_response(profile: BrowserProfile) -> dict[str, Any]:
    data = profile.to_dict()
    data["has_email_api"] = bool(resolve_profile_email_api_url(profile))
    return data


async def handle_list_profiles(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    group_id = request.query.get("group_id") or None
    search = request.query.get("search") or None
    tag = request.query.get("tag") or None
    health = request.query.get("health") or None
    if health is not None and health not in VALID_HEALTH_STATUSES:
        raise ValueError("Invalid health filter")
    status_filter = request.query.get("status") or None
    offset = _int_param(request.query.get("offset", "0"), "offset")
    limit = _int_param(request.query["limit"], "limit") if "limit" in request.query else None

    running_map = {r["profile_id"]: r for r in mgr.list_running()}
    groups_map = {g.id: g.name for g in mgr.groups.list()}
    proxies_map = {px.id: px.to_dict() for px in mgr.proxies.list()}
    items = []
    profiles = mgr.store.list(group_id=group_id, search=search, tag=tag, health_status=health)
    for p in profiles:
        is_run = p.id in running_map
        if status_filter == "running" and not is_run:
            continue
        if status_filter == "stopped" and is_run:
            continue
        d = _profile_response(p)
        d["running"] = is_run
        d["group_name"] = groups_map.get(p.group_id, "未分组")
        if p.proxy_id and p.proxy_id in proxies_map:
            d["proxy_pool_item"] = proxies_map[p.proxy_id]
        if is_run:
            d["runtime"] = running_map[p.id]
        items.append(d)

    total = len(items)
    if offset or limit is not None:
        items = items[offset : None if limit is None else offset + limit]
    result = {"profiles": items, "total": total}
    if request.query.get("include_index") == "1":
        # Cross-module selectors need all profiles, not credentials or the current page.
        unfiltered = mgr.store.list() if group_id or search or tag or health else profiles
        result["index"] = [
            {
                "id": p.id, "seq_no": p.seq_no, "name": p.name, "tags": p.tags,
                "health_status": p.health_status,
                "has_email_api": bool(resolve_profile_email_api_url(p)),
                "group_id": p.group_id, "group_name": groups_map.get(p.group_id, "未分组"),
                "running": p.id in running_map,
                "runtime": {"cdp_port": running_map.get(p.id, {}).get("cdp_port")},
            }
            for p in unfiltered
        ]
    return web.json_response(result)


def _validate_profile_fields(body: dict[str, Any], mgr: BrowserManager) -> None:
    body.pop("has_email_api", None)
    for key in ("email_api_url", "health_note"):
        if key in body and not isinstance(body[key], str):
            raise ValueError(f"{key} must be a string")
    if "email_api_url" in body:
        url = body["email_api_url"].strip()
        body["email_api_url"] = validate_email_api_url(url) if url else ""
    if "health_status" in body and body["health_status"] not in VALID_HEALTH_STATUSES:
        raise ValueError("Invalid health_status")
    for key in ("hardware_concurrency", "device_memory", "screen_width", "screen_height"):
        value = body.get(key)
        if value is not None and (type(value) is not int or not 0 < value <= 2**31 - 1):
            raise ValueError(f"{key} must be a positive integer or null")
    for key in ("tags", "startup_urls", "extensions", "extra_args"):
        if key in body and (
            not isinstance(body[key], list) or not all(isinstance(x, str) for x in body[key])
        ):
            raise ValueError(f"{key} must be a list of strings")
    for key in ("clash_filter", "clash_node", "clash_sub", "proxy_id", "proxy", "dynamic_proxy_url",
                "anchor", "kernel_id", "locale", "timezone", "webrtc_ip", "geolocation"):
        if body.get(key) is not None and not isinstance(body[key], str):
            raise ValueError(f"{key} must be a string or null")
    if "auto_rotate_fingerprint" in body and not isinstance(body["auto_rotate_fingerprint"], bool):
        raise ValueError("auto_rotate_fingerprint must be a boolean")
    if body.get("clash_filter"):
        re.compile(body["clash_filter"], re.I)
    if body.get("proxy_id") and not mgr.proxies.get(body["proxy_id"]):
        raise KeyError("Proxy not found")
    if "deleted_at" in body:
        raise ValueError("Use the delete or recycle-bin routes to change deletion state")


async def handle_create_profile(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    _validate_profile_fields(body, mgr)
    prof = mgr.store.create(**body)
    _record_api_audit(
        request.app,
        "profile.create",
        target_type="profile",
        target_id=prof.id,
        detail={"name": prof.name, "group_id": prof.group_id, "platform": prof.platform},
    )
    return web.json_response(_profile_response(prof), status=201)


async def handle_batch_create_profiles(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    count = _int_param(body.pop("count", 5), "count", min_value=1, max_value=100)
    prefix = str(body.pop("prefix", "Env"))
    _validate_profile_fields(body, mgr)
    created = mgr.store.batch_create(count=count, prefix=prefix, **body)
    return web.json_response(
        {"created": len(created), "profiles": [_profile_response(p) for p in created]},
        status=201,
    )


async def handle_get_profile(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    prof = mgr.store.get(pid, include_deleted=True)
    if not prof:
        raise KeyError(f"Profile {pid} not found")
    d = _profile_response(prof)
    rb = mgr.get_running(pid)
    d["running"] = rb is not None
    if rb:
        d["runtime"] = rb.summary()
    return web.json_response(d)


async def handle_update_profile(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    body = await _json_body(request)
    _validate_profile_fields(body, mgr)
    prof = mgr.store.update(pid, **body)
    return web.json_response(_profile_response(prof))


async def handle_delete_profile(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    permanent = request.query.get("permanent", "true").lower() in ("1", "true", "yes")
    wipe = request.query.get("wipe", "true").lower() in ("1", "true", "yes")
    await mgr.stop(pid)
    if permanent:
        ok = mgr.store.delete(pid, wipe_data=wipe)
    else:
        ok = mgr.store.soft_delete(pid)
    if not ok:
        raise KeyError(f"Profile {pid} not found")
    _record_api_audit(
        request.app,
        "profile.delete" if permanent else "profile.soft_delete",
        target_type="profile",
        target_id=pid,
        detail={"permanent": permanent, "wiped": wipe if permanent else False},
    )
    return web.json_response({"deleted": pid, "permanent": permanent, "wiped": wipe if permanent else False})


async def handle_clone_profile(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    body = await _json_body(request)
    clones = mgr.store.clone(
        pid,
        count=_int_param(body.get("count", 1), "count", min_value=1, max_value=50),
        new_seed=bool(body.get("new_seed", True)),
        copy_proxy=bool(body.get("copy_proxy", True)),
    )
    return web.json_response({"cloned": len(clones), "profiles": [_profile_response(c) for c in clones]}, status=201)


async def handle_explain_profile(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    prof = mgr.store.get(pid)
    if not prof:
        raise KeyError(f"Profile {pid} not found")
    report = await asyncio.to_thread(
        explain_profile,
        prof,
        kernel_manager=ctx.lookup(request.app, ctx.KERNELS_KEY, "kernels"),
        settings=ctx.lookup(request.app, ctx.SETTINGS_KEY, "settings"),
    )
    return web.json_response(report)


async def handle_preview_fingerprint(request: web.Request) -> web.Response:
    """Preview real C++ composed hardware fingerprint for an unsaved profile draft."""
    body = await _json_body(request)
    draft = BrowserProfile.from_dict({
        "id": "preview-draft",
        "name": "preview",
        **{k: v for k, v in body.items() if v is not None and v != ""},
    })
    # Never trigger live geoip network probes during instant form preview
    draft.geoip = False
    draft.proxy = None
    report = await asyncio.to_thread(
        explain_profile,
        draft,
        kernel_manager=ctx.lookup(request.app, ctx.KERNELS_KEY, "kernels"),
        settings=ctx.lookup(request.app, ctx.SETTINGS_KEY, "settings"),
    )
    return web.json_response(report)


def _start_kwargs(body: dict[str, Any], start: Callable[..., Any]) -> dict[str, Any]:
    kwargs: dict[str, Any] = {"headless": body.get("headless")}
    rotate_fp = body.get("rotate_fingerprint")
    if rotate_fp is not None and not isinstance(rotate_fp, bool):
        raise ValueError("rotate_fingerprint must be a boolean")
    if rotate_fp is not None:
        kwargs["rotate_fingerprint"] = rotate_fp
    silent = body.get("silent")
    actor = body.get("actor")
    if silent is not None and not isinstance(silent, bool):
        raise ValueError("silent must be a boolean")
    if actor is not None and not isinstance(actor, str):
        raise ValueError("actor must be a string")
    kwargs.update(start_options(start, actor=actor or "api", silent=silent))
    return kwargs


async def handle_batch_start(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    ids = _profile_ids(body)
    batch_kwargs = _start_kwargs(body, mgr.batch_start)
    batch_kwargs["delay_s"] = _nonnegative_float(body.get("delay_s", 0.25), "delay_s")
    res = await mgr.batch_start(ids, **batch_kwargs)
    return web.json_response({"results": res})


async def handle_batch_stop(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    ids = _profile_ids(body)
    res = await mgr.batch_stop(ids)
    return web.json_response({"results": res})


async def handle_stop_all(request: web.Request) -> web.Response:
    await _json_body(request)
    mgr: BrowserManager = ctx.get_manager(request.app)
    ids = [r["profile_id"] for r in mgr.list_running()]
    await mgr.stop_all()
    return web.json_response({"stopped_count": len(ids), "stopped_ids": ids})


async def handle_batch_move_group(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    gid = body.get("group_id") or DEFAULT_GROUP_ID
    if not mgr.groups.get(gid):
        raise KeyError(f"Group {gid} not found")
    moved = mgr.store.move_to_group(_profile_ids(body), gid)
    return web.json_response({"moved": moved, "group_id": gid})


async def handle_batch_health(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    ids = _profile_ids(body)
    if not ids:
        raise ValueError("At least one profile ID is required")
    status = body.get("health_status")
    if status not in VALID_HEALTH_STATUSES:
        raise ValueError("Invalid health_status")
    updated = mgr.store.batch_set_health(ids, status, body.get("health_note", ""))
    return web.json_response({"updated": updated, "health_status": status})


async def handle_fetch_email_code(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    prof = mgr.store.get(pid)
    if prof is None:
        raise KeyError(f"Profile {pid} not found")
    body = await _json_body(request)
    mode = str(body.get("mode") or "otp").strip().lower()
    if mode not in ("otp", "link"):
        raise ValueError("mode must be 'otp' or 'link'")
    timeout_ms = _int_param(body.get("timeout_ms", 10000), "timeout_ms", min_value=0, max_value=60000)
    poll_ms = _int_param(body.get("poll_interval_ms", 2000), "poll_interval_ms", min_value=200, max_value=15000)
    res = await fetch_profile_email_code(
        prof,
        api_url=body.get("api_url"),
        mode=mode,
        pattern=body.get("pattern"),
        subject_contains=body.get("subject_contains"),
        sender_contains=body.get("sender_contains"),
        timeout_ms=timeout_ms,
        poll_interval_ms=poll_ms,
    )
    return web.json_response(res)


async def handle_batch_new_fingerprint(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    ids = _profile_ids(body)
    updated = []
    skipped_running = []
    for pid in ids:
        if mgr.get_running(pid) is not None:
            skipped_running.append(pid)
            continue
        if mgr.store.get(pid):
            p = mgr.store.rotate_seed(pid)
            updated.append({"profile_id": pid, "seed": p.seed})
    return web.json_response({"updated": updated, "skipped_running": skipped_running})


async def handle_batch_clear_cache(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    ids = _profile_ids(body)
    types = body.get("types") or ["cache"]
    results = []
    for pid in ids:
        if mgr.get_running(pid):
            await mgr.stop(pid)
        results.append(mgr.store.clear_cache(pid, types))
    return web.json_response({"results": results})


async def handle_batch_delete(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    ids = _profile_ids(body)
    permanent = body.get("permanent", False)
    if not isinstance(permanent, bool):
        raise ValueError("permanent must be a boolean")
    done = []
    for pid in ids:
        await mgr.stop(pid)
        ok = mgr.store.delete(pid, wipe_data=True) if permanent else mgr.store.soft_delete(pid)
        if ok:
            done.append(pid)
    return web.json_response({"deleted": done, "permanent": permanent})


# Recycle Bin
async def handle_recycle_bin_list(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    groups_map = {g.id: g.name for g in mgr.groups.list()}
    items = []
    for p in mgr.store.list(only_deleted=True):
        d = _profile_response(p)
        d["group_name"] = groups_map.get(p.group_id, "未分组")
        items.append(d)
    return web.json_response({"profiles": items, "total": len(items)})


async def handle_recycle_bin_restore(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    ids = _profile_ids(body)
    group_id = body.get("group_id") or None
    if group_id and not mgr.groups.get(group_id):
        raise KeyError(f"Group {group_id} not found")
    restored = []
    for pid in ids:
        p = mgr.store.restore(pid, group_id=group_id)
        restored.append(p.id)
    return web.json_response({"restored": restored})


async def handle_recycle_bin_empty(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    # An explicit empty selection must never mean "purge everything".
    deleted = {p.id for p in mgr.store.list(only_deleted=True)}
    targets = _profile_ids(body) if "ids" in body else list(deleted)
    if any(pid not in deleted for pid in targets):
        raise ValueError("Only recycled profiles can be purged")
    purged = []
    for pid in targets:
        await mgr.stop(pid)
        profile = mgr.store.get(pid, include_deleted=True)
        if profile and profile.deleted_at and mgr.store.delete(pid, wipe_data=True):
            purged.append(pid)
    return web.json_response({"purged": purged})


# ---------------------------------------------------------------------------
# Lifecycle, Live Preview, Cookies & AI Actions
# ---------------------------------------------------------------------------

async def handle_profile_status(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    profile = mgr.store.get(pid)
    if profile is None:
        # Resolve only unambiguous live records without decoding the entire profile store.
        with mgr.store.storage.read_connection() as conn:
            matches = conn.execute(
                "SELECT id FROM profiles WHERE (deleted_at IS NULL OR deleted_at = '') "
                "AND (name = ? OR (seq_no > 0 AND CAST(seq_no AS TEXT) = ?)) LIMIT 2",
                (pid, pid.removeprefix("#")),
            ).fetchall()
        if len(matches) == 1:
            profile = mgr.store.get(matches[0]["id"])
    if profile is None:
        raise KeyError(pid)
    rb = mgr.get_running(profile.id)
    return web.json_response({
        "ok": True, "profile_id": profile.id, "seq_no": profile.seq_no, "name": profile.name,
        "running": rb is not None, "runtime": rb.summary() if rb else None,
        "health_status": profile.health_status, "health_note": profile.health_note,
        "proxy_id": profile.proxy_id, "clash_node": profile.clash_node,
    })


async def handle_start_profile(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    body = await _json_body(request)
    info = await mgr.start(pid, **_start_kwargs(body, mgr.start))
    silent = body.get("silent")
    keep_hidden = silent is True or (info.get("silent") is True and silent is not False)
    if info.get("already_running") and not keep_hidden:
        with suppress(Exception):
            await mgr.focus(pid)
    host = request.headers.get("Host") or f"127.0.0.1:{request.app[ctx.PORT_KEY]}"
    info["proxied_cdp_url"] = f"http://{host}/cdp/{pid}"
    return web.json_response(info)


async def handle_focus_profile(request: web.Request) -> web.Response:
    await _json_body(request)
    mgr: BrowserManager = ctx.get_manager(request.app)
    return web.json_response(await mgr.focus(request.match_info["id"]))


async def handle_window_visibility(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    pid = request.match_info.get("id")
    visible = body.get("visible")
    focus = body.get("focus", pid is not None)
    if not isinstance(visible, bool) or not isinstance(focus, bool):
        raise ValueError("visible and focus must be booleans")
    if pid is not None:
        result = await mgr.set_window_visibility(pid, visible=visible, focus=focus)
    else:
        ids = _profile_ids(body) if "ids" in body else None
        result = await mgr.batch_set_window_visibility(ids, visible=visible, focus=focus)
    return web.json_response(result)


async def handle_stop_profile(request: web.Request) -> web.Response:
    await _json_body(request)
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    stopped = await mgr.stop(pid)
    return web.json_response({"profile_id": pid, "stopped": stopped})


async def handle_live_screenshot(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    if not mgr.get_running(pid):
        raise ValueError(f"Profile {pid!r} is not running")
    full_page = request.query.get("full_page", "false").lower() in ("1", "true")
    png = await mgr.screenshot_bytes(pid, full_page=full_page, live_only=not full_page)
    return web.Response(body=png, content_type="image/png", headers={"Cache-Control": "no-store"})


async def handle_import_cookies(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    body = await _json_body(request)
    domain = body.get("default_domain") or ""
    if not isinstance(domain, str):
        raise ValueError("default_domain must be a string")
    res = await mgr.import_cookies_text(pid, normalize_cookie_import(body.get("text")), default_domain=domain)
    return web.json_response({"ok": True, **res})


async def handle_action(request: web.Request) -> web.Response:
    """Unified AI action endpoint: POST /profiles/{id}/action"""
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    body = await _json_body(request)
    act = body.get("action", "")
    if not isinstance(act, str):
        raise ValueError("action must be a string")
    act = act.strip().lower()

    if act == "goto":
        res = await mgr.goto(
            pid,
            body["url"],
            wait_until=body.get("wait_until", "domcontentloaded"),
            timeout_ms=_int_param(body.get("timeout_ms", 30000), "timeout_ms"),
        )
    elif act == "snapshot":
        res = await mgr.snapshot(
            pid,
            max_elements=_int_param(body.get("max_elements", 120), "max_elements"),
            max_text_chars=_int_param(body.get("max_text_chars", 6000), "max_text_chars"),
        )
    elif act == "click":
        res = await mgr.click(
            pid,
            ref=body.get("ref"),
            selector=body.get("selector"),
            x=body.get("x"),
            y=body.get("y"),
            timeout_ms=_int_param(body.get("timeout_ms", 15000), "timeout_ms"),
        )
    elif act == "type":
        res = await mgr.type_text(
            pid,
            body["text"],
            ref=body.get("ref"),
            selector=body.get("selector"),
            clear_first=bool(body.get("clear_first", True)),
            press_enter=bool(body.get("press_enter", False)),
            timeout_ms=_int_param(body.get("timeout_ms", 15000), "timeout_ms"),
        )
    elif act == "scroll":
        res = await mgr.scroll(
            pid,
            delta_y=_int_param(body.get("delta_y", 500), "delta_y", min_value=-(2**31)),
            delta_x=_int_param(body.get("delta_x", 0), "delta_x", min_value=-(2**31)),
        )
    elif act == "press_key":
        res = await mgr.press_key(pid, body["key"])
    elif act in ("eval", "evaluate"):
        val = await mgr.eval_js(pid, body["expression"])
        res = {"result": val}
    elif act == "wait_for":
        res = await mgr.wait_for(
            pid, selector=body.get("selector"), ref=body.get("ref"), state=body.get("state", "visible"),
            timeout_ms=_int_param(body.get("timeout_ms", 15000), "timeout_ms"),
        )
    elif act == "screenshot":
        res = await mgr.screenshot(
            pid,
            full_page=bool(body.get("full_page", False)),
            filename=body.get("filename"),
        )
    elif act == "get_cookies":
        res = {"cookies": await mgr.get_cookies(pid, body.get("urls"))}
    elif act == "set_cookies":
        res = await mgr.set_cookies(pid, body.get("cookies", []))
    elif act == "tabs":
        res = await mgr.manage_tabs(
            pid,
            action=body.get("tab_action", "list"),
            index=_int_param(body["index"], "index") if body.get("index") is not None else None,
            url=body.get("url"),
        )
    elif act == "open_tab_stealth":
        res = await mgr.open_tab_stealth(pid, body["url"])
    elif act == "detach_cdp":
        rb = mgr.get_running(pid)
        if rb is not None:
            await mgr._detach_playwright(rb)
        res = {"detached": True}
    else:
        raise ValueError(
            f"Unknown action {act!r}. Supported: goto, snapshot, click, type, scroll, "
            "press_key, eval, evaluate, wait_for, screenshot, get_cookies, set_cookies, tabs"
        )
    return web.json_response({"ok": True, "profile_id": pid, "action": act, "data": res})


# ---------------------------------------------------------------------------
# Clash / Mihomo Subscription & Node Routing API
# ---------------------------------------------------------------------------

async def handle_clash_status(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    return web.json_response(mgr.clash.status())


async def handle_clash_list_subs(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    return web.json_response({"subscriptions": mgr.clash.store.list_subscriptions()})


async def handle_clash_add_sub(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    res = await asyncio.to_thread(
        mgr.clash.store.add_or_update,
        body.get("name") or body.get("sub_id") or "default",
        sub_id=body.get("sub_id"),
        url=body.get("url"),
        yaml_content=body.get("yaml_content"),
        file_path=body.get("file_path"),
        fetch_proxy=body.get("fetch_proxy"),
    )
    if mgr.clash.is_running():
        await mgr.clash.ensure_running_and_sync()
    return web.json_response(res, status=201)


async def handle_clash_refresh_sub(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    sub_id = request.match_info.get("id")
    body = await _json_body(request)
    res = await asyncio.to_thread(
        mgr.clash.store.refresh,
        sub_id,
        fetch_proxy=body.get("fetch_proxy"),
    )
    if mgr.clash.is_running():
        await mgr.clash.ensure_running_and_sync()
    return web.json_response({"refreshed": res})


async def handle_clash_delete_sub(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    sub_id = request.match_info["id"]
    ok = mgr.clash.store.remove(sub_id)
    if not ok:
        raise KeyError(f"Subscription {sub_id} not found")
    if mgr.clash.is_running():
        await mgr.clash.ensure_running_and_sync()
    return web.json_response({"deleted": sub_id})


async def handle_clash_list_nodes(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pattern = request.query.get("filter") or None
    sub_id = request.query.get("sub") or None
    include_info = request.query.get("include_info", "false").lower() in ("1", "true", "yes")
    nodes = mgr.clash.list_nodes(pattern=pattern, sub_id=sub_id, include_info=include_info)
    return web.json_response({"count": len(nodes), "nodes": nodes})


async def handle_clash_test_nodes(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    body = await _json_body(request)
    results = await mgr.clash.test_nodes(
        pattern=body.get("filter"),
        sub_id=body.get("sub"),
        timeout_ms=_int_param(body.get("timeout_ms", 5000), "timeout_ms"),
        limit=_int_param(body.get("limit", 30), "limit"),
    )
    return web.json_response({"count": len(results), "results": results})


# ---------------------------------------------------------------------------
# CDP Reverse Proxy (Playwright connect_over_cdp compatible)
# ---------------------------------------------------------------------------

async def _resolve_cdp_profile(request: web.Request) -> str:
    pid = request.match_info.get("id")
    if not pid:
        qs = parse_qs(request.query_string)
        pid = (qs.get("profile") or qs.get("fingerprint") or [None])[0]
    if not pid:
        raise ValueError("Missing profile id in URL path (/cdp/{id}/...) or ?profile=<id>")
    return pid


async def handle_cdp_json_version(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = await _resolve_cdp_profile(request)
    rb = mgr.get_running(pid)
    if rb is None:
        await mgr.start(pid)
        rb = mgr.get_running(pid)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
        async with s.get(f"{rb.cdp_url}/json/version") as resp:
            data = await resp.json()
    host = request.headers.get("Host") or f"127.0.0.1:{request.app[ctx.PORT_KEY]}"
    orig_ws = data.get("webSocketDebuggerUrl", "")
    tail = orig_ws.split("/devtools/")[-1] if "/devtools/" in orig_ws else ""
    data["webSocketDebuggerUrl"] = f"ws://{host}/cdp/{pid}/devtools/{tail}"
    return web.json_response(data)


async def handle_cdp_json_list(request: web.Request) -> web.Response:
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = await _resolve_cdp_profile(request)
    rb = mgr.get_running(pid)
    if rb is None:
        await mgr.start(pid)
        rb = mgr.get_running(pid)
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=5)) as s:
        async with s.get(f"{rb.cdp_url}/json/list") as resp:
            data = await resp.json()
    host = request.headers.get("Host") or f"127.0.0.1:{request.app[ctx.PORT_KEY]}"
    for entry in data:
        if "webSocketDebuggerUrl" in entry and "/devtools/" in entry["webSocketDebuggerUrl"]:
            tail = entry["webSocketDebuggerUrl"].split("/devtools/")[-1]
            entry["webSocketDebuggerUrl"] = f"ws://{host}/cdp/{pid}/devtools/{tail}"
    return web.json_response(data)


async def handle_cdp_ws(request: web.Request) -> web.StreamResponse:
    if not _origin_is_allowed(request.headers.get("Origin"), request.headers.get("Host")):
        return web.Response(status=403, text="Forbidden: untrusted WebSocket origin\n")
    mgr: BrowserManager = ctx.get_manager(request.app)
    pid = request.match_info["id"]
    path = request.match_info["path"]
    rb = mgr.get_running(pid)
    if rb is None:
        await mgr.start(pid)
        rb = mgr.get_running(pid)

    ws = web.WebSocketResponse(heartbeat=WS_HEARTBEAT_SECONDS)
    await ws.prepare(request)
    target = f"ws://127.0.0.1:{rb.cdp_port}/devtools/{path}"

    rb.active_cdp_clients += 1
    try:
        async with websockets.connect(
            target, max_size=None, ping_interval=None, ping_timeout=None
        ) as cdp_ws:
            async def c2d():
                async for msg in ws:
                    if msg.type in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                        await cdp_ws.send(msg.data)
                    elif msg.type in (aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.CLOSING, aiohttp.WSMsgType.CLOSED):
                        break

            async def d2c():
                async for msg in cdp_ws:
                    if isinstance(msg, str):
                        await ws.send_str(msg)
                    else:
                        await ws.send_bytes(msg)

            # A client disconnect may cancel the handler itself. In either
            # direction, drain both pumps before closing the upstream socket.
            async with asyncio.TaskGroup() as group:
                pumps = (group.create_task(c2d()), group.create_task(d2c()))
                _, pending = await asyncio.wait(pumps, return_when=asyncio.FIRST_COMPLETED)
                for task in pending:
                    task.cancel()
    except Exception as exc:
        logger.debug("CDP WS closed for %s: %s", pid, exc)
    finally:
        rb.active_cdp_clients -= 1
    return ws


def create_app(
    *,
    manager: BrowserManager | None = None,
    port: int = DEFAULT_API_PORT,
    api_token: str | None = None,
    compat_port: int | None = None,
    desktop_mode: bool = False,
    on_show_window: Callable[[], None] | None = None,
) -> web.Application:
    if sys.stdout is None or sys.stderr is None:
        from .logging_setup import setup_logging

        setup_logging()
    app = web.Application(middlewares=[loopback_csrf_middleware, auth_middleware])
    mgr = manager or BrowserManager(ProfileStore(), api_port=port)

    # Wire shared v2 stores/services cleanly (tolerant of lightweight mock managers in unit tests)
    storage = getattr(getattr(mgr, "store", None), "storage", None)
    db_path = getattr(getattr(mgr, "store", None), "db_path", None)
    data_dir = db_path.parent if isinstance(db_path, Path) else None

    settings_store = getattr(mgr, "settings", None)
    if not isinstance(settings_store, SettingsStore):
        settings_store = SettingsStore(storage=storage) if storage is not None else SettingsStore(db_path=db_path)

    audit_store = getattr(mgr, "audit", None)
    if not isinstance(audit_store, AuditStore):
        audit_store = AuditStore(storage=storage) if storage is not None else AuditStore(db_path=db_path)

    kernel_mgr = getattr(mgr, "kernels", None)
    if not isinstance(kernel_mgr, KernelManager):
        kernel_mgr = KernelManager(settings=settings_store)

    ext_store = getattr(mgr, "extensions", None)
    if not isinstance(ext_store, ExtensionStore):
        ext_store = ExtensionStore(
            extensions_dir=(data_dir / "extensions") if data_dir is not None else None,
            storage=storage,
            db_path=None if storage is not None else db_path,
        )

    bm_store = getattr(mgr, "bookmarks", None)
    if not isinstance(bm_store, BookmarkStore):
        bm_store = BookmarkStore(storage=storage) if storage is not None else BookmarkStore(db_path=db_path)

    guard = getattr(mgr, "process_guard", None)
    if not isinstance(guard, ProfileProcessGuard):
        limit = int(settings_store.get("max_concurrent_launches", 6) or 6)
        guard = ProfileProcessGuard(max_concurrent_launches=limit)

    syncer = getattr(mgr, "syncer", None)
    if not isinstance(syncer, WindowSyncer):
        syncer = WindowSyncer(mgr)
        try:
            mgr.syncer = syncer  # type: ignore[attr-defined]
        except Exception:
            pass

    ctx.AppContext(
        manager=mgr, port=port,
        api_token=api_token if api_token is not None else os.environ.get("FPBROWSER_API_TOKEN"),
        desktop_mode=desktop_mode, on_show_window=on_show_window,
        settings=settings_store, audit=audit_store, kernels=kernel_mgr,
        extension_store=ext_store, bookmark_store=bm_store,
        process_guard=guard, syncer=syncer,
    ).bind(app)

    # Web Console UI
    _install_console_cache(app, mgr)
    _register_core_routes(app)

    # Auto-discover and mount v2 plugin route modules (idempotent):
    # routes_network_kernel, routes_assets, routes_sync_rpa, compat_bitbrowser
    discover_and_register_routes(app)

    from .compat_bitbrowser import get_port_mirror

    mirror = get_port_mirror(app)
    try:
        mgr._port_mirror = mirror  # type: ignore[attr-defined]
    except Exception:
        pass

    async def on_startup(application: web.Application) -> None:
        from . import logging_setup

        getattr(logging_setup, "install_asyncio_exception_filter", lambda *_: None)(asyncio.get_running_loop())
        st: SettingsStore = ctx.get_settings(application)
        m = get_port_mirror(application)
        want_port: int | None = compat_port
        if want_port is None and st.get("bitbrowser_compat_port_enabled", False):
            want_port = int(st.get("bitbrowser_compat_port", 54345) or 54345)
        if want_port is not None and not m.running:
            try:
                await m.start(port=int(want_port))
                if hasattr(mgr, "_compat_port"):
                    mgr._compat_port = m.port
            except OSError as exc:
                logger.warning("Could not bind BitBrowser compat port %s on startup: %s", want_port, exc)

    async def on_shutdown(application: web.Application) -> None:
        await ctx.get_manager(application).stop_all()

    app.on_startup.append(on_startup)
    app.on_shutdown.append(on_shutdown)
    return app


async def handle_openapi_spec(request: web.Request) -> web.Response:
    paths: dict[str, dict[str, Any]] = {}
    for route in request.app.router.routes():
        path = route.resource.canonical
        method = route.method.lower()
        if path == "/static" or method not in ("get", "post", "put", "patch", "delete", "options", "head", "trace"):
            continue
        summary = route.handler.__name__.removeprefix("handle_").replace("_", " ").capitalize()
        paths.setdefault(path, {})[method] = {
            "summary": summary,
            "parameters": [
                {"name": name, "in": "path", "required": True, "schema": {"type": "string"}}
                for name in re.findall(r"{([^{}]+)}", path)
            ],
            "responses": {"default": {"description": "API response"}},
        }
    return web.json_response({
        "openapi": "3.1.0", "info": {"title": "FPBrowser Local API", "version": __version__}, "paths": paths,
    })


def _register_core_routes(app: web.Application) -> None:
    app.router.add_get("/", handle_web_index)
    app.router.add_get("/favicon.ico", handle_favicon)
    if WEB_DIR.is_dir():
        app.router.add_static("/static", WEB_DIR)

    # System, Settings & Audit Logs
    from .network_diagnostic import handle_network_diagnostic

    app.router.add_get("/network-diagnostic", handle_network_diagnostic)
    app.router.add_get("/health", handle_health)
    app.router.add_get("/openapi.json", handle_openapi_spec)
    app.router.add_get("/system/info", handle_system_info)
    app.router.add_get("/system/memory", handle_system_memory)
    app.router.add_post("/system/trim-memory", handle_trim_memory)
    app.router.add_post("/system/show-window", handle_show_window)
    app.router.add_post("/system/open-folder", handle_open_folder)
    try:
        from .self_check import handle_self_check
    except ImportError:
        pass  # Optional in builds without the desktop diagnostics module.
    else:
        app.router.add_get("/self-check", handle_self_check)
    app.router.add_get("/system/install-status", handle_install_status)
    app.router.add_post("/system/install-engine", handle_install_engine)
    app.router.add_get("/settings", handle_get_settings)
    app.router.add_patch("/settings", handle_patch_settings)
    app.router.add_get("/audit-logs", handle_list_audit_logs)

    # Groups
    app.router.add_get("/groups", handle_list_groups)
    app.router.add_post("/groups", handle_create_group)
    app.router.add_patch("/groups/{id}", handle_update_group)
    app.router.add_delete("/groups/{id}", handle_delete_group)

    # Proxy Pool & Checker
    app.router.add_get("/proxies", handle_list_proxies)
    app.router.add_post("/proxies", handle_create_proxy)
    app.router.add_post("/proxies/batch", handle_batch_import_proxies)
    app.router.add_post("/proxies/check", handle_check_proxy)
    app.router.add_patch("/proxies/{id}", handle_update_proxy)
    app.router.add_delete("/proxies/{id}", handle_delete_proxy)

    # Profiles (static/batch routes MUST precede /profiles/{id})
    app.router.add_get("/profiles", handle_list_profiles)
    app.router.add_post("/profiles", handle_create_profile)
    app.router.add_post("/profiles/preview-fingerprint", handle_preview_fingerprint)
    app.router.add_post("/profiles/batch/create", handle_batch_create_profiles)
    app.router.add_post("/profiles/batch/start", handle_batch_start)
    app.router.add_post("/profiles/batch/visibility", handle_window_visibility)
    app.router.add_post("/profiles/batch/stop", handle_batch_stop)
    app.router.add_post("/profiles/stop-all", handle_stop_all)
    app.router.add_post("/profiles/arrange", handle_arrange_windows)
    app.router.add_post("/profiles/batch/move-group", handle_batch_move_group)
    app.router.add_post("/profiles/batch/health", handle_batch_health)
    app.router.add_post("/profiles/batch/new-fingerprint", handle_batch_new_fingerprint)
    app.router.add_post("/profiles/batch-rotate-fingerprint", handle_batch_new_fingerprint)
    app.router.add_post("/profiles/batch/clear-cache", handle_batch_clear_cache)
    app.router.add_post("/profiles/batch/delete", handle_batch_delete)

    app.router.add_get("/profiles/{id}", handle_get_profile)
    app.router.add_patch("/profiles/{id}", handle_update_profile)
    app.router.add_delete("/profiles/{id}", handle_delete_profile)
    app.router.add_post("/profiles/{id}/clone", handle_clone_profile)
    app.router.add_get("/profiles/{id}/explain", handle_explain_profile)
    app.router.add_get("/profiles/{id}/status", handle_profile_status)
    app.router.add_post("/profiles/{id}/start", handle_start_profile)
    app.router.add_post("/profiles/{id}/focus", handle_focus_profile)
    app.router.add_post("/profiles/{id}/visibility", handle_window_visibility)
    app.router.add_post("/profiles/{id}/stop", handle_stop_profile)
    app.router.add_get("/profiles/{id}/screenshot-live", handle_live_screenshot)
    app.router.add_post("/profiles/{id}/cookies/import", handle_import_cookies)
    app.router.add_post("/profiles/{id}/fetch-email-code", handle_fetch_email_code)
    app.router.add_post("/profiles/{id}/action", handle_action)

    # Recycle Bin
    app.router.add_get("/recycle-bin", handle_recycle_bin_list)
    app.router.add_post("/recycle-bin/restore", handle_recycle_bin_restore)
    app.router.add_post("/recycle-bin/empty", handle_recycle_bin_empty)

    # Clash / Mihomo subscription & node management
    app.router.add_get("/clash/status", handle_clash_status)
    app.router.add_get("/clash/subscriptions", handle_clash_list_subs)
    app.router.add_post("/clash/subscriptions", handle_clash_add_sub)
    app.router.add_post("/clash/subscriptions/refresh", handle_clash_refresh_sub)
    app.router.add_post("/clash/subscriptions/{id}/refresh", handle_clash_refresh_sub)
    app.router.add_delete("/clash/subscriptions/{id}", handle_clash_delete_sub)
    app.router.add_get("/clash/nodes", handle_clash_list_nodes)
    app.router.add_post("/clash/test", handle_clash_test_nodes)

    # CDP reverse proxy routes (with & without trailing slash)
    app.router.add_get("/json/version", handle_cdp_json_version)
    app.router.add_get("/json/version/", handle_cdp_json_version)
    app.router.add_get("/json/list", handle_cdp_json_list)
    app.router.add_get("/json/list/", handle_cdp_json_list)
    app.router.add_get("/cdp/{id}/json/version", handle_cdp_json_version)
    app.router.add_get("/cdp/{id}/json/version/", handle_cdp_json_version)
    app.router.add_get("/cdp/{id}/json/list", handle_cdp_json_list)
    app.router.add_get("/cdp/{id}/json/list/", handle_cdp_json_list)
    app.router.add_get("/cdp/{id}/devtools/{path:.+}", handle_cdp_ws)


# Snapshot once. Edits on disk cannot change the identity of a running daemon.
CODE_STAMP = _code_stamp()


def run_server(
    host: str = DEFAULT_API_HOST,
    port: int = DEFAULT_API_PORT,
    api_token: str | None = None,
    compat_port: int | None = None,
) -> None:
    app = create_app(port=port, api_token=api_token, compat_port=compat_port)
    logger.info("fpbrowser Web Console + Local API + CDP Multiplexer listening on http://%s:%d", host, port)
    web.run_app(app, host=host, port=port, print=None)
