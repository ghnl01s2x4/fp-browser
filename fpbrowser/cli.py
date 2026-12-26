"""Command-line interface for fpbrowser."""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx

from .clash import ClashManager
from .config import (
    DEFAULT_API_HOST,
    DEFAULT_API_PORT,
    DEFAULT_MCP_PORT,
    get_engine_path,
    get_home_dir,
    get_mihomo_path,
)
from .engine import explain_profile
from .installer import DEFAULT_KERNEL_ID
from .logging_setup import setup_logging
from .profiles import BrowserProfile, ProfileStore


def _cmd_doctor(_args: argparse.Namespace) -> None:
    print("fpbrowser diagnostics")
    print(f"  Home:   {get_home_dir()}")
    try:
        eng = get_engine_path()
        print(f"  Engine: OK ({eng})")
    except FileNotFoundError as exc:
        print(f"  Engine: MISSING ({exc})")
        sys.exit(1)

    try:
        mh = get_mihomo_path()
        print(f"  Mihomo: OK ({mh})")
    except FileNotFoundError:
        print("  Mihomo: not installed (optional; run `python -m fpbrowser install-mihomo` for Clash subscriptions)")

    sample = BrowserProfile(id="doctor-probe", name="doctor-probe", seed="doctor-seed-001")
    rep = explain_profile(sample)
    print(f"  Chrome: {rep['header'].get('chromium', '?')}")
    print(f"  Anchor: {rep['surfaces'].get('anchor', {}).get('value', '?')}")
    print(f"  GPU:    {rep['surfaces'].get('gpu_identity', {}).get('value', '?')}")
    print(f"  CPU:    {rep['surfaces'].get('cpu', {}).get('value', '?')}")
    print(f"  RAM:    {rep['surfaces'].get('memory', {}).get('value', '?')}")

    for pkg in ("playwright", "aiohttp", "websockets", "httpx", "mcp", "geoip2", "socksio", "yaml"):
        try:
            __import__(pkg)
            status = "ok"
        except ImportError:
            status = "MISSING"
        print(f"  mod/{pkg}: {status}")


def _cmd_install(args: argparse.Namespace) -> None:
    from .installer import install_engine, install_mihomo

    path = install_engine(force=args.force)
    print(f"Chromium: {path}")
    if getattr(args, "with_mihomo", False):
        mpath = install_mihomo(force=args.force)
        print(f"Mihomo:   {mpath}")


def _cmd_install_mihomo(args: argparse.Namespace) -> None:
    from .installer import install_mihomo

    path = install_mihomo(force=args.force)
    print(path)


def _cmd_serve(args: argparse.Namespace) -> None:
    from .server import run_server

    run_server(host=args.host, port=args.port, api_token=args.token, compat_port=args.compat_port)


def _cmd_ui(args: argparse.Namespace) -> None:
    import threading
    import webbrowser
    from .server import run_server

    url = f"http://{args.host}:{args.port}/"
    threading.Timer(0.8, lambda: webbrowser.open(url)).start()
    print(f"Opening fpbrowser Web Management Console at {url}")
    run_server(host=args.host, port=args.port, api_token=args.token, compat_port=args.compat_port)


def _cmd_desktop(args: argparse.Namespace) -> None:
    from .desktop import run_desktop

    run_desktop(
        host=args.host,
        port=args.port,
        api_token=args.token,
        minimize_to_tray=not args.no_tray,
        compat_port=args.compat_port,
    )


def _cmd_mcp(args: argparse.Namespace) -> None:
    from .mcp_server import run_mcp

    run_mcp(transport=args.transport, host=args.host, port=args.port)


def _print_json(value: Any) -> None:
    print(json.dumps(value, indent=2, ensure_ascii=False, default=str), flush=True)


def _profile_summary(profile: BrowserProfile) -> dict[str, Any]:
    result = profile.to_dict()
    for key in ("totp_secret", "account_pass", "proxy", "dynamic_proxy_url"):
        result.pop(key, None)
    return result


