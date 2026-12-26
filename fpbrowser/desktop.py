"""Native Desktop Client for FPBrowser (Edge WebView2 + System Tray + Embedded Server).

Behaves like AdsPower Global / BitBrowser:
- Double-click `FPBrowser.exe` (or `python -m fpbrowser desktop`) opens a native
  frameless-browser-free Win32 desktop window with Windows 11 dark titlebar.
- Runs the embedded Local REST API + CDP Multiplexer (`127.0.0.1:9322`) in-process
  so AI agents, Playwright scripts, and manual GUI operations share live state.
- Single-instance protection: launching a second time brings the existing desktop
  window to the foreground instead of spawning a duplicate server.
- Closing the window hides to the Windows System Tray so running fingerprint
  profiles and Local API keep working; choosing "退出" from the tray cleanly closes
  all browsers & Mihomo before exiting.
"""

from __future__ import annotations

import asyncio
import ipaddress
import json
import logging
import math
import os
import select
import socket
import sys
import threading
import time
import webbrowser
from contextlib import ExitStack
from typing import Any

import httpx

from . import process_guard, server
from .config import DEFAULT_API_HOST, DEFAULT_API_PORT, get_assets_dir, get_data_dir
from .desktop_bridge import DesktopJSBridge
from .desktop_entry import _configure_windows_desktop_environment
from .logging_setup import install_asyncio_exception_filter
from .window_layout import list_monitors

logger = logging.getLogger("fpbrowser.desktop")


def _owned_win32_hwnd(window: Any, user32: Any) -> Any:
    """A caption is neither unique nor stable. Only touch our WinForms HWND."""
    import ctypes
    from ctypes import wintypes

    hwnd = wintypes.HWND(window.native.Handle.ToInt64())
    pid = wintypes.DWORD()
    if hwnd and user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid)) and pid.value == os.getpid():
        return hwnd
    return None


def _raise_win32_window(window: Any) -> None:
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        hwnd = _owned_win32_hwnd(window, user32)
        if not hwnd:
            return
        SW_RESTORE = 9
        HWND_TOPMOST, HWND_NOTOPMOST = wintypes.HWND(-1), wintypes.HWND(-2)
        flags = 0x0002 | 0x0001 | 0x0040  # SWP_NOMOVE | SWP_NOSIZE | SWP_SHOWWINDOW
        if str(window.native.WindowState) != "Maximized":
            user32.ShowWindow(hwnd, SW_RESTORE)
        try:
            user32.SetWindowPos(hwnd, HWND_TOPMOST, 0, 0, 0, 0, flags)
        finally:
            user32.SetWindowPos(hwnd, HWND_NOTOPMOST, 0, 0, 0, 0, flags)
        user32.SetForegroundWindow(hwnd)
    except Exception as exc:
        logger.debug("Win32 window activation skipped: %s", exc)


def _notify_host_hidden(win: Any, hidden: bool) -> None:
    """Keep evaluate_js off the WinForms UI thread: it may invoke that same thread."""
    def notify() -> None:
        try:
            win.evaluate_js(
                f"globalThis.__fpSetHostHidden && globalThis.__fpSetHostHidden({'true' if hidden else 'false'});"
            )
        except Exception:
            pass

    threading.Thread(target=notify, daemon=True).start()


