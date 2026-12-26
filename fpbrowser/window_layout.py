"""Native OS multi-monitor window arrangement & control for running browser profiles.

Zero external dependencies on Windows (pure Win32 ctypes with 64-bit-safe
prototypes). Preserves 100% backward compatibility with
``arrange_windows_by_pids(pids, mode=...)`` while adding:
- Multi-monitor enumeration (`list_monitors()`) with work areas, bounds, and DPI.
- Custom grid (`cols`, `rows`, `start_x`, `start_y`, `cell_w`, `cell_h`,
  `gap_x`, `gap_y`, `monitor_index`), `cascade`, `horizontal`, and `vertical`
  layouts.
- Per-window OS actions (`control_windows_by_pids`: `minimize`, `restore`,
  `bring_to_front`, `topmost`, `notopmost`, `hide_silent`, `show_window`).
"""

from __future__ import annotations

import math
import sys
import threading
import time
from contextlib import contextmanager
from typing import Any, Sequence

from .process_guard import browser_window_threads, owns_browser_windows

VALID_LAYOUT_MODES: tuple[str, ...] = ("grid", "cascade", "horizontal", "vertical")
VALID_WINDOW_ACTIONS: tuple[str, ...] = (
    "minimize",
    "restore",
    "bring_to_front",
    "topmost",
    "notopmost",
    "hide_silent",
    "show_window",
)


# ---------------------------------------------------------------------------
# Pure Cross-Platform Geometry Calculator (Unit-Testable Without Win32)
# ---------------------------------------------------------------------------

