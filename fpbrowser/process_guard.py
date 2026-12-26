"""Windows process-tree supervisor, per-profile advisory locks, and lifecycle guard.

Provides:
- Pure Win32 ``ctypes`` process-tree discovery and memory/CPU telemetry
  (``CreateToolhelp32Snapshot`` + ``OpenProcess`` + ``K32GetProcessMemoryInfo``
  + ``GetProcessTimes`` — zero subprocess spawning, sub-millisecond overhead).
- Post-``Browser.close`` graceful wait with ``taskkill /T /F /PID`` fallback
  only when root or descendant renderer/GPU processes outlive the grace window.
- OS-level per-profile advisory file lock (``<profile_dir>/profile.lock``).
- Startup stale lock and orphan process cleanup.
- ``ProfileProcessGuard`` managing ``idle/starting/running/stopping`` transitions
  and a configurable ``asyncio.Semaphore`` launch concurrency queue.
"""

from __future__ import annotations

import asyncio
import ctypes
import json
import logging
import os
import signal
import subprocess
import sys
import threading
import time
from collections import deque
from collections.abc import Iterator, Sequence
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Awaitable, Callable
from weakref import WeakValueDictionary

from .child_process import CREATE_NO_WINDOW

logger = logging.getLogger("fpbrowser.process_guard")

LOCK_FILENAME = "profile.lock"
VALID_STATES = ("idle", "starting", "running", "stopping")
_MB = 1024 * 1024


class ProfileLockError(RuntimeError):
    """Raised when a profile advisory lock is already held by another owner."""


class LifecycleStateError(RuntimeError):
    """Raised on an illegal profile lifecycle state transition."""


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


# ---------------------------------------------------------------------------
# Pure Win32 ctypes bindings (zero external wheels, zero subprocess spawning)
# ---------------------------------------------------------------------------

if sys.platform == "win32":
    import msvcrt
    from ctypes import wintypes

    TH32CS_SNAPPROCESS = 0x00000002
    TH32CS_SNAPTHREAD = 0x00000004
    PROCESS_SET_QUOTA = 0x0100
    PROCESS_SET_INFORMATION = 0x0200
    PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
    PROCESS_VM_READ = 0x0010
    ProcessCommandLineInformation = 60
    GW_OWNER = 4
    SW_SHOWMINNOACTIVE = 7
    BELOW_NORMAL_PRIORITY_CLASS = 0x4000
    NORMAL_PRIORITY_CLASS = 0x20
    PROCESS_POWER_THROTTLING = 4
    PROCESS_POWER_THROTTLING_EXECUTION_SPEED = 0x1
    STILL_ACTIVE = 259
    ERROR_ACCESS_DENIED = 5
    INVALID_HANDLE_VALUE = ctypes.c_void_p(-1).value

    class _UNICODE_STRING(ctypes.Structure):
        _fields_ = [
            ("Length", wintypes.USHORT),
            ("MaximumLength", wintypes.USHORT),
            ("Buffer", ctypes.c_void_p),
        ]

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD),
            ("cntUsage", wintypes.DWORD),
            ("th32ProcessID", wintypes.DWORD),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", wintypes.DWORD),
            ("cntThreads", wintypes.DWORD),
            ("th32ParentProcessID", wintypes.DWORD),
            ("pcPriClassBase", wintypes.LONG),
            ("dwFlags", wintypes.DWORD),
            ("szExeFile", wintypes.WCHAR * 260),
        ]

    class THREADENTRY32(ctypes.Structure):
        _fields_ = [
            ("dwSize", wintypes.DWORD), ("cntUsage", wintypes.DWORD),
            ("th32ThreadID", wintypes.DWORD), ("th32OwnerProcessID", wintypes.DWORD),
            ("tpBasePri", wintypes.LONG), ("tpDeltaPri", wintypes.LONG), ("dwFlags", wintypes.DWORD),
        ]

    class MEMORYSTATUSEX(ctypes.Structure):
        _fields_ = [
            ("dwLength", wintypes.DWORD),
            ("dwMemoryLoad", wintypes.DWORD),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    class PROCESS_POWER_THROTTLING_STATE(ctypes.Structure):
        _fields_ = [
            ("Version", wintypes.DWORD),
            ("ControlMask", wintypes.DWORD),
            ("StateMask", wintypes.DWORD),
        ]

    class PROCESS_MEMORY_COUNTERS_EX(ctypes.Structure):
        _fields_ = [
            ("cb", wintypes.DWORD),
            ("PageFaultCount", wintypes.DWORD),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivateUsage", ctypes.c_size_t),
        ]

    class FILETIME(ctypes.Structure):
        _fields_ = [
            ("dwLowDateTime", wintypes.DWORD),
            ("dwHighDateTime", wintypes.DWORD),
        ]

    class _SYSTEM_PROCESS_INFORMATION(ctypes.Structure):
        _fields_ = [
            ("NextEntryOffset", wintypes.ULONG),
            ("NumberOfThreads", wintypes.ULONG),
            ("WorkingSetPrivateSize", ctypes.c_longlong),
            ("HardFaultCount", wintypes.ULONG),
            ("NumberOfThreadsHighWatermark", wintypes.ULONG),
            ("CycleTime", ctypes.c_ulonglong),
            ("CreateTime", ctypes.c_longlong),
            ("UserTime", ctypes.c_longlong),
            ("KernelTime", ctypes.c_longlong),
            ("ImageName", _UNICODE_STRING),
            ("BasePriority", ctypes.c_long),
            ("UniqueProcessId", ctypes.c_void_p),
            ("InheritedFromUniqueProcessId", ctypes.c_void_p),
            ("HandleCount", wintypes.ULONG),
            ("SessionId", wintypes.ULONG),
            ("UniqueProcessKey", ctypes.c_size_t),
            ("PeakVirtualSize", ctypes.c_size_t),
            ("VirtualSize", ctypes.c_size_t),
            ("PageFaultCount", wintypes.ULONG),
            ("PeakWorkingSetSize", ctypes.c_size_t),
            ("WorkingSetSize", ctypes.c_size_t),
            ("QuotaPeakPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPagedPoolUsage", ctypes.c_size_t),
            ("QuotaPeakNonPagedPoolUsage", ctypes.c_size_t),
            ("QuotaNonPagedPoolUsage", ctypes.c_size_t),
            ("PagefileUsage", ctypes.c_size_t),
            ("PeakPagefileUsage", ctypes.c_size_t),
            ("PrivatePageCount", ctypes.c_size_t),
        ]

    _ntdll = ctypes.WinDLL("ntdll")
    _ntdll.NtQueryInformationProcess.argtypes = [
        wintypes.HANDLE, wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG),
    ]
    _ntdll.NtQueryInformationProcess.restype = wintypes.ULONG  # unsigned NTSTATUS comparisons
    _ntdll.NtQuerySystemInformation.argtypes = [
        wintypes.ULONG, ctypes.c_void_p, wintypes.ULONG, ctypes.POINTER(wintypes.ULONG),
    ]
    _ntdll.NtQuerySystemInformation.restype = wintypes.ULONG
    _kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
    _kernel32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
    _kernel32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _kernel32.Process32FirstW.restype = wintypes.BOOL
    _kernel32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
    _kernel32.Process32NextW.restype = wintypes.BOOL
    _kernel32.Thread32First.argtypes = _kernel32.Thread32Next.argtypes = [
        wintypes.HANDLE, ctypes.POINTER(THREADENTRY32),
    ]
    _kernel32.Thread32First.restype = _kernel32.Thread32Next.restype = wintypes.BOOL
    _kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    _kernel32.OpenProcess.restype = wintypes.HANDLE
    _kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel32.CloseHandle.restype = wintypes.BOOL
    _kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
    _kernel32.GetExitCodeProcess.restype = wintypes.BOOL
    _kernel32.GetProcessTimes.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
        ctypes.POINTER(FILETIME),
    ]
    _kernel32.GetProcessTimes.restype = wintypes.BOOL
    _kernel32.GlobalMemoryStatusEx.argtypes = [ctypes.POINTER(MEMORYSTATUSEX)]
    _kernel32.GlobalMemoryStatusEx.restype = wintypes.BOOL
    _kernel32.SetPriorityClass.argtypes = [wintypes.HANDLE, wintypes.DWORD]
    _kernel32.SetPriorityClass.restype = wintypes.BOOL
    _set_process_information = getattr(_kernel32, "SetProcessInformation", None)
    if _set_process_information is not None:
        _set_process_information.argtypes = [
            wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD,
        ]
        _set_process_information.restype = wintypes.BOOL
    _user32 = ctypes.WinDLL("user32", use_last_error=True)
    _user32.GetForegroundWindow.argtypes = []
    _user32.GetForegroundWindow.restype = wintypes.HWND
    _user32.GetWindowThreadProcessId.argtypes = [wintypes.HWND, ctypes.POINTER(wintypes.DWORD)]
    _user32.GetWindowThreadProcessId.restype = wintypes.DWORD
    _WNDENUMPROC = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)
    _user32.EnumWindows.argtypes = [_WNDENUMPROC, wintypes.LPARAM]
    _user32.EnumWindows.restype = wintypes.BOOL
    _user32.IsWindowVisible.argtypes = _user32.IsIconic.argtypes = [wintypes.HWND]
    _user32.IsWindowVisible.restype = _user32.IsIconic.restype = wintypes.BOOL
    _user32.GetWindow.argtypes = [wintypes.HWND, wintypes.UINT]
    _user32.GetWindow.restype = wintypes.HWND
    _user32.GetWindowTextLengthW.argtypes = [wintypes.HWND]
    _user32.GetWindowTextLengthW.restype = ctypes.c_int
    _user32.ShowWindowAsync.argtypes = [wintypes.HWND, ctypes.c_int]
    _user32.ShowWindowAsync.restype = wintypes.BOOL

    try:
        _empty_working_set = _kernel32.K32EmptyWorkingSet
    except AttributeError:
        _empty_working_set = ctypes.WinDLL("psapi", use_last_error=True).EmptyWorkingSet
    _empty_working_set.argtypes = [wintypes.HANDLE]
    _empty_working_set.restype = wintypes.BOOL

    try:
        _get_process_memory_info = _kernel32.K32GetProcessMemoryInfo
    except AttributeError:
        _psapi = ctypes.WinDLL("psapi", use_last_error=True)
        _get_process_memory_info = _psapi.GetProcessMemoryInfo

    _get_process_memory_info.argtypes = [
        wintypes.HANDLE,
        ctypes.POINTER(PROCESS_MEMORY_COUNTERS_EX),
        wintypes.DWORD,
    ]
    _get_process_memory_info.restype = wintypes.BOOL