def _apply_win32_window_polish(window: Any) -> None:
    """Apply Windows 11 dark titlebar & custom .ico icon to the WebView2 window."""
    if sys.platform != "win32":
        return
    try:
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.windll.user32
        dwmapi = ctypes.windll.dwmapi

        hwnd = _owned_win32_hwnd(window, user32)
        if not hwnd:
            return

        # Enable Windows 11/10 dark titlebar (DWMWA_USE_IMMERSIVE_DARK_MODE = 20 / 19)
        dark = ctypes.c_int(1)
        for attr in (20, 19):
            dwmapi.DwmSetWindowAttribute(hwnd, attr, ctypes.byref(dark), ctypes.sizeof(dark))

        # Apply custom .ico to window caption & taskbar
        ico_path = get_assets_dir() / "fpbrowser.ico"
        if ico_path.is_file():
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x0010
            WM_SETICON = 0x0080
            user32.LoadImageW.restype = wintypes.HANDLE
            user32.SendMessageW.argtypes = [wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            hicon_big = user32.LoadImageW(0, str(ico_path), IMAGE_ICON, 64, 64, LR_LOADFROMFILE)
            hicon_small = user32.LoadImageW(0, str(ico_path), IMAGE_ICON, 16, 16, LR_LOADFROMFILE)
            if hicon_big:
                user32.SendMessageW(hwnd, WM_SETICON, 1, hicon_big)
            if hicon_small:
                user32.SendMessageW(hwnd, WM_SETICON, 0, hicon_small)
    except Exception as exc:
        logger.debug("Win32 window polish skipped: %s", exc)


def _desktop_geometry(monitors: list[dict[str, Any]], saved: Any) -> dict[str, Any]:
    """Persist physical WinForms bounds, but pass logical size AND position to pywebview."""
    if not monitors:
        return dict(width=1380, height=860, min_size=(1024, 680))
    monitor = monitors[0]
    valid = (isinstance(saved, dict)
             and all(type(saved.get(k)) is int for k in ("x", "y", "width", "height"))
             and saved["width"] > 0 and saved["height"] > 0)
    if valid:
        x, y, w, h = (saved[k] for k in ("x", "y", "width", "height"))

        def overlap(m: dict[str, Any]) -> int:
            a, b, mw, mh = m["work_area"]
            return (max(0, min(x + w, a + mw) - max(x, a))
                    * max(0, min(y + h, b + mh) - max(y, b)))

        monitor = max(monitors, key=overlap)
        recenter = not overlap(monitor)
    else:
        recenter = True
    left, top, width, height = monitor["work_area"]
    scale = monitor["dpi_x"] / 96
    if not valid:
        w, h = round(width * 0.84), round(height * 0.85)
    if recenter:
        x, y = left + (width - min(w, width)) // 2, top + (height - min(h, height)) // 2
    # WinForms creates the handle on the primary monitor before setting Location.
    initial_scale = monitors[0]["dpi_x"] / 96

    def axis(pos: int, size: int, origin: int, span: int, minimum: int) -> tuple[int, int, int]:
        start = math.ceil(origin / initial_scale)
        available = int((origin + span - int(start * initial_scale)) / scale)
        minimum = max(1, min(minimum, int(available * 0.85)))
        length = max(minimum, min(round(size / scale), available))
        end = math.floor((origin + span - int(length * scale)) / initial_scale)
        return max(start, min(round(pos / initial_scale), end)), length, minimum

    x, w, min_w = axis(x, w, left, width, 1024)
    y, h, min_h = axis(y, h, top, height, 680)
    return dict(x=x, y=y, width=w, height=h, min_size=(min_w, min_h),
                maximized=valid and saved.get("maximized") is True)


def _load_window_geometry() -> dict[str, Any]:
    try:
        saved = json.loads((get_data_dir() / "desktop_window.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        saved = None
    return _desktop_geometry(list_monitors(), saved)


def _save_window_geometry(form: Any) -> None:
    """Called on the WinForms UI thread; never save minimized or maximized frame bounds."""
    try:
        state = str(form.WindowState)
        if state == "Minimized":
            return
        maximized = state == "Maximized"
        rect = form.RestoreBounds if maximized else form.Bounds
        if rect.Width <= 0 or rect.Height <= 0:
            return
        data = dict(x=int(rect.X), y=int(rect.Y), width=int(rect.Width),
                    height=int(rect.Height), maximized=maximized)
        path = get_data_dir() / "desktop_window.json"
        tmp = path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data), encoding="utf-8")
        tmp.replace(path)
    except (OSError, AttributeError, RuntimeError) as exc:
        logger.debug("Window geometry not saved: %s", exc)


def _desktop_instance_file() -> Any:
    return get_data_dir() / "desktop_instance.json"


_PROBE_TIMEOUT = 0.08


def _recorded_desktop_port() -> int | None:
    try:
        marker = _desktop_instance_file()
        info = json.loads(marker.read_text(encoding="utf-8-sig"))
        if not isinstance(info, dict):
            return None
        pid = int(info.get("pid") or 0)
        if not process_guard.is_pid_alive(pid):
            marker.unlink(missing_ok=True)
            return None
        port = int(info.get("port") or 0)
        return port if 0 < port <= 65535 else None
    except (OSError, ValueError, TypeError, OverflowError):
        return None


def _listening_fallback_ports(host: str, port: int, *, budget: float = _PROBE_TIMEOUT) -> list[int]:
    """Share one deadline across the eleven local desktop fallback ports."""
    if host.lower() == "localhost":
        host = "127.0.0.1"
    try:
        address = ipaddress.ip_address(host.strip("[]"))
    except ValueError:
        return []
    if not address.is_loopback:
        return []
    family = socket.AF_INET6 if address.version == 6 else socket.AF_INET
    deadline = time.monotonic() + min(_PROBE_TIMEOUT, budget)
    listening = []
    with ExitStack() as stack:
        pending = {}
        for candidate in range(port + 1, min(port + 12, 65536)):
            try:
                sock = stack.enter_context(socket.socket(family, socket.SOCK_STREAM))
                sock.setblocking(False)
                sock.connect((str(address), candidate))
            except BlockingIOError:
                pending[sock] = candidate
            except OSError:
                continue
            else:
                listening.append(candidate)
        while pending:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                break
            _, ready, failed = select.select([], list(pending), list(pending), remaining)
            if not ready and not failed:
                break
            for sock in ready:
                # Unix also reports a refused connection as writable.
                if not sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR):
                    listening.append(pending[sock])
            for sock in ready + failed:
                pending.pop(sock, None)
    return sorted(listening)


