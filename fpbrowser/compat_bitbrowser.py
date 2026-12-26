"""BitBrowser Local API 100% Drop-in Compatibility Layer for fp-browser.

Exposes BitBrowser's local HTTP API contract so existing Selenium, Playwright,
Puppeteer, and YingDao (影刀) RPA scripts connect to ``fp-browser`` with zero
code changes:

- BitBrowser commands retain the HTTP 200 success/error envelope, including
  malformed JSON. Invalid numeric parameters in a parsed request return HTTP
  400 with the same error envelope and an additional REST error field.
- ``register_routes(app)`` implements the ``fpbrowser.plugin_routes`` contract
  so this module mounts cleanly without editing ``server.py``.
- ``BitBrowserPortMirror`` dynamically binds/unbinds a secondary
  ``aiohttp.web.TCPSite`` on ``127.0.0.1:54345`` (BitBrowser's default port)
  sharing the exact same ``aiohttp.web.Application`` instance.
"""

from __future__ import annotations

import asyncio
import functools
import logging
import re
from typing import Any, Awaitable, Callable
from urllib.parse import quote, unquote, urlparse

import aiohttp
from aiohttp import web

from . import context as ctx
from .profiles import BrowserProfile, DEFAULT_GROUP_ID, ProxyItem
from .security_http import install_security_middleware, is_loopback_host
from .server import RequestParameterError, _int_param as _coerce_int, _json_body as _read_json_body
from .window_layout import arrange_windows_by_pids

logger = logging.getLogger("fpbrowser.compat_bitbrowser")

BITBROWSER_DEFAULT_HOST = "127.0.0.1"
BITBROWSER_DEFAULT_PORT = 54345

_RESOLUTION_RE = re.compile(r"^\s*(\d+)\s*[_xX*,]\s*(\d+)\s*$")
_VALID_PROXY_SCHEMES = frozenset({"http", "https", "socks5", "socks4", "socks5h"})
_IP_LITERAL_RE = re.compile(r"^[0-9a-fA-F:.]+$")

HandlerFn = Callable[[web.Request], Awaitable[web.Response]]


# ---------------------------------------------------------------------------
# BitBrowser HTTP 200 JSON Envelope Helpers
# ---------------------------------------------------------------------------

def bit_ok(data: Any = None) -> web.Response:
    """Return BitBrowser's canonical HTTP 200 success envelope."""
    return web.json_response({"success": True, "data": data}, status=200)


def bit_err(msg: str) -> web.Response:
    """Return BitBrowser's canonical HTTP 200 error envelope."""
    return web.json_response({"success": False, "msg": str(msg)}, status=200)


def _bit_envelope(fn: HandlerFn) -> HandlerFn:
    """Keep command failures distinct from malformed FPBrowser API requests."""

    @functools.wraps(fn)
    async def _wrapped(request: web.Request) -> web.Response:
        try:
            return await fn(request)
        except RequestParameterError as exc:
            return web.json_response({"success": False, "msg": str(exc), "error": str(exc)}, status=400)
        except KeyError as exc:
            return bit_err(str(exc).strip("'") or "Resource not found")
        except (ValueError, TypeError) as exc:
            return bit_err(str(exc))
        except web.HTTPException:
            raise
        except Exception as exc:
            logger.exception("BitBrowser compat error on %s %s", request.method, request.path)
            return bit_err(str(exc))

    return _wrapped


def _coerce_bool(val: Any) -> bool:
    if isinstance(val, bool):
        return val
    if isinstance(val, (int, float)):
        return val != 0
    if isinstance(val, str):
        return val.strip().lower() in ("1", "true", "yes", "on")
    return bool(val)


# ---------------------------------------------------------------------------
# Field Mappers (BitBrowser Schema <-> fp-browser BrowserProfile)
# ---------------------------------------------------------------------------

def _map_os_to_platform(ostype: Any = None, os_val: Any = None, platform_val: Any = None) -> str | None:
    """Normalize BitBrowser ``ostype`` / ``os`` values to ``windows|macos|linux``."""
    candidates = [os_val, ostype, platform_val]
    for raw in candidates:
        if raw is None:
            continue
        s = str(raw).strip().lower()
        if not s:
            continue
        if "win" in s:
            return "windows"
        if any(tok in s for tok in ("mac", "darwin", "osx", "ios")):
            return "macos"
        if any(tok in s for tok in ("linux", "ubuntu", "debian", "x11")):
            return "linux"
    for raw in candidates:
        if raw is not None and str(raw).strip().lower() == "pc":
            return "windows"
    return None


def _platform_to_bit_os(platform: str) -> str:
    plat = (platform or "windows").lower()
    if plat == "macos":
        return "MacIntel"
    if plat == "linux":
        return "Linux x86_64"
    return "Win32"


def _parse_screen_resolution(raw: Any) -> tuple[int, int]:
    """Parse ``"1920_1080"``, ``"1920x1080"``, ``"1920*1080"``, or ``"1920,1080"``."""
    s = str(raw).strip()
    m = _RESOLUTION_RE.match(s)
    if not m:
        raise ValueError(f"Invalid screenResolution format: {raw!r} (expected e.g. '1920_1080' or '1920x1080')")
    w, h = int(m.group(1)), int(m.group(2))
    if w <= 0 or h <= 0:
        raise ValueError(f"screenResolution dimensions must be positive: {raw!r}")
    return w, h