else:
    import fcntl  # type: ignore[import-not-found]


def ensure_windows_igpu_preference(exe_path: Path | str) -> bool:
    """Set a per-executable power-saving preference without overriding a user's choice."""
    if sys.platform != "win32" or os.environ.get("FPBROWSER_SKIP_GPU_PREF_REGISTRY") == "1":
        return False
    try:
        import winreg

        path = Path(exe_path).resolve()
        if path.suffix.lower() != ".exe" or not path.is_file() or path.stat().st_size <= 65536:
            return False
        with winreg.CreateKeyEx(
            winreg.HKEY_CURRENT_USER, r"Software\Microsoft\DirectX\UserGpuPreferences",
            0, winreg.KEY_QUERY_VALUE | winreg.KEY_SET_VALUE,
        ) as key:
            try:
                value, kind = winreg.QueryValueEx(key, str(path))
            except FileNotFoundError:
                winreg.SetValueEx(key, str(path), 0, winreg.REG_SZ, "GpuPreference=1;")
                return True
            return kind == winreg.REG_SZ and isinstance(value, str) and "GpuPreference=1" in value.split(";")
    except (OSError, ValueError, RuntimeError, ImportError):
        return False


def get_system_memory_status() -> dict[str, Any]:
    """Physical RAM and commit headroom in MiB; zero totals mean unavailable."""
    phys_total = phys_avail = commit_total = commit_avail = 0.0
    if sys.platform == "win32":
        status = MEMORYSTATUSEX()
        status.dwLength = ctypes.sizeof(status)
        if _kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):
            phys_total = status.ullTotalPhys / _MB
            phys_avail = status.ullAvailPhys / _MB
            commit_total = status.ullTotalPageFile / _MB
            commit_avail = status.ullAvailPageFile / _MB
    phys_used = 100 * (phys_total - phys_avail) / phys_total if phys_total else 0.0
    commit_used = 100 * (commit_total - commit_avail) / commit_total if commit_total else 0.0
    pressure = "normal"
    if commit_total and (commit_avail < 2500 or commit_used >= 92.0):
        pressure = "critical"
    elif (commit_total and commit_avail < 5000) or phys_used >= 85.0:
        pressure = "elevated"
    return {
        "phys_total_mb": round(phys_total, 2), "phys_avail_mb": round(phys_avail, 2),
        "phys_used_pct": round(phys_used, 2),
        "commit_total_mb": round(commit_total, 2), "commit_avail_mb": round(commit_avail, 2),
        "commit_used_pct": round(commit_used, 2), "pressure": pressure,
    }