def _desktop_health(client: httpx.Client, base: str) -> bool:
    response = client.get(f"{base}/health", headers={"X-FPBrowser-Probe": "desktop"}, timeout=_PROBE_TIMEOUT)
    return response.status_code == 200 and response.json().get("status") == "ok"


def _try_raise_desktop_on_port(
    client: httpx.Client, host: str, port: int, headers: dict[str, str], *, healthy: bool = False,
) -> bool:
    try:
        if not healthy and not _desktop_health(client, f"http://{host}:{port}"):
            return False
        sw = client.post(f"http://{host}:{port}/system/show-window", headers=headers)
        return sw.status_code == 200 and sw.json().get("ok") is True
    except (httpx.HTTPError, ValueError, AttributeError):
        return False


def _probe_existing_instance(host: str, port: int, token: str | None = None) -> str:
    """Inspect whether host:port (or a fallback desktop port) already runs FPBrowser.

    Returns:
      - 'raised'   : existing Desktop Client found and brought to front
      - 'attach'   : existing compatible headless `fpbrowser serve` found (attach UI to it)
      - 'occupied' : port occupied by an older/other process (pick a free port)
      - 'free'     : port is free to bind
    """
    deadline = time.monotonic() + 0.20
    recorded = _recorded_desktop_port()
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    timeout = httpx.Timeout(1.0, connect=_PROBE_TIMEOUT)
    occupied = False
    with httpx.Client(trust_env=False, timeout=timeout) as client:
        base = f"http://{host}:{port}"
        try:
            healthy = _desktop_health(client, base)
            occupied = True
            if healthy:
                if _try_raise_desktop_on_port(client, host, port, headers, healthy=True):
                    return "raised"
                response = client.get(f"{base}/system/info", headers=headers)
                info = response.json() if response.status_code == 200 else {}
                # A live owner takes precedence over both a stale fallback
                # desktop and an exact match of the bundled console assets.
                counts = info.get("counts")
                if (info.get("service") == "fpbrowser" and isinstance(counts, dict)
                        and int(counts.get("running") or 0) > 0):
                    return "attach"
                if ("counts" in info and "system_memory" in info
                        and info.get("code_stamp", server.CODE_STAMP) == server.CODE_STAMP):
                    index = client.get(f"{base}/", headers=headers)
                    if index.status_code == 200 and index.content == (server.WEB_DIR / "index.html").read_bytes():
                        return "attach"
        except (httpx.HTTPError, ValueError, TypeError, AttributeError, OSError, OverflowError):
            pass

        if recorded and recorded != port and _try_raise_desktop_on_port(client, host, recorded, headers):
            return "raised"

        # Keep a short readiness check even after a slow/non-HTTP primary.
        budget = max(0.01, deadline - time.monotonic())
        for alt_port in _listening_fallback_ports(host, port, budget=budget):
            if alt_port != recorded and _try_raise_desktop_on_port(client, host, alt_port, headers):
                return "raised"

    if occupied:
        return "occupied"
    try:
        family = socket.AF_INET6 if ":" in host else socket.AF_INET
        with socket.socket(family, socket.SOCK_STREAM) as s:
            s.bind((host.strip("[]"), port))
        return "free"
    except OSError:
        return "occupied"


