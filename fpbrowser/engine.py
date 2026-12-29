"""Chromium 159 (Apostate/AliasMode) argument builder and hardware explainer.

Maps BrowserProfile settings cleanly onto Chromium 159 C++ engine switches:
  --fingerprint, --fingerprint-platform, --fingerprint-locale,
  --fingerprint-timezone, --fingerprint-webrtc-ip, --fingerprint-webrtc-udp,
  --fingerprint-geolocation, --fingerprint-noise, --fingerprint-gpu-host,
  --fingerprint-anchor, --fingerprint-hardware-concurrency,
  --fingerprint-device-memory, --fingerprint-screen-width/height,
  --window-name, --aliasmode-window-label, --aliasmode-closed-loopback-ports, --aliasmode-keep-alive
"""

from __future__ import annotations

import logging
import os
import re
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import quote, unquote, urlparse, urlunparse

from . import window_identity, window_layout
from .child_process import CREATE_NO_WINDOW
from .config import get_engine_path
from .geoip import resolve_exit_ip, resolve_geo_with_ip
from .logging_setup import loopback_bypass
from .process_guard import ensure_windows_igpu_preference
from .profiles import BrowserProfile

if TYPE_CHECKING:
    from .extensions import ExtensionStore
    from .kernels import KernelManager
    from .settings import SettingsStore

logger = logging.getLogger("fpbrowser.engine")

# A socket timeout doesn't cover DNS, redirects or the first GeoLite download.
# Keep stalled lookups out of the event loop's shared executor and bound their
# concurrency independently of the number of profiles being launched.
_LAUNCH_LOOKUP_TIMEOUT = 5.0
_LOOKUPS = ThreadPoolExecutor(max_workers=6, thread_name_prefix="fp-geo")

BASE_CHROME_ARGS = [
    "--no-first-run",
    "--no-default-browser-check",
    "--disable-background-networking",
    "--disable-sync",
    "--disable-translate",
]


# BASE_CHROME_ARGS already disables background networking, sync and first-run UI.
HIGH_DENSITY_CHROME_ARGS = [
    "--renderer-process-limit=4",
    "--process-per-site",
    "--disable-component-update",
    "--disable-domain-reliability",
    "--disable-client-side-phishing-detection",
    "--disable-component-extensions-with-background-pages",
    "--disable-default-apps",
    "--disable-breakpad",
    "--metrics-recording-only",
    "--no-pings",
    "--disable-features=SpareRendererForSitePerProcess,HardwareMediaKeyHandling,"
    "OptimizationHints,MediaRouter,AutofillServerCommunication,"
    "DirectCompositionGpuOverlays,DirectCompositionVideoOverlays,CalculateNativeWinOcclusion",
    "--enable-features=HighEfficiencyModeAvailable,BatterySaverModeAvailable,IntensiveWakeUpThrottling",
]


def chromium_env(*, prefer_igpu: bool = True) -> dict[str, str]:
    """Isolate Chromium from the desktop host's proxy, token and WebView2 flags."""
    remove = {
        "http_proxy", "https_proxy", "all_proxy", "no_proxy", "fpbrowser_api_token",
        "webview2_additional_browser_arguments",
    }
    env = {key: val for key, val in os.environ.items() if key.lower() not in remove}
    env["NO_PROXY"] = env["no_proxy"] = loopback_bypass()
    if prefer_igpu:
        env["SHIM_MCCOMPAT"] = "0x800000000"
        env["DXGI_GPU_PREFERENCE"] = "1"
    return env