def get_foreground_pid() -> int:
    if sys.platform != "win32":
        return 0
    hwnd = _user32.GetForegroundWindow()
    pid = wintypes.DWORD()
    if hwnd:
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
    return pid.value


def _browser_window_count(root_pid: int, *, minimize: bool) -> int:
    if sys.platform != "win32" or root_pid <= 0:
        return 0
    count = 0

    @_WNDENUMPROC
    def visit(hwnd, _param):
        nonlocal count
        pid = wintypes.DWORD()
        _user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))
        if (
            pid.value != root_pid or not _user32.IsWindowVisible(hwnd)
            or _user32.GetWindow(hwnd, GW_OWNER) or _user32.IsIconic(hwnd)
            or _user32.GetWindowTextLengthW(hwnd) <= 0
        ):
            return True
        # Focus can change while the manager is counting other browser windows.
        if minimize and get_foreground_pid() == root_pid:
            return False
        if not minimize or _user32.ShowWindowAsync(hwnd, SW_SHOWMINNOACTIVE):
            count += 1
        return True

    _user32.EnumWindows(visit, 0)
    return count


def count_unminimized_browser_windows(root_pid: int) -> int:
    return _browser_window_count(root_pid, minimize=False)


def minimize_browser_window_noactive(root_pid: int) -> int:
    """Return the number of accepted minimize requests without activating the windows."""
    return _browser_window_count(root_pid, minimize=True)


@contextmanager
def watch_foreground(on_change: Callable[[int], None]):
    """Wake the owning asyncio loop on focus changes, with no polling while idle."""
    if sys.platform != "win32":
        yield
        return
    loop = asyncio.get_running_loop()
    stopping = threading.Event()

    def pump() -> None:
        # Out-of-context WinEvents are delivered only to a pumping thread.
        user = ctypes.WinDLL("user32")
        callback_type = ctypes.WINFUNCTYPE(
            None, wintypes.HANDLE, wintypes.DWORD, wintypes.HWND, wintypes.LONG,
            wintypes.LONG, wintypes.DWORD, wintypes.DWORD,
        )

        @callback_type
        def changed(_hook, _event, _hwnd, _obj, _child, _thread, _time):
            if not stopping.is_set():
                loop.call_soon_threadsafe(on_change, get_foreground_pid())

        user.SetWinEventHook.argtypes = [
            wintypes.DWORD, wintypes.DWORD, wintypes.HMODULE, callback_type,
            wintypes.DWORD, wintypes.DWORD, wintypes.DWORD,
        ]
        user.SetWinEventHook.restype = wintypes.HANDLE
        user.UnhookWinEvent.argtypes = [wintypes.HANDLE]
        msg = wintypes.MSG()
        user.PeekMessageW(ctypes.byref(msg), None, 0, 0, 0)  # create the thread queue
        hook = user.SetWinEventHook(3, 3, None, changed, 0, 0, 0)  # EVENT_SYSTEM_FOREGROUND
        if not hook:
            logger.debug("Foreground hook unavailable; governor will recheck focus")
            return
        try:
            while not stopping.is_set() and user.GetMessageW(ctypes.byref(msg), None, 0, 0) > 0:
                user.DispatchMessageW(ctypes.byref(msg))
        finally:
            user.UnhookWinEvent(hook)

    thread = threading.Thread(target=pump, name="fpbrowser-focus", daemon=True)
    thread.start()
    try:
        yield
    finally:
        stopping.set()
        if thread.is_alive():
            _user32.PostThreadMessageW(thread.native_id, 0x0012, 0, 0)  # WM_QUIT
            thread.join(timeout=0.25)


def _filetime_to_seconds(ft: Any) -> float:
    ticks_100ns = (int(ft.dwHighDateTime) << 32) | int(ft.dwLowDateTime)
    return ticks_100ns / 10_000_000.0


def _creation_ticks_win32(handle: int) -> int | None:
    created, exited, kernel, user = FILETIME(), FILETIME(), FILETIME(), FILETIME()
    if not _kernel32.GetProcessTimes(
        handle, ctypes.byref(created), ctypes.byref(exited), ctypes.byref(kernel), ctypes.byref(user),
    ):
        return None
    return (created.dwHighDateTime << 32) | created.dwLowDateTime


def _process_birth(pid: int) -> int | None:
    """Exact creation FILETIME of a live process; never trust a PID on its own."""
    if sys.platform != "win32" or not 0 < pid <= 0xFFFFFFFF:
        return None
    handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return None
    try:
        status = wintypes.DWORD()
        if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(status)) or status.value != STILL_ACTIVE:
            return None
        return _creation_ticks_win32(handle)
    finally:
        _kernel32.CloseHandle(handle)


def _read_process_cmdline_from_handle_win32(handle: Any) -> str:
    if sys.platform != "win32" or not isinstance(handle, int) or handle <= 0:
        return ""
    try:
        size = 4096
        needed = wintypes.ULONG()
        for attempt in range(2):
            buf = ctypes.create_string_buffer(size)
            status = _ntdll.NtQueryInformationProcess(
                wintypes.HANDLE(handle), ProcessCommandLineInformation, buf, size, ctypes.byref(needed),
            )
            if not attempt and status in (0xC0000004, 0x80000005) and 0 < needed.value <= 131072:
                size = needed.value
                continue
            if status:
                return ""
            cmd = _UNICODE_STRING.from_buffer(buf)
            # The returned string must fit entirely inside this caller-owned buffer.
            start = ctypes.addressof(buf)
            if not cmd.Buffer or cmd.Length % 2 or not start <= cmd.Buffer <= start + size - cmd.Length:
                return ""
            return ctypes.wstring_at(cmd.Buffer, cmd.Length // 2)
    except Exception:
        return ""
    return ""


def _is_protected_chromium_cmdline(cmdline: str) -> bool:
    if not cmdline:
        return False
    low = cmdline.lower()
    return (
        "--type=gpu-process" in low or "--type=crashpad-handler" in low
        or ("--type=" not in low and ("--user-data-dir=" in low or "--remote-debugging-port=" in low))
    )


_protected_processes: dict[tuple[int, int], bool] = {}
_protection_lock = threading.Lock()


def _is_protected_process_handle_win32(pid: int, handle: Any) -> bool:
    """Cache only the classification, never a command line or a bare (reusable) PID."""
    if sys.platform != "win32" or not isinstance(handle, int) or handle <= 0:
        return False
    ticks = _creation_ticks_win32(handle)
    if not ticks:
        return _is_protected_chromium_cmdline(_read_process_cmdline_from_handle_win32(handle))
    key = (pid, ticks)
    with _protection_lock:
        if key not in _protected_processes:
            if len(_protected_processes) >= 4096:
                _protected_processes.clear()
            _protected_processes[key] = _is_protected_chromium_cmdline(
                _read_process_cmdline_from_handle_win32(handle),
            )
        return _protected_processes[key]


def browser_window_threads(pids: set[int]) -> list[int]:
    """Enumerate thread IDs, not desktop HWNDs, and keep only authorized roots."""
    if not pids or sys.platform != "win32":
        return []

    snapshot = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPTHREAD, 0)
    if not snapshot or snapshot == INVALID_HANDLE_VALUE:
        return []
    threads = []
    try:
        entry = THREADENTRY32()
        entry.dwSize = ctypes.sizeof(entry)
        ok = _kernel32.Thread32First(snapshot, ctypes.byref(entry))
        while ok:
            if entry.th32OwnerProcessID in pids:
                threads.append(entry.th32ThreadID)
            entry.dwSize = ctypes.sizeof(entry)
            ok = _kernel32.Thread32Next(snapshot, ctypes.byref(entry))
    finally:
        _kernel32.CloseHandle(snapshot)
    return threads


