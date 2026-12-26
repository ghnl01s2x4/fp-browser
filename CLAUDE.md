# CLAUDE.md — FPBrowser 2.0.0

Follow [AGENTS.md](AGENTS.md) for repository rules and [docs/AI_GUIDE.md](docs/AI_GUIDE.md) for tool names and operating examples.

## Before acting

Run `python -m fpbrowser doctor`. Use an isolated `FPBROWSER_HOME` for tests. Start Desktop or `serve` once, then connect MCP and CLI to that loopback daemon. Compare `GET /health` with `python -m fpbrowser profile running`. Check the service URL, home and authentication before retrying; never duplicate a failed write locally.

The 10 console modules are windows, groups, proxies, Clash, extensions, bookmarks & credentials, sync & layout, RPA, AI & Local API, and system & kernels. The recycle bin is separate. MCP exposes 39 tools and `fpbrowser://guide`. BitBrowser Local API clients using supported routes can reuse `:54345` without code changes when the optional mirror is enabled.

- Check `browser_list_running` and `profile_list` before `browser_start`. Refresh `page_snapshot` refs after navigation or DOM updates. Use `/self-check` for offline fingerprint and compatibility diagnostics. Stop only windows you started, using `browser_stop`.
- SQLite WAL lives in `data/fpbrowser.db`. Win32 DPAPI protects selected credentials; the non-Windows fallback is not encryption. Keep Cookie/CSV/JSON/ZIP migration files, TOTP values, local paths, credentials and runtime data out of chat and Git.
- Multi-kernel installs stream downloads. Poll `/kernels/install-progress` until completion. Native CRX3 unpacking keeps the Extension ID stable. Apply offline bookmark encoding only to stopped profiles.
- Cross-DPI master/follower sync is distinct from multi-monitor window arrangement. On Windows `Alt+Shift+S` pauses/resumes sync. Check participants before input and confirm the targets and schedule before enabling interval or daily RPA runs.

## Five required gates

```sh
python -m pytest tests/unit -q
python tests/verify_e2e.py
python tests/verify_clash.py
python tests/verify_console.py
python scripts/build_desktop.py --skip-build --print-cmd
```

Require 15/15, 8/8 and 8/8 for the live suites and no residual test profiles. For a Windows release, build with `python scripts/build_desktop.py`, check the EXE's `RT_VERSION` and confirm both version flags print `FPBrowser 2.0.0`. A preview does not compile the application.