def compute_layout_rects(
    count: int,
    work_area: tuple[int, int, int, int],
    *,
    mode: str = "grid",
    cols: int | None = None,
    rows: int | None = None,
    start_x: int | None = None,
    start_y: int | None = None,
    cell_w: int | None = None,
    cell_h: int | None = None,
    gap_x: int = 0,
    gap_y: int = 0,
) -> list[tuple[int, int, int, int]]:
    """Compute `(x, y, width, height)` rectangles for `count` windows inside `work_area`.

    Parameters
    ----------
    count:
        Number of windows to place.
    work_area:
        Monitor usable work area `(work_x, work_y, work_w, work_h)`.
    mode:
        One of ``"grid"``, ``"cascade"``, ``"horizontal"``, ``"vertical"``.
    cols / rows:
        Optional explicit grid columns/rows (used in ``"grid"`` mode).
    start_x / start_y:
        Optional custom origin in virtual desktop coordinates (defaults to work area origin).
    cell_w / cell_h:
        Optional explicit window width/height in pixels.
    gap_x / gap_y:
        Horizontal/vertical spacing between windows in pixels (or step offset in cascade mode).
    """
    n = int(count)
    if n <= 0:
        return []

    norm_mode = (mode or "grid").strip().lower()
    if norm_mode not in VALID_LAYOUT_MODES:
        raise ValueError(
            f"Unsupported layout mode {mode!r}. Expected one of {VALID_LAYOUT_MODES}"
        )

    work_x, work_y, work_w, work_h = (
        int(work_area[0]),
        int(work_area[1]),
        max(1, int(work_area[2])),
        max(1, int(work_area[3])),
    )
    ox = work_x if start_x is None else int(start_x)
    oy = work_y if start_y is None else int(start_y)
    gx = max(0, int(gap_x or 0))
    gy = max(0, int(gap_y or 0))

    avail_w = max(1, (work_x + work_w) - ox)
    avail_h = max(1, (work_y + work_h) - oy)

    rects: list[tuple[int, int, int, int]] = []

    if norm_mode == "cascade":
        cw = min(avail_w, max(200, int(cell_w or avail_w * 0.72)))
        ch = min(avail_h, max(150, int(cell_h or avail_h * 0.78)))
        step_x = gx if gx > 0 else 36
        step_y = gy if gy > 0 else 36
        max_dx = avail_w - cw + 1
        max_dy = avail_h - ch + 1
        for i in range(n):
            x = ox + (i * step_x) % max_dx
            y = oy + (i * step_y) % max_dy
            rects.append((x, y, cw, ch))
        return rects

    if norm_mode == "horizontal":
        eff_cols = n
        eff_rows = 1
    elif norm_mode == "vertical":
        eff_cols = 1
        eff_rows = n
    else:
        # grid
        if cols is not None and rows is not None:
            eff_cols = max(1, int(cols))
            eff_rows = max(1, int(rows))
        elif cols is not None:
            eff_cols = max(1, int(cols))
            eff_rows = max(1, math.ceil(n / eff_cols))
        elif rows is not None:
            eff_rows = max(1, int(rows))
            eff_cols = max(1, math.ceil(n / eff_rows))
        else:
            eff_cols = math.ceil(math.sqrt(n))
            eff_rows = math.ceil(n / eff_cols)

    cw = (
        max(160, int(cell_w))
        if cell_w
        else max(160, (avail_w - gx * max(0, eff_cols - 1)) // eff_cols)
    )
    ch = (
        max(120, int(cell_h))
        if cell_h
        else max(120, (avail_h - gy * max(0, eff_rows - 1)) // eff_rows)
    )

    # Chromium can expand a narrow auto-grid cell past the screen edge.
    # When disjoint cells cannot fit, distribute the overlap across the row
    # instead of piling the last windows into one slot off-screen.
    if norm_mode == "grid" and not cell_w and cols is None and rows is None:
        cw = max(cw, 500)
    cw, ch = min(cw, avail_w), min(ch, avail_h)
    stride_x = min(cw + gx, (avail_w - cw) / max(1, eff_cols - 1))
    stride_y = min(ch + gy, (avail_h - ch) / max(1, eff_rows - 1))
    page_capacity = eff_cols * eff_rows
    for i in range(n):
        page_idx = i // page_capacity
        slot = i % page_capacity
        r = slot // eff_cols
        c = slot % eff_cols
        # If more windows than explicit cols*rows, cascade subsequent layers slightly
        layer_offset = page_idx * 24
        x = ox + min(avail_w - cw, round(c * stride_x) + layer_offset)
        y = oy + min(avail_h - ch, round(r * stride_y) + layer_offset)
        rects.append((x, y, cw, ch))

    return rects


# ---------------------------------------------------------------------------
# Win32 Monitor Enumeration & Window Discovery Helpers
# ---------------------------------------------------------------------------

def _get_monitor_dpi(hmonitor: int) -> tuple[int, int]:
    """Query per-monitor effective DPI via shcore.dll, falling back to 96 DPI."""
    if sys.platform != "win32":
        return (96, 96)
    import ctypes
    from ctypes import wintypes

    try:
        shcore = ctypes.WinDLL("shcore")
        shcore.GetDpiForMonitor.argtypes = [
            wintypes.HMONITOR,
            ctypes.c_int,
            ctypes.POINTER(wintypes.UINT),
            ctypes.POINTER(wintypes.UINT),
        ]
        shcore.GetDpiForMonitor.restype = ctypes.c_long
        dpi_x = wintypes.UINT(96)
        dpi_y = wintypes.UINT(96)
        MDT_EFFECTIVE_DPI = 0
        hr = shcore.GetDpiForMonitor(hmonitor, MDT_EFFECTIVE_DPI, ctypes.byref(dpi_x), ctypes.byref(dpi_y))
        if hr == 0 and dpi_x.value > 0 and dpi_y.value > 0:
            return (int(dpi_x.value), int(dpi_y.value))
    except Exception:
        pass

    try:
        user32 = ctypes.windll.user32
        dpi = int(user32.GetDpiForSystem())
        if dpi > 0:
            return (dpi, dpi)
    except Exception:
        pass
    return (96, 96)


@contextmanager
def _physical_pixels():
    """Use physical coordinates even in a DPI-unaware CLI/daemon worker thread."""
    if sys.platform != "win32":
        yield
        return
    import ctypes

    previous = None
    try:
        switch = ctypes.windll.user32.SetThreadDpiAwarenessContext
        switch.argtypes = [ctypes.c_void_p]
        switch.restype = ctypes.c_void_p
        previous = switch(-4) or switch(-3)  # per-monitor v2 / v1
    except (AttributeError, OSError):
        pass
    try:
        yield
    finally:
        if previous:
            switch(previous)


def logical_work_area(monitor: dict[str, Any]) -> tuple[int, int, int, int]:
    """Round the usable rectangle inward so that DPI conversion cannot overflow."""
    x, y, w, h = monitor["work_area"]
    scale = monitor["dpi_x"] / 96
    left, top = math.ceil(x / scale), math.ceil(y / scale)
    return left, top, math.floor((x + w) / scale) - left, math.floor((y + h) / scale) - top


def _desktop_devices(user32: Any) -> set[str] | None:
    """Exclude detached and mirroring drivers, not active displays with virtual names."""
    import ctypes
    from ctypes import wintypes

    class DISPLAY_DEVICEW(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD), ("DeviceName", wintypes.WCHAR * 32),
            ("DeviceString", wintypes.WCHAR * 128), ("StateFlags", wintypes.DWORD),
            ("DeviceID", wintypes.WCHAR * 128), ("DeviceKey", wintypes.WCHAR * 128),
        ]

    enum = user32.EnumDisplayDevicesW
    enum.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, ctypes.POINTER(DISPLAY_DEVICEW), wintypes.DWORD]
    enum.restype = wintypes.BOOL
    devices = set()
    device = DISPLAY_DEVICEW()
    device.cb = ctypes.sizeof(device)
    index = 0
    while enum(None, index, ctypes.byref(device), 0):
        # DISPLAY_DEVICE_ATTACHED_TO_DESKTOP, DISPLAY_DEVICE_MIRRORING_DRIVER
        if device.StateFlags & 1 and not device.StateFlags & 8:
            devices.add(device.DeviceName.casefold())
        index += 1
    return devices if index else None  # API unavailable: still validate monitor rectangles.


