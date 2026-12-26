"""Native MCP Server for AI agents (Hermes / Claude / Cursor / Windsurf).

Exposes persistent C++ fingerprint browser profile management, lifecycle control,
humanized page interactions, AI-friendly DOM snapshots, JS eval, screenshots,
and cookie/tab control over MCP stdio or Streamable HTTP.

Uses the local desktop daemon when available, or owns a standalone manager.
"""

from __future__ import annotations

import asyncio
import inspect
import json
from contextlib import asynccontextmanager
from functools import wraps
from typing import Any

from mcp.server.fastmcp import FastMCP

from .config import DEFAULT_MCP_PORT
from .daemon_client import DaemonClient, path_segment, profile_path
from .engine import explain_profile
from .manager import BrowserManager, start_options
from .mcp_tools_v2 import register_v2_mcp_tools, resolve_visibility_ids
from .profiles import GroupStore, ProfileStore, ProxyStore


class _SharedStores:
    """SQLite-only tools share local storage; they must never construct a second process pool."""

    def __init__(self):
        self.store = ProfileStore()
        self.groups = GroupStore()
        self.proxies = ProxyStore()
        self.running: dict[str, dict[str, Any]] = {}

    def get_running(self, profile_id: str) -> dict[str, Any] | None:
        return self.running.get(profile_id)