def is_pid_alive(pid: int) -> bool:
    """Return True if an OS process with ``pid`` is currently running."""
    try:
        pid_int = int(pid)
    except (TypeError, ValueError):
        return False
    if pid_int <= 0:
        return False

    if sys.platform == "win32":
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid_int)
        if not handle:
            err = ctypes.get_last_error()
            return err == ERROR_ACCESS_DENIED
        try:
            exit_code = wintypes.DWORD(0)
            if not _kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return False
            return exit_code.value == STILL_ACTIVE
        finally:
            _kernel32.CloseHandle(handle)

    try:
        os.kill(pid_int, 0)
        return True
    except PermissionError:
        return True
    except OSError:
        return False


def _iter_processes_win32() -> Iterator[PROCESSENTRY32W]:
    """Yield a reusable Toolhelp entry, valid only until the next iteration."""
    snap = _kernel32.CreateToolhelp32Snapshot(TH32CS_SNAPPROCESS, 0)
    if not snap or snap == INVALID_HANDLE_VALUE:
        return

    try:
        pe = PROCESSENTRY32W()
        pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        ok = _kernel32.Process32FirstW(snap, ctypes.byref(pe))
        while ok:
            yield pe
            ok = _kernel32.Process32NextW(snap, ctypes.byref(pe))
    finally:
        _kernel32.CloseHandle(snap)


def _snapshot_process_map_win32() -> tuple[set[int], dict[int, list[int]]]:
    all_pids: set[int] = set()
    children: dict[int, list[int]] = {}
    for pe in _iter_processes_win32():
        pid = int(pe.th32ProcessID)
        ppid = int(pe.th32ParentProcessID)
        if pid > 0:
            all_pids.add(pid)
            if ppid > 0 and ppid != pid:
                children.setdefault(ppid, []).append(pid)
    return all_pids, children


_dwm_lock = threading.Lock()
_dwm_pids: tuple[int, ...] = ()
_dwm_snapshot_at = 0.0


def _query_pids_commit_ntdll_win32(pids: Sequence[int]) -> int:
    """Read private commit bytes without OpenProcess (needed for protected dwm.exe)."""
    if sys.platform != "win32" or not pids:
        return 0
    target = {int(p) for p in pids if int(p) > 0}
    if not target:
        return 0
    try:
        size = 1024 * 1024
        needed = wintypes.ULONG(0)
        buf = None
        for _ in range(5):
            candidate = (ctypes.c_ubyte * size)()
            status = _ntdll.NtQuerySystemInformation(5, candidate, size, ctypes.byref(needed))
            if status == 0:
                buf = candidate
                break
            if status != 0xC0000004 or needed.value > 64 * 1024 * 1024:
                return 0
            size = max(size * 2, int(needed.value) + 65536)
        if buf is None:
            return 0
        base_addr = ctypes.addressof(buf)
        limit = len(buf) - ctypes.sizeof(_SYSTEM_PROCESS_INFORMATION)
        offset = 0
        total = 0
        while 0 <= offset <= limit:
            spi = _SYSTEM_PROCESS_INFORMATION.from_address(base_addr + offset)
            pid = int(spi.UniqueProcessId or 0)
            if pid in target:
                total += int(spi.PagefileUsage or 0)
            if not spi.NextEntryOffset:
                break
            offset += int(spi.NextEntryOffset)
        return total
    except Exception:
        return 0


def get_dwm_commit_mb() -> float:
    """Sample current private commit across sessions; cache only DWM discovery."""
    global _dwm_pids, _dwm_snapshot_at
    if sys.platform != "win32":
        return 0.0
    with _dwm_lock:
        now = time.monotonic()
        if not _dwm_pids or now - _dwm_snapshot_at >= 5.0 or not all(map(is_pid_alive, _dwm_pids)):
            _dwm_pids = tuple(
                pe.th32ProcessID for pe in _iter_processes_win32()
                if pe.szExeFile.lower() == "dwm.exe" and is_pid_alive(pe.th32ProcessID)
            )
            _dwm_snapshot_at = now
        pids = _dwm_pids
    total = sum(_probe_single_pid_win32(pid, cpu=False)[1] for pid in pids)
    if total == 0 and pids:
        total = _query_pids_commit_ntdll_win32(pids)
    return round(total / _MB, 2)