_MONITOR_CACHE_TTL_S = 15.0
_monitor_cache_lock = threading.Lock()
_monitor_cache: tuple[float, tuple[Any, ...], list[dict[str, Any]]] | None = None


def clear_monitor_cache() -> None:
    global _monitor_cache
    with _monitor_cache_lock:
        _monitor_cache = None


def _clone_monitors(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [{**m, "work_area": list(m["work_area"]), "bounds": list(m["bounds"])} for m in rows]


def list_monitors(*, refresh: bool = False) -> list[dict[str, Any]]:
    """Enumerate display monitors with work areas, full bounds, primary flag, and DPI.

    Reuse a successful probe for up to 15 seconds unless refresh is requested.
    Returns a list of dicts sorted with the primary monitor first (`index == 0`):
    ``{"index", "device", "work_area": [x, y, w, h], "bounds": [x, y, w, h],
       "is_primary", "dpi_x", "dpi_y", "scale"}``.
    """
    global _monitor_cache
    if sys.platform != "win32":
        return []

    import ctypes

    cache_token = (sys.platform, id(ctypes.WinDLL), id(_desktop_devices), id(_get_monitor_dpi))
    # Serialize misses too: concurrent launches should share a single driver probe.
    with _monitor_cache_lock:
        if not refresh and _monitor_cache is not None:
            expires_at, token, rows = _monitor_cache
            if token == cache_token and time.monotonic() < expires_at:
                return _clone_monitors(rows)

        raw_monitors = _enumerate_monitors()
        if raw_monitors:
            _monitor_cache = (
                time.monotonic() + _MONITOR_CACHE_TTL_S, cache_token, _clone_monitors(raw_monitors)
            )
        return _clone_monitors(raw_monitors)


@_physical_pixels()
def _enumerate_monitors() -> list[dict[str, Any]]:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.WinDLL("user32")

    CCHDEVICENAME = 32
    MONITORINFOF_PRIMARY = 0x00000001

    class MONITORINFOEXW(ctypes.Structure):
        _fields_ = [
            ("cbSize", wintypes.DWORD),
            ("rcMonitor", wintypes.RECT),
            ("rcWork", wintypes.RECT),
            ("dwFlags", wintypes.DWORD),
            ("szDevice", wintypes.WCHAR * CCHDEVICENAME),
        ]

    MONITORENUMPROC = ctypes.WINFUNCTYPE(
        wintypes.BOOL,
        wintypes.HMONITOR,
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        wintypes.LPARAM,
    )

    user32.GetMonitorInfoW.argtypes = [wintypes.HMONITOR, ctypes.POINTER(MONITORINFOEXW)]
    user32.GetMonitorInfoW.restype = wintypes.BOOL
    user32.EnumDisplayMonitors.argtypes = [
        wintypes.HDC,
        ctypes.POINTER(wintypes.RECT),
        MONITORENUMPROC,
        wintypes.LPARAM,
    ]
    user32.EnumDisplayMonitors.restype = wintypes.BOOL

    devices = _desktop_devices(user32)
    raw_monitors: list[dict[str, Any]] = []

    def _enum_cb(hmon: int, _hdc: int, _lprect: Any, _lparam: int) -> bool:
        info = MONITORINFOEXW()
        info.cbSize = ctypes.sizeof(MONITORINFOEXW)
        if user32.GetMonitorInfoW(hmon, ctypes.byref(info)):
            rm = info.rcMonitor
            rw = info.rcWork
            if (not info.szDevice or (devices is not None and info.szDevice.casefold() not in devices)
                    or rm.right <= rm.left or rm.bottom <= rm.top
                    or rw.right <= rw.left or rw.bottom <= rw.top):
                return True
            dpi_x, dpi_y = _get_monitor_dpi(hmon)
            raw_monitors.append({
                "device": str(info.szDevice),
                "is_primary": bool(info.dwFlags & MONITORINFOF_PRIMARY),
                "work_area": [
                    int(rw.left),
                    int(rw.top),
                    int(rw.right - rw.left),
                    int(rw.bottom - rw.top),
                ],
                "bounds": [
                    int(rm.left),
                    int(rm.top),
                    int(rm.right - rm.left),
                    int(rm.bottom - rm.top),
                ],
                "dpi_x": dpi_x,
                "dpi_y": dpi_y,
                "scale": round(dpi_x / 96.0, 2),
            })
        return True

    user32.EnumDisplayMonitors(None, None, MONITORENUMPROC(_enum_cb), 0)

    # Order primary monitor first so monitor_index=0 always targets the primary display
    raw_monitors.sort(key=lambda m: (0 if m["is_primary"] else 1, m["bounds"][0], m["bounds"][1]))
    for idx, mon in enumerate(raw_monitors):
        mon["index"] = idx
    return raw_monitors


def _window_pid(user32: Any, hwnd: int) -> int:
    import ctypes
    from ctypes import wintypes

    proc_id = wintypes.DWORD()
    user32.GetWindowThreadProcessId(hwnd, ctypes.byref(proc_id))
    return proc_id.value


def _still_owned(user32: Any, hwnd: int, pid: int) -> bool:
    return _window_pid(user32, hwnd) == pid and owns_browser_windows(pid)


def _find_windows_for_pids(pids: Sequence[int]) -> list[tuple[int, int]]:
    """Find visible, unowned Chromium browser windows matching `pids`.

    Ordered to follow the caller's `pids` order.
    """
    return _enumerate_browser_windows(pids, frames_only=False, include_hidden=False)


def _find_browser_frame_windows_for_pids(
    pids: Sequence[int], *, include_hidden: bool = True,
) -> list[tuple[int, int]]:
    """Find real browser frames, including those created with SW_HIDE."""
    return _enumerate_browser_windows(pids, frames_only=True, include_hidden=include_hidden)


def _enumerate_browser_windows(
    pids: Sequence[int], *, frames_only: bool, include_hidden: bool,
) -> list[tuple[int, int]]:
    if sys.platform != "win32" or not pids:
        return []

    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    pid_order: dict[int, int] = {}
    for idx, p in enumerate(pids):
        ip = int(p)
        if ip not in pid_order and owns_browser_windows(ip):
            pid_order[ip] = idx
    if not pid_order:
        return []

    found: list[tuple[int, int]] = []
    WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    GW_OWNER = 4
    GWL_EXSTYLE = -20
    WS_EX_TOOLWINDOW = 0x00000080
    user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    user32.GetWindow.restype = wintypes.HWND
    user32.GetWindowLongW.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.GetClassNameW.argtypes = [wintypes.HWND, wintypes.LPWSTR, ctypes.c_int]
    user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    user32.GetWindowRect.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.RECT)]
    user32.IsWindowVisible.argtypes = user32.IsIconic.argtypes = [wintypes.HWND]
    user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]

    def _enum_cb(hwnd: int, _lparam: int) -> bool:
        pid = _window_pid(user32, hwnd)
        if pid not in pid_order or not owns_browser_windows(pid):
            return True
        visible = bool(user32.IsWindowVisible(hwnd))
        if (not visible and not include_hidden) or user32.GetWindow(hwnd, GW_OWNER):
            return True
        if user32.GetWindowLongW(hwnd, GWL_EXSTYLE) & WS_EX_TOOLWINDOW:
            return True
        name = ctypes.create_unicode_buffer(64)
        if not user32.GetClassNameW(hwnd, name, 64):
            return True
        if frames_only:
            if name.value != "Chrome_WidgetWin_1":
                return True
            if not visible and user32.GetWindowTextLengthW(hwnd) <= 0:
                rect = wintypes.RECT()
                if not user32.GetWindowRect(hwnd, ctypes.byref(rect)) or (
                    rect.right <= rect.left or rect.bottom <= rect.top
                ):
                    return True
        else:
            if not name.value.startswith("Chrome_WidgetWin_") or user32.GetWindowTextLengthW(hwnd) <= 0:
                return True
            if not user32.IsIconic(hwnd):
                rect = wintypes.RECT()
                user32.GetWindowRect(hwnd, ctypes.byref(rect))
                if rect.right - rect.left < 200 or rect.bottom - rect.top < 150:
                    return True
        found.append((int(hwnd), pid))
        return True

    user32.EnumThreadWindows.argtypes = [wintypes.DWORD, WNDENUMPROC, wintypes.LPARAM]
    callback = WNDENUMPROC(_enum_cb)
    for thread in browser_window_threads(set(pid_order)):
        user32.EnumThreadWindows(thread, callback, 0)
    found.sort(key=lambda pair: pid_order.get(pair[1], 10**9))
    return found


