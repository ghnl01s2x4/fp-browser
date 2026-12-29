"""Multi-kernel Chromium catalog, custom binary registry, and install progress tracker.

Manages browser kernels under ``<FPBROWSER_HOME>/engine/<kernel_id>/``:
- Built-in default kernel ``chrome-159`` (Chromium 159.0.8154.34 AliasMode).
- User-registered local custom Chromium binaries or downloadable open-source builds.
- Persistent default kernel selection and custom registry stored in ``SettingsStore``.
- Real-time thread-safe download/verification progress tracking.
"""

from __future__ import annotations

import logging
import platform
import shutil
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .config import get_home_dir
from .installer import (
    DEFAULT_KERNEL_ID,
    PLATFORM_ASSETS,
    RELEASE_BASE,
    SAFE_KERNEL_ID_RE,
    ProgressCallback,
    install_engine,
    install_mihomo,
    make_progress_payload,
)
from .settings import SettingsStore

logger = logging.getLogger("fpbrowser.kernels")

CUSTOM_KERNELS_SETTING_KEY = "custom_kernels"
DEFAULT_KERNEL_SETTING_KEY = "default_kernel_id"
RESERVED_ENGINE_DIRS = {"mihomo"}


@dataclass(frozen=True)
class BuiltinKernelSpec:
    id: str
    name: str
    version: str
    release_base: str
    platform_assets: dict[tuple[str, str], str]


BUILTIN_KERNELS: dict[str, BuiltinKernelSpec] = {
    DEFAULT_KERNEL_ID: BuiltinKernelSpec(
        id=DEFAULT_KERNEL_ID,
        name="Chromium 159 (AliasMode)",
        version="159.0.8154.34",
        release_base=RELEASE_BASE,
        platform_assets=PLATFORM_ASSETS,
    ),
}

# Optional one-click open-source anti-detect Chromium preset catalog (SHA-256 verified per platform).
# Kept separate from BUILTIN_KERNELS so default installation remains lightweight until registered.
MOLTSKIN_RELEASE_BASE = "https://github.com/yushui2022/Moltskin-Browser/releases/download/kernel-159.0.8154.113-v120"
OPTIONAL_KERNEL_PRESETS: dict[str, dict[str, Any]] = {
    "moltskin-159": {
        "id": "moltskin-159",
        "name": "Moltskin Chromium 159 (V8 Stealth v120)",
        "version": "159.0.8154.113",
        "description": "C++ 深度反检测 Chromium 159 内核（原生桌面 + Android 移动端指纹与 V8 零注入隔离）",
        "assets": {
            ("Windows", "AMD64"): (
                f"{MOLTSKIN_RELEASE_BASE}/Moltskin-Kernel-159.0.8154.113-win-x64.zip",
                "18ca60b624756e1455c66652b6c91a06a709815c010d42b8b8d24e5cba412014",
            ),
            ("Windows", "x86_64"): (
                f"{MOLTSKIN_RELEASE_BASE}/Moltskin-Kernel-159.0.8154.113-win-x64.zip",
                "18ca60b624756e1455c66652b6c91a06a709815c010d42b8b8d24e5cba412014",
            ),
            ("Darwin", "arm64"): (
                f"{MOLTSKIN_RELEASE_BASE}/Moltskin-Kernel-159.0.8154.113-macos-arm64.zip",
                "f1e6b329172753cf7e592fd720340f08b90e4710bf83a4706e1bb12d543fb375",
            ),
            ("Darwin", "x86_64"): (
                f"{MOLTSKIN_RELEASE_BASE}/Moltskin-Kernel-159.0.8154.113-macos-x64.zip",
                "f0e81e3f23e2116ecbd00fd3d796f989cc06e7992104e8e38fd8488c1e4a051b",
            ),
            ("Linux", "x86_64"): (
                f"{MOLTSKIN_RELEASE_BASE}/Moltskin-Kernel-159.0.8154.113-linux-x64.zip",
                "e341dcbb53194e456e1808280037b02764f1d3866f0c1bb58569ed6783d0795f",
            ),
        },
    },
}