def _snapshot_process_map_posix(
    rss_by_pid: dict[int, int] | None = None,
) -> tuple[set[int], dict[int, list[int]]]:
    all_pids: set[int] = set()
    children: dict[int, list[int]] = {}
    try:
        proc = subprocess.run(
            ["ps", "-eo", "pid=,ppid=,rss=" if rss_by_pid is not None else "pid=,ppid="],
            creationflags=CREATE_NO_WINDOW,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        for line in proc.stdout.splitlines():
            parts = line.split()
            if len(parts) >= 2:
                try:
                    pid = int(parts[0])
                    ppid = int(parts[1])
                except ValueError:
                    continue
                if pid > 0:
                    all_pids.add(pid)
                    if rss_by_pid is not None and len(parts) > 2 and parts[2].isdigit():
                        rss_by_pid[pid] = int(parts[2]) * 1024
                    if ppid > 0 and ppid != pid:
                        children.setdefault(ppid, []).append(pid)
    except Exception:
        pass
    return all_pids, children


def get_process_tree_pids(root_pid: int) -> list[int]:
    """Return ``[root_pid, ...descendant_pids]`` if ``root_pid`` exists, else ``[]``."""
    try:
        root = int(root_pid)
    except (TypeError, ValueError):
        return []
    if root <= 0:
        return []

    if sys.platform == "win32":
        all_pids, children = _snapshot_process_map_win32()
    else:
        all_pids, children = _snapshot_process_map_posix()

    return _tree_pids(root, all_pids, children)


def _tree_pids(root: int, all_pids: set[int], children: dict[int, list[int]]) -> list[int]:
    if root not in all_pids:
        return []

    tree: list[int] = []
    visited: set[int] = set()
    queue = deque([root])
    while queue:
        cur = queue.popleft()
        if cur in visited:
            continue
        visited.add(cur)
        tree.append(cur)
        for child in children.get(cur, ()):
            if child not in visited:
                queue.append(child)
    return tree


def _memory_counters(handle: int) -> tuple[int, int] | None:
    counters = PROCESS_MEMORY_COUNTERS_EX()
    counters.cb = ctypes.sizeof(counters)
    if _get_process_memory_info(handle, ctypes.byref(counters), counters.cb):
        return counters.WorkingSetSize, counters.PrivateUsage
    return None


def _probe_single_pid_win32(pid: int, *, cpu: bool = True) -> tuple[int, int, float]:
    """Read working set, private commit and optionally CPU time using one handle."""
    handle = _kernel32.OpenProcess(
        PROCESS_QUERY_LIMITED_INFORMATION | PROCESS_VM_READ,
        False,
        pid,
    )
    if not handle:
        handle = _kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
    if not handle:
        return 0, 0, 0.0

    try:
        rss_bytes, commit_bytes = _memory_counters(handle) or (0, 0)
        if not cpu:
            return rss_bytes, commit_bytes, 0.0

        cpu_s = 0.0
        creation = FILETIME()
        exit_t = FILETIME()
        kernel = FILETIME()
        user = FILETIME()
        if _kernel32.GetProcessTimes(
            handle,
            ctypes.byref(creation),
            ctypes.byref(exit_t),
            ctypes.byref(kernel),
            ctypes.byref(user),
        ):
            cpu_s = _filetime_to_seconds(kernel) + _filetime_to_seconds(user)

        return rss_bytes, commit_bytes, cpu_s
    finally:
        _kernel32.CloseHandle(handle)


def _probe_tree_posix(tree_pids: list[int]) -> tuple[int, float]:
    if not tree_pids:
        return 0, 0.0
    rss_bytes = 0
    try:
        pid_csv = ",".join(str(p) for p in tree_pids)
        proc = subprocess.run(
            ["ps", "-o", "rss=", "-p", pid_csv],
            creationflags=CREATE_NO_WINDOW,
            capture_output=True,
            text=True,
            timeout=5.0,
            check=False,
        )
        for line in proc.stdout.splitlines():
            s = line.strip()
            if s.isdigit():
                rss_bytes += int(s) * 1024
    except Exception:
        pass
    return rss_bytes, 0.0


def get_process_tree_stats(pid: int) -> dict[str, Any]:
    """Return aggregated RAM/CPU/count statistics for ``pid`` and its process tree."""
    try:
        root_pid = int(pid)
    except (TypeError, ValueError):
        return {
            "pid": 0,
            "alive": False,
            "rss_mb": 0.0,
            "proc_count": 0,
            "cpu_time_s": 0.0,
            "pids": [],
        }

    tree_pids = get_process_tree_pids(root_pid)
    if not tree_pids:
        return {
            "pid": root_pid,
            "alive": False,
            "rss_mb": 0.0,
            "proc_count": 0,
            "cpu_time_s": 0.0,
            "pids": [],
        }

    total_rss = 0
    total_cpu = 0.0
    if sys.platform == "win32":
        for p in tree_pids:
            rss, _, cpu = _probe_single_pid_win32(p)
            total_rss += rss
            total_cpu += cpu
    else:
        total_rss, total_cpu = _probe_tree_posix(tree_pids)

    return {
        "pid": root_pid,
        "alive": True,
        "rss_mb": round(total_rss / (1024.0 * 1024.0), 2),
        "proc_count": len(tree_pids),
        "cpu_time_s": round(total_cpu, 3),
        "pids": tree_pids,
    }


def get_multi_process_tree_stats(root_pids: Sequence[int]) -> dict[int, dict[str, Any]]:
    """Sample all requested trees from one process table, reading each PID at most once."""
    if not root_pids:
        return {}
    rss: dict[int, int] = {}
    commit: dict[int, int] = {}
    if sys.platform == "win32":
        all_pids, children = _snapshot_process_map_win32()
    else:
        all_pids, children = _snapshot_process_map_posix(rss)
    result = {}
    for root in dict.fromkeys(root_pids):
        pids = _tree_pids(root, all_pids, children)
        if sys.platform == "win32":
            for pid in pids:
                if pid not in rss:
                    rss[pid], commit[pid], _ = _probe_single_pid_win32(pid, cpu=False)
        result[root] = {
            "pid": root, "alive": bool(pids), "pids": pids, "proc_count": len(pids),
            "rss_mb": round(sum(rss.get(p, 0) for p in pids) / _MB, 2),
            "commit_mb": round(sum(commit.get(p, 0) for p in pids) / _MB, 2),
        }
    return result


def trim_process_tree_memory(
    root_pid: int, *, tree_pids: list[int] | None = None, include_foreground: bool = False,
) -> dict[str, Any]:
    """Trim resident pages, not private commit. Reuse the same handle for both readings."""
    before = after = trimmed = 0
    if sys.platform == "win32":
        pids = get_process_tree_pids(root_pid) if tree_pids is None else tree_pids
        for pid in pids:
            # A focus change can race a queued trim or a long process tree.
            if not include_foreground and get_foreground_pid() in pids:
                break
            handle = _kernel32.OpenProcess(PROCESS_SET_QUOTA | PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                continue
            try:
                if _is_protected_process_handle_win32(pid, handle):
                    continue
                initial, _ = _memory_counters(handle) or (0, 0)
                before += initial
                if _empty_working_set(handle):
                    trimmed += 1
                current, _ = _memory_counters(handle) or (initial, 0)
                after += current
            finally:
                _kernel32.CloseHandle(handle)
    return {
        "pid": root_pid, "trimmed_pids": trimmed,
        "before_ws_mb": round(before / _MB, 2), "after_ws_mb": round(after / _MB, 2),
        "freed_ws_mb": round(max(0, before - after) / _MB, 2),
    }


def set_process_tree_eco_qos(root_pid: int, enabled: bool, *, tree_pids: list[int] | None = None) -> int:
    """Best-effort priority and execution-speed policy for managed Windows processes."""
    if sys.platform != "win32":
        return 0
    pids = get_process_tree_pids(root_pid) if tree_pids is None else tree_pids
    priority = BELOW_NORMAL_PRIORITY_CLASS if enabled else NORMAL_PRIORITY_CLASS
    mask = PROCESS_POWER_THROTTLING_EXECUTION_SPEED
    state = PROCESS_POWER_THROTTLING_STATE(1, mask, mask if enabled else 0)
    changed = 0
    access = PROCESS_SET_INFORMATION
    if isinstance(access, int) and isinstance(PROCESS_QUERY_LIMITED_INFORMATION, int):
        access |= PROCESS_QUERY_LIMITED_INFORMATION
    for pid in pids:
        handle = _kernel32.OpenProcess(access, False, pid)
        if not handle and access != PROCESS_SET_INFORMATION:
            handle = _kernel32.OpenProcess(PROCESS_SET_INFORMATION, False, pid)
        if not handle:
            continue
        try:
            if enabled and _is_protected_process_handle_win32(pid, handle):
                continue
            applied = _kernel32.SetPriorityClass(handle, priority)
            if _set_process_information is not None:
                applied = _set_process_information(
                    handle, PROCESS_POWER_THROTTLING, ctypes.byref(state), ctypes.sizeof(state),
                ) or applied
            if applied:
                changed += 1
        finally:
            _kernel32.CloseHandle(handle)
    return changed


# ---------------------------------------------------------------------------
# Process-Tree Cleanup (Graceful wait -> Windows taskkill /T /F /PID fallback)
# ---------------------------------------------------------------------------

def _force_kill_pids(root_pid: int, surviving_pids: list[int]) -> list[int]:
    killed: list[int] = []
    targets: list[int] = []
    if is_pid_alive(root_pid):
        targets.append(root_pid)
    for p in surviving_pids:
        if p != root_pid and p not in targets and is_pid_alive(p):
            targets.append(p)

    if sys.platform == "win32":
        for target_pid in targets:
            if not is_pid_alive(target_pid):
                continue
            try:
                subprocess.run(
                    ["taskkill", "/T", "/F", "/PID", str(target_pid)],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    timeout=10.0,
                    creationflags=CREATE_NO_WINDOW,
                    check=False,
                )
                killed.append(target_pid)
            except Exception as exc:
                logger.warning("taskkill failed for PID %d: %s", target_pid, exc)
    else:
        for target_pid in targets:
            try:
                os.kill(target_pid, signal.SIGTERM)
            except OSError:
                pass
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline and any(is_pid_alive(p) for p in targets):
            time.sleep(0.05)
        for target_pid in targets:
            if is_pid_alive(target_pid):
                try:
                    os.kill(target_pid, signal.SIGKILL)
                    killed.append(target_pid)
                except OSError:
                    pass
            else:
                killed.append(target_pid)
    return killed


def kill_process_tree(pid: int, *, grace_timeout: float = 3.0) -> dict[str, Any]:
    """Wait up to ``grace_timeout`` for ``pid`` and its children to exit, then force-kill.

    Only invokes ``taskkill /T /F /PID <pid>`` on Windows if root or child
    processes are still alive after ``grace_timeout``.
    """
    try:
        root_pid = int(pid)
    except (TypeError, ValueError):
        return {"pid": 0, "forced": False, "killed_pids": [], "ok": True}
    if root_pid <= 0:
        return {"pid": root_pid, "forced": False, "killed_pids": [], "ok": True}

    tracked = set(get_process_tree_pids(root_pid))
    if not tracked and is_pid_alive(root_pid):
        tracked.add(root_pid)

    if not tracked:
        return {"pid": root_pid, "forced": False, "killed_pids": [], "ok": True}

    deadline = time.monotonic() + max(0.0, float(grace_timeout))
    while True:
        # Refresh descendants in case new child processes spawned before root exited
        current_tree = get_process_tree_pids(root_pid)
        tracked.update(current_tree)
        surviving = [p for p in tracked if is_pid_alive(p)]
        if not surviving:
            return {"pid": root_pid, "forced": False, "killed_pids": [], "ok": True}
        if time.monotonic() >= deadline:
            break
        time.sleep(0.05)

    killed = _force_kill_pids(root_pid, surviving)
    return {
        "pid": root_pid,
        "forced": True,
        "killed_pids": killed,
        "ok": True,
    }


async def async_kill_process_tree(pid: int, *, grace_timeout: float = 3.0) -> dict[str, Any]:
    """Async variant of :func:`kill_process_tree` that yields during grace wait."""
    try:
        root_pid = int(pid)
    except (TypeError, ValueError):
        return {"pid": 0, "forced": False, "killed_pids": [], "ok": True}
    if root_pid <= 0:
        return {"pid": root_pid, "forced": False, "killed_pids": [], "ok": True}

    tracked = set(await asyncio.to_thread(get_process_tree_pids, root_pid))
    if not tracked and await asyncio.to_thread(is_pid_alive, root_pid):
        tracked.add(root_pid)

    if not tracked:
        return {"pid": root_pid, "forced": False, "killed_pids": [], "ok": True}

    deadline = time.monotonic() + max(0.0, float(grace_timeout))
    surviving: list[int] = []
    while True:
        current_tree = await asyncio.to_thread(get_process_tree_pids, root_pid)
        tracked.update(current_tree)
        surviving = [p for p in tracked if is_pid_alive(p)]
        if not surviving:
            return {"pid": root_pid, "forced": False, "killed_pids": [], "ok": True}
        if time.monotonic() >= deadline:
            break
        await asyncio.sleep(0.05)

    killed = await asyncio.to_thread(_force_kill_pids, root_pid, surviving)
    return {
        "pid": root_pid,
        "forced": True,
        "killed_pids": killed,
        "ok": True,
    }


# ---------------------------------------------------------------------------
# Per-Profile Advisory File Lock (profile.lock) + Stale Lock Cleanup
# ---------------------------------------------------------------------------

_HELD_LOCKS_GUARD = threading.Lock()
_HELD_LOCK_PATHS: set[str] = set()


def _canonical_lock_key(path: Path) -> str:
    return os.path.normcase(str(path.resolve()))


def _os_try_lock_fd(fd: int) -> None:
    if sys.platform == "win32":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)


def _os_unlock_fd(fd: int) -> None:
    if sys.platform == "win32":
        os.lseek(fd, 0, os.SEEK_SET)
        msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    else:
        fcntl.flock(fd, fcntl.LOCK_UN)


class ProfileFileLock:
    """Exclusive non-blocking OS advisory lock stored at ``<profile_dir>/profile.lock``."""

    def __init__(self, profile_dir: Path | str, *, profile_id: str = ""):
        self.profile_dir = Path(profile_dir)
        self.profile_id = profile_id or self.profile_dir.name
        self.lock_path = self.profile_dir / LOCK_FILENAME
        self._fd: int | None = None
        self._key: str | None = None
        self._meta: dict[str, Any] = {}

    @property
    def is_acquired(self) -> bool:
        return self._fd is not None

    def _write_meta(self) -> None:
        if self._fd is None:
            return
        payload = json.dumps(self._meta, ensure_ascii=False).encode("utf-8")
        os.lseek(self._fd, 0, os.SEEK_SET)
        os.write(self._fd, payload)
        os.ftruncate(self._fd, len(payload))

    def acquire(self, *, state: str = "starting", browser_pid: int | None = None) -> dict[str, Any]:
        if self._fd is not None:
            raise ProfileLockError(f"Lock already acquired for profile {self.profile_id!r}")

        self.profile_dir.mkdir(parents=True, exist_ok=True)
        key = _canonical_lock_key(self.lock_path)

        with _HELD_LOCKS_GUARD:
            if key in _HELD_LOCK_PATHS:
                raise ProfileLockError(f"Profile {self.profile_id!r} is already locked ({self.lock_path})")
            _HELD_LOCK_PATHS.add(key)

        fd: int | None = None
        try:
            fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR)
            try:
                _os_try_lock_fd(fd)
            except OSError as exc:
                raise ProfileLockError(
                    f"Profile {self.profile_id!r} lock is held by another process ({self.lock_path})"
                ) from exc

            self._fd = fd
            self._key = key
            self._meta = {
                "profile_id": self.profile_id,
                "owner_pid": os.getpid(),
                "browser_pid": browser_pid,
                "state": state,
                "acquired_at": _now_iso(),
            }
            self._write_meta()
            return dict(self._meta)
        except Exception:
            # Metadata can fail after the OS lock and self._fd were set.
            # Closing the descriptor releases the advisory lock in both cases.
            if fd is not None:
                try:
                    os.close(fd)
                except OSError:
                    pass
            with _HELD_LOCKS_GUARD:
                _HELD_LOCK_PATHS.discard(key)
            self._fd = None
            self._key = None
            raise

    def update(self, *, state: str | None = None, browser_pid: int | None = None) -> dict[str, Any]:
        if self._fd is None:
            raise ProfileLockError(f"Cannot update unacquired lock for profile {self.profile_id!r}")
        if state is not None:
            self._meta["state"] = state
        if browser_pid is not None:
            self._meta["browser_pid"] = int(browser_pid)
        self._meta["updated_at"] = _now_iso()
        self._write_meta()
        return dict(self._meta)

    def release(self) -> None:
        fd = self._fd
        key = self._key
        self._fd = None
        self._key = None
        if fd is None:
            return
        try:
            try:
                _os_unlock_fd(fd)
            except OSError:
                pass
            try:
                os.close(fd)
            except OSError:
                pass
            try:
                self.lock_path.unlink(missing_ok=True)
            except OSError:
                pass
        finally:
            if key is not None:
                with _HELD_LOCKS_GUARD:
                    _HELD_LOCK_PATHS.discard(key)

    def __enter__(self) -> ProfileFileLock:
        self.acquire()
        return self

    def __exit__(self, _exc_type, _exc, _tb) -> None:
        self.release()