def _resolve_work_area(monitor_index: int = 0) -> tuple[tuple[int, int, int, int], int]:
    """Return `((work_x, work_y, work_w, work_h), resolved_monitor_index)` on Windows."""
    monitors = list_monitors()
    if monitors:
        idx = int(monitor_index)
        if idx < 0 or idx >= len(monitors):
            # A newly attached display may not be in the cached snapshot yet.
            monitors = list_monitors(refresh=True)
            if idx < 0 or idx >= len(monitors):
                raise ValueError(f"monitor_index {idx} out of range for {len(monitors)} monitors")
        wa = monitors[idx]["work_area"]
        return (int(wa[0]), int(wa[1]), int(wa[2]), int(wa[3])), idx

    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    SPI_GETWORKAREA = 0x0030
    rect = wintypes.RECT()
    user32.SystemParametersInfoW(SPI_GETWORKAREA, 0, ctypes.byref(rect), 0)
    wx, wy = int(rect.left), int(rect.top)
    ww = max(800, int(rect.right - rect.left))
    wh = max(600, int(rect.bottom - rect.top))
    return (wx, wy, ww, wh), 0


# ---------------------------------------------------------------------------
# Public Arrangement & Window Control APIs
# ---------------------------------------------------------------------------

def _position_api() -> Any:
    import ctypes
    from ctypes import wintypes

    user32 = ctypes.windll.user32
    user32.SetWindowPos.argtypes = [
        wintypes.HWND, wintypes.HWND, ctypes.c_int, ctypes.c_int,
        ctypes.c_int, ctypes.c_int, wintypes.UINT,
    ]
    user32.SetWindowPos.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = user32.ShowWindowAsync.argtypes = [wintypes.HWND, wintypes.INT]
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.IsZoomed.argtypes = [wintypes.HWND]
    user32.MonitorFromWindow.argtypes = [wintypes.HWND, wintypes.DWORD]
    user32.MonitorFromRect.argtypes = [ctypes.POINTER(wintypes.RECT), wintypes.DWORD]
    user32.MonitorFromWindow.restype = user32.MonitorFromRect.restype = wintypes.HMONITOR
    return user32


