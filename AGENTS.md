# AGENTS.md — FPBrowser 2.0.0 operating manual

Read this before modifying or operating the project. Work only on authorized profiles and sites. See [the integration guide](docs/AI_GUIDE.md) for the 39 MCP tools and [the README](README.md) for installation and distribution.

## Preflight and ownership

1. Run `python -m fpbrowser doctor` before launching a browser. For a new Python 3.11+ checkout install `python -m pip install -e ".[desktop,dev,build]"`. If the binaries are missing, run `python -m fpbrowser install --with-mihomo` and repeat the doctor. Existing installations can set `FPBROWSER_BINARY_PATH` and `FPBROWSER_MIHOMO_PATH`.
2. Choose **one** process owner. Double-click `FPBrowser.exe`, run `python -m fpbrowser desktop`, or start `python -m fpbrowser serve`. Desktop can attach to an existing service. The default console is `http://127.0.0.1:9322/`. Use `GET /health` for running windows and `GET /system/info` to identify the service.
3. Start MCP after the owner: `python -m fpbrowser mcp` (stdio, **39 tools**, `fpbrowser://guide`). CLI and MCP discover the loopback daemon through `daemon_client.py`. Match `FPBROWSER_HOME`, `FPBROWSER_API_URL` and authentication. A standalone MCP session can own a separate manager if no daemon is found; reconnect after starting Desktop. Never replay a failed daemon mutation locally.
4. The BitBrowser Local API mirror is **off by default**. Enable `:54345` only if required, in settings or with `serve --compat-port 54345`. It shares the same application and state. Clients using supported routes such as `POST /browser/list` need no code change. Check `GET /compat/bitbrowser/status` before assuming it is active.

## Operating loop

- Check `browser_list_running` and `profile_list` first. Reuse an approved profile or create an isolated test profile with `profile_create`. Record which windows this task started.
- Start via `browser_start`. Use `page_goto` for the agreed destination, then `page_snapshot` before `page_click` or `page_type`. **Refresh the snapshot after navigation or any DOM change**; refs are temporary. Pause for the operator at authentication prompts.
- Open `/self-check` in the browser under test. This offline fingerprint and compatibility page makes no third-party requests. The optional profile label does not select a different browser.
- For Playwright handoff, use the returned CDP endpoint (gateway `/cdp/{id}`), not another browser launch. In cleanup, use `browser_stop` or `POST /profiles/{id}/stop` for profiles the task opened. Do not force-kill Chromium or stop unrelated sessions.
- Keep the OS sandbox enabled. Do not change system proxy settings. Use isolated Mihomo listeners for Clash profiles. For automatic GeoIP, set `geoip=True` with `locale=None` and `timezone=None`; lookups and subscription refresh can require network access.
- Keep the API on loopback. Use the environment for authentication. Never commit `data/`, `engine/`, credentials, subscription URLs, browser storage, exports, local absolute paths or machine identifiers.

## Console and code map

The **10 console modules** are windows, groups, proxy pool, Clash routing, extensions, bookmarks & credentials, sync & layout, RPA & schedules, AI & Local API, and system & kernels. The recycle bin is a separate recovery view.

| Files under `fpbrowser/` | Contract to preserve |
|---|---|
| `config.py`, `__init__.py`, `cli.py` | Portable paths, public SDK names and lazy imports. |
| `storage_sqlite.py`, `profiles.py`, `settings.py`, `audit.py`, `vault.py` | SQLite WAL at `data/fpbrowser.db`, legacy JSON migration and backups. Win32 DPAPI protects selected credential fields, not the database. Non-Windows `plain:` is encoding only. |
| `desktop.py`, `desktop_entry.py`, `desktop_bridge.py`, `logging_setup.py` | WebView2, tray, trusted embedded window only, file dialogs, rotating `data/logs/fpbrowser.log` and startup diagnostics. |
| `server.py`, `context.py`, `plugin_routes.py`, `security_http.py`, `compat_bitbrowser.py` | Shared manager and stores. Preserve loopback, origin and authentication checks on both listeners. |
| `daemon_client.py`, `mcp_server.py`, `mcp_tools_v2.py` | Forward process-owned actions to the live service. Keep stdio free of diagnostic output. |
| `manager.py`, `process_guard.py`, `engine.py`, `human/` | Browser lifecycle, per-profile ownership, launch options, snapshots and input. |
| `kernels.py`, `installer.py`, `routes_network_kernel.py` | Multiple kernels, default selection and streaming downloads. Poll `GET /kernels/install-progress` for bytes, speed and final status. HTTP 202 is not completion. |
| `clash.py`, `geoip.py`, `proxy_service.py` | Per-profile networking, subscriptions and optional location lookup. |
| `extensions.py`, `bookmarks.py`, `totp.py`, `transfer.py`, `routes_assets.py` | Native CRX3 unpacking with stable Extension ID, offline bookmark encoding for stopped profiles, local TOTP and Cookie/CSV/JSON/ZIP migration. Treat bundles as sensitive. |
| `syncer.py`, `window_layout.py`, `rpa.py`, `routes_sync_rpa.py` | Cross-DPI master/follower sync, Windows `Alt+Shift+S` pause/resume, multi-monitor grid/cascade/horizontal/vertical placement, interval and daily RPA scheduling. Verify followers before input. |
| `web/`, `self_check.py` | Local console and offline diagnostics. Keep the self-check free of external resources. |

## Five verification gates

Use disposable data, never personal profiles. Run live scripts serially from the repository root. Verify no temporary files remain under `data/` without deleting unrelated data.

1. `python -m pytest tests/unit -q` — includes `tests/unit/test_c3_sdk_packaging.py`.
2. `python tests/verify_e2e.py` — real engine and service, **15/15**.
3. `python tests/verify_clash.py` — real Mihomo and browser routing, **8/8**.
4. `python tests/verify_console.py` — real console, **8/8**.
5. `python scripts/build_desktop.py --skip-build --print-cmd` — inspect imports, assets and `build/version_info.txt`. For Windows releases run `python scripts/build_desktop.py` and check `dist/FPBrowser/FPBrowser.exe`: both `--version` and `-V` must print `FPBrowser 2.0.0`. Verify `RT_VERSION` file and product versions against `pyproject.toml`.

Report actual counts, skips and blockers. A preview is not proof that the executable runs.
