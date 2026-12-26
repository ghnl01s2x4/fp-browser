"""Configuration and path resolution for fpbrowser (supports source & frozen .exe portable mode)."""

from __future__ import annotations

import os
import platform
import sys
from pathlib import Path

DEFAULT_API_HOST = "127.0.0.1"
DEFAULT_API_PORT = 9322
DEFAULT_MCP_PORT = 9323
BASE_CDP_PORT = 19200
CLASH_CTRL_PORT_BASE = 24000
BASE_CLASH_PORT = 24100


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def get_bundle_dir() -> Path:
    """Directory containing bundled package resources (`web/`, `assets/`)."""
    if is_frozen() and hasattr(sys, "_MEIPASS"):
        meipass = Path(sys._MEIPASS)  # type: ignore[attr-defined]
        if (meipass / "fpbrowser").is_dir():
            return meipass / "fpbrowser"
        return meipass
    return Path(__file__).resolve().parent


def get_home_dir() -> Path:
    """Writable root directory holding `engine/` and `data/`.

    In frozen portable mode (`FPBrowser.exe`):
      1. `FPBROWSER_HOME` env var if set
      2. `<exe_dir>` if `<exe_dir>/engine` exists
      3. `<exe_dir>/../..` if running from `<repo>/dist/FPBrowser/FPBrowser.exe` and repo has `engine/`
      4. `<exe_dir>` (portable self-contained folder on any new machine)
    """
    custom = os.environ.get("FPBROWSER_HOME")
    if custom:
        return Path(custom).resolve()

    if is_frozen():
        exe_dir = Path(sys.executable).resolve().parent
        if (exe_dir / "engine").is_dir() or (exe_dir / "data").is_dir():
            return exe_dir
        repo_candidate = exe_dir.parent.parent
        if (repo_candidate / "engine").is_dir() and (repo_candidate / "fpbrowser").is_dir():
            return repo_candidate
        return exe_dir

    return Path(__file__).resolve().parent.parent


def get_web_dir() -> Path:
    return get_bundle_dir() / "web"


def get_assets_dir() -> Path:
    return get_bundle_dir() / "assets"


def get_data_dir() -> Path:
    d = get_home_dir() / "data"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_profiles_file() -> Path:
    return get_data_dir() / "profiles.json"


def get_profiles_dir() -> Path:
    d = get_data_dir() / "profiles"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_screenshots_dir() -> Path:
    d = get_data_dir() / "screenshots"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_geoip_dir() -> Path:
    d = get_data_dir() / "geoip"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_clash_dir() -> Path:
    d = get_data_dir() / "clash"
    d.mkdir(parents=True, exist_ok=True)
    return d


def get_mihomo_path(override: str | None = None) -> Path:
    """Resolve the open-source Mihomo (Clash.Meta) binary path."""
    import shutil

    candidates: list[Path] = []
    if override:
        candidates.append(Path(override))
    env_bin = os.environ.get("FPBROWSER_MIHOMO_PATH")
    if env_bin:
        candidates.append(Path(env_bin))

    exe_name = "mihomo.exe" if platform.system() == "Windows" else "mihomo"
    candidates.append(get_home_dir() / "engine" / "mihomo" / exe_name)

    for c in candidates:
        if c.is_file():
            return c.resolve()

    which = shutil.which("mihomo")
    if which:
        return Path(which).resolve()

    raise FileNotFoundError(
        "Mihomo (Clash.Meta) binary not found. Run `python -m fpbrowser install-mihomo` "
        "or install it from the Desktop Client settings."
    )


def get_engine_path(override: str | None = None) -> Path:
    """Resolve the open-source fingerprint Chromium binary path."""
    candidates: list[Path] = []
    if override:
        candidates.append(Path(override))
    env_bin = os.environ.get("FPBROWSER_BINARY_PATH")
    if env_bin:
        candidates.append(Path(env_bin))

    engine_root = get_home_dir() / "engine"
    exe_name = "chrome.exe" if platform.system() == "Windows" else "chrome"
    candidates.append(engine_root / "chrome-159" / exe_name)
    if platform.system() == "Darwin":
        candidates.append(
            engine_root / "chrome-159" / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
        )

    for c in candidates:
        if c.is_file():
            return c.resolve()

    raise FileNotFoundError(
        "Fingerprint Chromium binary not found. Checked: "
        + ", ".join(str(c) for c in candidates)
        + ". Run `python -m fpbrowser install` or install it from the Desktop Client."
    )