def _parse_proxy_fields(body: dict[str, Any]) -> dict[str, Any]:
    """Extract proxy-related ``BrowserProfile`` kwargs from a BitBrowser payload."""
    out: dict[str, Any] = {}
    has_proxy_keys = any(
        k in body
        for k in (
            "proxyMethod",
            "proxyType",
            "host",
            "port",
            "proxyUserName",
            "proxyPassword",
            "extractIpUrl",
            "proxyId",
        )
    )
    if not has_proxy_keys:
        return out

    if "proxyId" in body and body["proxyId"] is not None:
        out["proxy_id"] = str(body["proxyId"]).strip() or None

    raw_method = body.get("proxyMethod")
    method: int | None = None
    if raw_method is not None and str(raw_method).strip() != "":
        method = _coerce_int(raw_method, "proxyMethod")

    extract_url = str(body.get("extractIpUrl") or "").strip()

    # proxyMethod=1 => direct connection (no proxy)
    if method == 1:
        out["proxy"] = None
        out["dynamic_proxy_url"] = None
        return out

    # proxyMethod=3 => extract IP / dynamic rotating proxy URL
    if method == 3:
        if not extract_url:
            raise ValueError("extractIpUrl is required when proxyMethod is 3")
        out["proxy"] = None
        out["dynamic_proxy_url"] = extract_url
        return out

    if extract_url and method is None and not body.get("host"):
        out["dynamic_proxy_url"] = extract_url
        out["proxy"] = None
        return out

    # proxyMethod=2 (custom) or proxyType/host/port supplied directly
    raw_type = str(body.get("proxyType") or "").strip().lower()
    host = str(body.get("host") or "").strip()
    raw_port = body.get("port")

    if raw_type in ("noproxy", "none", "direct") or (not raw_type and not host):
        if raw_type in ("noproxy", "none", "direct") or method == 2:
            out["proxy"] = None
            out["dynamic_proxy_url"] = None
        return out

    scheme = raw_type or "http"
    if scheme not in _VALID_PROXY_SCHEMES:
        raise ValueError(f"Unsupported proxyType {raw_type!r}; choose from noproxy, http, https, socks5, socks4")
    if scheme == "socks5h":
        scheme = "socks5"

    if not host:
        raise ValueError("Proxy host is required for custom proxy configuration")
    if raw_port is None or str(raw_port).strip() == "":
        raise ValueError("Proxy port is required when host is provided")
    port = _coerce_int(raw_port, "port", min_value=1, max_value=65535)

    user = str(body.get("proxyUserName") or "")
    pwd = str(body.get("proxyPassword") or "")
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    if user:
        enc_user = quote(user, safe="")
        enc_pass = quote(pwd, safe="")
        auth = f"{enc_user}:{enc_pass}@" if pwd else f"{enc_user}@"
    else:
        auth = ""

    out["proxy"] = f"{scheme}://{auth}{host_fmt}:{port}"
    out["dynamic_proxy_url"] = None
    return out


def _parse_webrtc(val: Any) -> tuple[str | None, str | None, bool]:
    """Map BitBrowser ``webrtc`` setting to ``(webrtc_ip, webrtc_udp, matched)``."""
    if val is None:
        return None, None, False
    s = str(val).strip().lower()
    if not s:
        return None, None, False
    if s in ("0", "replace", "proxy", "altered", "auto"):
        return "auto", None, True
    if s in ("1", "real", "direct", "default"):
        return None, "direct", True
    if s in ("2", "disable", "disabled", "block", "3"):
        return None, "block", True
    if _IP_LITERAL_RE.match(s) and ("." in s or ":" in s):
        return s, None, True
    return None, None, False


def _parse_position(fp: dict[str, Any]) -> tuple[str | None, bool]:
    """Map BitBrowser ``position`` / ``latitude`` / ``longitude`` to ``(geolocation, provided)``."""
    lat = fp.get("latitude")
    lon = fp.get("longitude")
    acc = fp.get("accuracy")
    if lat is not None and lon is not None and str(lat).strip() != "" and str(lon).strip() != "":
        acc_str = str(acc).strip() if acc is not None and str(acc).strip() != "" else "100"
        return f"{str(lat).strip()},{str(lon).strip()},{acc_str}", True

    if "position" not in fp:
        return None, False

    pos = fp["position"]
    if pos is None or pos == "":
        return None, True
    if isinstance(pos, dict):
        dlat = pos.get("latitude", pos.get("lat"))
        dlon = pos.get("longitude", pos.get("lon", pos.get("lng")))
        dacc = pos.get("accuracy", 100)
        if dlat is not None and dlon is not None:
            return f"{dlat},{dlon},{dacc}", True
        return None, False

    s = str(pos).strip()
    if "," in s:
        parts = [p.strip() for p in s.split(",") if p.strip()]
        if len(parts) == 2:
            return f"{parts[0]},{parts[1]},100", True
        if len(parts) >= 3:
            return f"{parts[0]},{parts[1]},{parts[2]}", True
    # BitBrowser permission codes: "1"=ask, "2"=allow, "3"=disable
    if s in ("3", "disable", "disabled", "block"):
        return None, True
    return None, False