def expand_accept_languages(locale_str: str) -> str:
    """Expand a single BCP-47 locale tag into an RFC 9110 Accept-Language preference list.

    If *locale_str* already contains a comma-separated list, preserve it verbatim (trimmed).
    Examples:
      - 'ja-JP' -> 'ja-JP,ja,en-US,en'
      - 'zh-CN' -> 'zh-CN,zh,en-US,en'
      - 'en-US' -> 'en-US,en'
      - 'en-GB' -> 'en-GB,en,en-US'
      - 'fr-FR,fr' -> 'fr-FR,fr'
    """
    raw = (locale_str or "").strip()
    if not raw:
        return ""
    if "," in raw:
        return ",".join(part.strip() for part in raw.split(",") if part.strip())

    candidates: list[str] = [raw]
    if "-" in raw or "_" in raw:
        primary = raw.replace("_", "-").split("-", 1)[0].strip()
        if primary:
            candidates.append(primary)
    if raw.lower() != "en-us":
        candidates.append("en-US")
    if "en" not in [c.lower() for c in candidates]:
        candidates.append("en")

    deduped: list[str] = []
    seen_lower: set[str] = set()
    for item in candidates:
        low = item.lower()
        if low not in seen_lower:
            seen_lower.add(low)
            deduped.append(item)
    return ",".join(deduped)


_NOTE_URL_RE = re.compile(r"https?://[^\s\"'<>，；,;)\]]+", re.IGNORECASE)

_WEBMAIL_DOMAINS: dict[str, str] = {
    "163.com": "https://mail.163.com/",
    "126.com": "https://mail.126.com/",
    "yeah.net": "https://www.yeah.net/",
    "qq.com": "https://mail.qq.com/",
    "foxmail.com": "https://mail.qq.com/",
    "outlook.com": "https://outlook.live.com/mail/",
    "hotmail.com": "https://outlook.live.com/mail/",
    "live.com": "https://outlook.live.com/mail/",
    "msn.com": "https://outlook.live.com/mail/",
    "gmail.com": "https://mail.google.com/",
    "googlemail.com": "https://mail.google.com/",
    "yahoo.com": "https://mail.yahoo.com/",
    "proton.me": "https://mail.proton.me/",
    "protonmail.com": "https://mail.proton.me/",
    "icloud.com": "https://www.icloud.com/mail/",
    "yandex.com": "https://mail.yandex.com/",
    "yandex.ru": "https://mail.yandex.com/",
    "mail.ru": "https://e.mail.ru/",
    "zoho.com": "https://mail.zoho.com/",
}


def _normalize_open_url(raw: str) -> str:
    u = (raw or "").strip()
    if not u:
        return ""
    if re.match(r"^[a-zA-Z][a-zA-Z0-9+.-]*://", u) or u.startswith(("about:", "chrome:", "data:")):
        return u
    return f"https://{u}"


def _has_saved_chromium_session(user_data_dir: Path | None) -> bool:
    if user_data_dir is None:
        return False
    sessions_dir = Path(user_data_dir) / "Default" / "Sessions"
    if not sessions_dir.is_dir():
        return False
    return any(
        p.is_file() and (p.name.startswith("Session_") or p.name.startswith("Tabs_")) and p.stat().st_size > 0
        for p in sessions_dir.iterdir()
    )


def _infer_webmail_url(profile: BrowserProfile) -> str:
    acct = (profile.account_user or "").strip().lower()
    if "@" in acct:
        domain = acct.rsplit("@", 1)[-1].strip()
        if domain in _WEBMAIL_DOMAINS:
            return _WEBMAIL_DOMAINS[domain]
    name_low = (profile.name or "").strip().lower()
    if "outlook" in name_low or "hotmail" in name_low:
        return "https://outlook.live.com/mail/"
    if "gmail" in name_low:
        return "https://mail.google.com/"
    if "163" in name_low and "mail" in name_low:
        return "https://mail.163.com/"
    return ""


