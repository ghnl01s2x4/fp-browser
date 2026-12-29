"""Persistent system settings backed by SQLite WAL storage."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Iterable

from . import vault
from .storage_sqlite import SQLiteStorage

DEFAULT_SETTINGS: dict[str, Any] = {
    "max_concurrent_launches": 6,
    "high_density_mode": True,
    "ai_default_silent": True,
    "ai_api_base": "https://api.openai.com/v1",
    "ai_api_key": "",
    "ai_model": "gpt-4o-mini",
    "ai_self_heal_enabled": True,
    "same_ip_stagger_ms": 2500,
    "open_workbench_tab": True,
    "separate_taskbar_icons": True,
    "auto_memory_trim": True,
    "min_free_commit_mb": 3800,
    "dwm_guard_mb": 900,
    "screencast_wake_enabled": True,
    "bitbrowser_compat_port_enabled": False,
    "bitbrowser_compat_port": 54345,
    "auto_clear_cache_on_stop": False,
    "default_auto_rotate_fingerprint": False,
    "download_proxy": "",
    "default_kernel_id": "chrome-159",
    "max_resident_windows": 12,
    "idle_hibernate_minutes": 30,
    "auto_hibernate_enabled": False,
}


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def mask_api_key(raw: str) -> str:
    if not raw:
        return ""
    return "••••" + raw[-4:] if len(raw) > 8 else "••••••••"


def _decode_setting(key: str, value_json: str) -> Any:
    value = json.loads(value_json)
    return vault.decrypt_secret(value).removeprefix("\0") if key == "ai_api_key" else value


def _coerce_bool(val: Any, key: str) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)) and val in (0, 1):
        return bool(val)
    if isinstance(val, str):
        low = val.strip().lower()
        if low in ("true", "1", "yes", "on"):
            return True
        if low in ("false", "0", "no", "off"):
            return False
    raise ValueError(f"Setting {key!r} must be a boolean, got {val!r}")


def _validate_setting(key: str, value: Any) -> Any:
    if key == "same_ip_stagger_ms":
        if type(value) is not int or not 0 <= value <= 60000:
            raise ValueError("Setting 'same_ip_stagger_ms' must be an integer (0..60000)")
        return value

    if key in ("ai_api_base", "ai_api_key", "ai_model"):
        if not isinstance(value, str):
            raise ValueError(f"Setting {key!r} must be a string")
        return value if key == "ai_api_key" else value.strip()

    if key == "max_concurrent_launches":
        if isinstance(value, bool):
            raise ValueError("Setting 'max_concurrent_launches' must be an integer >= 1")
        try:
            iv = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Setting 'max_concurrent_launches' must be an integer: {value!r}") from exc
        if iv < 1:
            raise ValueError("Setting 'max_concurrent_launches' must be >= 1")
        return iv

    if key == "bitbrowser_compat_port":
        if isinstance(value, bool):
            raise ValueError("Setting 'bitbrowser_compat_port' must be an integer port (1..65535)")
        try:
            port = int(value)
        except (TypeError, ValueError) as exc:
            raise ValueError(f"Setting 'bitbrowser_compat_port' must be an integer: {value!r}") from exc
        if not (1 <= port <= 65535):
            raise ValueError(f"Setting 'bitbrowser_compat_port' out of range (1..65535): {port}")
        return port

    if key in ("min_free_commit_mb", "dwm_guard_mb"):
        low, high = (900, 16384) if key == "dwm_guard_mb" else (0, 65536)
        message = f"Setting {key!r} must be an integer ({low}..{high})"
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError(message)
        try:
            minimum = int(value)
        except ValueError as exc:
            raise ValueError(message) from exc
        if not low <= minimum <= high:
            raise ValueError(f"Setting {key!r} out of range ({low}..{high})")
        return minimum

    if key in ("max_resident_windows", "idle_hibernate_minutes"):
        low, high = (1, 200) if key == "max_resident_windows" else (1, 1440)
        if isinstance(value, bool) or not isinstance(value, (int, str)):
            raise ValueError(f"Setting {key!r} must be an integer ({low}..{high})")
        try:
            iv = int(value)
        except ValueError as exc:
            raise ValueError(f"Setting {key!r} must be an integer ({low}..{high})") from exc
        if not low <= iv <= high:
            raise ValueError(f"Setting {key!r} out of range ({low}..{high})")
        return iv

    if key in ("bitbrowser_compat_port_enabled", "auto_clear_cache_on_stop", "default_auto_rotate_fingerprint",
               "high_density_mode", "auto_memory_trim", "open_workbench_tab", "separate_taskbar_icons",
               "ai_default_silent", "ai_self_heal_enabled", "screencast_wake_enabled", "auto_hibernate_enabled"):
        return _coerce_bool(value, key)

    if key in ("download_proxy", "default_kernel_id"):
        if value is None:
            return "" if key == "download_proxy" else DEFAULT_SETTINGS["default_kernel_id"]
        return str(value).strip()

    # Custom/extension settings: ensure JSON serializability
    try:
        json.dumps(value, ensure_ascii=False)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"Setting {key!r} value is not JSON-serializable: {exc}") from exc
    return value


class SettingsStore:
    """Thread-safe SQLite-backed persistent configuration store."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        storage: SQLiteStorage | None = None,
    ):
        self._storage = storage or SQLiteStorage(db_path)

    @property
    def db_path(self) -> Path:
        return self._storage.db_path

    @property
    def storage(self) -> SQLiteStorage:
        return self._storage

    def get_all(self) -> dict[str, Any]:
        merged = dict(DEFAULT_SETTINGS)
        with self._storage.read_connection() as conn:
            rows = conn.execute("SELECT key, value_json FROM settings").fetchall()
        for row in rows:
            try:
                merged[row["key"]] = _decode_setting(row["key"], row["value_json"])
            except json.JSONDecodeError:
                continue
        return merged

    def get(self, key: str, default: Any = None) -> Any:
        with self._storage.read_connection() as conn:
            row = conn.execute(
                "SELECT value_json FROM settings WHERE key = ?",
                (key,),
            ).fetchone()
        if row is not None:
            try:
                return _decode_setting(key, row["value_json"])
            except json.JSONDecodeError:
                pass
        if key in DEFAULT_SETTINGS:
            return DEFAULT_SETTINGS[key]
        return default

    def update(self, **kvs: Any) -> dict[str, Any]:
        if not kvs:
            return self.get_all()
        validated = {k: _validate_setting(k, v) for k, v in kvs.items()}
        if raw := validated.get("ai_api_key"):
            # The vault treats strings with a ciphertext prefix as already sealed.
            # Escape literal provider keys that would otherwise bypass protection.
            if vault.is_encrypted(raw) or raw.startswith("\0"):
                raw = "\0" + raw
            validated["ai_api_key"] = vault.encrypt_secret(raw)
        now = _now_iso()
        with self._storage.write_transaction() as conn:
            for k, v in validated.items():
                conn.execute(
                    """
                    INSERT INTO settings (key, value_json, updated_at)
                    VALUES (?, ?, ?)
                    ON CONFLICT(key) DO UPDATE SET
                        value_json = excluded.value_json,
                        updated_at = excluded.updated_at
                    """,
                    (k, json.dumps(v, ensure_ascii=False), now),
                )
        return self.get_all()

    def set(self, key: str, value: Any) -> dict[str, Any]:
        return self.update(**{key: value})

    def reset(self, keys: Iterable[str] | None = None) -> dict[str, Any]:
        with self._storage.write_transaction() as conn:
            if keys is None:
                conn.execute("DELETE FROM settings")
            else:
                key_list = [str(k) for k in keys]
                if key_list:
                    placeholders = ",".join("?" for _ in key_list)
                    conn.execute(f"DELETE FROM settings WHERE key IN ({placeholders})", key_list)
        return self.get_all()