def _find_free_port(host: str, start: int) -> int:
    for p in range(start, start + 200):
        try:
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.bind((host, p))
            return p
        except OSError:
            continue
    raise RuntimeError(f"No free port found near {start}")


class _EmbeddedServerThread(threading.Thread):
    def __init__(
        self,
        host: str,
        port: int,
        api_token: str | None,
        on_show_window: Any,
        compat_port: int | None = None,
    ):
        super().__init__(daemon=True, name="fpbrowser-api-server")
        self.host = host
        self.port = port
        self.api_token = api_token
        self.on_show_window = on_show_window
        self.compat_port = compat_port
        self.ready_event = threading.Event()
        self.startup_error: BaseException | None = None
        self.loop: asyncio.AbstractEventLoop | None = None
        self.app: Any = None
        self._stop_event: asyncio.Event | None = None

    def run(self) -> None:
        from aiohttp import web

        async def _serve() -> None:
            self._stop_event = asyncio.Event()
            self.app = server.create_app(
                port=self.port, api_token=self.api_token, compat_port=self.compat_port,
                desktop_mode=True, on_show_window=self.on_show_window,
            )

            runner = web.AppRunner(self.app)
            await runner.setup()
            site = web.TCPSite(runner, self.host, self.port)
            await site.start()
            self.ready_event.set()
            logger.info("Embedded FPBrowser API ready on http://%s:%d", self.host, self.port)
            await self._stop_event.wait()
            await runner.cleanup()

        self.loop = asyncio.new_event_loop()
        asyncio.set_event_loop(self.loop)
        install_asyncio_exception_filter(self.loop)
        try:
            self.loop.run_until_complete(_serve())
        except BaseException as exc:
            self.startup_error = exc
            self.ready_event.set()
        finally:
            self.loop.close()

    def stop_all_profiles_sync(self) -> None:
        if self.loop and not self.loop.is_closed() and self.app:
            try:
                from .context import get_manager

                fut = asyncio.run_coroutine_threadsafe(get_manager(self.app).stop_all(), self.loop)
                fut.result(timeout=15)
            except Exception as exc:
                logger.debug("stop_all error: %s", exc)

    def trim_memory_sync(self) -> None:
        loop = self.loop
        if not loop or not loop.is_running() or self.app is None:
            return
        try:
            from .context import get_manager

            mgr = get_manager(self.app)
            if not hasattr(mgr, "trim_memory"):
                logger.debug("Memory trimming unavailable on this manager")
                return
            fut = asyncio.run_coroutine_threadsafe(mgr.trim_memory(), loop)
            try:
                result = fut.result(timeout=10)
            except TimeoutError:
                fut.cancel()
                logger.warning("Background memory trim timed out")
                return
            logger.info("Background memory trim: %s", result)
        except Exception as exc:
            logger.warning("Background memory trim failed: %s", exc)

    def arrange_sync(self, mode: str = "grid") -> None:
        if self.loop and not self.loop.is_closed() and self.app:
            try:
                from .context import get_manager
                from .window_layout import arrange_windows_by_pids

                pids = [r["pid"] for r in get_manager(self.app).list_running() if r.get("pid")]
                arrange_windows_by_pids(pids, mode=mode)
            except Exception as exc:
                logger.debug("arrange error: %s", exc)

    def toggle_sync_pause_sync(self) -> str:
        """Toggle pause/resume if Window Synchronizer is active; return resulting state."""
        if self.loop and not self.loop.is_closed() and self.app:
            try:
                from .context import get_syncer

                syncer = get_syncer(self.app)
                if syncer is not None:
                    st = syncer.status()
                    if st.get("running"):
                        if st.get("paused"):
                            syncer.resume()
                            return "running"
                        syncer.pause()
                        return "paused"
            except Exception as exc:
                logger.debug("toggle_sync error: %s", exc)
        return "idle"

    def shutdown_sync(self) -> None:
        if self.loop and not self.loop.is_closed() and self._stop_event:
            try:
                self.loop.call_soon_threadsafe(self._stop_event.set)
                self.join(timeout=12)
            except Exception:
                pass