def bitbrowser_payload_to_profile_kwargs(
    body: dict[str, Any],
    *,
    is_update: bool = False,
) -> dict[str, Any]:
    """Convert a BitBrowser ``/browser/update|add|modify`` JSON body to ``BrowserProfile`` kwargs."""
    kwargs: dict[str, Any] = {}

    if "name" in body and body["name"] is not None:
        name_val = str(body["name"]).strip()
        if name_val or not is_update:
            kwargs["name"] = name_val or None
    if "groupId" in body and body["groupId"] is not None:
        gid = str(body["groupId"]).strip()
        if gid:
            kwargs["group_id"] = gid
        elif not is_update:
            kwargs["group_id"] = DEFAULT_GROUP_ID
    if "remark" in body and body["remark"] is not None:
        kwargs["notes"] = str(body["remark"])

    # Account & platform URL fields
    if "platformUrl" in body and body["platformUrl"] is not None:
        kwargs["site_url"] = str(body["platformUrl"]).strip()
    elif "platform" in body and isinstance(body["platform"], str):
        p_raw = body["platform"].strip()
        if p_raw.startswith(("http://", "https://")):
            kwargs["site_url"] = p_raw

    if "userName" in body and body["userName"] is not None:
        kwargs["account_user"] = str(body["userName"])
    if "password" in body and body["password"] is not None:
        kwargs["account_pass"] = str(body["password"])
    if "faSecretKey" in body and body["faSecretKey"] is not None:
        kwargs["totp_secret"] = str(body["faSecretKey"]).strip()

    if "openUrls" in body and isinstance(body["openUrls"], list):
        kwargs["startup_urls"] = [str(u).strip() for u in body["openUrls"] if str(u).strip()]
    elif "url" in body and body["url"]:
        u_val = str(body["url"]).strip()
        if u_val:
            kwargs["startup_urls"] = [u_val]

    if "clearCacheFilesBeforeLaunch" in body:
        kwargs["auto_clear_cache"] = _coerce_bool(body["clearCacheFilesBeforeLaunch"])
    if "headless" in body and body["headless"] is not None:
        kwargs["headless"] = _coerce_bool(body["headless"])

    # Proxy settings
    kwargs.update(_parse_proxy_fields(body))

    # Fingerprint settings (browserFingerPrint object + optional top-level os/ostype/coreVersion)
    fp_raw = body.get("browserFingerPrint")
    fp: dict[str, Any] = fp_raw if isinstance(fp_raw, dict) else {}

    plat_from_top = (
        body.get("platform")
        if isinstance(body.get("platform"), str)
        and not body["platform"].strip().startswith(("http://", "https://"))
        else None
    )
    platform = _map_os_to_platform(
        ostype=fp.get("ostype", body.get("ostype")),
        os_val=fp.get("os", body.get("os")),
        platform_val=fp.get("platform", plat_from_top),
    )
    if platform is not None:
        kwargs["platform"] = platform

    core_ver = fp.get("coreVersion", body.get("coreVersion"))
    if core_ver is not None and str(core_ver).strip() != "":
        cv = str(core_ver).strip()
        kwargs["kernel_id"] = cv if cv.lower().startswith("chrome-") else f"chrome-{cv}"

    hw = fp.get("hardwareConcurrency", body.get("hardwareConcurrency"))
    if hw is not None and str(hw).strip() != "":
        kwargs["hardware_concurrency"] = _coerce_int(hw, "hardwareConcurrency", min_value=1, max_value=256)

    mem = fp.get("deviceMemory", body.get("deviceMemory"))
    if mem is not None and str(mem).strip() != "":
        kwargs["device_memory"] = _coerce_int(mem, "deviceMemory", min_value=1, max_value=512)

    res_val = fp.get("screenResolution", fp.get("resolution", body.get("screenResolution")))
    if res_val is not None and str(res_val).strip() != "":
        sw, sh = _parse_screen_resolution(res_val)
        kwargs["screen_width"] = sw
        kwargs["screen_height"] = sh

    lang = fp.get("language", body.get("language"))
    if lang is not None and str(lang).strip() != "":
        first_lang = str(lang).split(",", 1)[0].strip()
        if first_lang:
            kwargs["locale"] = first_lang

    tz = fp.get("timeZone", body.get("timeZone"))
    if tz is not None and str(tz).strip() != "":
        kwargs["timezone"] = str(tz).strip()

    geo_flags_present = [
        k for k in ("isIpCreateTimeZone", "isIpCreateLanguage") if k in fp or k in body
    ]
    if geo_flags_present:
        tz_auto = _coerce_bool(fp.get("isIpCreateTimeZone", body.get("isIpCreateTimeZone", False)))
        lang_auto = _coerce_bool(fp.get("isIpCreateLanguage", body.get("isIpCreateLanguage", False)))
        kwargs["geoip"] = bool(tz_auto or lang_auto)
        if tz_auto and "timezone" not in kwargs:
            kwargs["timezone"] = None
        if lang_auto and "locale" not in kwargs:
            kwargs["locale"] = None

    webrtc_val = fp.get("webrtc", body.get("webrtc"))
    if webrtc_val is not None:
        w_ip, w_udp, matched = _parse_webrtc(webrtc_val)
        if matched:
            kwargs["webrtc_ip"] = w_ip
            kwargs["webrtc_udp"] = w_udp

    geo_str, geo_provided = _parse_position(fp if ("position" in fp or "latitude" in fp) else body)
    if geo_provided:
        kwargs["geolocation"] = geo_str

    if fp.get("webGLVendor"):
        kwargs["gpu_vendor"] = str(fp["webGLVendor"]).strip()
    if fp.get("webGLRenderer"):
        kwargs["gpu_renderer"] = str(fp["webGLRenderer"]).strip()
    if fp.get("seed"):
        kwargs["seed"] = str(fp["seed"]).strip()

    # For create, remove None name so ProfileStore generates default name cleanly
    if not is_update and kwargs.get("name") is None:
        kwargs.pop("name", None)

    return kwargs


def _unpack_proxy_for_bitbrowser(
    prof: BrowserProfile,
    proxy_item: ProxyItem | None = None,
) -> dict[str, Any]:
    """Decompose ``BrowserProfile`` proxy state into BitBrowser proxy fields."""
    if prof.dynamic_proxy_url:
        return {
            "proxyMethod": 3,
            "proxyType": "noproxy",
            "host": "",
            "port": "",
            "proxyUserName": "",
            "proxyPassword": "",
            "extractIpUrl": prof.dynamic_proxy_url,
        }

    proxy_url = prof.proxy
    if not proxy_url and proxy_item is not None:
        proxy_url = proxy_item.to_url()

    if not proxy_url:
        return {
            "proxyMethod": 1,
            "proxyType": "noproxy",
            "host": "",
            "port": "",
            "proxyUserName": "",
            "proxyPassword": "",
            "extractIpUrl": "",
        }

    parsed = urlparse(proxy_url if "://" in proxy_url else f"http://{proxy_url}")
    scheme = (parsed.scheme or "http").lower()
    if scheme == "socks5h":
        scheme = "socks5"
    return {
        "proxyMethod": 2,
        "proxyType": scheme,
        "host": parsed.hostname or "",
        "port": parsed.port or "",
        "proxyUserName": unquote(parsed.username or ""),
        "proxyPassword": unquote(parsed.password or ""),
        "extractIpUrl": "",
    }


