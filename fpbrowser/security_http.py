"""HTTP loopback CSRF & cross-site probe protection middleware for aiohttp.

Defends the local REST API (default ``127.0.0.1:9322``) and BitBrowser
compatibility port (default ``127.0.0.1:54345``) against drive-by cross-site
JavaScript probes (e.g. malicious public web pages calling
``fetch("http://127.0.0.1:54345/browser/open")``) while permitting:
- Non-browser automation clients that omit ``Origin`` (Python SDK, Playwright,
  Selenium, Puppeteer, YingDao RPA, curl, MCP).
- Local Web Console / WebView2 and browser DevTools origins on loopback hosts
  (``127.0.0.1``, ``localhost``, ``[::1]``, ``devtools://``,
  ``chrome-devtools://``).
"""

from __future__ import annotations

import ipaddress
import logging
from typing import Awaitable, Callable
from urllib.parse import urlparse

from aiohttp import web

logger = logging.getLogger("fpbrowser.security_http")

TRUSTED_SCHEMES = frozenset({"devtools", "chrome-devtools"})
HTTP_SCHEMES = frozenset({"http", "https"})

Handler = Callable[[web.Request], Awaitable[web.StreamResponse]]


def is_loopback_host(hostname: str | None) -> bool:
    """Return True if *hostname* refers to a local loopback address."""
    if not hostname:
        return False
    h = hostname.strip()
    if not h:
        return False
    # Strip IPv6 brackets and trailing DNS dot
    if h.startswith("[") and h.endswith("]"):
        h = h[1:-1]
    h = h.rstrip(".").lower()
    if not h:
        return False
    if h == "localhost":
        return True
    try:
        return ipaddress.ip_address(h).is_loopback
    except ValueError:
        return False


def is_cross_site_fetch(sec_fetch_site: str | None) -> bool:
    """Return True when ``Sec-Fetch-Site`` explicitly marks a cross-site request."""
    if sec_fetch_site is None:
        return False
    return sec_fetch_site.strip().lower() == "cross-site"


def is_trusted_origin(origin: str | None) -> bool:
    """Validate an HTTP ``Origin`` header for loopback-only local APIs.

    - ``None`` (header absent) -> allowed (non-browser CLI/SDK/RPA clients).
    - ``""`` or ``"null"`` -> rejected (sandboxed iframes / ``file://`` / opaque origins).
    - ``devtools://...`` or ``chrome-devtools://...`` -> allowed.
    - ``http://`` or ``https://`` -> allowed only when the host is loopback and
      no embedded userinfo (``user:pass@``) is present.
    """
    if origin is None:
        return True
    raw = origin.strip()
    if not raw or raw.lower() == "null":
        return False
    try:
        parsed = urlparse(raw)
    except ValueError:
        return False

    scheme = (parsed.scheme or "").lower()
    if scheme in TRUSTED_SCHEMES:
        return True
    if scheme not in HTTP_SCHEMES:
        return False
    if parsed.username is not None or parsed.password is not None:
        return False
    return is_loopback_host(parsed.hostname)


def evaluate_request_origin(request: web.Request) -> tuple[bool, str | None]:
    """Check whether *request* passes loopback cross-site guards.

    Returns ``(allowed, rejection_reason)``.
    """
    sec_fetch_site = request.headers.get("Sec-Fetch-Site")
    if is_cross_site_fetch(sec_fetch_site):
        return (
            False,
            f"Forbidden: cross-site browser request blocked (Sec-Fetch-Site: {sec_fetch_site})",
        )

    origin = request.headers.get("Origin")
    if origin is not None and not is_trusted_origin(origin):
        return (
            False,
            f"Forbidden: non-loopback Origin header rejected ({origin})",
        )

    return True, None


@web.middleware
async def loopback_csrf_middleware(
    request: web.Request,
    handler: Handler,
) -> web.StreamResponse:
    """aiohttp middleware rejecting cross-site browser probes to local APIs.

    Blocks any request carrying ``Sec-Fetch-Site: cross-site`` or a
    non-loopback/opaque ``Origin`` header with HTTP 403 Forbidden.
    """
    allowed, reason = evaluate_request_origin(request)
    if not allowed:
        msg = reason or "Forbidden: cross-site request rejected"
        logger.warning(
            "Blocked cross-site local API probe: %s %s (Origin=%r, Sec-Fetch-Site=%r)",
            request.method,
            request.path,
            request.headers.get("Origin"),
            request.headers.get("Sec-Fetch-Site"),
        )
        return web.json_response(
            {"error": msg, "success": False, "msg": msg},
            status=403,
        )
    return await handler(request)


def install_security_middleware(app: web.Application) -> None:
    """Ensure ``loopback_csrf_middleware`` is installed at the front of *app*'s middleware chain."""
    if loopback_csrf_middleware not in app.middlewares:
        app.middlewares.insert(0, loopback_csrf_middleware)
