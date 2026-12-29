"""Plugin route registration hook for aiohttp sub-route modules.

Allows feature modules (e.g. ``routes_network_kernel``, ``routes_assets``,
``routes_sync_rpa``, ``compat_bitbrowser``) to expose a standard
``register_routes(app: aiohttp.web.Application) -> None`` entry point and be
mounted cleanly without editing ``server.py``.
"""

from __future__ import annotations

import importlib
import logging
from typing import Any, Callable, Protocol, Sequence

from aiohttp import web

logger = logging.getLogger("fpbrowser.plugin_routes")

DEFAULT_PLUGIN_MODULES: tuple[str, ...] = (
    "fpbrowser.routes_network_kernel",
    "fpbrowser.routes_assets",
    "fpbrowser.routes_sync_rpa",
    "fpbrowser.routes_studio",
    "fpbrowser.routes_ai",
    "fpbrowser.routes_commerce",
    "fpbrowser.routes_hibernation",
    "fpbrowser.compat_bitbrowser",
)

_APP_REGISTRY_KEY: web.AppKey[set[str]] = web.AppKey(
    "fpbrowser_registered_route_plugins", set
)


class RouteModule(Protocol):
    """Protocol implemented by optional route plugin modules."""

    def register_routes(self, app: web.Application) -> None: ...


def _normalize_module_name(module_name: str) -> str:
    name = module_name.strip()
    if not name:
        raise ValueError("Module name must be non-empty")
    if "." not in name:
        return f"fpbrowser.{name}"
    return name


def _is_missing_target_module(exc: ModuleNotFoundError, target_module: str) -> bool:
    missing = exc.name or ""
    return missing == target_module or target_module.startswith(missing + ".")


class RouteRegistrar:
    """Idempotent aiohttp route registrar for plugin modules and callables."""

    def __init__(self, app: web.Application):
        self._app = app
        if _APP_REGISTRY_KEY not in app:
            app[_APP_REGISTRY_KEY] = set()

    @property
    def app(self) -> web.Application:
        return self._app

    @property
    def registered_plugins(self) -> set[str]:
        return self._app[_APP_REGISTRY_KEY]

    def register_callable(
        self,
        fn: Callable[[web.Application], Any],
        *,
        name: str | None = None,
    ) -> bool:
        """Mount routes via a callable ``fn(app)`` once per application."""
        plugin_name = name or f"{fn.__module__}.{fn.__qualname__}"
        if plugin_name in self.registered_plugins:
            logger.debug("Route plugin %s already registered; skipping duplicate", plugin_name)
            return False
        fn(self._app)
        self.registered_plugins.add(plugin_name)
        logger.debug("Registered route plugin callable: %s", plugin_name)
        return True

    def register_module(
        self,
        module_name: str,
        *,
        optional: bool = True,
        strict: bool = False,
    ) -> str:
        """Import *module_name* and invoke its ``register_routes(app)`` hook.

        Returns one of ``"registered"``, ``"already_registered"``,
        ``"skipped"``, or ``"failed"``.
        """
        full_name = _normalize_module_name(module_name)
        if full_name in self.registered_plugins:
            return "already_registered"

        try:
            mod = importlib.import_module(full_name)
        except ModuleNotFoundError as exc:
            if optional and _is_missing_target_module(exc, full_name):
                logger.debug("Optional route plugin %s not present; skipping", full_name)
                return "skipped"
            logger.error("Failed importing route plugin %s: %s", full_name, exc)
            if strict:
                raise
            return "failed"
        except Exception as exc:
            logger.error("Error importing route plugin %s: %s", full_name, exc)
            if strict:
                raise
            return "failed"

        register_fn = getattr(mod, "register_routes", None)
        if not callable(register_fn):
            msg = f"Route plugin module {full_name!r} does not define callable register_routes(app)"
            logger.warning(msg)
            if strict:
                raise AttributeError(msg)
            return "failed"

        try:
            register_fn(self._app)
        except Exception as exc:
            logger.error("Error executing register_routes() in %s: %s", full_name, exc)
            if strict:
                raise
            return "failed"

        self.registered_plugins.add(full_name)
        logger.info("Registered plugin routes from %s", full_name)
        return "registered"

    def discover_and_register(
        self,
        modules: Sequence[str] | None = None,
        *,
        strict: bool = False,
    ) -> dict[str, list[str]]:
        """Discover and register all configured optional route plugin modules."""
        targets = tuple(modules) if modules is not None else DEFAULT_PLUGIN_MODULES
        report: dict[str, list[str]] = {
            "registered": [],
            "skipped": [],
            "failed": [],
        }
        for mod_name in targets:
            full_name = _normalize_module_name(mod_name)
            status = self.register_module(full_name, optional=True, strict=strict)
            if status in ("registered", "already_registered"):
                report["registered"].append(full_name)
            elif status == "skipped":
                report["skipped"].append(full_name)
            else:
                report["failed"].append(full_name)
        return report


def discover_and_register_routes(
    app: web.Application,
    modules: Sequence[str] | None = None,
    *,
    strict: bool = False,
) -> dict[str, list[str]]:
    """Convenience entry point to auto-discover and register plugin route modules."""
    registrar = RouteRegistrar(app)
    return registrar.discover_and_register(modules=modules, strict=strict)