def _webrtc_to_bitbrowser(prof: BrowserProfile) -> str:
    if prof.webrtc_udp == "block":
        return "2"
    if prof.webrtc_udp == "direct":
        return "1"
    if prof.webrtc_ip == "auto":
        return "0"
    if prof.webrtc_ip:
        return prof.webrtc_ip
    return "0"


def profile_to_bitbrowser_dict(
    prof: BrowserProfile,
    *,
    running: dict[str, Any] | None = None,
    group_name: str = "",
    proxy_item: ProxyItem | None = None,
) -> dict[str, Any]:
    """Serialize a ``BrowserProfile`` into BitBrowser's window/browser schema."""
    proxy_fields = _unpack_proxy_for_bitbrowser(prof, proxy_item=proxy_item)
    core_version = ""
    if prof.kernel_id:
        core_version = prof.kernel_id[len("chrome-") :] if prof.kernel_id.lower().startswith("chrome-") else prof.kernel_id
    else:
        core_version = "159"

    screen_res = (
        f"{prof.screen_width}_{prof.screen_height}"
        if prof.screen_width and prof.screen_height
        else ""
    )

    return {
        "id": prof.id,
        "seq": prof.seq_no,
        "code": str(prof.seq_no),
        "name": prof.name,
        "groupId": prof.group_id,
        "groupName": group_name,
        "remark": prof.notes,
        "platform": prof.site_url,
        "platformUrl": prof.site_url,
        "userName": prof.account_user,
        "password": prof.account_pass,
        "faSecretKey": prof.totp_secret,
        "openUrls": list(prof.startup_urls),
        **proxy_fields,
        "status": 1 if running else 0,
        "isOpen": bool(running),
        "createdTime": prof.created_at,
        "updateTime": prof.updated_at,
        "lastOpenTime": prof.last_opened_at or "",
        "browserFingerPrint": {
            "coreVersion": core_version,
            "ostype": "PC",
            "os": _platform_to_bit_os(prof.platform),
            "platform": prof.platform,
            "hardwareConcurrency": prof.hardware_concurrency,
            "deviceMemory": prof.device_memory,
            "screenResolution": screen_res,
            "language": prof.locale or "",
            "timeZone": prof.timezone or "",
            "isIpCreateTimeZone": bool(prof.geoip),
            "isIpCreateLanguage": bool(prof.geoip),
            "webrtc": _webrtc_to_bitbrowser(prof),
            "position": prof.geolocation or "",
            "webGLVendor": prof.gpu_vendor or "",
            "webGLRenderer": prof.gpu_renderer or "",
        },
    }


def _group_to_bitbrowser_dict(grp: Any, profile_count: int = 0) -> dict[str, Any]:
    return {
        "id": grp.id,
        "groupName": grp.name,
        "name": grp.name,
        "sortNum": grp.sort_order,
        "remark": grp.remark,
        "profileCount": profile_count,
        "createdTime": grp.created_at,
    }


# ---------------------------------------------------------------------------
# Browser-level CDP WebSocket URL Resolution
# ---------------------------------------------------------------------------

async def _resolve_browser_ws_url(cdp_port: int, candidate_ws: str | None = None) -> str:
    """Ensure ``/browser/open`` always returns a browser-level ``/devtools/browser/...`` WS URL."""
    if candidate_ws and isinstance(candidate_ws, str):
        ws = candidate_ws.strip()
        if ws.startswith(("ws://", "wss://")) and "/devtools/browser/" in ws:
            return ws

    url = f"http://127.0.0.1:{cdp_port}/json/version"
    try:
        async with aiohttp.ClientSession(
            trust_env=False,
            timeout=aiohttp.ClientTimeout(total=3.0),
        ) as session:
            async with session.get(url) as resp:
                if resp.status == 200:
                    payload = await resp.json()
                    ws_url = str(payload.get("webSocketDebuggerUrl") or "").strip()
                    if ws_url.startswith(("ws://", "wss://")) and "/devtools/browser/" in ws_url:
                        return ws_url
    except Exception as exc:
        logger.debug("Could not fetch /json/version on port %s: %s", cdp_port, exc)

    if candidate_ws and isinstance(candidate_ws, str) and candidate_ws.strip().startswith(("ws://", "wss://")):
        # Never leak a single-tab /devtools/page/ URL as browser WS
        if "/devtools/page/" not in candidate_ws:
            return candidate_ws.strip()
    return ""


# ---------------------------------------------------------------------------
# Secondary Port Mirror (127.0.0.1:54345 sharing the exact same aiohttp app)
# ---------------------------------------------------------------------------