async def _profile_runtime(args: argparse.Namespace) -> None:
    from .daemon_client import DaemonClient, profile_path

    client = await DaemonClient.discover()
    if client:
        if args.p_cmd == "running":
            _print_json(await client.running())
        elif args.p_cmd == "start":
            _print_json(await client.start(args.id, args.headless))
        elif args.p_cmd == "stop":
            _print_json(await client.stop(args.id))
        else:
            await client.request("DELETE", profile_path(args.id), params={"wipe": not args.keep_data})
            _print_json({"deleted": True, "id": args.id})
        return

    if args.p_cmd == "running":
        _print_json({"count": 0, "running": []})
    elif args.p_cmd == "stop":
        _print_json({"profile_id": args.id, "stopped": False})
    elif args.p_cmd == "delete":
        _print_json({"deleted": ProfileStore().delete(args.id, wipe_data=not args.keep_data), "id": args.id})
    else:
        # Don't orphan Chromium or a proxy when this short-lived CLI process exits.
        # Own the local API in the foreground so another CLI can list/stop the window.
        from aiohttp import web

        from .context import get_manager
        from .server import create_app

        url = httpx.URL(DaemonClient().base_url)
        if url.scheme != "http" or url.path != "/" or not url.port:
            raise RuntimeError("Configured daemon unavailable; launch fpbrowser serve first")
        app = create_app(port=url.port)
        runner = web.AppRunner(app)
        await runner.setup()
        try:
            await web.TCPSite(runner, url.host, url.port).start()
            manager = get_manager(app)
            _print_json(await manager.start(args.id, headless=args.headless))
            while manager.list_running():
                await asyncio.sleep(0.5)
        finally:
            await runner.cleanup()


def _profile_transfer(args: argparse.Namespace, store: ProfileStore) -> None:
    from .transfer import export_profiles_csv, export_profiles_json, import_profiles_csv, import_profiles_json

    path = args.path
    fmt = args.format or ("csv" if path and path.suffix.lower() == ".csv" else "json")
    if args.p_cmd == "import":
        load = import_profiles_csv if fmt == "csv" else import_profiles_json
        result = load(store, path.read_text(encoding="utf-8-sig"))
        _print_json({"imported": result["imported"], "errors": result["errors"]})
        if result["errors"]:
            raise SystemExit(1)
        return

    profiles = store.list()
    if args.ids:
        wanted = set(_profile_ids(args.ids))
        missing = wanted.difference(p.id for p in profiles)
        if missing:
            raise ValueError(f"Unknown profiles: {', '.join(sorted(missing))}")
        profiles = [p for p in profiles if p.id in wanted]
    export = export_profiles_csv if fmt == "csv" else export_profiles_json
    # Export portable settings only, not credentials, subscription URLs, or session data.
    safe = [replace(p, proxy=None, dynamic_proxy_url=None, extra_args=[]) for p in profiles]
    data = export(safe, include_secrets=False)
    if path:
        path.write_text(data, encoding="utf-8", newline="")
        _print_json({"exported": len(safe), "path": str(path.resolve())})
    else:
        print(data, end="" if data.endswith("\n") else "\n")


def _profile_ids(raw: str) -> list[str]:
    ids = list(dict.fromkeys(s.strip() for s in raw.split(",") if s.strip()))
    if not ids:
        raise ValueError("Specify at least one profile ID")
    return ids


async def _run_workflow(args: argparse.Namespace) -> dict[str, Any]:
    from .daemon_client import DaemonClient
    from .manager import BrowserManager
    from .rpa import RPAEngine, RPAStore

    ids = _profile_ids(args.profiles)
    client = await DaemonClient.discover()
    if client:
        return await client.run_workflow(args.workflow_id, ids)
    manager = BrowserManager()
    engine = RPAEngine(manager, RPAStore())
    try:
        return await engine.start_run(args.workflow_id, ids, wait=True)
    finally:
        await engine.shutdown()
        await manager.stop_all()


async def _settings(args: argparse.Namespace) -> dict[str, Any]:
    from .daemon_client import DaemonClient
    from .settings import SettingsStore

    client = await DaemonClient.discover()
    if args.operation == "get":
        return (await client.request("GET", "/settings"))["settings"] if client else SettingsStore().get_all()
    try:
        value = json.loads(args.value)
    except json.JSONDecodeError:
        value = args.value
    if client:
        return (await client.request("PATCH", "/settings", {args.key: value}))["settings"]
    return SettingsStore().set(args.key, value)