def resolve_profile_startup_urls(
    profile: BrowserProfile,
    *,
    user_data_dir: Path | None = None,
    headless: bool = False,
) -> tuple[list[str], bool]:
    """Resolve initial URLs and session-restore behavior for a real browser launch.

    Order of precedence:
      1. Explicit ``profile.site_url`` + ``profile.startup_urls`` (always honored).
      2. Interactive GUI launches (``not headless``) with no explicit URLs:
         a) Any ``http(s)://...`` links stored in ``profile.notes`` (e.g. webmail/inbox links).
         b) Existing Chromium ``Default/Sessions`` (``--restore-last-session``).
         c) Known webmail URL inferred from ``account_user`` email domain or ``mail-*`` name.
    """
    urls: list[str] = []
    seen: set[str] = set()

    def _add(raw_url: str) -> None:
        norm = _normalize_open_url(raw_url)
        if norm and norm not in seen:
            seen.add(norm)
            urls.append(norm)

    if getattr(profile, "site_url", ""):
        _add(profile.site_url)
    for item in (profile.startup_urls or []):
        _add(item)

    if urls or headless:
        return urls, False

    notes = getattr(profile, "notes", "") or ""
    if notes:
        for match in _NOTE_URL_RE.findall(notes):
            cleaned = match.rstrip(".,;:!?")
            _add(cleaned)
    if urls:
        return urls, False

    if _has_saved_chromium_session(user_data_dir):
        return [], True

    inferred = _infer_webmail_url(profile)
    if inferred:
        _add(inferred)
    return urls, False


def normalize_proxy_url(proxy: str) -> str:
    """Normalize proxy URL for Apostate Chromium's native credential parser.

    Notes from switches.mdx:
    - socks5:// already resolves DNS on the proxy; socks5h:// with creds is refused.
    - Percent-encode special characters in username/password.
    """
    raw = proxy.strip()
    if "://" not in raw:
        raw = f"http://{raw}"
    if raw.lower().startswith("socks5h://"):
        raw = "socks5://" + raw[len("socks5h://") :]
    parsed = urlparse(raw)
    if parsed.username is None and parsed.password is None:
        return raw
    host = parsed.hostname or ""
    if ":" in host:
        host = f"[{host}]"
    enc_user = quote(unquote(parsed.username or ""), safe="")
    if parsed.password is not None:
        enc_pass = quote(unquote(parsed.password), safe="")
        userinfo = f"{enc_user}:{enc_pass}@"
    else:
        userinfo = f"{enc_user}@"
    netloc = f"{userinfo}{host}"
    if parsed.port is not None:
        netloc += f":{parsed.port}"
    return urlunparse((parsed.scheme, netloc, parsed.path, "", "", ""))


def _resolve_profile_binary(
    profile: BrowserProfile,
    *,
    binary_override: str | None = None,
    kernel_manager: KernelManager | None = None,
    settings: SettingsStore | None = None,
) -> Path:
    """Resolve Chromium executable using binary_override, KernelManager, or default engine path."""
    if binary_override:
        return get_engine_path(binary_override)

    requested_kid = (profile.kernel_id or "").strip() or None
    env_bin = os.environ.get("FPBROWSER_BINARY_PATH")

    km = kernel_manager
    if km is None and (requested_kid is not None or settings is not None):
        from .kernels import KernelManager as _KernelManager

        km = _KernelManager(settings=settings)

    if km is not None:
        target_kid = requested_kid or km.get_default_kernel_id()
        # Honor explicit FPBROWSER_BINARY_PATH env override when targeting default chrome-159
        if requested_kid is None and target_kid == "chrome-159" and env_bin:
            return get_engine_path(None)
        try:
            return km.resolve_binary_path(target_kid)
        except (FileNotFoundError, KeyError):
            if requested_kid is not None and requested_kid != "chrome-159":
                raise
            # Built-in default kernel fallback (supports FPBROWSER_BINARY_PATH & legacy layouts)
            return get_engine_path(None)

    return get_engine_path(None)


def _merge_extension_paths(
    profile: BrowserProfile,
    *,
    extension_store: ExtensionStore | None = None,
    extra_extensions: list[str] | None = None,
) -> list[str]:
    """Merge profile.extensions, ExtensionStore resolved extensions, and extra_extensions."""
    raw_paths: list[str] = []
    if extension_store is not None:
        raw_paths.extend(extension_store.resolve_paths_for_profile(profile))
    else:
        raw_paths.extend(profile.extensions or [])
    if extra_extensions:
        raw_paths.extend(extra_extensions)

    merged: list[str] = []
    seen: set[str] = set()
    for p in raw_paths:
        s = str(p or "").strip()
        if not s:
            continue
        abs_p = os.path.abspath(s)
        key = os.path.normcase(abs_p)
        if key not in seen:
            seen.add(key)
            merged.append(abs_p)
    return merged