def _prepare_frames(user32: Any, found: list[tuple[int, int]], rects: list[tuple[int, int, int, int]]) -> None:
    """Restore and cross monitors before measuring normal, destination-DPI borders."""
    import ctypes
    from ctypes import wintypes

    pending = {}
    for (hwnd, pid), (x, y, w, h) in zip(found, rects):
        if not _still_owned(user32, hwnd, pid):
            continue
        restore = user32.IsIconic(hwnd) or user32.IsZoomed(hwnd)
        if restore:
            user32.ShowWindowAsync(hwnd, 4)  # SW_SHOWNOACTIVATE
        box = wintypes.RECT(x, y, x + w, y + h)
        dest = user32.MonitorFromRect(ctypes.byref(box), 2)  # MONITOR_DEFAULTTONEAREST
        current = user32.MonitorFromWindow(hwnd, 2)
        if dest and current and dest != current and _still_owned(user32, hwnd, pid):
            # Queue WM_DPICHANGED without raising or activating the window.
            user32.SetWindowPos(hwnd, 0, x, y, w, h, 0x4214)
            pending[hwnd] = dest
        elif restore:
            pending[hwnd] = None

    # One bounded wait per batch, never an unbounded wait on a hung browser.
    for _ in range(20):
        if not pending:
            break
        time.sleep(0.01)
        pending = {
            hwnd: dest for hwnd, dest in pending.items()
            if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd)
            or (dest and user32.MonitorFromWindow(hwnd, 2) != dest)
        }


