"""GeoIP-based timezone, locale, and exit-IP resolution for proxy alignment.

Standalone module (MIT-derived, zero proprietary backend dependencies).
Downloads GeoLite2-City.mmdb on first use into `<FPBROWSER_HOME>/data/geoip/`.
"""

from __future__ import annotations

import ipaddress
import logging
import os
import socket
import tempfile
import threading
import time
from pathlib import Path
from urllib.parse import urlparse

import httpx

from .config import get_geoip_dir
from .logging_setup import sanitize_no_proxy_env

logger = logging.getLogger("fpbrowser.geoip")

GEOIP_DB_URL = "https://github.com/P3TERX/GeoLite.mmdb/raw/download/GeoLite2-City.mmdb"
GEOIP_DB_FILENAME = "GeoLite2-City.mmdb"
GEOIP_UPDATE_INTERVAL = 30 * 86_400

_GEOIP_DOWNLOAD_LOCK = threading.Lock()

_IP_ECHO_URLS = [
    "https://api.ipify.org",
    "https://checkip.amazonaws.com",
    "https://ifconfig.me/ip",
]

COUNTRY_LOCALE_MAP: dict[str, str] = {
    "US": "en-US", "GB": "en-GB", "AU": "en-AU", "CA": "en-CA", "NZ": "en-NZ",
    "IE": "en-IE", "ZA": "en-ZA", "SG": "en-SG", "PH": "en-PH",
    "DE": "de-DE", "AT": "de-AT", "CH": "de-CH",
    "FR": "fr-FR", "BE": "fr-BE", "LU": "fr-LU",
    "ES": "es-ES", "MX": "es-MX", "AR": "es-AR", "CO": "es-CO", "CL": "es-CL",
    "BR": "pt-BR", "PT": "pt-PT",
    "IT": "it-IT", "NL": "nl-NL",
    "JP": "ja-JP", "KR": "ko-KR", "CN": "zh-CN", "TW": "zh-TW", "HK": "zh-HK",
    "RU": "ru-RU", "UA": "uk-UA", "PL": "pl-PL", "CZ": "cs-CZ", "RO": "ro-RO",
    "IL": "he-IL", "TR": "tr-TR", "SA": "ar-SA", "AE": "ar-AE", "EG": "ar-EG",
    "IN": "hi-IN", "ID": "id-ID", "TH": "th-TH", "VN": "vi-VN", "MY": "ms-MY",
    "SE": "sv-SE", "NO": "nb-NO", "DK": "da-DK", "FI": "fi-FI",
    "GR": "el-GR", "HU": "hu-HU", "BG": "bg-BG",
}


def _normalize_proxy_arg(proxy_url: str | None) -> str | None:
    if not proxy_url:
        return None
    cleaned = proxy_url.strip()
    return cleaned or None


def resolve_exit_ip(proxy_url: str | None = None, timeout: float = 5.0) -> str | None:
    """Discover egress IP directly or through `proxy_url`.

    Always uses ``httpx.Client(trust_env=False, ...)`` so host OS/environment
    proxy variables (HTTP_PROXY/HTTPS_PROXY/ALL_PROXY) never pollute direct or
    per-proxy probes. Retries share one budget; HTTPX timeouts apply per I/O.
    """
    budget = float(timeout)
    if budget <= 0:
        return None

    sanitize_no_proxy_env()
    proxy_arg = _normalize_proxy_arg(proxy_url)
    deadline = time.monotonic() + budget

    for url in _IP_ECHO_URLS:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            break
        req_timeout = min(8.0, remaining)
        try:
            with httpx.Client(
                trust_env=False,
                proxy=proxy_arg,
                timeout=httpx.Timeout(req_timeout),
                follow_redirects=True,
            ) as client:
                resp = client.get(url)
                resp.raise_for_status()
            ip = resp.text.strip()
            ipaddress.ip_address(ip)
            return ip
        except Exception as exc:
            logger.debug("Exit IP probe failed via %s: %s", url, exc)
            continue
    return None


def _is_private_ip(ip: str) -> bool:
    try:
        return not ipaddress.ip_address(ip).is_global
    except ValueError:
        return False


def _resolve_proxy_host_ip(proxy_url: str) -> str | None:
    try:
        host = urlparse(proxy_url).hostname
        if not host:
            return None
        try:
            ipaddress.ip_address(host)
            return host
        except ValueError:
            pass
        results = socket.getaddrinfo(host, None, socket.AF_UNSPEC, socket.SOCK_STREAM)
        return results[0][4][0] if results else None
    except Exception:
        return None


def _ensure_geoip_db() -> Path | None:
    db_path = get_geoip_dir() / GEOIP_DB_FILENAME
    if db_path.exists():
        if time.time() - db_path.stat().st_mtime > GEOIP_UPDATE_INTERVAL:
            threading.Thread(target=_bg_refresh, args=(db_path,), daemon=True).start()
        return db_path

    with _GEOIP_DOWNLOAD_LOCK:
        if db_path.exists():
            return db_path
        try:
            _download_geoip_db(db_path)
            return db_path
        except Exception as exc:
            logger.warning("Failed to download GeoIP DB: %s", exc)
            return None


def _bg_refresh(db_path: Path) -> None:
    if not _GEOIP_DOWNLOAD_LOCK.acquire(blocking=False):
        return
    try:
        _download_geoip_db(db_path)
    except Exception:
        pass
    finally:
        _GEOIP_DOWNLOAD_LOCK.release()


def _download_geoip_db(dest: Path) -> None:
    sanitize_no_proxy_env()
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(dir=dest.parent, suffix=".tmp")
    tmp_path = Path(tmp_name)
    try:
        # Own the descriptor even if connecting or checking HTTP status fails.
        with os.fdopen(tmp_fd, "wb") as f:
            with httpx.stream("GET", GEOIP_DB_URL, follow_redirects=True, timeout=180.0) as resp:
                resp.raise_for_status()
                for chunk in resp.iter_bytes(chunk_size=65_536):
                    f.write(chunk)
        os.replace(tmp_path, dest)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


def lookup_geo_for_ip(ip: str) -> tuple[str | None, str | None]:
    """Look up ``(timezone, locale)`` for an already-known IP via local GeoLite2 DB."""
    import geoip2.database

    db_path = _ensure_geoip_db()
    if not db_path:
        return None, None

    try:
        with geoip2.database.Reader(str(db_path)) as reader:
            resp = reader.city(ip)
            tz = resp.location.time_zone
            country = resp.country.iso_code
            locale = COUNTRY_LOCALE_MAP.get(country, "en-US") if country else "en-US"
            return tz, locale
    except Exception as exc:
        logger.warning("GeoIP lookup failed for %s: %s", ip, exc)
        return None, None


def resolve_geo_with_ip(
    proxy_url: str | None = None,
    timeout: float = 5.0,
    *,
    allow_host_fallback: bool = True,
) -> tuple[str | None, str | None, str | None]:
    """Return ``(timezone, locale, exit_ip)`` from egress IP via local GeoLite2 DB.

    Passes ``timeout`` end-to-end into :func:`resolve_exit_ip` (with
    ``trust_env=False``). Set ``allow_host_fallback=False`` for strict proxy
    connectivity checks so unreachable proxies are never misreported as online.
    """
    ip = resolve_exit_ip(proxy_url, timeout=timeout)
    if ip is None and proxy_url and allow_host_fallback:
        cand = _resolve_proxy_host_ip(proxy_url)
        if cand and not _is_private_ip(cand):
            ip = cand
    if not ip:
        return None, None, None

    tz, locale = lookup_geo_for_ip(ip)
    return tz, locale, ip