def _cmd_v2(args: argparse.Namespace) -> None:
    if args.cmd == "kernel":
        from .kernels import KernelManager

        kernels = KernelManager()
        if args.operation == "list":
            _print_json({"kernels": kernels.list_kernels(), "default_kernel_id": kernels.get_default_kernel_id()})
        elif args.operation == "default":
            _print_json({"default_kernel_id": kernels.set_default_kernel(args.id)})
        else:
            _print_json(kernels.install_target(kernel_id=args.id, force=args.force))
    elif args.cmd == "ext":
        from .extensions import ExtensionStore

        extensions = ExtensionStore()
        if args.operation == "list":
            _print_json({"extensions": [item.to_dict() for item in extensions.list()]})
        else:
            _print_json(extensions.import_extension(args.path).to_dict())
    elif args.cmd == "rpa":
        from .rpa import RPAStore

        if args.operation == "list":
            _print_json({"workflows": RPAStore().list_workflows()})
        else:
            run = asyncio.run(_run_workflow(args))
            _print_json(run)
            if run.get("status") in {"partial", "failed", "cancelled"}:
                raise SystemExit(1)
    elif args.cmd == "settings":
        _print_json(asyncio.run(_settings(args)))
    elif args.cmd == "audit":
        from .audit import AuditStore

        if args.limit < 1:
            raise ValueError("--limit must be positive")
        _print_json({"entries": AuditStore().list(limit=args.limit)})


def _cmd_profile(args: argparse.Namespace) -> None:
    if args.p_cmd in {"start", "stop", "running", "delete"}:
        asyncio.run(_profile_runtime(args))
        return
    store = ProfileStore()
    if args.p_cmd == "list":
        _print_json([_profile_summary(p) for p in store.list()])
    elif args.p_cmd == "create":
        prof = store.create(
            name=args.name,
            profile_id=args.id,
            seed=args.seed,
            platform=args.platform,
            locale=args.locale,
            timezone=args.timezone,
            proxy=args.proxy,
            clash_node=args.clash_node,
            clash_filter=args.clash_filter,
            clash_sub=args.clash_sub,
            geoip=args.geoip,
            headless=args.headless,
            notes=args.notes or "",
        )
        _print_json(_profile_summary(prof))
    elif args.p_cmd == "explain":
        prof = store.get(args.id)
        if not prof:
            print(f"Profile {args.id!r} not found", file=sys.stderr)
            sys.exit(1)
        rep = explain_profile(prof)
        print(rep["raw"])
    elif args.p_cmd == "clone":
        clones = store.clone(args.id)
        _print_json({"cloned": len(clones), "profiles": [_profile_summary(p) for p in clones]})
    elif args.p_cmd == "totp":
        from .totp import generate_totp

        prof = store.get(args.id)
        if not prof:
            raise KeyError(f"Profile {args.id!r} not found")
        if not prof.totp_secret:
            raise ValueError("Profile has no TOTP configured")
        _print_json({"profile_id": args.id, **generate_totp(prof.totp_secret)})
    elif args.p_cmd in {"import", "export"}:
        _profile_transfer(args, store)


