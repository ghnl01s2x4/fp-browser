"""Windows launch policy for FPBrowser children, including Playwright's Node driver."""

from __future__ import annotations

import asyncio
import subprocess
import sys
from typing import Any

# Unlike SW_HIDE, CREATE_NO_WINDOW does not hide a headed GUI application.
CREATE_NO_WINDOW = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
GROUP_FLAGS = CREATE_NO_WINDOW | (subprocess.CREATE_NEW_PROCESS_GROUP if sys.platform == "win32" else 0)


def browser_startupinfo(silent: bool = False) -> subprocess.STARTUPINFO | None:
    """Return SW_HIDE STARTUPINFO only for opt-in silent headed browser launches on Win32."""
    if not silent or sys.platform != "win32":
        return None
    info = subprocess.STARTUPINFO()
    info.dwFlags |= subprocess.STARTF_USESHOWWINDOW
    info.wShowWindow = 0  # SW_HIDE
    return info


class _DriverAsyncio:
    """Adapt only Playwright's pipe transport, never the process-wide event loop."""

    def __getattr__(self, name: str) -> Any:
        return getattr(asyncio, name)

    async def create_subprocess_exec(self, *args: Any, creationflags: int = 0, **kwargs: Any) -> Any:
        return await asyncio.create_subprocess_exec(
            *args, creationflags=creationflags | CREATE_NO_WINDOW, **kwargs,
        )


async def start_playwright() -> Any:
    from playwright.async_api import async_playwright

    if sys.platform == "win32":
        # PipeTransport.connect currently supplies SW_HIDE but not creationflags.
        # Replace its module-local reference once, not asyncio itself: concurrent
        # starts and unrelated subprocesses must not race a patch/restore pair.
        from playwright._impl import _transport

        if _transport.asyncio is asyncio:
            _transport.asyncio = _DriverAsyncio()
    return await async_playwright().start()