def _outer_rect(user32: Any, hwnd: int, target: tuple[int, int, int, int]) -> tuple[int, int, int, int]:
    """Translate a visible frame target into SetWindowPos's outer rectangle."""
    import ctypes
    from ctypes import wintypes

    outer, visible = wintypes.RECT(), wintypes.RECT()
    if user32.IsIconic(hwnd) or user32.IsZoomed(hwnd) or not user32.GetWindowRect(hwnd, ctypes.byref(outer)):
        return target
    try:
        get_frame = ctypes.windll.dwmapi.DwmGetWindowAttribute
        get_frame.argtypes = [wintypes.HWND, wintypes.DWORD, ctypes.c_void_p, wintypes.DWORD]
        get_frame.restype = ctypes.c_long
        if get_frame(hwnd, 9, ctypes.byref(visible), ctypes.sizeof(visible)) != 0:  # EXTENDED_FRAME_BOUNDS
            return target
    except (AttributeError, OSError):
        return target
    left, top = visible.left - outer.left, visible.top - outer.top
    right, bottom = outer.right - visible.right, outer.bottom - visible.bottom
    # Reject stale DWM data during a transition rather than moving a window off screen.
    if (visible.right <= visible.left or visible.bottom <= visible.top
            or not all(0 <= v <= 64 for v in (left, top, right, bottom))):
        return target
    x, y, w, h = target
    return x - left, y - top, w + left + right, h + top + bottom