def _find_binary_in_dir(kernel_dir: Path) -> Path | None:
    """Locate a Chromium executable inside ``engine/<kernel_id>/``."""
    if not kernel_dir.is_dir():
        return None
    system = platform.system()
    if system == "Windows":
        candidates = [kernel_dir / "chrome.exe", kernel_dir / "chromium.exe"]
    elif system == "Darwin":
        candidates = [
            kernel_dir / "Chromium.app" / "Contents" / "MacOS" / "Chromium",
            kernel_dir / "Google Chrome.app" / "Contents" / "MacOS" / "Google Chrome",
            kernel_dir / "chrome",
            kernel_dir / "chromium",
        ]
    else:
        candidates = [kernel_dir / "chrome", kernel_dir / "chromium"]

    for cand in candidates:
        if cand.is_file():
            return cand.resolve()
    return None


class InstallProgressTracker:
    """Thread-safe holder for real-time kernel/Mihomo download progress."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._state: dict[str, Any] = make_progress_payload(status="idle")

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            return dict(self._state)

    def is_running(self) -> bool:
        with self._lock:
            return self._state.get("status") == "running"

    def update(self, **fields: Any) -> dict[str, Any]:
        with self._lock:
            merged = dict(self._state)
            merged.update(fields)
            self._state = make_progress_payload(
                status=str(merged.get("status", "idle")),
                target=str(merged.get("target", "")),
                percent=float(merged.get("percent", 0.0)),
                bytes_downloaded=int(merged.get("bytes_downloaded", 0)),
                total_bytes=int(merged.get("total_bytes", 0)),
                speed_bps=int(merged.get("speed_bps", 0)),
                message=str(merged.get("message", "")),
            )
            return dict(self._state)

    def reset(self) -> dict[str, Any]:
        with self._lock:
            self._state = make_progress_payload(status="idle")
            return dict(self._state)


class KernelManager:
    """Multi-kernel catalog and lifecycle manager."""

    def __init__(
        self,
        *,
        home_dir: Path | None = None,
        settings: SettingsStore | None = None,
        progress: InstallProgressTracker | None = None,
    ):
        self._home_dir = Path(home_dir).resolve() if home_dir is not None else None
        self._settings = settings
        self.progress = progress or InstallProgressTracker()

    @property
    def home_dir(self) -> Path:
        return self._home_dir if self._home_dir is not None else get_home_dir()

    @property
    def engine_root(self) -> Path:
        return self.home_dir / "engine"

    @property
    def settings(self) -> SettingsStore:
        if self._settings is None:
            self._settings = SettingsStore()
        return self._settings

    def _load_custom_records(self) -> dict[str, dict[str, Any]]:
        raw = self.settings.get(CUSTOM_KERNELS_SETTING_KEY, {})
        if not isinstance(raw, dict):
            return {}
        out: dict[str, dict[str, Any]] = {}
        for kid, rec in raw.items():
            if isinstance(kid, str) and isinstance(rec, dict):
                out[kid] = dict(rec)
        return out

    def _save_custom_records(self, records: dict[str, dict[str, Any]]) -> None:
        self.settings.set(CUSTOM_KERNELS_SETTING_KEY, records)

    def _discover_unregistered_dirs(self, known_ids: set[str]) -> dict[str, Path]:
        discovered: dict[str, Path] = {}
        root = self.engine_root
        if not root.is_dir():
            return discovered
        for child in sorted(root.iterdir()):
            if not child.is_dir():
                continue
            name = child.name
            if name.startswith(".") or name in RESERVED_ENGINE_DIRS or name in known_ids:
                continue
            if not SAFE_KERNEL_ID_RE.match(name):
                continue
            binary = _find_binary_in_dir(child)
            if binary is not None:
                discovered[name] = binary
        return discovered

    def get_default_kernel_id(self) -> str:
        configured = str(self.settings.get(DEFAULT_KERNEL_SETTING_KEY, DEFAULT_KERNEL_ID) or "").strip()
        if not configured:
            return DEFAULT_KERNEL_ID
        if configured in BUILTIN_KERNELS:
            return configured
        custom = self._load_custom_records()
        if configured in custom:
            return configured
        discovered = self._discover_unregistered_dirs(set(BUILTIN_KERNELS) | set(custom))
        if configured in discovered:
            return configured
        return DEFAULT_KERNEL_ID

    def set_default_kernel(self, kernel_id: str) -> str:
        kid = (kernel_id or "").strip()
        if not kid:
            raise ValueError("kernel_id is required")
        if self.get_kernel(kid) is None:
            raise KeyError(f"Kernel {kid!r} not found")
        self.settings.set(DEFAULT_KERNEL_SETTING_KEY, kid)
        return kid

    def list_kernels(self) -> list[dict[str, Any]]:
        default_id = self.get_default_kernel_id()
        custom = self._load_custom_records()
        kernels: list[dict[str, Any]] = []

        # 1. Built-in kernels
        for kid, spec in BUILTIN_KERNELS.items():
            binary = _find_binary_in_dir(self.engine_root / kid)
            kernels.append({
                "id": spec.id,
                "name": spec.name,
                "version": spec.version,
                "installed": binary is not None,
                "binary_path": str(binary) if binary else None,
                "is_default": kid == default_id,
                "source": "builtin",
            })

        # 2. Explicitly registered custom kernels
        for kid in sorted(custom.keys()):
            if kid in BUILTIN_KERNELS:
                continue
            rec = custom[kid]
            raw_bin = str(rec.get("binary_path") or "").strip()
            resolved_bin: Path | None = None
            if raw_bin:
                cand = Path(raw_bin).expanduser()
                if cand.is_file():
                    resolved_bin = cand.resolve()
            if resolved_bin is None:
                resolved_bin = _find_binary_in_dir(self.engine_root / kid)
            kernels.append({
                "id": kid,
                "name": str(rec.get("name") or kid),
                "version": str(rec.get("version") or ""),
                "installed": resolved_bin is not None,
                "binary_path": str(resolved_bin) if resolved_bin else (raw_bin or None),
                "is_default": kid == default_id,
                "source": "custom",
            })

        # 3. Auto-discovered local engine/<kernel_id>/ directories
        known = {k["id"] for k in kernels}
        for kid, binary in self._discover_unregistered_dirs(known).items():
            kernels.append({
                "id": kid,
                "name": kid,
                "version": "",
                "installed": True,
                "binary_path": str(binary),
                "is_default": kid == default_id,
                "source": "custom",
            })

        return kernels

    def get_kernel(self, kernel_id: str) -> dict[str, Any] | None:
        kid = (kernel_id or "").strip()
        for item in self.list_kernels():
            if item["id"] == kid:
                return item
        return None

    def resolve_binary_path(self, kernel_id: str | None = None) -> Path:
        kid = (kernel_id or "").strip() or self.get_default_kernel_id()
        entry = self.get_kernel(kid)
        if entry is None:
            raise KeyError(f"Kernel {kid!r} not found")
        if not entry["installed"] or not entry["binary_path"]:
            raise FileNotFoundError(
                f"Kernel {kid!r} is registered but not installed. "
                f"Install it or check binary_path={entry['binary_path']!r}."
            )
        return Path(entry["binary_path"]).resolve()

    def register_kernel(
        self,
        *,
        kernel_id: str,
        name: str,
        binary_path: str | Path | None = None,
        version: str = "",
        download_url: str | None = None,
        expected_sha256: str | None = None,
    ) -> dict[str, Any]:
        """Register a local custom Chromium binary or downloadable open-source build."""
        kid = (kernel_id or "").strip()
        if not SAFE_KERNEL_ID_RE.match(kid):
            raise ValueError(f"Invalid kernel id {kid!r}: must match [A-Za-z0-9][A-Za-z0-9._-]{{0,63}}")
        if kid in BUILTIN_KERNELS or kid in RESERVED_ENGINE_DIRS:
            raise ValueError(f"Cannot overwrite built-in or reserved kernel id {kid!r}")
        clean_name = (name or "").strip()
        if not clean_name:
            raise ValueError("Kernel name is required")

        resolved_path_str: str | None = None
        if binary_path is not None and str(binary_path).strip():
            p = Path(str(binary_path).strip()).expanduser()
            if not p.is_file():
                raise ValueError(f"Kernel binary_path does not exist or is not a file: {p}")
            resolved_path_str = str(p.resolve())
        elif not download_url:
            raise ValueError("binary_path is required when registering a local custom kernel")

        records = self._load_custom_records()
        rec: dict[str, Any] = {
            "id": kid,
            "name": clean_name,
            "version": str(version or "").strip(),
            "binary_path": resolved_path_str,
        }
        if download_url:
            rec["download_url"] = str(download_url).strip()
        if expected_sha256:
            rec["expected_sha256"] = str(expected_sha256).strip().lower()

        records[kid] = rec
        self._save_custom_records(records)
        result = self.get_kernel(kid)
        assert result is not None
        return result

    def list_kernel_presets(self) -> list[dict[str, Any]]:
        """Return optional one-click downloadable open-source anti-detect kernels for current host OS."""
        key = (platform.system(), platform.machine())
        registered = {k["id"]: k for k in self.list_kernels()}
        out: list[dict[str, Any]] = []
        for pid, spec in OPTIONAL_KERNEL_PRESETS.items():
            asset_pair = spec["assets"].get(key)
            existing = registered.get(pid)
            out.append({
                "id": pid,
                "name": spec["name"],
                "version": spec["version"],
                "description": spec.get("description", ""),
                "supported_on_host": asset_pair is not None,
                "download_url": asset_pair[0] if asset_pair else None,
                "expected_sha256": asset_pair[1] if asset_pair else None,
                "registered": existing is not None,
                "installed": bool(existing and existing.get("installed")),
            })
        return out

    def register_preset_kernel(self, preset_id: str) -> dict[str, Any]:
        """Register an optional verified kernel preset (e.g. `moltskin-159`) for download."""
        pid = (preset_id or "").strip()
        spec = OPTIONAL_KERNEL_PRESETS.get(pid)
        if spec is None:
            raise KeyError(f"Kernel preset {pid!r} not found")
        key = (platform.system(), platform.machine())
        asset_pair = spec["assets"].get(key)
        if asset_pair is None:
            raise ValueError(f"Kernel preset {pid!r} does not have a binary for {key[0]} {key[1]}")
        dl_url, sha = asset_pair
        return self.register_kernel(
            kernel_id=pid,
            name=spec["name"],
            version=spec["version"],
            download_url=dl_url,
            expected_sha256=sha,
        )

    def delete_kernel(self, kernel_id: str, *, remove_files: bool = True) -> dict[str, Any]:
        """Delete a custom kernel registration, or clean files only for built-in kernels."""
        kid = (kernel_id or "").strip()
        if not kid:
            raise ValueError("kernel_id is required")

        managed_dir = (self.engine_root / kid).resolve()
        is_inside_engine = managed_dir.is_relative_to(self.engine_root.resolve())

        # Built-in kernel: never remove metadata, only clean installed files
        if kid in BUILTIN_KERNELS:
            files_removed = False
            if remove_files and is_inside_engine and managed_dir.exists():
                shutil.rmtree(managed_dir)
                files_removed = True
            return {
                "deleted": False,
                "files_removed": files_removed,
                "kernel_id": kid,
                "default_kernel_id": self.get_default_kernel_id(),
                "message": "Built-in kernel metadata preserved; local files cleaned"
                if files_removed
                else "Built-in kernel metadata preserved; no local files to remove",
            }

        records = self._load_custom_records()
        in_records = kid in records
        discovered_exists = is_inside_engine and managed_dir.is_dir() and kid not in RESERVED_ENGINE_DIRS
        if not in_records and not discovered_exists:
            raise KeyError(f"Kernel {kid!r} not found")

        if in_records:
            records.pop(kid, None)
            self._save_custom_records(records)

        files_removed = False
        if remove_files and is_inside_engine and managed_dir.exists() and kid not in RESERVED_ENGINE_DIRS:
            shutil.rmtree(managed_dir)
            files_removed = True

        # Reset default kernel if the deleted kernel was active default
        if self.settings.get(DEFAULT_KERNEL_SETTING_KEY) == kid:
            self.settings.set(DEFAULT_KERNEL_SETTING_KEY, DEFAULT_KERNEL_ID)

        return {
            "deleted": True,
            "files_removed": files_removed,
            "kernel_id": kid,
            "default_kernel_id": self.get_default_kernel_id(),
        }

    def install_target(
        self,
        *,
        target: str = "chromium",
        kernel_id: str = DEFAULT_KERNEL_ID,
        force: bool = False,
        proxy: str | None = None,
        progress_cb: ProgressCallback | None = None,
    ) -> dict[str, str]:
        """Synchronously install ``chromium``, ``mihomo``, or ``both`` with live progress updates."""
        clean_target = (target or "chromium").strip().lower()
        if clean_target not in ("chromium", "mihomo", "both"):
            raise ValueError("target must be 'chromium', 'mihomo', or 'both'")

        kid = (kernel_id or DEFAULT_KERNEL_ID).strip()
        effective_proxy = (proxy or "").strip() or str(self.settings.get("download_proxy", "") or "").strip() or None
        installed: dict[str, str] = {}

        def _forward(sub_target: str, payload: dict[str, Any]) -> None:
            pct = float(payload.get("percent", 0.0))
            if clean_target == "both":
                # Map chromium to 0..85%, mihomo to 85..100%
                pct = pct * 0.85 if sub_target == "chromium" else 85.0 + pct * 0.15
            updated = self.progress.update(
                status="running",
                target=clean_target,
                percent=round(min(100.0, pct), 2),
                bytes_downloaded=int(payload.get("bytes_downloaded", 0)),
                total_bytes=int(payload.get("total_bytes", 0)),
                speed_bps=int(payload.get("speed_bps", 0)),
                message=str(payload.get("message", "")),
            )
            if progress_cb is not None:
                progress_cb(updated)

        self.progress.update(
            status="running",
            target=clean_target,
            percent=0.0,
            bytes_downloaded=0,
            total_bytes=0,
            speed_bps=0,
            message=f"Starting installation for {clean_target}...",
        )

        try:
            if clean_target in ("chromium", "both"):
                spec = BUILTIN_KERNELS.get(kid)
                custom_rec = self._load_custom_records().get(kid)
                if spec is not None:
                    bin_path = install_engine(
                        force=force,
                        progress_cb=lambda p: _forward("chromium", p),
                        proxy=effective_proxy,
                        kernel_id=spec.id,
                        release_base=spec.release_base,
                        platform_assets=spec.platform_assets,
                    )
                elif custom_rec and custom_rec.get("download_url"):
                    bin_path = install_engine(
                        force=force,
                        progress_cb=lambda p: _forward("chromium", p),
                        proxy=effective_proxy,
                        kernel_id=kid,
                        download_url=custom_rec["download_url"],
                        expected_sha256=custom_rec.get("expected_sha256"),
                    )
                else:
                    raise KeyError(f"Downloadable kernel {kid!r} not found in catalog")
                installed["chromium"] = str(bin_path)

            if clean_target in ("mihomo", "both"):
                mihomo_path = install_mihomo(
                    force=force,
                    progress_cb=lambda p: _forward("mihomo", p),
                    proxy=effective_proxy,
                )
                installed["mihomo"] = str(mihomo_path)

            final = self.progress.update(
                status="done",
                target=clean_target,
                percent=100.0,
                message=f"{clean_target} installation complete",
            )
            if progress_cb is not None:
                progress_cb(final)
            return installed
        except Exception as exc:
            err_state = self.progress.update(
                status="error",
                target=clean_target,
                message=str(exc),
            )
            if progress_cb is not None:
                progress_cb(err_state)
            raise