def cleanup_stale_locks(
    profiles_dir: Path | str,
    *,
    kill_orphans: bool = False,
) -> dict[str, Any]:
    """Scan ``<profiles_dir>/*/profile.lock`` and remove stale locks from crashed runs.

    Active locks held by this process or another live process are left untouched.
    When ``kill_orphans=True``, live orphaned browser processes referenced in a
    stale lock are terminated via :func:`kill_process_tree` before removing the lock.
    """
    root = Path(profiles_dir)
    report: dict[str, Any] = {
        "scanned": 0,
        "removed": [],
        "active": [],
        "orphans_found": [],
        "orphans_killed": [],
    }
    if not root.exists():
        return report

    lock_files: list[Path] = []
    direct = root / LOCK_FILENAME
    if direct.is_file():
        lock_files.append(direct)
    if root.is_dir():
        for child in sorted(root.iterdir()):
            if child.is_dir():
                lf = child / LOCK_FILENAME
                if lf.is_file():
                    lock_files.append(lf)

    for lf in lock_files:
        report["scanned"] += 1
        key = _canonical_lock_key(lf)
        with _HELD_LOCKS_GUARD:
            in_process_active = key in _HELD_LOCK_PATHS
        if in_process_active:
            report["active"].append(str(lf))
            continue

        fd: int | None = None
        try:
            fd = os.open(str(lf), os.O_RDWR)
        except OSError:
            report["active"].append(str(lf))
            continue

        try:
            try:
                _os_try_lock_fd(fd)
            except OSError:
                report["active"].append(str(lf))
                continue

            os.lseek(fd, 0, os.SEEK_SET)
            raw = os.read(fd, 65536).decode("utf-8", errors="replace").strip()
            meta: dict[str, Any] = {}
            if raw:
                try:
                    parsed = json.loads(raw)
                    if isinstance(parsed, dict):
                        meta = parsed
                except json.JSONDecodeError:
                    meta = {}

            owner_pid = meta.get("owner_pid")
            browser_pid = meta.get("browser_pid") or meta.get("pid")

            # Check if an orphaned browser process is still running
            if isinstance(browser_pid, int) and browser_pid > 0 and browser_pid != os.getpid():
                if is_pid_alive(browser_pid):
                    if kill_orphans:
                        kill_process_tree(browser_pid, grace_timeout=0.5)
                        report["orphans_killed"].append(browser_pid)
                    else:
                        report["orphans_found"].append(browser_pid)
                        report["active"].append(str(lf))
                        continue

            # If a different live owner PID is recorded, treat as active
            if isinstance(owner_pid, int) and owner_pid > 0 and owner_pid != os.getpid():
                if is_pid_alive(owner_pid):
                    report["active"].append(str(lf))
                    continue

            # Stale lock: release fd before unlinking (required on Windows)
            try:
                _os_unlock_fd(fd)
            except OSError:
                pass
            os.close(fd)
            fd = None

            try:
                lf.unlink(missing_ok=True)
                report["removed"].append(str(lf))
            except OSError as exc:
                logger.warning("Failed to remove stale lock %s: %s", lf, exc)
        finally:
            if fd is not None:
                try:
                    _os_unlock_fd(fd)
                except OSError:
                    pass
                try:
                    os.close(fd)
                except OSError:
                    pass

    return report