class BitBrowserPortMirror:
    """Dynamically bind/unbind a secondary ``web.TCPSite`` on ``127.0.0.1:54345``.

    Shares the exact same ``aiohttp.web.Application`` instance (router,
    middlewares, and ``app[MANAGER_KEY]``) without re-running application startup
    or triggering application shutdown when toggled off.
    """

    def __init__(
        self,
        app: web.Application,
        *,
        host: str = BITBROWSER_DEFAULT_HOST,
        port: int = BITBROWSER_DEFAULT_PORT,
        runner: web.BaseRunner | None = None,
    ):
        self._app = app
        self._host = host
        self._configured_port = int(port)
        self._bound_port: int | None = None
        self._external_runner = runner
        self._owned_runner: web.ServerRunner | None = None
        self._site: web.TCPSite | None = None
        self._lock = asyncio.Lock()

    @property
    def running(self) -> bool:
        return self._site is not None

    @property
    def host(self) -> str:
        return self._host

    @property
    def port(self) -> int:
        if self._bound_port is not None:
            return self._bound_port
        return self._configured_port

    def status(self) -> dict[str, Any]:
        return {
            "enabled": self.running,
            "running": self.running,
            "host": self._host,
            "port": self.port,
            "url": f"http://{self._host}:{self.port}" if self.running else None,
        }

    async def start(
        self,
        port: int | None = None,
        *,
        host: str | None = None,
    ) -> dict[str, Any]:
        """Bind a secondary ``web.TCPSite`` on ``host:port`` sharing ``self._app``."""
        async with self._lock:
            target_host = (host or self._host or BITBROWSER_DEFAULT_HOST).strip()
            target_port = self._configured_port if port is None else _coerce_int(port, "port", min_value=0, max_value=65535)

            if self._site is not None:
                if (
                    target_host == self._host
                    and target_port != 0
                    and target_port == self._bound_port
                ):
                    return self.status()
                await self._stop_unlocked()

            runner = self._external_runner or self._app.get(ctx.APP_RUNNER_KEY)
            owned_runner: web.ServerRunner | None = None
            if runner is None or getattr(runner, "server", None) is None:
                loop = asyncio.get_running_loop()
                web_server = self._app._make_handler(loop=loop)
                owned_runner = web.ServerRunner(web_server, handle_signals=False)
                await owned_runner.setup()
                runner = owned_runner

            site = web.TCPSite(runner, target_host, target_port)
            try:
                await site.start()
            except Exception:
                if owned_runner is not None:
                    await owned_runner.cleanup()
                raise

            self._owned_runner = owned_runner
            self._site = site
            self._host = target_host
            self._bound_port = site.port
            if target_port != 0:
                self._configured_port = target_port
            logger.info("BitBrowser port mirror listening on http://%s:%d", self._host, self.port)
            return self.status()

    async def _stop_unlocked(self) -> None:
        if self._site is not None:
            try:
                await self._site.stop()
            finally:
                self._site = None
        if self._owned_runner is not None:
            try:
                await self._owned_runner.cleanup()
            finally:
                self._owned_runner = None
        self._bound_port = None

    async def stop(self) -> dict[str, Any]:
        """Unbind and stop the secondary ``web.TCPSite`` cleanly."""
        async with self._lock:
            await self._stop_unlocked()
            logger.info("BitBrowser port mirror stopped")
            return self.status()

    async def toggle(
        self,
        enabled: bool,
        *,
        port: int | None = None,
        host: str | None = None,
    ) -> dict[str, Any]:
        if enabled:
            return await self.start(port=port, host=host)
        return await self.stop()


BITBROWSER_MIRROR_KEY: web.AppKey[BitBrowserPortMirror] = web.AppKey(
    "fpbrowser_bitbrowser_port_mirror", BitBrowserPortMirror
)


def get_port_mirror(app: web.Application) -> BitBrowserPortMirror:
    """Return (or lazily attach) the ``BitBrowserPortMirror`` controller for *app*."""
    mirror = app.get(BITBROWSER_MIRROR_KEY)
    if mirror is None:
        mirror = BitBrowserPortMirror(app)
        app[BITBROWSER_MIRROR_KEY] = mirror
    return mirror


# ---------------------------------------------------------------------------
# BitBrowser Route Handlers
# ---------------------------------------------------------------------------

@_bit_envelope
async def handle_bit_health(request: web.Request) -> web.Response:
    await _read_json_body(request)
    return bit_ok("ok")


@_bit_envelope
async def handle_browser_upsert(request: web.Request) -> web.Response:
    """Handle ``POST /browser/update``, ``POST /browser/add``, ``POST /browser/modify``.

    - No ``id`` (or empty string) -> create a new profile.
    - Non-empty ``id`` -> update existing profile.
    """
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    pid = str(body.get("id") or "").strip()

    groups_map = {g.id: g.name for g in mgr.groups.list()}
    if not pid:
        kwargs = bitbrowser_payload_to_profile_kwargs(body, is_update=False)
        prof = mgr.store.create(**kwargs)
    else:
        existing = mgr.store.get(pid)
        if existing is None:
            return bit_err(f"Browser profile {pid!r} not found")
        kwargs = bitbrowser_payload_to_profile_kwargs(body, is_update=True)
        prof = mgr.store.update(pid, **kwargs) if kwargs else existing

    rb = mgr.get_running(prof.id)
    px = mgr.proxies.get(prof.proxy_id) if prof.proxy_id else None
    return bit_ok(
        profile_to_bitbrowser_dict(
            prof,
            running=rb.summary() if rb else None,
            group_name=groups_map.get(prof.group_id, ""),
            proxy_item=px,
        )
    )


@_bit_envelope
async def handle_browser_open(request: web.Request) -> web.Response:
    """Handle ``POST /browser/open`` -> launch profile and return browser-level CDP endpoints."""
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    pid = str(body.get("id") or "").strip()
    if not pid:
        return bit_err("Missing required field: id")
    if "args" in body and body["args"] is not None and not isinstance(body["args"], list):
        return bit_err("Field 'args' must be a list")

    prof = mgr.store.get(pid)
    if prof is None:
        return bit_err(f"Browser profile {pid!r} not found")

    from .manager import start_options

    opt = start_options(
        mgr.start,
        actor="api",
        silent=body["silent"] if isinstance(body.get("silent"), bool) else None,
    )
    if "headless" in body and body["headless"] is not None:
        info = await mgr.start(pid, headless=_coerce_bool(body["headless"]), **opt)
    else:
        info = await mgr.start(pid, **opt)

    cdp_port = info.get("cdp_port")
    if cdp_port is None:
        rb = mgr.get_running(pid)
        if rb is not None:
            cdp_port = rb.cdp_port
    if cdp_port is None:
        return bit_err(f"Failed to obtain CDP port for profile {pid!r}")

    ws_url = await _resolve_browser_ws_url(
        int(cdp_port),
        candidate_ws=info.get("ws_url") or info.get("ws"),
    )
    if not ws_url:
        return bit_err(f"Failed to obtain browser-level WebSocket debugger URL on port {cdp_port}")

    return bit_ok(
        {
            "id": pid,
            "http": f"127.0.0.1:{int(cdp_port)}",
            "ws": ws_url,
            "pid": int(info["pid"]) if info.get("pid") is not None else 0,
            "name": prof.name,
            "remark": prof.notes,
            "seq": prof.seq_no,
        }
    )