class _Tools:
    """Bind one backend per FastMCP server, including direct calls without a lifespan."""

    def __init__(self, server: FastMCP):
        self.server = server
        self.client: DaemonClient | None = None
        self.local: BrowserManager | None = None
        self.stores: _SharedStores | None = None
        self._lock = asyncio.Lock()
        self._sessions = 0

    async def connect(self, *, session: bool = False) -> None:
        async with self._lock:
            if self.client is None and self.local is None:
                self.client = await DaemonClient.discover()
                if self.client is None:
                    self.local = BrowserManager(ProfileStore())
            if session:
                self._sessions += 1

    async def disconnect(self) -> None:
        async with self._lock:
            self._sessions -= 1
            if not self._sessions:
                owned = self.local
                self.local = self.client = self.stores = None
                if owned is not None:
                    await owned.stop_all()

    def get_manager(self) -> Any:
        if self.local is not None:
            return self.local
        if self.client is None:
            raise RuntimeError("MCP backend not initialized")
        if self.stores is None:
            self.stores = _SharedStores()
        return self.stores

    def tool(self):
        """Register native and v2 tools using the original schemas and return shapes."""
        def register(fn):
            signature = inspect.signature(fn)

            @wraps(fn)
            async def dispatch(*args, **kwargs):
                await self.connect()
                if self.client is not None:
                    bound = signature.bind(*args, **kwargs)
                    bound.apply_defaults()
                    result = await self.forward(self.client, fn.__name__, bound.arguments)
                    if result is not None:
                        return _dump(result)
                return await fn(*args, **kwargs)

            return self.server.tool()(dispatch)
        return register

    async def forward(self, client: DaemonClient, name: str, args: dict[str, Any]) -> dict | None:
        """Forward process-owned operations; return None only for shared-store operations."""
        request = client.request
        if name == "browser_start":
            return await client.start(**args, actor="mcp")
        if name == "browser_stop":
            return await client.stop(**args)
        if name == "browser_list_running":
            return await client.running()
        if name == "browser_stop_all":
            return await request("POST", "/profiles/stop-all", {})
        if name.startswith("page_"):
            return await _page_action(client, name, args)
        if name == "profile_list":
            profiles = (await request("GET", "/profiles"))["profiles"]
            for item in profiles:
                runtime = item.get("runtime") or {}
                for key in ("cdp_url", "pid"):
                    if key in runtime:
                        item[key] = runtime[key]
                for key in ("account_pass", "totp_secret", "proxy_pool_item", "proxy",
                            "dynamic_proxy_url", "extra_args", "runtime"):
                    item.pop(key, None)
            return {"profiles": profiles, "count": len(profiles)}
        if name == "profile_delete":
            pid = args["profile_id"]
            result = await request("DELETE", profile_path(pid), params={"wipe": args["wipe_data"]})
            return {"deleted": bool(result["deleted"]), "profile_id": pid, "wiped": result["wiped"]}
        if name == "profile_clear_cache":
            body = {"ids": [args["profile_id"]], "types": args["types"] or ["cache"]}
            return (await request("POST", "/profiles/batch/clear-cache", body))["results"][0]
        if name == "recycle_bin_manage" and args["action"] in {"soft_delete", "empty"}:
            if args["action"] == "empty":
                return await request("POST", "/recycle-bin/empty", {"ids": args["profile_ids"]})
            result = await request("POST", "/profiles/batch/delete", {"ids": args["profile_ids"]})
            return {"soft_deleted": result["deleted"]}
        if name == "window_sync_control":
            action = args["action"].lower().strip()
            if action == "status":
                return {"ok": True, "action": action, "status": await request("GET", "/sync/status")}
            if action not in {"start", "pause", "resume", "stop"}:
                return {"ok": False, "error": "Unsupported sync action"}
            body = {
                **(args["options"] or {}),
                "master_id": args["master_profile_id"],
                "slave_ids": args["slave_profile_ids"] or [],
            }
            return {"ok": True, "action": action, "result": await request("POST", f"/sync/{action}", body)}
        if name == "window_layout_arrange":
            action = args.get("action", "arrange").strip().lower()
            if action in ("hide_silent", "show_window"):
                ids = resolve_visibility_ids(self.get_manager, args.get("profile_ids"), args.get("seqs"))
                show = action == "show_window"
                return await client.set_visibility(ids, visible=show, focus=show)
            if action != "arrange":
                return {"ok": False, "error": "Invalid window action"}
            mode = args["mode"].lower().strip()
            mode = {"box": "grid", "diagonal": "cascade"}.get(mode, mode)
            if mode not in {"grid", "cascade"}:
                return {"ok": False, "error": "Invalid layout mode"}
            ids = args["profile_ids"]
            if not ids and args["seqs"]:
                ids = [p.id for p in self.get_manager().store.list() if p.seq_no in args["seqs"]]
                if not ids:  # An empty list in the REST API means all windows.
                    return {"ok": True, "pids": []}
            result = await request("POST", "/window-layout/arrange", {"mode": mode, "profile_ids": ids})
            return {"ok": True, **result}
        if name == "rpa_workflow_manage" and args["action"].strip().lower() == "run":
            run = await client.run_workflow(args["workflow_id"], args["profile_ids"] or [], args["variables"])
            return {"ok": True, "run": run}
        if name == "bookmark_apply":
            self.get_manager().running = {r["profile_id"]: r for r in (await client.running())["running"]}
        if name == "clash_add_subscription":
            return await request("POST", "/clash/subscriptions", args)
        if name == "clash_list_subscriptions":
            return await request("GET", "/clash/status")
        if name == "clash_refresh_subscription":
            sid = args["sub_id"]
            suffix = "/" + path_segment(sid) if sid else ""
            return await request("POST", f"/clash/subscriptions{suffix}/refresh", {})
        if name in {"clash_list_nodes", "clash_test_nodes"}:
            args["filter"] = args.pop("filter_regex")
            if name == "clash_list_nodes":
                return await request("GET", "/clash/nodes", params={k: v for k, v in args.items() if v is not None})
            return await request("POST", "/clash/test", args)
        return None


async def _page_action(client: DaemonClient, name: str, args: dict[str, Any]) -> dict:
    pid = args.pop("profile_id")
    action = name.removeprefix("page_")
    if action == "tabs":
        args["tab_action"] = args.pop("action")
    if action in {"cookies", "eval"}:
        if not (client.info or {}).get("auth_enabled"):
            raise PermissionError("Sensitive page operations require an authenticated local daemon")
    if action == "cookies":
        verb = args.pop("action")
        if verb not in {"get", "set"}:
            raise ValueError("Expected get or set")
        action = f"{verb}_cookies"
        raw = args.pop("cookies_json")
        if verb == "set":
            items = json.loads(raw or "[]")
            if not isinstance(items, list):
                raise ValueError("Expected a list of cookies")
            args["cookies"] = items
    timeout = max(60.0, args.get("timeout_ms", 0) / 1000 + 5)
    response = await client.request(
        "POST", profile_path(pid) + "/action", {"action": action, **args}, timeout=timeout,
    )
    result = response["data"]
    if action == "get_cookies":
        result["count"] = len(result["cookies"])
    return result


