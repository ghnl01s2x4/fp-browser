---
name: fp-browser
description: "Operate authorized local FPBrowser 2.0.0 profiles, diagnose desktop and MCP state, manage offline assets, and verify SDK builds."
---

# FPBrowser 2.0.0

## Connect to the right workspace

Run `python -m fpbrowser doctor`. For a new install see [the README](../../README.md). Check the selected `FPBROWSER_HOME` and loopback URL before opening a profile. Start Desktop or `python -m fpbrowser serve` first. CLI and MCP can share its single daemon and running windows; do not start a second manager to retry a failed write.

Use `python -m fpbrowser mcp` for stdio (39 tools and `fpbrowser://guide`). Consult the connected tool schemas and [the tool index](../../docs/AI_GUIDE.md). Default REST is `http://127.0.0.1:9322`. The optional BitBrowser Local API mirror on `:54345` supports existing clients without code changes for implemented routes. Check `/compat/bitbrowser/status`; do not enable it without a need.

## Choose a workflow

The 10 console modules are windows, groups, proxy pool, Clash, extensions, bookmarks & credentials, sync & layout, RPA & schedules, AI & Local API, and system & kernels. Recovery uses a separate recycle bin.

1. **Inspect first.** Use `browser_list_running` and `profile_list`. Record only the necessary IDs and whether windows were already open. If the list differs from Desktop, check the daemon URL, home and authentication.
2. **Run an authorized page task.** Launch only if needed with `browser_start`. For an offline fingerprint check, open `/self-check` in the intended window. For other approved destinations use `page_goto`, then `page_snapshot`. Use fresh refs for `page_click`/`page_type` and repeat the snapshot after navigation or DOM changes. Pause at interactive sign-in.
3. **Manage local assets.** Check multi-kernel download progress at `/kernels/install-progress` while the installer streams bytes. Use trusted CRX3 packages; native unpacking preserves a stable Extension ID. Apply offline bookmark encoding only after the target has stopped.
4. **Arrange or synchronize.** Prefer multi-monitor arrangement when only the layout should change. For cross-DPI master/follower input, verify every participant, then check `window_sync_control(action="status")`. Windows `Alt+Shift+S` toggles pause/resume; it does not end synchronization. Stop before entering sensitive data.
5. **Schedule only when requested.** Confirm profiles, timing and limits. Use a manual RPA run before enabling an interval or daily schedule. Record the run result and disable test schedules.
6. **Clean up.** End task-owned sync, call `browser_stop` for windows opened by this task, and recheck the running list. Leave unrelated sessions intact.

## Data boundaries

SQLite WAL stores application state in `data/fpbrowser.db`. Win32 DPAPI protects selected credential fields; the non-Windows fallback is only encoding. Never disclose TOTP values, secrets, profile contents or machine identifiers. Cookie/CSV/JSON/ZIP migration needs explicit scope and a protected destination. Prefer a configuration-only CLI export. Do not commit runtime folders or archives.

## Five gates after code changes

Run `python -m pytest tests/unit -q`, `python tests/verify_e2e.py` (15/15), `python tests/verify_clash.py` (8/8), `python tests/verify_console.py` (8/8), then `python scripts/build_desktop.py --skip-build --print-cmd`. Check for leftover test data. For a Windows release also build the EXE and inspect its `RT_VERSION` and `--version` output. Report failures and unrun checks separately.