@_bit_envelope
async def handle_browser_close(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    pid = str(body.get("id") or "").strip()
    if not pid:
        return bit_err("Missing required field: id")
    stopped = await mgr.stop(pid)
    return bit_ok({"id": pid, "closed": bool(stopped)})


@_bit_envelope
async def handle_browser_close_byseqs(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    raw_seqs = body.get("seqs")
    if raw_seqs is None:
        raw_seqs = body.get("seqlist")
    if not isinstance(raw_seqs, list):
        return bit_err("Field 'seqs' must be a list of integers")

    target_seqs = {_coerce_int(s, "seqs[]", min_value=0) for s in raw_seqs}
    seq_to_id = {p.seq_no: p.id for p in mgr.store.list(include_deleted=True)}
    closed_ids: list[str] = []
    matched_seqs: list[int] = []
    for seq in sorted(target_seqs):
        pid = seq_to_id.get(seq)
        if pid:
            matched_seqs.append(seq)
            if await mgr.stop(pid):
                closed_ids.append(pid)
    return bit_ok({"seqs": matched_seqs, "closedIds": closed_ids})


@_bit_envelope
async def handle_browser_closing_reset(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    pid = str(body.get("id") or "").strip()
    ids = body.get("ids")
    reset_ids: list[str] = []

    if pid:
        await mgr.stop(pid)
        reset_ids.append(pid)
    elif isinstance(ids, list):
        for item in ids:
            sid = str(item).strip()
            if sid:
                await mgr.stop(sid)
                reset_ids.append(sid)
    else:
        # Prune dead/stale process handles without disrupting healthy running sessions
        mgr.list_running()

    return bit_ok({"reset": True, "ids": reset_ids})


def _pagination(request: web.Request, body: dict[str, Any]) -> tuple[int, int]:
    page = body.get("page", request.query.get("page", "0"))
    size = body.get("pageSize", request.query.get("pageSize", "50"))
    return _coerce_int(page, "page"), _coerce_int(size, "pageSize", min_value=1, max_value=1000)


@_bit_envelope
async def handle_browser_list(request: web.Request) -> web.Response:
    """Handle ``POST /browser/list`` with 0-indexed pagination."""
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)

    page, page_size = _pagination(request, body)
    group_id = str(body.get("groupId") or "").strip() or None
    name_filter = str(body.get("name") or "").strip().lower()
    remark_filter = str(body.get("remark") or "").strip().lower()
    seq_filter = body.get("seq")
    min_seq = body.get("minSeq")
    max_seq = body.get("maxSeq")

    profiles = mgr.store.list(group_id=group_id)
    if name_filter:
        profiles = [p for p in profiles if name_filter in p.name.lower()]
    if remark_filter:
        profiles = [p for p in profiles if remark_filter in p.notes.lower()]
    if seq_filter is not None and str(seq_filter).strip() != "":
        sv = _coerce_int(seq_filter, "seq", min_value=0)
        profiles = [p for p in profiles if p.seq_no == sv]
    if min_seq is not None and str(min_seq).strip() != "":
        mn = _coerce_int(min_seq, "minSeq", min_value=0)
        profiles = [p for p in profiles if p.seq_no >= mn]
    if max_seq is not None and str(max_seq).strip() != "":
        mx = _coerce_int(max_seq, "maxSeq", min_value=0)
        profiles = [p for p in profiles if p.seq_no <= mx]

    total = len(profiles)
    offset = page * page_size
    sliced = profiles[offset : offset + page_size]

    running_map = {r["profile_id"]: r for r in mgr.list_running()}
    groups_map = {g.id: g.name for g in mgr.groups.list()}
    proxies_map = {px.id: px for px in mgr.proxies.list()}

    items = [
        profile_to_bitbrowser_dict(
            p,
            running=running_map.get(p.id),
            group_name=groups_map.get(p.group_id, ""),
            proxy_item=proxies_map.get(p.proxy_id) if p.proxy_id else None,
        )
        for p in sliced
    ]
    return bit_ok(
        {
            "page": page,
            "pageSize": page_size,
            "totalNum": total,
            "list": items,
        }
    )


@_bit_envelope
async def handle_browser_detail(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    pid = str(body.get("id") or "").strip()
    if not pid:
        return bit_err("Missing required field: id")
    prof = mgr.store.get(pid)
    if prof is None:
        return bit_err(f"Browser profile {pid!r} not found")

    rb = mgr.get_running(pid)
    grp = mgr.groups.get(prof.group_id)
    px = mgr.proxies.get(prof.proxy_id) if prof.proxy_id else None
    return bit_ok(
        profile_to_bitbrowser_dict(
            prof,
            running=rb.summary() if rb else None,
            group_name=grp.name if grp else "",
            proxy_item=px,
        )
    )


@_bit_envelope
async def handle_browser_delete(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    pid = str(body.get("id") or "").strip()
    if not pid:
        return bit_err("Missing required field: id")
    await mgr.stop(pid)
    ok = mgr.store.delete(pid, wipe_data=True)
    if not ok:
        return bit_err(f"Browser profile {pid!r} not found")
    return bit_ok({"id": pid, "deleted": True})


@_bit_envelope
async def handle_browser_delete_ids(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    ids = body.get("ids")
    if not isinstance(ids, list) or not ids:
        return bit_err("Field 'ids' must be a non-empty list")
    deleted: list[str] = []
    for raw_id in ids:
        pid = str(raw_id).strip()
        if not pid:
            continue
        await mgr.stop(pid)
        if mgr.store.delete(pid, wipe_data=True):
            deleted.append(pid)
    return bit_ok({"ids": deleted, "deletedCount": len(deleted)})


@_bit_envelope
async def handle_browser_pids(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    ids = body.get("ids")
    if not isinstance(ids, list):
        return bit_err("Field 'ids' must be a list")
    running_map = {r["profile_id"]: r["pid"] for r in mgr.list_running() if r.get("pid") is not None}
    out = {str(pid): running_map[str(pid)] for pid in ids if str(pid) in running_map}
    return bit_ok(out)


@_bit_envelope
async def handle_browser_pids_all(request: web.Request) -> web.Response:
    await _read_json_body(request)
    mgr = ctx.get_manager(request.app)
    out = {r["profile_id"]: r["pid"] for r in mgr.list_running() if r.get("pid") is not None}
    return bit_ok(out)


@_bit_envelope
async def handle_browser_ports(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    ids = body.get("ids")
    running = mgr.list_running()
    if isinstance(ids, list) and ids:
        wanted = {str(x) for x in ids}
        out = {
            r["profile_id"]: str(r["cdp_port"])
            for r in running
            if r["profile_id"] in wanted and r.get("cdp_port") is not None
        }
    else:
        out = {
            r["profile_id"]: str(r["cdp_port"])
            for r in running
            if r.get("cdp_port") is not None
        }
    return bit_ok(out)


# ---------------------------------------------------------------------------
# Group Route Handlers
# ---------------------------------------------------------------------------

@_bit_envelope
async def handle_group_list(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    page, page_size = _pagination(request, body)

    all_groups = mgr.groups.list()
    counts: dict[str, int] = {}
    for p in mgr.store.list():
        counts[p.group_id] = counts.get(p.group_id, 0) + 1

    total = len(all_groups)
    offset = page * page_size
    sliced = all_groups[offset : offset + page_size]
    items = [_group_to_bitbrowser_dict(g, counts.get(g.id, 0)) for g in sliced]
    return bit_ok(
        {
            "page": page,
            "pageSize": page_size,
            "totalNum": total,
            "list": items,
        }
    )


@_bit_envelope
async def handle_group_add(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    name = str(body.get("groupName") or body.get("name") or "").strip()
    if not name:
        return bit_err("Missing required field: groupName")
    sort_raw = body.get("sortNum", body.get("sortOrder", body.get("sort_order", 10)))
    sort_order = _coerce_int(sort_raw, "sortNum")
    remark = str(body.get("remark") or "")
    grp = mgr.groups.create(
        name=name,
        group_id=body.get("id") or body.get("groupId"),
        sort_order=sort_order,
        remark=remark,
    )
    return bit_ok(_group_to_bitbrowser_dict(grp, 0))


@_bit_envelope
async def handle_group_edit(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    gid = str(body.get("id") or body.get("groupId") or "").strip()
    if not gid:
        return bit_err("Missing required field: id")
    changes: dict[str, Any] = {}
    if "groupName" in body or "name" in body:
        name = str(body.get("groupName") if "groupName" in body else body.get("name") or "").strip()
        if not name:
            return bit_err("groupName cannot be empty")
        changes["name"] = name
    if "sortNum" in body or "sortOrder" in body or "sort_order" in body:
        sort_raw = body.get("sortNum", body.get("sortOrder", body.get("sort_order")))
        changes["sort_order"] = _coerce_int(sort_raw, "sortNum")
    if "remark" in body and body["remark"] is not None:
        changes["remark"] = str(body["remark"])
    grp = mgr.groups.update(gid, **changes)
    count = mgr.store.count(group_id=gid)
    return bit_ok(_group_to_bitbrowser_dict(grp, count))


@_bit_envelope
async def handle_group_del(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    gid = str(body.get("id") or body.get("groupId") or "").strip()
    if not gid:
        return bit_err("Missing required field: id")
    if gid == DEFAULT_GROUP_ID:
        return bit_err("Cannot delete the built-in default group")
    if mgr.groups.get(gid) is None:
        return bit_err(f"Group {gid!r} not found")
    reassigned = mgr.store.reassign_group(gid, DEFAULT_GROUP_ID)
    mgr.groups.delete(gid)
    return bit_ok({"id": gid, "deleted": True, "reassignedProfiles": reassigned})


# ---------------------------------------------------------------------------
# Window Bounds & Cache Clear Handlers
# ---------------------------------------------------------------------------

def _collect_target_pids(mgr: Any, seqlist: list[Any] | None = None) -> list[int]:
    running = mgr.list_running()
    if not running:
        return []
    if seqlist:
        wanted_seqs = [_coerce_int(s, "seqlist[]", min_value=0) for s in seqlist]
        id_to_seq = {p.id: p.seq_no for p in mgr.store.list(include_deleted=True)}
        seq_to_pid: dict[int, int] = {}
        for r in running:
            pid_num = r.get("pid")
            seq = id_to_seq.get(r["profile_id"])
            if pid_num is not None and seq is not None:
                seq_to_pid[seq] = int(pid_num)
        return [seq_to_pid[s] for s in wanted_seqs if s in seq_to_pid]
    return [int(r["pid"]) for r in running if r.get("pid") is not None]


@_bit_envelope
async def handle_windowbounds(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    bounds_type = str(body.get("type") or "box").strip().lower()
    if bounds_type not in ("box", "diagonal"):
        return bit_err(f"Invalid windowbounds type {bounds_type!r}; expected 'box' or 'diagonal'")
    mode = "cascade" if bounds_type == "diagonal" else "grid"
    seqlist = body.get("seqlist")
    if seqlist is not None and not isinstance(seqlist, list):
        return bit_err("Field 'seqlist' must be a list of sequence numbers")

    pids = _collect_target_pids(mgr, seqlist)
    res = await asyncio.to_thread(arrange_windows_by_pids, pids, mode=mode)
    return bit_ok(
        {
            **res,
            "type": bounds_type,
            "pids": pids,
            "seqlist": seqlist or [],
        }
    )


@_bit_envelope
async def handle_windowbounds_flexable(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    bounds_type = str(body.get("type") or "box").strip().lower()
    mode = "cascade" if bounds_type == "diagonal" else "grid"
    seqlist = body.get("seqlist")
    if seqlist is not None and not isinstance(seqlist, list):
        return bit_err("Field 'seqlist' must be a list of sequence numbers")

    pids = _collect_target_pids(mgr, seqlist)
    res = await asyncio.to_thread(arrange_windows_by_pids, pids, mode=mode)
    return bit_ok(
        {
            **res,
            "flexable": True,
            "type": bounds_type,
            "pids": pids,
        }
    )


@_bit_envelope
async def handle_cache_clear(request: web.Request) -> web.Response:
    mgr = ctx.get_manager(request.app)
    body = await _read_json_body(request)
    ids = body.get("ids")
    if ids is None and body.get("id"):
        ids = [body["id"]]
    if not isinstance(ids, list) or not ids:
        return bit_err("Field 'ids' must be a non-empty list")
    types = body.get("types")
    if types is not None and not isinstance(types, list):
        return bit_err("Field 'types' must be a list")

    cleared_types = [str(t) for t in types] if types else ["cache"]
    results: list[dict[str, Any]] = []
    for raw_id in ids:
        pid = str(raw_id).strip()
        if not pid:
            continue
        if mgr.get_running(pid):
            await mgr.stop(pid)
        results.append(mgr.store.clear_cache(pid, cleared_types))
    return bit_ok({"ids": [r["profile_id"] for r in results], "results": results})


# ---------------------------------------------------------------------------
# Port Mirror Management Endpoints (for Web Console AI & API Center)
# ---------------------------------------------------------------------------

async def handle_compat_status(request: web.Request) -> web.Response:
    mirror = get_port_mirror(request.app)
    return web.json_response(mirror.status())


async def handle_compat_toggle(request: web.Request) -> web.Response:
    mirror = get_port_mirror(request.app)
    try:
        body = await _read_json_body(request)
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc), **mirror.status()}, status=400)

    if not isinstance(body.get("enabled"), bool):
        return web.json_response(
            {"ok": False, "error": "'enabled' must be a boolean", **mirror.status()},
            status=400,
        )
    enabled = body["enabled"]
    port = body.get("port")
    host = body.get("host")
    try:
        if host is not None and (not isinstance(host, str) or not is_loopback_host(host)):
            raise ValueError("host must be a loopback address")
        if port is not None:
            port = _coerce_int(port, "port", max_value=65535)
        state = await mirror.toggle(enabled, port=port, host=host)
        return web.json_response({"ok": True, **state})
    except ValueError as exc:
        return web.json_response({"ok": False, "error": str(exc), **mirror.status()}, status=400)
    except OSError as exc:
        return web.json_response({"ok": False, "error": str(exc), **mirror.status()}, status=409)


# ---------------------------------------------------------------------------
# Plugin Route Registration Entry Point (fpbrowser.plugin_routes contract)
# ---------------------------------------------------------------------------

def register_routes(app: web.Application) -> None:
    """Mount all BitBrowser Local API routes and port-mirror controls onto *app*."""
    install_security_middleware(app)
    mirror = get_port_mirror(app)

    # Health (POST /health coexists cleanly with FPBrowser's GET /health)
    app.router.add_post("/health", handle_bit_health)
    app.router.add_post("/browser/health", handle_bit_health)
    app.router.add_get("/browser/health", handle_bit_health)

    # Browser CRUD & lifecycle
    app.router.add_post("/browser/update", handle_browser_upsert)
    app.router.add_post("/browser/add", handle_browser_upsert)
    app.router.add_post("/browser/modify", handle_browser_upsert)
    app.router.add_post("/browser/open", handle_browser_open)
    app.router.add_post("/browser/close", handle_browser_close)
    app.router.add_post("/browser/close/byseqs", handle_browser_close_byseqs)
    app.router.add_post("/browser/ClosingReset", handle_browser_closing_reset)
    app.router.add_post("/browser/closingreset", handle_browser_closing_reset)
    app.router.add_post("/browser/list", handle_browser_list)
    app.router.add_post("/browser/detail", handle_browser_detail)
    app.router.add_post("/browser/delete", handle_browser_delete)
    app.router.add_post("/browser/delete/ids", handle_browser_delete_ids)
    app.router.add_post("/browser/pids", handle_browser_pids)
    app.router.add_post("/browser/pids/all", handle_browser_pids_all)
    app.router.add_post("/browser/ports", handle_browser_ports)

    # Groups
    app.router.add_post("/group/list", handle_group_list)
    app.router.add_post("/group/add", handle_group_add)
    app.router.add_post("/group/edit", handle_group_edit)
    app.router.add_post("/group/del", handle_group_del)

    # Window arrangement & cache clear
    app.router.add_post("/windowbounds", handle_windowbounds)
    app.router.add_post("/windowbounds/flexable", handle_windowbounds_flexable)
    app.router.add_post("/cache/clear", handle_cache_clear)

    # Port mirror management endpoints
    app.router.add_get("/compat/bitbrowser/status", handle_compat_status)
    app.router.add_post("/compat/bitbrowser/toggle", handle_compat_toggle)

    async def _shutdown_mirror(_application: web.Application) -> None:
        if mirror.running:
            await mirror.stop()

    app.on_shutdown.append(_shutdown_mirror)