@dataclass
class ResolvedLaunchPlan:
    binary: Path
    args: list[str]
    timezone: str | None
    locale: str | None
    webrtc_ip: str | None
    proxy: str | None
    kernel_id: str | None = None
    extensions: list[str] | None = None


def _place_browser(flags: dict[str, str], port: int) -> None:
    """Chromium expects DIPs, independent of the emulated screen resolution."""
    if "--restore-last-session" in flags or "--start-maximized" in flags:
        return
    monitors = window_layout.list_monitors()
    if not monitors:
        return
    x, y, width, height = window_layout.logical_work_area(monitors[0])
    w, h = min(1360, int(width * 0.86)), min(860, int(height * 0.88))
    if "--window-size" in flags:
        try:
            w, h = map(int, flags["--window-size"].partition("=")[2].split(","))
        except ValueError:
            return  # Leave nonstandard explicit arguments entirely up to Chrome.
    elif w and h:
        flags["--window-size"] = f"--window-size={w},{h}"
    if "--window-position" in flags or not (0 < w <= width and 0 < h <= height):
        return
    step = port % 5 - 2
    x += (width - w) // 2 + step * min(24, (width - w) // 5)
    y += (height - h) // 2 + step * min(20, (height - h) // 5)
    flags["--window-position"] = f"--window-position={x},{y}"