# ---------------------------------------------------------------------------
# Profile Lifecycle Guard & Launch Concurrency Queue
# ---------------------------------------------------------------------------

@dataclass
class ProfileRuntimeRecord:
    profile_id: str
    state: str = "idle"  # idle | starting | running | stopping
    pid: int | None = None
    lock: ProfileFileLock | None = None
    updated_at: float = 0.0
    birth: int | None = None


# Layout requests may contain raw PIDs. Only the manager's running browser
# process owns top-level windows, not its renderer/GPU helpers or stale locks.
_window_roots: WeakValueDictionary[int, ProfileRuntimeRecord] = WeakValueDictionary()
_roots_lock = threading.Lock()


def owns_browser_windows(pid: int) -> bool:
    with _roots_lock:
        rec = _window_roots.get(pid)
        return bool(rec and rec.state == "running" and rec.birth and _process_birth(pid) == rec.birth)


class ProfileProcessGuard:
    """Supervises per-profile lifecycle state, advisory file locks, and launch concurrency."""

    def __init__(self, *, max_concurrent_launches: int = 6):
        limit = max(1, int(max_concurrent_launches))
        self._max_concurrent_launches = limit
        self._launch_sem = asyncio.Semaphore(limit)
        self._state_lock = threading.RLock()
        self._records: dict[str, ProfileRuntimeRecord] = {}

    @property
    def max_concurrent_launches(self) -> int:
        return self._max_concurrent_launches

    def set_max_concurrent_launches(self, value: int) -> int:
        limit = max(1, int(value))
        self._max_concurrent_launches = limit
        self._launch_sem = asyncio.Semaphore(limit)
        return limit

    @asynccontextmanager
    async def launch_slot(self):
        """Acquire one concurrency slot from the launch queue semaphore."""
        async with self._launch_sem:
            yield

    def get_state(self, profile_id: str) -> str:
        with self._state_lock:
            rec = self._records.get(profile_id)
            return rec.state if rec else "idle"

    def list_states(self) -> dict[str, dict[str, Any]]:
        with self._state_lock:
            return {
                pid: {
                    "state": rec.state,
                    "pid": rec.pid,
                    "locked": bool(rec.lock and rec.lock.is_acquired),
                }
                for pid, rec in self._records.items()
            }

    def acquire_start(self, profile_id: str, profile_dir: Path | str) -> ProfileFileLock:
        """Transition ``idle -> starting`` and acquire ``<profile_dir>/profile.lock``."""
        with self._state_lock:
            cur = self._records.get(profile_id)
            if cur is not None and cur.state != "idle":
                raise LifecycleStateError(
                    f"Cannot start profile {profile_id!r} while in state {cur.state!r}"
                )
            lock = ProfileFileLock(profile_dir, profile_id=profile_id)
            lock.acquire(state="starting")
            self._records[profile_id] = ProfileRuntimeRecord(
                profile_id=profile_id,
                state="starting",
                pid=None,
                lock=lock,
                updated_at=time.monotonic(),
            )
            return lock

    def mark_running(self, profile_id: str, pid: int) -> None:
        """Transition ``starting -> running`` and persist ``browser_pid`` into ``profile.lock``."""
        with self._state_lock:
            rec = self._records.get(profile_id)
            if rec is None or rec.state != "starting":
                cur_state = rec.state if rec else "idle"
                raise LifecycleStateError(
                    f"Cannot mark profile {profile_id!r} running from state {cur_state!r}"
                )
            rec.state = "running"
            rec.pid = int(pid)
            rec.updated_at = time.monotonic()
            if rec.lock and rec.lock.is_acquired:
                rec.lock.update(state="running", browser_pid=int(pid))
            rec.birth = _process_birth(rec.pid)
            if rec.birth:
                with _roots_lock:
                    _window_roots[rec.pid] = rec

    def begin_stopping(self, profile_id: str) -> None:
        """Transition ``running|starting -> stopping``."""
        with self._state_lock:
            rec = self._records.get(profile_id)
            if rec is None or rec.state not in ("running", "starting"):
                cur_state = rec.state if rec else "idle"
                raise LifecycleStateError(
                    f"Cannot stop profile {profile_id!r} from state {cur_state!r}"
                )
            rec.state = "stopping"
            rec.updated_at = time.monotonic()
            if rec.lock and rec.lock.is_acquired:
                rec.lock.update(state="stopping")

    def release_profile(self, profile_id: str) -> None:
        """Release advisory lock and transition profile back to ``idle``."""
        with self._state_lock:
            rec = self._records.pop(profile_id, None)
            if rec and rec.pid:
                with _roots_lock:
                    if _window_roots.get(rec.pid) is rec:
                        del _window_roots[rec.pid]
        if rec and rec.lock:
            rec.lock.release()

    async def stop_profile_tree(
        self,
        profile_id: str,
        pid: int | None = None,
        *,
        graceful_close: Callable[[], Awaitable[Any]] | None = None,
        grace_timeout: float = 3.0,
    ) -> dict[str, Any]:
        """Run graceful close + process-tree cleanup fallback and release profile lock."""
        with self._state_lock:
            rec = self._records.get(profile_id)
            target_pid = pid if pid is not None else (rec.pid if rec else None)
            if rec is not None and rec.state in ("running", "starting"):
                try:
                    self.begin_stopping(profile_id)
                except OSError as exc:
                    # A failed metadata write must not strand a live browser.
                    logger.warning("Could not persist stopping state for %s: %s", profile_id, exc)

        try:
            if graceful_close is not None:
                try:
                    await graceful_close()
                except Exception as exc:
                    logger.debug("Graceful close raised for %s: %s", profile_id, exc)
            if target_pid is not None and int(target_pid) > 0:
                return await async_kill_process_tree(int(target_pid), grace_timeout=grace_timeout)
            return {"pid": 0, "forced": False, "killed_pids": [], "ok": True}
        finally:
            self.release_profile(profile_id)

    @staticmethod
    def get_process_tree_stats(pid: int) -> dict[str, Any]:
        return get_process_tree_stats(pid)

    @staticmethod
    def kill_process_tree(pid: int, *, grace_timeout: float = 3.0) -> dict[str, Any]:
        return kill_process_tree(pid, grace_timeout=grace_timeout)

    @staticmethod
    def cleanup_stale_locks(profiles_dir: Path | str, *, kill_orphans: bool = False) -> dict[str, Any]:
        return cleanup_stale_locks(profiles_dir, kill_orphans=kill_orphans)
