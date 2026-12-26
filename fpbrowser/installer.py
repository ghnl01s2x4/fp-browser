"""Download and SHA-256-verify open-source Chromium kernels and Mihomo.

Fetches official open-source builds from aliasmode/aliasmode-chromium GitHub Releases
(zero license key, zero phone-home, 177 public C++ patches) and MetaCubeX/mihomo
releases, with real-time byte/percentage/speed progress callbacks, optional
download proxy support, and strict SHA-256 verification.
"""

from __future__ import annotations

import gzip
import hashlib
import logging
import os
import platform
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
import time
import zipfile
from pathlib import Path
from typing import Any, Callable

import httpx

from .child_process import CREATE_NO_WINDOW
from .config import get_home_dir
from .logging_setup import sanitize_no_proxy_env

logger = logging.getLogger("fpbrowser.installer")

SAFE_KERNEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
DEFAULT_KERNEL_ID = "chrome-159"

RELEASE_TAG = "v159.0.8154.34-aliasmode.1"
RELEASE_BASE = f"https://github.com/aliasmode/aliasmode-chromium/releases/download/{RELEASE_TAG}"

PLATFORM_ASSETS: dict[tuple[str, str], str] = {
    ("Windows", "AMD64"): "aliasmode-chromium-159.0.8154.34-windows-x64.zip",
    ("Windows", "x86_64"): "aliasmode-chromium-159.0.8154.34-windows-x64.zip",
    ("Darwin", "arm64"): "aliasmode-chromium-159.0.8154.34-macos-arm64.zip",
    ("Darwin", "x86_64"): "aliasmode-chromium-159.0.8154.34-macos-x64.zip",
    ("Linux", "x86_64"): "aliasmode-chromium-159.0.8154.34-linux-x64.tar.zst",
}

ProgressCallback = Callable[[dict[str, Any]], None]


def normalize_download_proxy(proxy: str | None) -> str | None:
    """Normalize an optional download proxy URL (empty string -> None)."""
    if not proxy:
        return None
    cleaned = proxy.strip()
    if not cleaned:
        return None
    if cleaned.lower().startswith("socks5h://"):
        cleaned = "socks5://" + cleaned[len("socks5h://") :]
    return cleaned


def _make_http_client(*, proxy: str | None = None, timeout: float = 60.0) -> httpx.Client:
    sanitize_no_proxy_env()
    norm_proxy = normalize_download_proxy(proxy)
    if norm_proxy:
        return httpx.Client(
            proxy=norm_proxy,
            trust_env=False,
            follow_redirects=True,
            timeout=timeout,
        )
    return httpx.Client(
        follow_redirects=True,
        timeout=timeout,
    )


def make_progress_payload(
    *,
    status: str = "idle",
    target: str = "",
    percent: float = 0.0,
    bytes_downloaded: int = 0,
    total_bytes: int = 0,
    speed_bps: int = 0,
    message: str = "",
) -> dict[str, Any]:
    return {
        "status": status,
        "target": target,
        "percent": round(float(percent), 2),
        "bytes_downloaded": int(bytes_downloaded),
        "total_bytes": int(total_bytes),
        "speed_bps": int(speed_bps),
        "message": str(message),
    }


def _emit_progress(progress_cb: ProgressCallback | None, payload: dict[str, Any]) -> None:
    if progress_cb is None:
        return
    try:
        progress_cb(dict(payload))
    except Exception as exc:
        logger.debug("Progress callback raised: %s", exc)


def _asset_name(platform_assets: dict[tuple[str, str], str] | None = None) -> str:
    assets = platform_assets if platform_assets is not None else PLATFORM_ASSETS
    key = (platform.system(), platform.machine())
    asset = assets.get(key)
    if not asset:
        raise RuntimeError(
            f"Unsupported platform {key}. Supported: {', '.join(f'{s}-{m}' for s, m in assets)}"
        )
    return asset