@_physical_pixels()
def arrange_windows_by_pids(
    pids: list[int],
    *,
    mode: str = "grid",
    monitor_index: int = 0,
    cols: int | None = None,
    rows: int | None = None,
    start_x: int | None = None,
    start_y: int | None = None,
    cell_w: int | None = None,
    cell_h: int | None = None,
    gap_x: int = 0,
    gap_y: int = 0,
) -> dict[str, Any]:
    """Arrange visible top-level windows belonging to `pids`.

    Backward compatible with `arrange_windows_by_pids(pids, mode=...)`.
    Supports `grid`, `cascade`, `horizontal`, `vertical`, multi-monitor selection,
    and custom geometry overrides.
    """
    norm_mode = (mode or "grid").strip().lower()
    if norm_mode not in VALID_LAYOUT_MODES:
        raise ValueError(
            f"Unsupported layout mode {mode!r}. Expected one of {VALID_LAYOUT_MODES}"
        )

    if not pids:
        return {"arranged": 0, "mode": norm_mode, "supported": sys.platform == "win32"}
    if sys.platform != "win32":
        return {
            "arranged": 0,
            "mode": norm_mode,
            "supported": False,
            "note": "Window tiling currently supports Windows",
        }

    found = _find_windows_for_pids(pids)
    if not found:
        return {
            "arranged": 0,
            "mode": norm_mode,
            "supported": True,
            "monitor_index": int(monitor_index),
        }

    work_area, resolved_idx = _resolve_work_area(monitor_index)
    rects = compute_layout_rects(
        len(found),
        work_area,
        mode=norm_mode,
        cols=cols,
        rows=rows,
        start_x=start_x,
        start_y=start_y,
        cell_w=cell_w,
        cell_h=cell_h,
        gap_x=gap_x,
        gap_y=gap_y,
    )

    user32 = _position_api()
    _prepare_frames(user32, found, rects)
    SWP_NOZORDER = 0x0004
    SWP_NOACTIVATE = 0x0010
    SWP_NOOWNERZORDER = 0x0200
    SWP_ASYNCWINDOWPOS = 0x4000
    flags = SWP_NOACTIVATE | SWP_ASYNCWINDOWPOS
    if norm_mode != "cascade":
        flags |= SWP_NOZORDER | SWP_NOOWNERZORDER
    placed: list[dict[str, Any]] = []

    for index, ((hwnd, pid), (x, y, w, h)) in enumerate(zip(found, rects)):
        if len(found) >= 12 and index and index % 10 == 0:
            time.sleep(0.006)
        if not _still_owned(user32, hwnd, pid):
            continue
        outer = _outer_rect(user32, hwnd, (x, y, w, h))
        if _still_owned(user32, hwnd, pid) and user32.SetWindowPos(hwnd, 0, *outer, flags):
            placed.append({"pid": pid, "hwnd": hwnd, "rect": [x, y, w, h]})

    return {
        "arranged": len(placed),
        "mode": norm_mode,
        "supported": True,
        "monitor_index": resolved_idx,
        "work_area": [work_area[2], work_area[3]],
        "monitor_work_area": list(work_area),
        "windows": placed,
    }