def build_launch_args(
    profile: BrowserProfile,
    *,
    user_data_dir: Path | None = None,
    cdp_port: int | None = None,
    headless: bool | None = None,
    window_visibility_control: bool = False,
    proxy_override: str | None = None,
    skip_network_lookup: bool = False,
    closed_loopback_ports: list[int | str] | None = None,
    binary_override: str | None = None,
    kernel_manager: KernelManager | None = None,
    settings: SettingsStore | None = None,
    extension_store: ExtensionStore | None = None,
    extra_extensions: list[str] | None = None,
    compat_port: int | None = None,
    group_name: str | None = None,
    display_proxy: str | None = None,
    clash_node: str | None = None,
) -> ResolvedLaunchPlan:
    """Build deterministic Chromium 159 CLI args for a BrowserProfile."""
    binary = _resolve_profile_binary(
        profile,
        binary_override=binary_override,
        kernel_manager=kernel_manager,
        settings=settings,
    )
    resolved_kernel_id = (profile.kernel_id or "").strip() or (
        kernel_manager.get_default_kernel_id()
        if kernel_manager is not None
        else (str(settings.get("default_kernel_id", "chrome-159") or "chrome-159") if settings is not None else "chrome-159")
    )
    use_headless = profile.headless if headless is None else headless

    effective_proxy = proxy_override if proxy_override is not None else profile.proxy
    proxy_norm = normalize_proxy_url(effective_proxy) if effective_proxy else None
    tz = (profile.timezone or "").strip() or None
    locale = (profile.locale or "").strip() or None
    webrtc_ip = profile.webrtc_ip
    exit_ip: str | None = None

    # GeoIP auto-alignment (timezone + locale + WebRTC exit IP)
    if not skip_network_lookup and (profile.geoip or (webrtc_ip == "auto" and proxy_norm)):
        lookup = _LOOKUPS.submit(resolve_geo_with_ip if profile.geoip else resolve_exit_ip, proxy_norm)
        try:
            result = lookup.result(timeout=_LAUNCH_LOOKUP_TIMEOUT)
            if profile.geoip:
                geo_tz, geo_locale, exit_ip = result
                tz = tz or geo_tz
                locale = locale or geo_locale
            else:
                exit_ip = result
        except TimeoutError:
            lookup.cancel()
            logger.warning("Optional network lookup timed out for profile %s", profile.id)

    if cdp_port is not None and profile.geoip and not locale:
        locale = "en-US"

    if webrtc_ip == "auto":
        webrtc_ip = exit_ip
    elif webrtc_ip is None and exit_ip and proxy_norm:
        webrtc_ip = exit_ip

    seen: dict[str, str] = {}

    def put(flag: str) -> None:
        key = flag.split("=", 1)[0]
        seen[key] = flag

    for arg in BASE_CHROME_ARGS:
        put(arg)

    if profile.no_sandbox:
        put("--no-sandbox")

    # Core C++ fingerprint switches (supports both AliasMode Chromium 159 and Moltskin 159 kernels)
    is_moltskin = resolved_kernel_id.lower().startswith("moltskin")
    is_android = (profile.platform or "").strip().lower() == "android"

    if is_moltskin:
        put(f"--moltskin-seed={profile.seed}")
        if profile.seed.lower() not in ("host", "off", "false", "0", "disable", "disabled"):
            put(f"--moltskin-platform={profile.platform}")
            if profile.gpu_vendor:
                put(f"--moltskin-gpu-vendor={profile.gpu_vendor}")
            if profile.gpu_renderer:
                put(f"--moltskin-gpu-renderer={profile.gpu_renderer}")
            if profile.hardware_concurrency is not None:
                put(f"--moltskin-hardware-concurrency={int(profile.hardware_concurrency)}")
            if profile.device_memory is not None:
                put(f"--moltskin-device-memory={int(profile.device_memory)}")
            if profile.screen_width is not None and profile.screen_height is not None:
                put(f"--moltskin-screen={int(profile.screen_width)}x{int(profile.screen_height)}")
        if profile.noise:
            put("--moltskin-noise")
        if locale:
            put(f"--moltskin-locale={expand_accept_languages(locale)}")
        if tz:
            put(f"--moltskin-timezone={tz}")
        if webrtc_ip:
            put(f"--moltskin-webrtc-ip={webrtc_ip}")
        if profile.webrtc_udp in ("direct", "block"):
            put(f"--moltskin-webrtc-policy={profile.webrtc_udp}")
        elif proxy_norm:
            put("--moltskin-webrtc-policy=block")
        if profile.geolocation:
            put(f"--moltskin-geolocation={profile.geolocation}")
    else:
        put(f"--fingerprint={profile.seed}")
        if profile.seed.lower() not in ("host", "off", "false", "0", "disable", "disabled"):
            # AliasMode C++ catalogue provides desktop personas; map android to linux + mobile Chrome 159 UA/touch.
            eff_platform = "linux" if is_android else profile.platform
            put(f"--fingerprint-platform={eff_platform}")
            if is_android:
                put(
                    "--user-agent=Mozilla/5.0 (Linux; Android 14; Pixel 8) "
                    "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/159.0.0.0 Mobile Safari/537.36"
                )
                put("--touch-events=enabled")
            if profile.anchor:
                put(f"--fingerprint-anchor={profile.anchor}")
            if profile.gpu_host:
                put("--fingerprint-gpu-host")
            if profile.gpu_vendor:
                put(f"--fingerprint-gpu-vendor={profile.gpu_vendor}")
            if profile.gpu_renderer:
                put(f"--fingerprint-gpu-renderer={profile.gpu_renderer}")
            if profile.hardware_concurrency is not None:
                put(f"--fingerprint-hardware-concurrency={int(profile.hardware_concurrency)}")
            if profile.device_memory is not None:
                put(f"--fingerprint-device-memory={int(profile.device_memory)}")
            eff_sw = profile.screen_width if profile.screen_width is not None else (412 if is_android else None)
            eff_sh = profile.screen_height if profile.screen_height is not None else (915 if is_android else None)
            if eff_sw is not None:
                put(f"--fingerprint-screen-width={int(eff_sw)}")
            if eff_sh is not None:
                put(f"--fingerprint-screen-height={int(eff_sh)}")

        if profile.noise:
            put("--fingerprint-noise")
        if locale:
            put(f"--fingerprint-locale={expand_accept_languages(locale)}")
        if tz:
            put(f"--fingerprint-timezone={tz}")
        if webrtc_ip:
            put(f"--fingerprint-webrtc-ip={webrtc_ip}")
        if profile.webrtc_udp in ("direct", "block"):
            put(f"--fingerprint-webrtc-udp={profile.webrtc_udp}")
        elif proxy_norm:
            # Block non-proxied WebRTC STUN UDP whenever a proxy is active to prevent real-IP/UDP leaks
            put("--fingerprint-webrtc-udp=block")
        if profile.geolocation:
            put(f"--fingerprint-geolocation={profile.geolocation}")

    if proxy_norm:
        put(f"--proxy-server={proxy_norm}")
        put("--disable-quic")
        proxy_parts = urlparse(proxy_norm)
        if proxy_parts.scheme == "socks5":
            # SOCKS resolves URL hosts remotely; suppress speculative local lookups too.
            put(f"--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE {proxy_parts.hostname}, EXCLUDE localhost, EXCLUDE 127.0.0.1, EXCLUDE [::1]")
    elif not any(a.split("=", 1)[0] in {"--proxy-server", "--proxy-pac-url", "--proxy-auto-detect"}
                 for a in profile.extra_args):
        put("--no-proxy-server")

    managed_frame = (
        cdp_port is not None and user_data_dir is not None and not use_headless
        and not any(a.partition("=")[0] in ("--headless", "--fingerprint-explain") for a in profile.extra_args)
    )
    if use_headless:
        put("--headless=new")
    elif managed_frame and sys.platform == "win32":
        # Chromium 159 prefixes --window-name with the AliasMode label if both are set.
        put(f"--window-name=[#{max(1, profile.seq_no)}] {profile.name}")
    else:
        put(f"--aliasmode-window-label=[FP:{profile.name}]")

    if profile.window_size:
        put(f"--window-size={profile.window_size}")
    elif is_android and not use_headless:
        put("--window-size=412,915")

    merged_exts = _merge_extension_paths(
        profile,
        extension_store=extension_store,
        extra_extensions=extra_extensions,
    )
    if merged_exts:
        abs_exts = ",".join(merged_exts)
        put(f"--load-extension={abs_exts}")
        put(f"--disable-extensions-except={abs_exts}")

    effective_closed_ports: list[int | str] = list(closed_loopback_ports or [])
    if compat_port is not None and int(compat_port) > 0:
        effective_closed_ports.append(int(compat_port))
    elif settings is not None and settings.get("bitbrowser_compat_port_enabled", False):
        cfg_compat_port = int(settings.get("bitbrowser_compat_port", 54345) or 54345)
        if cfg_compat_port > 0:
            effective_closed_ports.append(cfg_compat_port)

    if effective_closed_ports:
        ports_str = ",".join(dict.fromkeys(str(p) for p in effective_closed_ports))
        put(f"--aliasmode-closed-loopback-ports={ports_str}")

    if cdp_port is not None:
        put(f"--remote-debugging-port={cdp_port}")
        put("--remote-debugging-address=127.0.0.1")
        if use_headless:
            put("--aliasmode-keep-alive")
        if settings is None or settings.get("high_density_mode", True):
            ensure_windows_igpu_preference(binary)
            if use_headless and not any(
                arg.partition("=")[0] in ("--disable-direct-composition", "--enable-direct-composition")
                for arg in profile.extra_args
            ):
                put("--disable-direct-composition")
            for arg in HIGH_DENSITY_CHROME_ARGS:
                # Preserve the existing proxy-launch contract; this switch is
                # for direct profiles only, not proxy/PAC-managed sessions.
                if arg == "--metrics-recording-only" and "--no-proxy-server" not in seen:
                    continue
                # Ordinary headed SDK launches retain native occlusion. Managed
                # windows can be hidden later, so they need this from birth.
                if not use_headless and not window_visibility_control:
                    arg = arg.removesuffix(",CalculateNativeWinOcclusion")
                put(arg)
        elif window_visibility_control:
            put("--disable-features=CalculateNativeWinOcclusion")

    if user_data_dir is not None:
        put(f"--user-data-dir={user_data_dir}")

    open_urls: list[str] = []
    if cdp_port is not None:
        open_urls, restore_session = resolve_profile_startup_urls(
            profile,
            user_data_dir=user_data_dir,
            headless=use_headless,
        )
        if restore_session:
            put("--restore-last-session")
        elif use_headless and not open_urls and not any(
            arg.split("=", 1)[0] in {"--app", "--app-id"} or re.match(r"^[a-zA-Z][\w+.-]*:", arg)
            for arg in profile.extra_args
        ):
            # Preserve the resolver's empty-list contract; skip Chromium's heavy new-tab page.
            open_urls.append("about:blank")

    # User extra args win last
    for extra in profile.extra_args:
        put(extra)

    if sys.platform == "win32" and cdp_port is not None and not use_headless:
        _place_browser(seen, cdp_port)

    if managed_frame and user_data_dir is not None:
        window_identity.prepare_frame(user_data_dir, profile)
        if settings is None or settings.get("open_workbench_tab", True):
            try:
                uri = window_identity.write_workbench(
                    user_data_dir, profile, open_urls, group_name=group_name,
                    proxy=display_proxy or proxy_norm, node=clash_node, webrtc_ip=webrtc_ip or exit_ip,
                    timezone=tz, locale=locale, kernel=resolved_kernel_id,
                )
                # A restored session already owns its tabs. Otherwise the inbox stays first.
                if "--restore-last-session" not in seen and uri not in open_urls:
                    open_urls.append(uri)
            except (OSError, ValueError):
                logger.debug("Offline workbench unavailable for %s", profile.id, exc_info=True)

    args = list(seen.values())
    # Startup URLs (only when launching a real browser, never with --fingerprint-explain)
    if cdp_port is not None and open_urls:
        args.extend(open_urls)

    return ResolvedLaunchPlan(
        binary=binary,
        args=args,
        timezone=tz,
        locale=locale,
        webrtc_ip=webrtc_ip,
        proxy=proxy_norm,
        kernel_id=resolved_kernel_id,
        extensions=merged_exts,
    )