def _fetch_expected_sha256(
    asset_name: str,
    *,
    release_base: str | None = None,
    proxy: str | None = None,
) -> str:
    base = (release_base or RELEASE_BASE).rstrip("/")
    url = f"{base}/SHA256SUMS.txt"
    with _make_http_client(proxy=proxy, timeout=30.0) as client:
        resp = client.get(url)
        resp.raise_for_status()
        text = resp.text
    for line in text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and parts[1].lstrip("*") == asset_name:
            return parts[0].lower()
    raise RuntimeError(f"Checksum for {asset_name} not found in SHA256SUMS.txt")


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _stream_download(
    url: str,
    dest_path: Path,
    *,
    timeout: float = 600.0,
    proxy: str | None = None,
    target: str = "chromium",
    progress_cb: ProgressCallback | None = None,
    message_prefix: str = "Downloading",
) -> tuple[int, int]:
    """Stream *url* to *dest_path* with real-time byte/percentage/speed progress."""
    started = time.monotonic()
    bytes_downloaded = 0
    total_bytes = 0
    last_log_pct = -1

    with _make_http_client(proxy=proxy, timeout=timeout) as client:
        with client.stream("GET", url) as resp:
            resp.raise_for_status()
            try:
                total_bytes = max(0, int(resp.headers.get("content-length", 0)))
            except (TypeError, ValueError):
                total_bytes = 0

            _emit_progress(
                progress_cb,
                make_progress_payload(
                    status="running",
                    target=target,
                    percent=0.0,
                    bytes_downloaded=0,
                    total_bytes=total_bytes,
                    speed_bps=0,
                    message=f"{message_prefix}...",
                ),
            )

            with open(dest_path, "wb") as f:
                for chunk in resp.iter_bytes(chunk_size=65536):
                    if not chunk:
                        continue
                    f.write(chunk)
                    bytes_downloaded += len(chunk)
                    elapsed = max(time.monotonic() - started, 1e-6)
                    speed_bps = int(bytes_downloaded / elapsed)
                    pct = (
                        min(100.0, bytes_downloaded * 100.0 / total_bytes)
                        if total_bytes > 0
                        else 0.0
                    )
                    if total_bytes > 0:
                        int_pct = int(pct)
                        if int_pct >= last_log_pct + 10:
                            last_log_pct = int_pct
                            logger.info(
                                "Download (%s): %d%% (%d/%d MB)",
                                target,
                                int_pct,
                                bytes_downloaded // 1048576,
                                total_bytes // 1048576,
                            )
                    _emit_progress(
                        progress_cb,
                        make_progress_payload(
                            status="running",
                            target=target,
                            percent=pct,
                            bytes_downloaded=bytes_downloaded,
                            total_bytes=total_bytes,
                            speed_bps=speed_bps,
                            message=(
                                f"{message_prefix}: {pct:.1f}%"
                                if total_bytes > 0
                                else f"{message_prefix}: {bytes_downloaded // 1024} KB"
                            ),
                        ),
                    )

    if total_bytes == 0:
        total_bytes = bytes_downloaded
    return bytes_downloaded, total_bytes


def _default_engine_binary(dest: Path) -> Path:
    if platform.system() == "Darwin":
        return dest / "Chromium.app" / "Contents" / "MacOS" / "Chromium"
    exe_name = "chrome.exe" if platform.system() == "Windows" else "chrome"
    return dest / exe_name