class _GlobalSyncHotkeyThread(threading.Thread):
    """Win32 global hotkey listener (`Alt+Shift+S`) to pause/resume WindowSyncer."""

    WM_HOTKEY = 0x0312
    WM_QUIT = 0x0012
    MOD_ALT = 0x0001
    MOD_SHIFT = 0x0004
    MOD_NOREPEAT = 0x4000
    HOTKEY_ID = 1

    def __init__(self, on_trigger: Any) -> None:
        super().__init__(daemon=True, name="fpbrowser-sync-hotkey")
        self._on_trigger = on_trigger
        self._win32_tid: int = 0
        self.ready_event = threading.Event()
        self.registered = False

    def run(self) -> None:
        if sys.platform != "win32":
            self.ready_event.set()
            return
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            kernel32 = ctypes.windll.kernel32
            self._win32_tid = int(kernel32.GetCurrentThreadId())
            msg = wintypes.MSG()
            user32.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)
            mods = self.MOD_ALT | self.MOD_SHIFT | self.MOD_NOREPEAT
            if not user32.RegisterHotKey(None, self.HOTKEY_ID, mods, ord("S")):
                logger.debug("Global hotkey Alt+Shift+S is occupied by another process; skipping.")
                self.ready_event.set()
                return
            self.registered = True
            self.ready_event.set()
            try:
                while user32.GetMessageW(ctypes.byref(msg), None, 0, 0) != 0:
                    if msg.message == self.WM_HOTKEY and msg.wParam == self.HOTKEY_ID:
                        try:
                            self._on_trigger()
                        except Exception as exc:
                            logger.debug("Hotkey callback error: %s", exc)
            finally:
                user32.UnregisterHotKey(None, self.HOTKEY_ID)
                self.registered = False
        except Exception as exc:
            logger.debug("Global hotkey thread exited: %s", exc)
            self.ready_event.set()

    def stop(self) -> None:
        if sys.platform == "win32" and self._win32_tid:
            try:
                import ctypes

                ctypes.windll.user32.PostThreadMessageW(self._win32_tid, self.WM_QUIT, 0, 0)
                self.join(timeout=2.0)
            except Exception:
                pass


