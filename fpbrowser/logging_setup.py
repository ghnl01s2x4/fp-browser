"""Logging shared by the CLI and windowed desktop entry points."""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import os
import re
import sys
from logging.handlers import RotatingFileHandler
from pathlib import Path

from .config import get_home_dir


def loopback_bypass() -> str:
    """Build HTTPX-compatible bypass entries without changing the OS settings."""
    entries: dict[str, str] = {}
    for key in ("NO_PROXY", "no_proxy"):
        for raw in os.environ.get(key, "").split(","):
            item = raw.strip()
            if not item:
                continue
            if item.startswith("["):
                match = re.fullmatch(r"\[([^\]]+)\](?::(\d+))?", item)
                if not match:
                    continue
                host, port = match.groups()
                try:
                    ipaddress.IPv6Address(host)
                except ValueError:
                    continue
                # HTTPX brackets bare IPv6 itself, but a port needs URL syntax.
                item = f"all://[{host}]:{port}" if port else host
            entries.setdefault(item.lower(), item)
    for host in ("127.0.0.1", "localhost", "::1"):
        entries[host] = host
    return ",".join(entries.values())


def sanitize_no_proxy_env() -> str:
    bypass = loopback_bypass()
    os.environ["NO_PROXY"] = os.environ["no_proxy"] = bypass
    return bypass


def install_asyncio_exception_filter(loop: asyncio.AbstractEventLoop | None = None) -> None:
    """Ignore socket teardown noise, never an unrelated callback or task failure."""
    loop = loop or asyncio.get_running_loop()
    previous = loop.get_exception_handler()
    if getattr(previous, "_fpbrowser_teardown_filter", False) is True:
        return

    def handler(active_loop, context):
        exc = context.get("exception")
        if isinstance(exc, OSError) and (
            isinstance(exc, (ConnectionResetError, ConnectionAbortedError, BrokenPipeError))
            or getattr(exc, "winerror", None) in (64, 995, 1236, 10053, 10054)
        ):
            callback = f"{context.get('message', '')} {context.get('handle', '')}".lower()
            if "transport" in callback and ("connection_lost" in callback or ".close(" in callback):
                return
        if previous is not None:
            previous(active_loop, context)
        else:
            active_loop.default_exception_handler(context)

    handler._fpbrowser_teardown_filter = True
    loop.set_exception_handler(handler)


def setup_logging(level: str | int = "INFO", log_to_file: bool = True) -> Path | None:
    """Configure our handlers without discarding those installed by an embedding app."""
    sanitize_no_proxy_env()
    if sys.stdout is None:
        sys.stdout = open(os.devnull, "w", encoding="utf-8")
    if sys.stderr is None:
        sys.stderr = open(os.devnull, "w", encoding="utf-8")

    root = logging.getLogger()
    root.setLevel(level.upper() if isinstance(level, str) else level)
    for handler in root.handlers[:]:
        if handler.name in {"fpbrowser.file", "fpbrowser.console"}:
            root.removeHandler(handler)
            handler.close()
        elif type(handler) is logging.StreamHandler and handler.stream is None:
            # basicConfig() may have run before PyInstaller's missing stderr was repaired.
            root.removeHandler(handler)
            handler.close()

    formatter = logging.Formatter("%(asctime)s %(levelname)s [%(name)s] %(message)s")
    if getattr(sys.stderr, "name", None) != os.devnull:
        console = logging.StreamHandler(sys.stderr)
        console.name = "fpbrowser.console"
        console.setFormatter(formatter)
        root.addHandler(console)

    if not log_to_file:
        return None
    path = get_home_dir() / "data" / "logs" / "fpbrowser.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        handler = RotatingFileHandler(path, maxBytes=5 * 1024 * 1024, backupCount=3, encoding="utf-8")
    except OSError as exc:
        root.warning("Could not open log file: %s", exc)
        return None
    handler.name = "fpbrowser.file"
    handler.setFormatter(formatter)
    root.addHandler(handler)
    return path