def install_engine(
    *,
    force: bool = False,
    progress_cb: ProgressCallback | None = None,
    proxy: str | None = None,
    kernel_id: str = DEFAULT_KERNEL_ID,
    release_base: str | None = None,
    platform_assets: dict[tuple[str, str], str] | None = None,
    expected_sha256: str | None = None,
    download_url: str | None = None,
) -> Path:
    """Download, verify SHA-256, and extract Chromium into `<FPBROWSER_HOME>/engine/<kernel_id>`."""
    kid = (kernel_id or DEFAULT_KERNEL_ID).strip()
    if not SAFE_KERNEL_ID_RE.match(kid):
        raise ValueError(f"Invalid kernel_id: {kernel_id!r}")

    dest = get_home_dir() / "engine" / kid
    target_bin = _default_engine_binary(dest)

    if target_bin.is_file() and not force:
        logger.info("Engine %s already installed at %s", kid, target_bin)
        _emit_progress(
            progress_cb,
            make_progress_payload(
                status="done",
                target="chromium",
                percent=100.0,
                bytes_downloaded=0,
                total_bytes=0,
                speed_bps=0,
                message=f"Kernel {kid} already installed",
            ),
        )
        return target_bin

    base = (release_base or RELEASE_BASE).rstrip("/")
    if download_url:
        dl_url = download_url.strip()
        asset = Path(dl_url.split("?", 1)[0]).name or f"{kid}.zip"
    else:
        asset = _asset_name(platform_assets)
        dl_url = f"{base}/{asset}"

    expected = (
        expected_sha256.strip().lower()
        if expected_sha256
        else _fetch_expected_sha256(asset, release_base=base, proxy=proxy)
    )
    logger.info("Downloading %s ...", dl_url)

    dest.parent.mkdir(parents=True, exist_ok=True)
    suffix = "".join(Path(asset).suffixes[-2:]) if asset.endswith((".tar.zst", ".tar.gz")) else Path(asset).suffix
    with tempfile.NamedTemporaryFile(dir=dest.parent, suffix=suffix or ".zip", delete=False) as tf:
        tmp_archive = Path(tf.name)

    try:
        started = time.monotonic()
        got, total = _stream_download(
            dl_url,
            tmp_archive,
            timeout=600.0,
            proxy=proxy,
            target="chromium",
            progress_cb=progress_cb,
            message_prefix=f"Downloading {kid}",
        )
        speed_bps = int(got / max(time.monotonic() - started, 1e-6))

        _emit_progress(
            progress_cb,
            make_progress_payload(
                status="running",
                target="chromium",
                percent=100.0 if total > 0 else 0.0,
                bytes_downloaded=got,
                total_bytes=total,
                speed_bps=speed_bps,
                message=f"Verifying SHA-256 for {kid}...",
            ),
        )

        actual = _sha256_file(tmp_archive)
        if actual != expected:
            raise RuntimeError(f"SHA-256 mismatch: expected {expected}, got {actual}")
        logger.info("SHA-256 verified: %s", actual)

        _emit_progress(
            progress_cb,
            make_progress_payload(
                status="running",
                target="chromium",
                percent=100.0,
                bytes_downloaded=got,
                total_bytes=total,
                speed_bps=speed_bps,
                message=f"Extracting {kid}...",
            ),
        )

        staging = dest.parent / f".{kid}-staging-{os.getpid()}"
        if staging.exists():
            shutil.rmtree(staging)
        staging.mkdir(parents=True)

        try:
            if asset.endswith(".zip"):
                with zipfile.ZipFile(tmp_archive, "r") as zf:
                    zf.extractall(staging)
            elif asset.endswith(".tar.zst"):
                subprocess.run(
                    ["tar", "--zstd", "-xf", str(tmp_archive), "-C", str(staging)],
                    check=True, creationflags=CREATE_NO_WINDOW,
                )
            elif asset.endswith((".tar.gz", ".tgz")):
                with tarfile.open(tmp_archive, "r:gz") as tf_arc:
                    tf_arc.extractall(staging)
            else:
                raise RuntimeError(f"Unsupported archive format: {asset}")

            entries = list(staging.iterdir())
            if len(entries) == 1 and entries[0].is_dir() and not entries[0].name.endswith(".app"):
                sub = entries[0]
                for item in sub.iterdir():
                    shutil.move(str(item), str(staging / item.name))
                sub.rmdir()

            if dest.exists():
                shutil.rmtree(dest)
            staging.rename(dest)
        except Exception:
            if staging.exists():
                shutil.rmtree(staging, ignore_errors=True)
            raise

        if platform.system() != "Windows" and target_bin.exists():
            target_bin.chmod(target_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
        if platform.system() == "Darwin":
            subprocess.run(["xattr", "-cr", str(dest)], capture_output=True, creationflags=CREATE_NO_WINDOW)

        _emit_progress(
            progress_cb,
            make_progress_payload(
                status="done",
                target="chromium",
                percent=100.0,
                bytes_downloaded=got,
                total_bytes=total,
                speed_bps=speed_bps,
                message=f"Kernel {kid} installed and verified",
            ),
        )
        logger.info("Engine ready: %s", target_bin)
        return target_bin
    finally:
        tmp_archive.unlink(missing_ok=True)


# ---------------------------------------------------------------------------
# Mihomo (Clash.Meta) open-source proxy engine installer (GPL-3.0)
# ---------------------------------------------------------------------------

MIHOMO_VERSION = "v1.19.35"
MIHOMO_RELEASE_BASE = f"https://github.com/MetaCubeX/mihomo/releases/download/{MIHOMO_VERSION}"

MIHOMO_ASSETS: dict[tuple[str, str], tuple[str, str]] = {
    ("Windows", "AMD64"): (
        f"mihomo-windows-amd64-v1-{MIHOMO_VERSION}.zip",
        "41c6bb95874d4975a4438e7afbebbb148cfc3167bf81d421a7243ceb9a338962",
    ),
    ("Windows", "x86_64"): (
        f"mihomo-windows-amd64-v1-{MIHOMO_VERSION}.zip",
        "41c6bb95874d4975a4438e7afbebbb148cfc3167bf81d421a7243ceb9a338962",
    ),
    ("Linux", "x86_64"): (
        f"mihomo-linux-amd64-v1-{MIHOMO_VERSION}.gz",
        "9380a643f794c115f4ac25ee6a78267e88992290222dea2b3e3523ae5e622ccb",
    ),
    ("Linux", "aarch64"): (
        f"mihomo-linux-arm64-{MIHOMO_VERSION}.gz",
        "c905e5b269be631c0b0335ea23e26693d168f01ffc6bedcd818f6e7fa86fcf94",
    ),
    ("Darwin", "arm64"): (
        f"mihomo-darwin-arm64-{MIHOMO_VERSION}.gz",
        "82964a173f0c8741e22cf361dd9b78da1e8840c02ec0a1af6b5aa849a684aed7",
    ),
    ("Darwin", "x86_64"): (
        f"mihomo-darwin-amd64-v1-{MIHOMO_VERSION}.gz",
        "567882f7d0d037947046a572c5c89e647f9e1fb4d66274f6ecb3d31e880acc4d",
    ),
}


def install_mihomo(
    *,
    force: bool = False,
    progress_cb: ProgressCallback | None = None,
    proxy: str | None = None,
) -> Path:
    """Download, verify SHA-256, and install Mihomo into `<FPBROWSER_HOME>/engine/mihomo/`."""
    dest_dir = get_home_dir() / "engine" / "mihomo"
    exe_name = "mihomo.exe" if platform.system() == "Windows" else "mihomo"
    target_bin = dest_dir / exe_name

    if target_bin.is_file() and not force:
        logger.info("Mihomo already installed at %s", target_bin)
        _emit_progress(
            progress_cb,
            make_progress_payload(
                status="done",
                target="mihomo",
                percent=100.0,
                bytes_downloaded=0,
                total_bytes=0,
                speed_bps=0,
                message="Mihomo already installed",
            ),
        )
        return target_bin

    key = (platform.system(), platform.machine())
    entry = MIHOMO_ASSETS.get(key)
    if not entry:
        raise RuntimeError(f"Unsupported platform {key} for Mihomo auto-install")
    asset, expected_sha = entry
    dl_url = f"{MIHOMO_RELEASE_BASE}/{asset}"
    logger.info("Downloading Mihomo %s (%s) ...", MIHOMO_VERSION, asset)

    dest_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=dest_dir, suffix=Path(asset).suffix, delete=False) as tf:
        tmp_archive = Path(tf.name)

    try:
        started = time.monotonic()
        got, total = _stream_download(
            dl_url,
            tmp_archive,
            timeout=300.0,
            proxy=proxy,
            target="mihomo",
            progress_cb=progress_cb,
            message_prefix=f"Downloading Mihomo {MIHOMO_VERSION}",
        )
        speed_bps = int(got / max(time.monotonic() - started, 1e-6))

        _emit_progress(
            progress_cb,
            make_progress_payload(
                status="running",
                target="mihomo",
                percent=100.0 if total > 0 else 0.0,
                bytes_downloaded=got,
                total_bytes=total,
                speed_bps=speed_bps,
                message="Verifying Mihomo SHA-256...",
            ),
        )

        actual = _sha256_file(tmp_archive)
        if actual != expected_sha:
            raise RuntimeError(f"Mihomo SHA-256 mismatch: expected {expected_sha}, got {actual}")
        logger.info("Mihomo SHA-256 verified: %s", actual)

        tmp_bin = dest_dir / f".{exe_name}.tmp.{os.getpid()}"
        try:
            if asset.endswith(".zip"):
                with zipfile.ZipFile(tmp_archive, "r") as zf:
                    exe_members = [m for m in zf.namelist() if m.lower().endswith(".exe")]
                    if not exe_members:
                        raise RuntimeError("No .exe found inside Mihomo zip archive")
                    with zf.open(exe_members[0]) as src, open(tmp_bin, "wb") as dst:
                        shutil.copyfileobj(src, dst)
            elif asset.endswith(".gz"):
                with gzip.open(tmp_archive, "rb") as src, open(tmp_bin, "wb") as dst:
                    shutil.copyfileobj(src, dst)
            else:
                raise RuntimeError(f"Unsupported Mihomo archive format: {asset}")

            if platform.system() != "Windows":
                tmp_bin.chmod(tmp_bin.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)
            os.replace(tmp_bin, target_bin)
        except Exception:
            tmp_bin.unlink(missing_ok=True)
            raise

        _emit_progress(
            progress_cb,
            make_progress_payload(
                status="done",
                target="mihomo",
                percent=100.0,
                bytes_downloaded=got,
                total_bytes=total,
                speed_bps=speed_bps,
                message=f"Mihomo {MIHOMO_VERSION} installed and verified",
            ),
        )
        logger.info("Mihomo ready: %s", target_bin)
        return target_bin
    finally:
        tmp_archive.unlink(missing_ok=True)
