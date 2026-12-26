"""FPBrowser public SDK. Resolve services on demand so version queries need no GUI or runtime."""

from importlib import import_module

from . import _win32_platform

__version__ = "2.0.0"

_EXPORTS = {
    "BrowserManager": "manager",
    "BrowserProfile": "profiles",
    "GroupStore": "profiles",
    "ProfileStore": "profiles",
    "ProxyStore": "profiles",
    "check_proxy_connectivity": "profiles",
    "ClashManager": "clash",
    "SubscriptionStore": "clash",
    "build_launch_args": "engine",
    "explain_profile": "engine",
    "get_engine_path": "config",
    "get_home_dir": "config",
    "get_mihomo_path": "config",
    "SettingsStore": "settings",
    "AuditStore": "audit",
    "SQLiteStorage": "storage_sqlite",
    "KernelManager": "kernels",
    "ExtensionStore": "extensions",
    "BookmarkStore": "bookmarks",
    "WindowSyncer": "syncer",
    "RPAStore": "rpa",
    "RPAEngine": "rpa",
    "RPAScheduler": "rpa",
    "generate_totp": "totp",
    "encrypt_secret": "vault",
    "decrypt_secret": "vault",
}

__all__ = ["__version__", *_EXPORTS]


def __getattr__(name: str):
    if name not in _EXPORTS:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    value = getattr(import_module(f".{_EXPORTS[name]}", __name__), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))
