"""Shared, typed aiohttp application state for the desktop and API plugins."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any, TypeVar

from aiohttp import web

from .audit import AuditStore
from .bookmarks import BookmarkStore
from .config import DEFAULT_API_PORT
from .extensions import ExtensionStore
from .kernels import KernelManager
from .manager import BrowserManager
from .process_guard import ProfileProcessGuard
from .settings import SettingsStore
from .syncer import WindowSyncer

MANAGER_KEY = web.AppKey("manager", BrowserManager)
PORT_KEY = web.AppKey("port", int)
API_TOKEN_KEY: web.AppKey[str | None] = web.AppKey("api_token")
DESKTOP_MODE_KEY = web.AppKey("desktop_mode", bool)
ON_SHOW_WINDOW_KEY: web.AppKey[Callable[[], None] | None] = web.AppKey("on_show_window")
INSTALL_STATE_KEY: web.AppKey[dict[str, Any]] = web.AppKey("install_state", dict)
SETTINGS_KEY = web.AppKey("settings", SettingsStore)
AUDIT_KEY = web.AppKey("audit", AuditStore)
KERNELS_KEY = web.AppKey("kernels", KernelManager)
EXTENSION_STORE_KEY = web.AppKey("extension_store", ExtensionStore)
BOOKMARK_STORE_KEY = web.AppKey("bookmark_store", BookmarkStore)
PROCESS_GUARD_KEY = web.AppKey("process_guard", ProfileProcessGuard)
SYNCER_KEY = web.AppKey("syncer", WindowSyncer)
PROXY_CHECKER_KEY: web.AppKey[Callable[..., Any]] = web.AppKey("proxy_checker")
APP_RUNNER_KEY = web.AppKey("app_runner", web.AppRunner)


@dataclass(frozen=True, slots=True)
class AppContext:
    """Initial bindings. Mutable services and install state are shared by reference."""

    manager: BrowserManager
    settings: SettingsStore
    audit: AuditStore
    kernels: KernelManager
    extension_store: ExtensionStore
    bookmark_store: BookmarkStore
    process_guard: ProfileProcessGuard
    syncer: WindowSyncer
    port: int = DEFAULT_API_PORT
    api_token: str | None = field(default=None, repr=False)
    desktop_mode: bool = False
    on_show_window: Callable[[], None] | None = None
    proxy_checker: Callable[..., Any] | None = None
    install_state: dict[str, Any] = field(default_factory=lambda: {"status": "idle", "message": ""})

    def bind(self, app: web.Application) -> None:
        app[APP_CONTEXT_KEY] = self
        app[MANAGER_KEY] = self.manager
        app[PORT_KEY] = self.port
        app[API_TOKEN_KEY] = self.api_token
        app[DESKTOP_MODE_KEY] = self.desktop_mode
        app[ON_SHOW_WINDOW_KEY] = self.on_show_window
        app[INSTALL_STATE_KEY] = self.install_state
        app[SETTINGS_KEY] = self.settings
        app[AUDIT_KEY] = self.audit
        app[KERNELS_KEY] = self.kernels
        app[EXTENSION_STORE_KEY] = self.extension_store
        app[BOOKMARK_STORE_KEY] = self.bookmark_store
        app[PROCESS_GUARD_KEY] = self.process_guard
        app[SYNCER_KEY] = self.syncer
        if self.proxy_checker is not None:
            app[PROXY_CHECKER_KEY] = self.proxy_checker


APP_CONTEXT_KEY = web.AppKey("context", AppContext)
_App = web.Application | dict[Any, Any]
_T = TypeVar("_T")


def lookup(app: _App, key: web.AppKey[_T], name: str) -> _T | None:
    """Prefer explicit plugin overrides. Only plain dict fixtures use string keys."""
    if key in app:
        return app[key]
    context = app.get(APP_CONTEXT_KEY)
    if context is not None:
        return getattr(context, name, None)
    return app.get(name) if isinstance(app, dict) else None


def get_manager(app: _App) -> BrowserManager:
    manager = lookup(app, MANAGER_KEY, "manager")
    if manager is None:
        raise RuntimeError("BrowserManager is not attached to the application")
    return manager


def get_settings(app: _App) -> SettingsStore:
    settings = lookup(app, SETTINGS_KEY, "settings")
    if settings is None:
        raise RuntimeError("SettingsStore is not attached to the application")
    return settings