def _dump(obj: Any) -> str:
    return json.dumps(obj, indent=2, ensure_ascii=False, default=str)


def create_mcp_server(host: str = "127.0.0.1", port: int = DEFAULT_MCP_PORT) -> FastMCP:
    @asynccontextmanager
    async def lifespan(_server: FastMCP):
        await tools.connect(session=True)
        try:
            yield {"manager": tools.local, "daemon": tools.client}
        finally:
            await tools.disconnect()

    mcp = FastMCP(
        name="fpbrowser",
        instructions=(
            "You are controlling fp-browser v2, an independent open-source Chromium 159 C++ fingerprint browser "
            "with SQLite WAL + Win32 DPAPI storage, multi-kernel support, Extension Center, Bookmarks, TOTP 2FA, "
            "Cross-DPI Window Synchronizer, RPA Workflows, isolated per-profile Clash/Mihomo routing, "
            "BitBrowser :54345 Local API compatibility, and humanized mouse/keyboard input (39 tools).\n\n"
            "STANDARD WORKFLOW:\n"
            "1) Optional Clash setup: clash_add_subscription(name, url=...) -> clash_test_nodes(filter_regex='US|JP').\n"
            "2) Identity: profile_create(name, clash_filter='US', geoip=True, locale=None, timezone=None, headless=False) "
            "or profile_list(). Call profile_explain(profile_id) to inspect C++ GPU/CPU/RAM before launch.\n"
            "3) Launch: browser_start(profile_id) — unlimited concurrency, each profile gets its own user_data_dir and Mihomo port.\n"
            "4) Browse loop: page_goto -> page_snapshot (tags visible controls as e1, e2, ...) -> page_type/page_click by ref.\n"
            "5) v2 Capabilities: totp_generate, extension_list/extension_import, bookmark_apply, proxy_batch_check, "
            "window_sync_control, window_layout_arrange, rpa_workflow_manage, audit_log_list.\n"
            "6) Cleanup: ALWAYS call browser_stop(profile_id) when done so cookies and localStorage flush cleanly to disk.\n\n"
            "CRITICAL RULES:\n"
            "- ALWAYS call page_snapshot again after navigation or DOM updates before reusing element refs (e1, e2...).\n"
            "- When using proxy/Clash, set geoip=True and omit locale/timezone so IP, timezone, locale, and WebRTC IP match.\n"
            "- Use headless=False for strict anti-bot targets (Turnstile, Akamai, reCAPTCHA v3).\n"
            "- Use page_screenshot when facing CAPTCHAs or visual blockers. Read resource fpbrowser://guide for full reference."
        ),
        host=host,
        port=port,
        lifespan=lifespan,
    )

    tools = _Tools(mcp)
    _get_manager = tools.get_manager

    @mcp.resource("fpbrowser://guide")
    def fpbrowser_ai_guide() -> str:
        """Complete AI Agent operating guide, workflows, and troubleshooting reference for fp-browser."""
        from .config import get_home_dir

        for rel in ("AGENTS.md", "docs/AI_GUIDE.md", "README.md"):
            p = get_home_dir() / rel
            if p.is_file():
                return p.read_text(encoding="utf-8")
        return "See AGENTS.md and docs/AI_GUIDE.md in the fp-browser repository."

    # ---- Profile management ----

    @tools.tool()
    async def profile_create(
        name: str,
        profile_id: str | None = None,
        group_id: str = "default",
        platform: str = "windows",
        seed: str | None = None,
        proxy: str | None = None,
        proxy_id: str | None = None,
        clash_node: str | None = None,
        clash_filter: str | None = None,
        clash_sub: str | None = None,
        geoip: bool = False,
        locale: str | None = None,
        timezone: str | None = None,
        webrtc_ip: str | None = None,
        headless: bool = False,
        humanize: bool = True,
        auto_rotate_fingerprint: bool = False,
        site_url: str = "",
        tags: list[str] | None = None,
        notes: str = "",
    ) -> str:
        """Create a persistent isolated fingerprint profile. Supports direct `proxy`, saved `proxy_id`, or Clash subscription binding via `clash_node` or `clash_filter` (regex like 'US|美国')."""
        effective_locale = locale if locale is not None else (None if geoip else "en-US")
        prof = _get_manager().store.create(
            name=name,
            profile_id=profile_id,
            group_id=group_id,
            seed=seed,
            platform=platform,
            proxy=proxy,
            proxy_id=proxy_id,
            clash_node=clash_node,
            clash_filter=clash_filter,
            clash_sub=clash_sub,
            geoip=geoip,
            locale=effective_locale,
            timezone=timezone,
            webrtc_ip=webrtc_ip,
            headless=headless,
            humanize=humanize,
            auto_rotate_fingerprint=auto_rotate_fingerprint,
            site_url=site_url,
            tags=tags,
            notes=notes,
        )
        return _dump(prof.to_dict())

    @tools.tool()
    async def profile_list() -> str:
        """List all saved fingerprint profiles and show which ones are currently running."""
        mgr = _get_manager()
        running = {r["profile_id"]: r for r in mgr.list_running()}
        out = []
        for p in mgr.store.list():
            d = p.to_dict()
            d["running"] = p.id in running
            if p.id in running:
                d["cdp_url"] = running[p.id]["cdp_url"]
                d["pid"] = running[p.id]["pid"]
            out.append(d)
        return _dump({"profiles": out, "count": len(out)})

    @tools.tool()
    async def profile_update(
        profile_id: str,
        proxy: str | None = None,
        clash_node: str | None = None,
        clash_filter: str | None = None,
        clash_sub: str | None = None,
        locale: str | None = None,
        timezone: str | None = None,
        geoip: bool | None = None,
        headless: bool | None = None,
        humanize: bool | None = None,
        auto_rotate_fingerprint: bool | None = None,
        notes: str | None = None,
    ) -> str:
        """Update settings (proxy, clash_node, clash_filter, locale, timezone, headless, humanize, auto_rotate_fingerprint, notes) on an existing profile."""
        changes = {
            k: v
            for k, v in {
                "proxy": proxy,
                "clash_node": clash_node,
                "clash_filter": clash_filter,
                "clash_sub": clash_sub,
                "locale": locale,
                "timezone": timezone,
                "geoip": geoip,
                "headless": headless,
                "humanize": humanize,
                "auto_rotate_fingerprint": auto_rotate_fingerprint,
                "notes": notes,
            }.items()
            if v is not None
        }
        prof = _get_manager().store.update(profile_id, **changes)
        return _dump(prof.to_dict())

    @tools.tool()
    async def profile_delete(profile_id: str, wipe_data: bool = True) -> str:
        """Stop and delete a profile (and optionally wipe its user_data_dir cookies/cache)."""
        mgr = _get_manager()
        await mgr.stop(profile_id)
        deleted = mgr.store.delete(profile_id, wipe_data=wipe_data)
        return _dump({"deleted": deleted, "profile_id": profile_id, "wiped": wipe_data})

    @tools.tool()
    async def profile_explain(profile_id: str) -> str:
        """Inspect the exact C++ composed hardware fingerprint (GPU, WebGPU, CPU, RAM, screen, audio, fonts) without opening a window."""
        prof = _get_manager().store.get(profile_id)
        if not prof:
            raise KeyError(f"Profile {profile_id!r} not found")
        report = await asyncio.to_thread(explain_profile, prof)
        return _dump({
            "profile_id": report["profile_id"],
            "seed": report["seed"],
            "header": report["header"],
            "surfaces": report["surfaces"],
        })

    # ---- Browser lifecycle ----

    @tools.tool()
    async def browser_start(
        profile_id: str,
        headless: bool | None = None,
        rotate_fingerprint: bool | None = None,
        silent: bool | None = None,
    ) -> str:
        """Launch a profile and return its CDP URL, PID and active fingerprint.

        On Windows, silent=True keeps a headed window in the background (AI default
        when ai_default_silent is enabled); silent=False shows it on the desktop.
        Set rotate_fingerprint=True to generate a fresh hardware seed before launch.
        """
        mgr = _get_manager()
        start_kwargs: dict[str, Any] = {"headless": headless}
        if rotate_fingerprint is not None:
            start_kwargs["rotate_fingerprint"] = rotate_fingerprint
        start_kwargs.update(start_options(mgr.start, actor="mcp", silent=silent))
        info = await mgr.start(profile_id, **start_kwargs)
        return _dump(info)

    @tools.tool()
    async def browser_stop(profile_id: str) -> str:
        """Gracefully close a running profile so all cookies and storage flush cleanly to disk."""
        stopped = await _get_manager().stop(profile_id)
        return _dump({"profile_id": profile_id, "stopped": stopped})

    @tools.tool()
    async def browser_list_running() -> str:
        """List all currently active fingerprint browser instances and their CDP URLs."""
        items = _get_manager().list_running()
        return _dump({"running": items, "count": len(items)})

    # ---- Page interaction (Humanized + AI-friendly) ----

    @tools.tool()
    async def page_goto(
        profile_id: str,
        url: str,
        wait_until: str = "domcontentloaded",
        timeout_ms: int = 30000,
    ) -> str:
        """Navigate the active tab of a profile to a URL (auto-starts profile if needed)."""
        res = await _get_manager().goto(profile_id, url, wait_until=wait_until, timeout_ms=timeout_ms)
        return _dump(res)

    @tools.tool()
    async def page_snapshot(
        profile_id: str,
        max_elements: int = 100,
        max_text_chars: int = 5000,
    ) -> str:
        """Get an AI-friendly snapshot: URL, title, visible text, and numbered interactive elements (e1, e2, ...) usable by page_click/page_type."""
        res = await _get_manager().snapshot(
            profile_id, max_elements=max_elements, max_text_chars=max_text_chars
        )
        return _dump(res)

    @tools.tool()
    async def page_click(
        profile_id: str,
        ref: str | None = None,
        selector: str | None = None,
        x: float | None = None,
        y: float | None = None,
    ) -> str:
        """Click an element (with human Bézier mouse curve when humanize=True) by snapshot `ref` (e.g. 'e5'), CSS/Playwright `selector`, or `(x, y)`."""
        res = await _get_manager().click(profile_id, ref=ref, selector=selector, x=x, y=y)
        return _dump(res)

    @tools.tool()
    async def page_type(
        profile_id: str,
        text: str,
        ref: str | None = None,
        selector: str | None = None,
        clear_first: bool = True,
        press_enter: bool = False,
    ) -> str:
        """Type text into an input (humanized per-character timing when humanize=True) by snapshot `ref` or `selector`."""
        res = await _get_manager().type_text(
            profile_id,
            text,
            ref=ref,
            selector=selector,
            clear_first=clear_first,
            press_enter=press_enter,
        )
        return _dump(res)

    @tools.tool()
    async def page_scroll(profile_id: str, delta_y: int = 500, delta_x: int = 0) -> str:
        """Scroll the page with mouse-wheel bursts (positive delta_y scrolls down, negative scrolls up)."""
        res = await _get_manager().scroll(profile_id, delta_y=delta_y, delta_x=delta_x)
        return _dump(res)

    @tools.tool()
    async def page_press_key(profile_id: str, key: str) -> str:
        """Press a keyboard key (e.g. 'Enter', 'Tab', 'Escape', 'Control+A')."""
        res = await _get_manager().press_key(profile_id, key)
        return _dump(res)

    @tools.tool()
    async def page_eval(profile_id: str, expression: str) -> str:
        """Evaluate a JavaScript expression in the active page and return the JSON-serialized result."""
        res = await _get_manager().eval_js(profile_id, expression)
        return _dump({"result": res})

    @tools.tool()
    async def page_screenshot(
        profile_id: str,
        full_page: bool = False,
        filename: str | None = None,
    ) -> str:
        """Save a PNG screenshot of the active page to data/screenshots/ and return its absolute file path."""
        res = await _get_manager().screenshot(profile_id, full_page=full_page, filename=filename)
        return _dump(res)

    @tools.tool()
    async def page_cookies(
        profile_id: str,
        action: str = "get",
        cookies_json: str | None = None,
    ) -> str:
        """Get or set cookies for the profile context. For action='set', pass cookies_json as a JSON list of Playwright cookie dicts."""
        mgr = _get_manager()
        if action == "set":
            items = json.loads(cookies_json or "[]")
            res = await mgr.set_cookies(profile_id, items)
            return _dump(res)
        cookies = await mgr.get_cookies(profile_id)
        return _dump({"count": len(cookies), "cookies": cookies})

    @tools.tool()
    async def page_tabs(
        profile_id: str,
        action: str = "list",
        index: int | None = None,
        url: str | None = None,
    ) -> str:
        """Manage tabs inside a profile: action='list' | 'new' | 'switch' | 'close'."""
        res = await _get_manager().manage_tabs(profile_id, action=action, index=index, url=url)
        return _dump(res)

    # ---- Clash / Mihomo subscription & node tools ----

    @tools.tool()
    async def clash_add_subscription(
        name: str,
        url: str | None = None,
        yaml_content: str | None = None,
        file_path: str | None = None,
        sub_id: str | None = None,
    ) -> str:
        """Import a Clash subscription (URL, inline Clash YAML / Base64 URI list, or local file) into fpbrowser's isolated Mihomo router."""
        mgr = _get_manager()
        res = await asyncio.to_thread(
            mgr.clash.store.add_or_update,
            name,
            sub_id=sub_id,
            url=url,
            yaml_content=yaml_content,
            file_path=file_path,
        )
        if mgr.clash.is_running():
            await mgr.clash.ensure_running_and_sync()
        return _dump(res)

    @tools.tool()
    async def clash_list_subscriptions() -> str:
        """List all imported Clash subscriptions and current Mihomo per-profile listener bindings."""
        return _dump(_get_manager().clash.status())

    @tools.tool()
    async def clash_refresh_subscription(sub_id: str | None = None) -> str:
        """Refresh one Clash subscription by id, or all URL subscriptions when sub_id is omitted."""
        mgr = _get_manager()
        res = await asyncio.to_thread(mgr.clash.store.refresh, sub_id)
        if mgr.clash.is_running():
            await mgr.clash.ensure_running_and_sync()
        return _dump({"refreshed": res})

    @tools.tool()
    async def clash_list_nodes(
        filter_regex: str | None = None,
        sub_id: str | None = None,
        include_info: bool = False,
    ) -> str:
        """Search/list parsed Clash nodes (optionally filtered by regex such as 'US|美国|JP', subscription id, or measured latency)."""
        nodes = _get_manager().clash.list_nodes(
            pattern=filter_regex, sub_id=sub_id, include_info=include_info
        )
        return _dump({"count": len(nodes), "nodes": nodes})

    @tools.tool()
    async def clash_test_nodes(
        filter_regex: str | None = None,
        sub_id: str | None = None,
        timeout_ms: int = 5000,
        limit: int = 30,
    ) -> str:
        """Run real HTTP latency tests through Mihomo on matching Clash nodes and return results sorted fastest-first."""
        results = await _get_manager().clash.test_nodes(
            pattern=filter_regex, sub_id=sub_id, timeout_ms=timeout_ms, limit=limit
        )
        return _dump({"count": len(results), "results": results})

    # ---- AdsPower/BitBrowser-grade batch, group, proxy pool & maintenance tools ----

    @tools.tool()
    async def profile_batch_create(
        count: int,
        prefix: str = "Env",
        group_id: str = "default",
        platform: str = "windows",
        clash_filter: str | None = None,
        geoip: bool = False,
        headless: bool = False,
    ) -> str:
        """Bulk-create N isolated profiles, each with its own fresh random C++ hardware fingerprint seed."""
        created = _get_manager().store.batch_create(
            count=count,
            prefix=prefix,
            group_id=group_id,
            platform=platform,
            clash_filter=clash_filter,
            geoip=geoip,
            headless=headless,
        )
        return _dump({"created": len(created), "profiles": [p.to_dict() for p in created]})

    @tools.tool()
    async def profile_new_fingerprint(profile_ids: list[str]) -> str:
        """Rotate / regenerate the C++ hardware fingerprint seed for one or more profiles."""
        mgr = _get_manager()
        updated = []
        for pid in profile_ids:
            if mgr.store.get(pid):
                p = mgr.store.rotate_seed(pid)
                updated.append({"profile_id": pid, "seed": p.seed})
        return _dump({"updated": updated})

    @tools.tool()
    async def profile_clear_cache(
        profile_id: str,
        types: list[str] | None = None,
    ) -> str:
        """Clear local browser data for a profile. `types` accepts any of: cache, cookies, local_storage, indexeddb, history, all."""
        mgr = _get_manager()
        if mgr.get_running(profile_id):
            await mgr.stop(profile_id)
        return _dump(mgr.store.clear_cache(profile_id, types or ["cache"]))

    @tools.tool()
    async def browser_stop_all() -> str:
        """Gracefully close ALL currently running fingerprint browser windows and flush cookies to disk."""
        mgr = _get_manager()
        ids = [r["profile_id"] for r in mgr.list_running()]
        await mgr.stop_all()
        return _dump({"stopped_count": len(ids), "stopped_ids": ids})

    @tools.tool()
    async def group_manage(
        action: str = "list",
        name: str | None = None,
        group_id: str | None = None,
        profile_ids: list[str] | None = None,
    ) -> str:
        """Manage profile groups: action='list' | 'create' | 'rename' | 'delete' | 'move_profiles'."""
        mgr = _get_manager()
        if action == "list":
            return _dump({"groups": [g.to_dict() for g in mgr.groups.list()]})
        if action == "create":
            return _dump(mgr.groups.create(name or "新分组").to_dict())
        if action == "rename" and group_id:
            return _dump(mgr.groups.update(group_id, name=name).to_dict())
        if action == "delete" and group_id:
            moved = mgr.store.reassign_group(group_id)
            return _dump({"deleted": mgr.groups.delete(group_id), "reassigned": moved})
        if action == "move_profiles" and group_id:
            return _dump({"moved": mgr.store.move_to_group(profile_ids or [], group_id), "group_id": group_id})
        raise ValueError("Invalid group_manage parameters")

    @tools.tool()
    async def proxy_pool_manage(
        action: str = "list",
        text: str | None = None,
        default_type: str = "socks5",
        proxy_id: str | None = None,
        proxy_url: str | None = None,
    ) -> str:
        """Manage reusable proxy pool & connectivity checker: action='list' | 'import' (one proxy per line, e.g. ip:port:u:p) | 'check' | 'delete'."""
        from .profiles import check_proxy_connectivity

        mgr = _get_manager()
        if action == "list":
            return _dump({"proxies": [p.to_dict() for p in mgr.proxies.list()]})
        if action == "import":
            items = mgr.proxies.batch_import(text or "", default_type=default_type)
            return _dump({"imported": len(items), "proxies": [p.to_dict() for p in items]})
        if action == "check":
            url = proxy_url
            if proxy_id:
                item = mgr.proxies.get(proxy_id)
                if not item:
                    raise KeyError(f"Proxy {proxy_id!r} not found")
                url = item.to_url()
            if not url:
                raise ValueError("Provide proxy_id or proxy_url")
            res = await asyncio.to_thread(check_proxy_connectivity, url)
            if proxy_id:
                mgr.proxies.record_check(proxy_id, res)
            return _dump({"proxy_id": proxy_id, **res})
        if action == "delete" and proxy_id:
            return _dump({"deleted": mgr.proxies.delete(proxy_id)})
        raise ValueError("Invalid proxy_pool_manage parameters")

    @tools.tool()
    async def recycle_bin_manage(
        action: str = "list",
        profile_ids: list[str] | None = None,
        group_id: str | None = None,
    ) -> str:
        """Manage soft-deleted profiles in the Recycle Bin: action='list' | 'soft_delete' | 'restore' | 'empty'."""
        mgr = _get_manager()
        if action == "list":
            return _dump({"profiles": [p.to_dict() for p in mgr.store.list(only_deleted=True)]})
        if action == "soft_delete":
            done = []
            for pid in (profile_ids or []):
                await mgr.stop(pid)
                if mgr.store.soft_delete(pid):
                    done.append(pid)
            return _dump({"soft_deleted": done})
        if action == "restore":
            restored = [mgr.store.restore(pid, group_id=group_id).id for pid in (profile_ids or [])]
            return _dump({"restored": restored})
        if action == "empty":
            targets = profile_ids or [p.id for p in mgr.store.list(only_deleted=True)]
            purged = [pid for pid in targets if mgr.store.delete(pid, wipe_data=True)]
            return _dump({"purged": purged})
        raise ValueError("Invalid recycle_bin_manage parameters")

    # ---- Register v2 commercial tools (TOTP, Extensions, Bookmarks, Sync, Layout, RPA, Audit) ----
    register_v2_mcp_tools(tools, _get_manager)

    return mcp


def run_mcp(
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = DEFAULT_MCP_PORT,
) -> None:
    server = create_mcp_server(host=host, port=port)
    server.run(transport=transport)  # type: ignore[arg-type]