def run_desktop(
    host: str = DEFAULT_API_HOST,
    port: int = DEFAULT_API_PORT,
    api_token: str | None = None,
    *,
    minimize_to_tray: bool = True,
    compat_port: int | None = None,
) -> None:
    """Launch the native FPBrowser Desktop Client (WebView2 + Tray + Embedded API)."""
    token = api_token if api_token is not None else os.environ.get("FPBROWSER_API_TOKEN")

    # Smart single-instance handling:
    # - If a Desktop Client is already running on host:port -> raise it and exit.
    # - If a compatible headless `fpbrowser serve` is running -> attach desktop window to it.
    # - If another/older service occupies the port -> auto-pick next free port.
    probe = _probe_existing_instance(host, port, token)
    if probe == "raised":
        logger.info("FPBrowser Desktop is already running on http://%s:%d — raised existing window.", host, port)
        return
    attach_only = probe == "attach"
    if probe == "occupied":
        port = _find_free_port(host, port + 1)
        logger.info("Default port busy; starting FPBrowser Desktop on http://%s:%d", host, port)

    # Both double-click and CLI desktop launches arrive here; other CLI modes do not.
    _configure_windows_desktop_environment()
    import webview

    window_title = "FPBrowser — 独立指纹浏览器"
    window_holder: dict[str, Any] = {"win": None, "quitting": False, "tray": None, "hotkey": None}

    def show_main_window(view: str | None = None) -> None:
        w = window_holder.get("win")
        if w is not None:
            try:
                w.show()
                if sys.platform != "win32" or str(w.native.WindowState) != "Maximized":
                    w.restore()
            except Exception as exc:
                logger.debug("WebView window restore skipped: %s", exc)
            _raise_win32_window(w)
            _notify_host_hidden(w, False)
            try:
                if view:
                    w.evaluate_js(f"if (typeof switchView === 'function') switchView({view!r});")
            except Exception:
                pass

    server_thread: _EmbeddedServerThread | None = None
    if not attach_only:
        server_thread = _EmbeddedServerThread(
            host=host,
            port=port,
            api_token=token,
            on_show_window=show_main_window,
            compat_port=compat_port,
        )
        server_thread.start()
        if not server_thread.ready_event.wait(timeout=15):
            server_thread.shutdown_sync()
            raise RuntimeError("Timed out waiting for the embedded server")
        if server_thread.startup_error:
            raise RuntimeError(f"Failed to start embedded server: {server_thread.startup_error}")
        try:
            _desktop_instance_file().write_text(
                json.dumps({"host": host, "port": port, "pid": os.getpid()}),
                encoding="utf-8",
            )
        except OSError:
            pass

    url = f"http://{host}:{port}/"
    # A pre-existing service or a remote host must not gain native privileges.
    bridge = DesktopJSBridge(url) if not attach_only and host in ("127.0.0.1", "localhost", "[::1]") else None
    win = webview.create_window(
        title=window_title,
        url=url,
        js_api=bridge,
        **_load_window_geometry(),
        background_color="#F5F7FA",
        resizable=True,
    )
    window_holder["win"] = win
    if bridge is not None:
        bridge._window = win

    def quit_everything() -> None:
        if window_holder["quitting"]:
            return
        window_holder["quitting"] = True
        hotkey = window_holder.get("hotkey")
        if hotkey:
            try:
                hotkey.stop()
            except Exception:
                pass
        tray = window_holder.get("tray")
        if tray:
            try:
                tray.stop()
            except Exception:
                pass
        if server_thread:
            server_thread.stop_all_profiles_sync()
            server_thread.shutdown_sync()
            try:
                inst_file = _desktop_instance_file()
                if inst_file.is_file():
                    info = json.loads(inst_file.read_text(encoding="utf-8"))
                    if int(info.get("pid") or 0) == os.getpid():
                        inst_file.unlink(missing_ok=True)
            except Exception:
                pass
        try:
            win.destroy()
        except Exception:
            pass

    if sys.platform == "win32":
        def bind_geometry() -> None:
            form = win.native
            last_state = str(form.WindowState)

            def state_changed(sender: Any, _event: Any) -> None:
                nonlocal last_state
                state = str(sender.WindowState)
                if state != last_state:
                    was_minimized = last_state == "Minimized"
                    last_state = state
                    _save_window_geometry(sender)
                    if state == "Minimized":
                        _notify_host_hidden(win, True)
                    elif was_minimized:
                        _notify_host_hidden(win, False)

            # ResizeEnd also fires after a move. Do not spawn Python threads or
            # perform disk I/O for every intermediate pointer position.
            form.ResizeEnd += lambda sender, event: _save_window_geometry(sender)
            form.Resize += state_changed

        win.events.before_show += bind_geometry

    def on_closing() -> bool:
        if sys.platform == "win32":
            _save_window_geometry(win.native)
        if window_holder["quitting"] or not minimize_to_tray:
            return True
        try:
            win.hide()
        except Exception:
            return True
        _notify_host_hidden(win, True)
        return False

    win.events.closing += on_closing

    def start_tray() -> None:
        try:
            import pystray
            from PIL import Image

            ico_path = get_assets_dir() / "fpbrowser.png"
            if ico_path.is_file():
                icon_img = Image.open(ico_path)
            else:
                icon_img = Image.new("RGBA", (64, 64), (79, 124, 255, 255))

            def _arrange(mode: str = "grid") -> None:
                if server_thread:
                    server_thread.arrange_sync(mode)
                else:
                    try:
                        with httpx.Client(trust_env=False, timeout=3.0) as c:
                            c.post(f"http://{host}:{port}/window-layout/arrange", json={"mode": mode})
                    except Exception:
                        pass

            def _toggle_sync() -> None:
                if server_thread:
                    res_state = server_thread.toggle_sync_pause_sync()
                    if res_state == "idle":
                        show_main_window("sync")
                else:
                    try:
                        headers = {"Authorization": f"Bearer {token}"} if token else {}
                        with httpx.Client(trust_env=False, timeout=3.0) as c:
                            st = c.get(f"http://{host}:{port}/sync/status", headers=headers).json()
                            if st.get("running"):
                                ep = "/sync/resume" if st.get("paused") else "/sync/pause"
                                c.post(f"http://{host}:{port}{ep}", headers=headers)
                            else:
                                show_main_window("sync")
                    except Exception:
                        show_main_window("sync")

            def _trim_memory() -> None:
                if server_thread:
                    threading.Thread(target=server_thread.trim_memory_sync, daemon=True).start()

            def _stop_all() -> None:
                if server_thread:
                    server_thread.stop_all_profiles_sync()
                else:
                    try:
                        with httpx.Client(trust_env=False, timeout=5.0) as c:
                            c.post(f"http://{host}:{port}/profiles/stop-all")
                    except Exception:
                        pass

            menu = pystray.Menu(
                pystray.MenuItem("打开 FPBrowser 主界面", lambda _i, _m: show_main_window(), default=True),
                pystray.MenuItem("打开窗口同步面板", lambda _i, _m: show_main_window("sync")),
                pystray.MenuItem("在浏览器中打开控制台", lambda _i, _m: webbrowser.open(url)),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("切换窗口同步 (暂停/恢复)", lambda _i, _m: _toggle_sync()),
                pystray.MenuItem("宫格排列已开窗口", lambda _i, _m: _arrange("grid")),
                pystray.MenuItem("阶梯排列已开窗口", lambda _i, _m: _arrange("cascade")),
                pystray.MenuItem("🧹 释放后台内存", _trim_memory, enabled=server_thread is not None),
                pystray.MenuItem("关闭全部指纹窗口", lambda _i, _m: _stop_all()),
                pystray.Menu.SEPARATOR,
                pystray.MenuItem("彻底退出 FPBrowser", lambda _i, _m: threading.Thread(target=quit_everything, daemon=True).start()),
            )
            tray = pystray.Icon("FPBrowser", icon_img, f"FPBrowser ({host}:{port})", menu)
            window_holder["tray"] = tray
            tray.run()
        except Exception as exc:
            logger.debug("System tray unavailable: %s", exc)

    def _hotkey_toggle_sync() -> None:
        if server_thread:
            server_thread.toggle_sync_pause_sync()
        else:
            try:
                headers = {"Authorization": f"Bearer {token}"} if token else {}
                with httpx.Client(trust_env=False, timeout=2.0) as c:
                    st = c.get(f"http://{host}:{port}/sync/status", headers=headers).json()
                    if st.get("running"):
                        ep = "/sync/resume" if st.get("paused") else "/sync/pause"
                        c.post(f"http://{host}:{port}{ep}", headers=headers)
            except Exception:
                pass

    def on_started() -> None:
        _apply_win32_window_polish(win)
        hk = _GlobalSyncHotkeyThread(_hotkey_toggle_sync)
        window_holder["hotkey"] = hk
        hk.start()
        if minimize_to_tray:
            threading.Thread(target=start_tray, daemon=True, name="fpbrowser-tray").start()

    try:
        gui = "edgechromium" if sys.platform == "win32" else None
        webview.start(func=on_started, gui=gui, debug=False)
    finally:
        window_holder["quitting"] = True
        if bridge is not None:
            bridge._window = None
        hotkey = window_holder.get("hotkey")
        if hotkey:
            try:
                hotkey.stop()
            except Exception:
                pass
        tray = window_holder.get("tray")
        if tray:
            try:
                tray.stop()
            except Exception:
                pass
        if server_thread:
            server_thread.stop_all_profiles_sync()
            server_thread.shutdown_sync()
            try:
                inst_file = _desktop_instance_file()
                if inst_file.is_file():
                    info = json.loads(inst_file.read_text(encoding="utf-8"))
                    if int(info.get("pid") or 0) == os.getpid():
                        inst_file.unlink(missing_ok=True)
            except Exception:
                pass