def explain_profile(
    profile: BrowserProfile,
    *,
    binary_override: str | None = None,
    kernel_manager: KernelManager | None = None,
    settings: SettingsStore | None = None,
) -> dict[str, Any]:
    """Run Chromium's `--fingerprint-explain` without opening a window and parse its report."""
    plan = build_launch_args(
        profile,
        binary_override=binary_override,
        kernel_manager=kernel_manager,
        settings=settings,
    )
    # The offline explainer needs the resolved fingerprint, not proxy credentials.
    args = [arg for arg in plan.args if not arg.startswith("--proxy-server=")]
    cmd = [str(plan.binary), *args, "--fingerprint-explain"]
    proc = subprocess.run(
        cmd, capture_output=True, text=True, timeout=15, env=chromium_env(), creationflags=CREATE_NO_WINDOW,
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"--fingerprint-explain failed (exit {proc.returncode}): {(proc.stderr or proc.stdout).strip()}"
        )
    raw = proc.stdout
    header: dict[str, str] = {}
    surfaces: dict[str, dict[str, str]] = {}
    in_surfaces = False
    for line in raw.splitlines():
        if line.startswith("surface ") and "layer" in line and "value" in line:
            in_surfaces = True
            continue
        if line.startswith("limitations"):
            in_surfaces = False
            continue
        if not in_surfaces:
            stripped = line.strip()
            if "  " in stripped and not stripped.startswith(("apostate", "-")):
                parts = [p.strip() for p in stripped.split("  ") if p.strip()]
                if len(parts) >= 2:
                    header[parts[0]] = parts[-1]
        else:
            if not line or line.startswith("  "):
                continue
            parts = line.split()
            if len(parts) >= 4:
                surfaces[parts[0]] = {
                    "layer": parts[1],
                    "evidence": parts[2],
                    "value": " ".join(parts[3:]),
                }
    return {
        "profile_id": profile.id,
        "seed": profile.seed,
        "platform": profile.platform,
        "header": header,
        "surfaces": surfaces,
        "raw": raw,
    }