def set_windows_silent_by_pids(
    pids: list[int], silent: bool, *, activate: bool = True,
) -> dict[str, Any]:
    """Hide or show managed browser frames in place without restarting Chromium."""
    if sys.platform != "win32" or not pids:
        return {"affected": 0, "silent": bool(silent), "supported": sys.platform == "win32"}

    user32 = _position_api()
    affected = 0
    for hwnd, pid in _find_browser_frame_windows_for_pids(pids, include_hidden=True):
        if not _still_owned(user32, hwnd, pid):
            continue
        if silent:
            if not user32.IsWindowVisible(hwnd):
                continue
            user32.ShowWindow(hwnd, 0)  # SW_HIDE
        else:
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9 if activate else 4)  # SW_RESTORE / SW_SHOWNOACTIVATE
            elif not user32.IsWindowVisible(hwnd):
                user32.ShowWindow(hwnd, 5 if activate else 8)  # SW_SHOW / SW_SHOWNA
            elif activate:
                user32.ShowWindow(hwnd, 5)
            if activate and affected == 0 and _still_owned(user32, hwnd, pid):
                try:
                    user32.SetForegroundWindow(hwnd)
                except OSError:
                    pass  # Windows may deny foreground activation.
        affected += 1
    return {"affected": affected, "silent": bool(silent), "supported": True}


def control_windows_by_pids(
    pids: Sequence[int],
    action: str,
) -> dict[str, Any]:
    """Perform OS window control actions on top-level windows belonging to `pids`.

    Supported actions: ``minimize``, ``restore``, ``bring_to_front``,
    ``topmost``, ``notopmost``, ``hide_silent``, ``show_window``.
    """
    act = (action or "").strip().lower()
    if act not in VALID_WINDOW_ACTIONS:
        raise ValueError(
            f"Unsupported window action {action!r}. Expected one of {VALID_WINDOW_ACTIONS}"
        )

    if act in ("hide_silent", "show_window"):
        targets = [int(pid) for pid in pids]
        if targets and sys.platform == "win32":
            # If ownership changed since the visible snapshot, don't retarget
            # that PID when widening discovery to include hidden frames.
            user32 = _position_api()
            stale = {
                pid for hwnd, pid in _find_windows_for_pids(targets)
                if not _still_owned(user32, hwnd, pid)
            }
            targets = [pid for pid in targets if pid not in stale]
        result = set_windows_silent_by_pids(targets, act == "hide_silent", activate=act == "show_window")
        return {"affected": result["affected"], "action": act, "supported": result["supported"]}

    if not pids:
        return {"affected": 0, "action": act, "supported": sys.platform == "win32"}
    if sys.platform != "win32":
        return {
            "affected": 0,
            "action": act,
            "supported": False,
            "note": "Window control currently supports Windows",
        }

    import ctypes
    user32 = _position_api()
    found = _find_windows_for_pids(pids)
    if not found:
        return {"affected": 0, "action": act, "supported": True}

    SW_SHOWMINNOACTIVE = 7
    SW_SHOWNOACTIVATE = 4
    HWND_TOPMOST = ctypes.c_void_p(-1)
    HWND_NOTOPMOST = ctypes.c_void_p(-2)
    SWP_NOSIZE = 0x0001
    SWP_NOMOVE = 0x0002
    SWP_NOACTIVATE = 0x0010

    affected = 0
    for hwnd, pid in found:
        if not _still_owned(user32, hwnd, pid):
            continue
        if act == "minimize":
            user32.ShowWindowAsync(hwnd, SW_SHOWMINNOACTIVE)
        elif act == "restore":
            user32.ShowWindowAsync(hwnd, SW_SHOWNOACTIVATE)
        elif act == "bring_to_front":
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, SW_SHOWNOACTIVATE)
            if not _still_owned(user32, hwnd, pid):
                continue
            user32.SetForegroundWindow(hwnd)
        else:
            order = HWND_TOPMOST if act == "topmost" else HWND_NOTOPMOST
            if not user32.SetWindowPos(hwnd, order, 0, 0, 0, 0, SWP_NOMOVE | SWP_NOSIZE | SWP_NOACTIVATE):
                continue
        affected += 1

    return {"affected": affected, "action": act, "supported": True}