def _cmd_clash(args: argparse.Namespace) -> None:
    cm = ClashManager()
    if args.c_cmd == "add":
        src = args.source
        if src.startswith(("http://", "https://")):
            res = cm.store.add_or_update(args.name, sub_id=args.id, url=src)
        else:
            res = cm.store.add_or_update(args.name, sub_id=args.id, file_path=src)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif args.c_cmd == "list":
        print(json.dumps(cm.status(), indent=2, ensure_ascii=False))
    elif args.c_cmd == "refresh":
        res = cm.store.refresh(args.id)
        print(json.dumps(res, indent=2, ensure_ascii=False))
    elif args.c_cmd == "nodes":
        nodes = cm.list_nodes(pattern=args.filter, sub_id=args.sub, include_info=args.include_info)
        print(json.dumps({"count": len(nodes), "nodes": nodes}, indent=2, ensure_ascii=False))
    elif args.c_cmd == "test":
        async def _run():
            try:
                return await cm.test_nodes(
                    pattern=args.filter,
                    sub_id=args.sub,
                    timeout_ms=args.timeout,
                    limit=args.limit,
                )
            finally:
                await cm.stop()

        res = asyncio.run(_run())
        print(json.dumps({"count": len(res), "results": res}, indent=2, ensure_ascii=False))
    elif args.c_cmd == "remove":
        ok = cm.store.remove(args.id)
        print(json.dumps({"deleted": ok, "id": args.id}))


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        prog="fpbrowser",
        description="Independent open-source C++ fingerprint browser (REST/CDP API + MCP Server + Clash/Mihomo).",
    )
    version = getattr(sys.modules[__package__], "__version__", None) or "2.0.0"
    parser.add_argument("--version", action="version", version=f"%(prog)s {version}")
    parser.add_argument("-v", "--verbose", action="store_true")
    sub = parser.add_subparsers(dest="cmd")

    sub.add_parser("doctor", help="Check Chromium 159 engine, Mihomo, and dependencies")

    p_inst = sub.add_parser("install", help="Download and verify the open-source Chromium 159 engine")
    p_inst.add_argument("--force", action="store_true", help="Re-download even if already installed")
    p_inst.add_argument("--with-mihomo", action="store_true", help="Also install Mihomo for Clash subscriptions")

    p_mh = sub.add_parser("install-mihomo", help="Download and verify Mihomo (Clash.Meta) proxy engine")
    p_mh.add_argument("--force", action="store_true", help="Re-download even if already installed")

    p_serve = sub.add_parser("serve", help="Run Web Management Console + Local REST API + CDP Multiplexer")
    p_serve.add_argument("--host", default=DEFAULT_API_HOST)
    p_serve.add_argument("--port", type=int, default=DEFAULT_API_PORT)
    p_serve.add_argument("--token", default=None, help="Optional Bearer API token")
    p_serve.add_argument(
        "--compat-port",
        type=int,
        default=None,
        help="Optional secondary BitBrowser-compatible port to bind on startup (e.g. 54345)",
    )

    p_ui = sub.add_parser("ui", help="Start Web Management Console and open it in your browser")
    p_ui.add_argument("--host", default=DEFAULT_API_HOST)
    p_ui.add_argument("--port", type=int, default=DEFAULT_API_PORT)
    p_ui.add_argument("--token", default=None, help="Optional Bearer API token")
    p_ui.add_argument(
        "--compat-port",
        type=int,
        default=None,
        help="Optional secondary BitBrowser-compatible port to bind on startup (e.g. 54345)",
    )

    p_desk = sub.add_parser("desktop", help="Launch native Desktop Client (WebView2 + System Tray)")
    p_desk.add_argument("--host", default=DEFAULT_API_HOST)
    p_desk.add_argument("--port", type=int, default=DEFAULT_API_PORT)
    p_desk.add_argument("--token", default=None, help="Optional Bearer API token")
    p_desk.add_argument("--no-tray", action="store_true", help="Exit directly when closing window")
    p_desk.add_argument(
        "--compat-port",
        type=int,
        default=None,
        help="Optional secondary BitBrowser-compatible port to bind on startup (e.g. 54345)",
    )

    p_mcp = sub.add_parser("mcp", help="Run native MCP Server for AI agents")
    p_mcp.add_argument("--transport", choices=("stdio", "streamable-http", "sse"), default="stdio")
    p_mcp.add_argument("--host", default="127.0.0.1")
    p_mcp.add_argument("--port", type=int, default=DEFAULT_MCP_PORT)

    p_prof = sub.add_parser("profile", help="Manage persistent fingerprint profiles")
    psub = p_prof.add_subparsers(dest="p_cmd", required=True)
    psub.add_parser("list", help="List all profiles")
    pc = psub.add_parser("create", help="Create a new profile")
    pc.add_argument("name")
    pc.add_argument("--id", default=None)
    pc.add_argument("--seed", default=None)
    pc.add_argument("--platform", default="windows", choices=("windows", "macos", "linux"))
    pc.add_argument("--locale", default="en-US")
    pc.add_argument("--timezone", default=None)
    pc.add_argument("--proxy", default=None)
    pc.add_argument("--clash-node", default=None, help="Bind exact/substring Clash node name")
    pc.add_argument("--clash-filter", default=None, help="Auto-pick Clash node matching regex (e.g. 'US|美国')")
    pc.add_argument("--clash-sub", default=None, help="Restrict Clash node selection to subscription id")
    pc.add_argument("--geoip", action="store_true")
    pc.add_argument("--headless", action="store_true")
    pc.add_argument("--notes", default="")
    pe = psub.add_parser("explain", help="Show C++ hardware fingerprint for a profile")
    pe.add_argument("id")
    pd = psub.add_parser("delete", help="Delete a profile")
    pd.add_argument("id")
    pd.add_argument("--keep-data", action="store_true")

    start = psub.add_parser("start", help="Start via the desktop daemon, or serve in the foreground until stopped")
    start.add_argument("id")
    start.add_argument("--headless", action="store_true", default=None)
    psub.add_parser("stop", help="Stop a running profile").add_argument("id")
    psub.add_parser("running", help="List running profiles")
    psub.add_parser("clone", help="Clone profile settings").add_argument("id")
    psub.add_parser("totp", help="Show the current local profile TOTP").add_argument("id")
    export = psub.add_parser("export", help="Export settings without secrets (default: JSON to stdout)")
    export.add_argument("path", nargs="?", type=Path)
    export.add_argument("--ids", help="Comma-separated profile IDs")
    export.add_argument("--format", choices=("json", "csv"))
    load = psub.add_parser("import", help="Import profile settings from JSON or CSV")
    load.add_argument("path", type=Path)
    load.add_argument("--format", choices=("json", "csv"))

    kernels = sub.add_parser("kernel", help="Manage browser kernels").add_subparsers(dest="operation", required=True)
    kernels.add_parser("list")
    kernels.add_parser("default").add_argument("id")
    install = kernels.add_parser("install")
    install.add_argument("id", nargs="?", default=DEFAULT_KERNEL_ID)
    install.add_argument("--force", action="store_true")

    extensions = sub.add_parser("ext", help="Manage extensions").add_subparsers(dest="operation", required=True)
    extensions.add_parser("list")
    extensions.add_parser("import").add_argument("path", type=Path)

    rpa = sub.add_parser("rpa", help="List or run workflows").add_subparsers(dest="operation", required=True)
    rpa.add_parser("list")
    run = rpa.add_parser("run")
    run.add_argument("workflow_id")
    run.add_argument("--profiles", required=True, help="Comma-separated profile IDs")

    settings = sub.add_parser("settings", help="Read or update settings").add_subparsers(dest="operation", required=True)
    settings.add_parser("get")
    update = settings.add_parser("set")
    update.add_argument("key")
    update.add_argument("value", help="JSON value or plain string")

    audit = sub.add_parser("audit", help="Query audit logs").add_subparsers(dest="operation", required=True)
    audit.add_parser("list").add_argument("--limit", default=20, type=int)

    p_clash = sub.add_parser("clash", help="Manage Clash subscriptions and multi-node routing")
    csub = p_clash.add_subparsers(dest="c_cmd", required=True)
    ca = csub.add_parser("add", help="Add a Clash subscription URL or local YAML file")
    ca.add_argument("name", help="Subscription label")
    ca.add_argument("source", help="https:// subscription URL or local YAML path")
    ca.add_argument("--id", default=None, help="Optional custom subscription id")
    csub.add_parser("list", help="Show subscriptions and Mihomo status")
    cr = csub.add_parser("refresh", help="Refresh one or all subscriptions")
    cr.add_argument("id", nargs="?", default=None)
    cn = csub.add_parser("nodes", help="List parsed Clash nodes")
    cn.add_argument("--filter", default=None, help="Regex filter on node name")
    cn.add_argument("--sub", default=None, help="Filter by subscription id")
    cn.add_argument("--include-info", action="store_true")
    ct = csub.add_parser("test", help="Test node latency via Mihomo")
    ct.add_argument("--filter", default=None)
    ct.add_argument("--sub", default=None)
    ct.add_argument("--timeout", type=int, default=5000)
    ct.add_argument("--limit", type=int, default=30)
    cd = csub.add_parser("remove", help="Remove a subscription")
    cd.add_argument("id")

    args = parser.parse_args(argv)
    if not args.cmd:
        parser.print_help()
        sys.exit(2)

    setup_logging("DEBUG" if args.verbose else "INFO")
    commands = {
        "doctor": _cmd_doctor, "install": _cmd_install, "install-mihomo": _cmd_install_mihomo,
        "serve": _cmd_serve, "ui": _cmd_ui, "desktop": _cmd_desktop, "mcp": _cmd_mcp,
        "profile": _cmd_profile, "clash": _cmd_clash,
    }
    try:
        commands.get(args.cmd, _cmd_v2)(args)
    except httpx.HTTPStatusError as exc:
        status = exc.response.status_code
        if status in (401, 403):
            parser.exit(1, f"Daemon access denied ({status}); check FPBROWSER_API_TOKEN.\n")
        parser.exit(1, f"Daemon returned HTTP {status} for {exc.request.url.path}\n")
    except (httpx.HTTPError, OSError, KeyError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"fpbrowser: {exc}\n")


if __name__ == "__main__":
    main()
