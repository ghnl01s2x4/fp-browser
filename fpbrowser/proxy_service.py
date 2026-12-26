"""Proxy connectivity batch checker, conflict detector, and dynamic IP extractor.

Builds on top of :mod:`fpbrowser.geoip` and :mod:`fpbrowser.profiles` without
mutating existing store schemas:
- Strict proxy connectivity checks (``trust_env=False`` + end-to-end timeout).
- Concurrent batch proxy checking bounded by ``asyncio.Semaphore(concurrency)``
  (default 20) with automatic SQLite write-back to ``ProxyStore``.
- Duplicate proxy / egress-IP / Clash-node conflict detection across active and
  saved profiles.
- Dynamic Extracting-IP proxy resolver supporting plain-text (``ip:port``,
  ``ip:port:user:pass``, ``user:pass@ip:port``, ``scheme://...``) and JSON
  provider API templates.
"""

from __future__ import annotations

import asyncio
import inspect
import ipaddress
import json
import logging
import time
from typing import Any, Callable, Sequence
from urllib.parse import quote, unquote, urlparse, urlunparse

import httpx

from . import proxy_relay
from .geoip import resolve_geo_with_ip
from .logging_setup import sanitize_no_proxy_env
from .profiles import ProfileStore, ProxyItem, ProxyStore, parse_proxy_line

logger = logging.getLogger("fpbrowser.proxy_service")

DEFAULT_BATCH_CONCURRENCY = 20
VALID_PROXY_SCHEMES = {"http", "https", "socks5", "socks4"}


def normalize_proxy_url(proxy: str, *, default_type: str = "socks5") -> str:
    """Normalize a proxy URL to standard ``scheme://[user:pass@]host:port`` form."""
    raw = proxy.strip()
    if not raw:
        raise ValueError("Proxy URL must be non-empty")

    scheme_default = (default_type or "socks5").strip().lower()
    if scheme_default == "socks5h":
        scheme_default = "socks5"
    if scheme_default not in VALID_PROXY_SCHEMES:
        raise ValueError(f"Unsupported proxy type: {default_type!r}")

    if "://" not in raw:
        raw = f"{scheme_default}://{raw}"
    if raw.lower().startswith("socks5h://"):
        raw = "socks5://" + raw[len("socks5h://") :]

    parsed = urlparse(raw)
    scheme = (parsed.scheme or scheme_default).lower()
    if scheme == "socks5h":
        scheme = "socks5"
    if scheme not in VALID_PROXY_SCHEMES:
        raise ValueError(f"Unsupported proxy scheme: {scheme!r}")

    host = (parsed.hostname or "").strip()
    if not host:
        raise ValueError(f"Missing proxy host in {proxy!r}")
    port = parsed.port
    if port is None or not (1 <= int(port) <= 65535):
        raise ValueError(f"Invalid or missing proxy port in {proxy!r}")

    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    if parsed.username is not None or parsed.password is not None:
        enc_user = quote(unquote(parsed.username or ""), safe="")
        if parsed.password is not None and parsed.password != "":
            enc_pass = quote(unquote(parsed.password), safe="")
            userinfo = f"{enc_user}:{enc_pass}@"
        elif enc_user:
            userinfo = f"{enc_user}@"
        else:
            userinfo = ""
    else:
        userinfo = ""

    netloc = f"{userinfo}{host_fmt}:{int(port)}"
    return urlunparse((scheme, netloc, "", "", "", ""))


def _extract_host_port(proxy_url: str) -> str | None:
    raw = (proxy_url or "").strip()
    if not raw:
        return None
    if "://" not in raw:
        raw = f"http://{raw}"
    try:
        parsed = urlparse(raw)
        host = (parsed.hostname or "").strip().lower()
        port = parsed.port
        if not host or not port:
            return None
        host_fmt = f"[{host}]" if ":" in host else host
        return f"{host_fmt}:{int(port)}"
    except Exception:
        return None


def _is_valid_ip(val: str | None) -> bool:
    if not val:
        return False
    try:
        ipaddress.ip_address(val.strip())
        return True
    except ValueError:
        return False


# ---------------------------------------------------------------------------
# 1. Single & Concurrent Batch Proxy Connectivity Checker
# ---------------------------------------------------------------------------

def check_proxy_connectivity(proxy_url: str, timeout: float = 10.0) -> dict[str, Any]:
    """Probe proxy connectivity, latency, egress IP, timezone, and locale.

    Uses ``resolve_geo_with_ip(..., timeout=timeout, allow_host_fallback=False)``
    so host environment proxies are ignored (``trust_env=False``), timeout is
    honored strictly, and dead proxies are never falsely reported as online.
    """
    t0 = time.monotonic()
    try:
        tz, locale, exit_ip = resolve_geo_with_ip(
            proxy_url,
            timeout=float(timeout),
            allow_host_fallback=False,
        )
        latency = int((time.monotonic() - t0) * 1000)
        if not exit_ip:
            return {
                "ok": False,
                "latency_ms": latency,
                "exit_ip": None,
                "timezone": None,
                "locale": None,
                "error": "Unable to reach IP echo service through proxy",
            }
        return {
            "ok": True,
            "latency_ms": latency,
            "exit_ip": exit_ip,
            "timezone": tz,
            "locale": locale,
            "error": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "exit_ip": None,
            "timezone": None,
            "locale": None,
            "error": str(exc),
        }


async def async_check_proxy_connectivity(
    proxy_url: str,
    timeout: float = 10.0,
    *,
    dialer: str | None = None,
) -> dict[str, Any]:
    """Async proxy connectivity + exit-IP checker supporting local front-hop proxy chaining."""
    from .proxy_relay import ProxyRelay, Upstream

    t0 = time.monotonic()
    relay: ProxyRelay | None = None
    try:
        norm = normalize_proxy_url(proxy_url)
        upstream = Upstream.parse(norm)
        probe_warn = await upstream.probe(timeout=min(float(timeout), 4.0), dialer=dialer)
        if probe_warn:
            return {
                "ok": False,
                "latency_ms": int((time.monotonic() - t0) * 1000),
                "exit_ip": None,
                "timezone": None,
                "locale": None,
                "error": probe_warn,
            }
        probe_target = norm
        if upstream.user is not None or not upstream.is_loopback:
            relay = ProxyRelay(upstream, dialer=dialer)
            probe_target = await relay.start()
        rem_timeout = float(timeout) - (time.monotonic() - t0)
        if rem_timeout <= 0:
            raise TimeoutError("Proxy check timed out")
        async with asyncio.timeout(rem_timeout):
            tz, locale, exit_ip = await asyncio.to_thread(
                resolve_geo_with_ip,
                probe_target,
                timeout=rem_timeout,
                allow_host_fallback=False,
            )
        latency = int((time.monotonic() - t0) * 1000)
        if not exit_ip:
            return {
                "ok": False,
                "latency_ms": latency,
                "exit_ip": None,
                "timezone": None,
                "locale": None,
                "error": "Unable to reach IP echo service through proxy",
            }
        return {
            "ok": True,
            "latency_ms": latency,
            "exit_ip": exit_ip,
            "timezone": tz,
            "locale": locale,
            "error": None,
        }
    except Exception as exc:
        return {
            "ok": False,
            "latency_ms": int((time.monotonic() - t0) * 1000),
            "exit_ip": None,
            "timezone": None,
            "locale": None,
            "error": str(exc) or type(exc).__name__,
        }
    finally:
        if relay is not None:
            await relay.close()


async def check_proxies_batch(
    proxy_store: ProxyStore,
    proxy_ids: Sequence[str] | None = None,
    *,
    timeout: float = 10.0,
    concurrency: int = DEFAULT_BATCH_CONCURRENCY,
    checker: Callable[[str, float], Any] | None = None,
) -> dict[str, Any]:
    """Concurrently check proxies bounded by ``asyncio.Semaphore(concurrency)``.

    When ``proxy_ids`` is ``None`` or empty, all proxies in ``proxy_store`` are
    checked. Results are written back to ``ProxyStore`` via ``record_check``.
    """
    eff_timeout = max(0.1, float(timeout))
    eff_concurrency = max(1, int(concurrency))
    probe_fn = checker or async_check_proxy_connectivity

    targets: list[tuple[str, ProxyItem | None]] = []
    if proxy_ids:
        seen_ids: set[str] = set()
        for pid in proxy_ids:
            clean_id = str(pid).strip()
            if not clean_id or clean_id in seen_ids:
                continue
            seen_ids.add(clean_id)
            targets.append((clean_id, proxy_store.get(clean_id)))
    else:
        for item in proxy_store.list():
            targets.append((item.id, item))

    sem = asyncio.Semaphore(eff_concurrency)

    async def _probe_one(pid: str, item: ProxyItem | None) -> dict[str, Any]:
        if item is None:
            return {
                "proxy_id": pid,
                "name": "",
                "ok": False,
                "latency_ms": None,
                "exit_ip": None,
                "timezone": None,
                "locale": None,
                "last_checked_at": None,
                "error": f"Proxy {pid!r} not found",
            }
        async with sem:
            proxy_url = item.to_url()
            try:
                if inspect.iscoroutinefunction(probe_fn):
                    res = await probe_fn(proxy_url, eff_timeout)
                else:
                    res = await asyncio.to_thread(probe_fn, proxy_url, eff_timeout)
            except Exception as exc:
                res = {
                    "ok": False,
                    "latency_ms": None,
                    "exit_ip": None,
                    "timezone": None,
                    "locale": None,
                    "error": str(exc),
                }

        updated = await asyncio.to_thread(proxy_store.record_check, item.id, res)
        return {
            "proxy_id": item.id,
            "name": item.name,
            "ok": bool(res.get("ok")),
            "latency_ms": res.get("latency_ms"),
            "exit_ip": res.get("exit_ip"),
            "timezone": res.get("timezone"),
            "locale": res.get("locale"),
            "last_checked_at": updated.last_checked_at if updated else None,
            "error": res.get("error"),
        }

    results = await asyncio.gather(*(_probe_one(pid, item) for pid, item in targets))
    ok_count = sum(1 for r in results if r["ok"])
    fail_count = len(results) - ok_count
    return {
        "checked": len(results),
        "ok_count": ok_count,
        "fail_count": fail_count,
        "results": list(results),
    }


# ---------------------------------------------------------------------------
# 2. Duplicate Egress-IP / Proxy / Clash-Node Conflict Detector
# ---------------------------------------------------------------------------

def detect_proxy_conflicts(
    profile_store: ProfileStore,
    proxy_store: ProxyStore | None = None,
    *,
    running_profiles: Sequence[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Scan all non-deleted profiles for duplicate proxy, exit IP, or Clash node usage.

    Returns::

        {
            "conflicts": [
                {
                    "kind": "exit_ip" | "proxy" | "clash_node",
                    "value": "...",
                    "profile_ids": [...],
                    "profile_names": [...],
                }
            ]
        }
    """
    profiles = profile_store.list(include_deleted=False)
    proxy_by_id: dict[str, ProxyItem] = {}
    proxy_by_hostport: dict[str, ProxyItem] = {}
    if proxy_store is not None:
        for px in proxy_store.list():
            proxy_by_id[px.id] = px
            hp = _extract_host_port(px.to_url())
            if hp and hp not in proxy_by_hostport:
                proxy_by_hostport[hp] = px

    running_by_id: dict[str, dict[str, Any]] = {}
    if running_profiles:
        for info in running_profiles:
            pid = info.get("profile_id")
            if pid:
                running_by_id[str(pid)] = info

    # Map (kind, value) -> ordered list of (profile_id, profile_name)
    buckets: dict[tuple[str, str], list[tuple[str, str]]] = {}

    def _add(kind: str, value: str | None, prof_id: str, prof_name: str) -> None:
        val = (value or "").strip()
        if not val:
            return
        key = (kind, val)
        members = buckets.setdefault(key, [])
        if all(existing_id != prof_id for existing_id, _ in members):
            members.append((prof_id, prof_name))

    for prof in profiles:
        run_info = running_by_id.get(prof.id, {})

        # A. Fixed Clash node or active running Clash node
        clash_node = (prof.clash_node or "").strip() or str(run_info.get("clash_node") or "").strip()
        if clash_node:
            _add("clash_node", clash_node, prof.id, prof.name)

        # B. Saved proxy_id / static proxy host:port + exit IP
        linked_proxy: ProxyItem | None = None
        if prof.proxy_id:
            linked_proxy = proxy_by_id.get(prof.proxy_id)
            if linked_proxy is not None:
                hp = _extract_host_port(linked_proxy.to_url())
                _add("proxy", hp or f"proxy_id:{prof.proxy_id}", prof.id, prof.name)
                if _is_valid_ip(linked_proxy.last_exit_ip):
                    _add("exit_ip", linked_proxy.last_exit_ip, prof.id, prof.name)
            else:
                _add("proxy", f"proxy_id:{prof.proxy_id}", prof.id, prof.name)
        elif prof.proxy:
            hp = _extract_host_port(prof.proxy)
            if hp:
                _add("proxy", hp, prof.id, prof.name)
                matched_px = proxy_by_hostport.get(hp)
                if matched_px and _is_valid_ip(matched_px.last_exit_ip):
                    _add("exit_ip", matched_px.last_exit_ip, prof.id, prof.name)

        # C. Runtime active exit IP (from running browser WebRTC/GeoIP alignment)
        run_ip = str(run_info.get("webrtc_ip") or "").strip()
        if _is_valid_ip(run_ip):
            _add("exit_ip", run_ip, prof.id, prof.name)

    conflicts: list[dict[str, Any]] = []
    for (kind, value) in sorted(buckets.keys()):
        members = buckets[(kind, value)]
        if len(members) >= 2:
            conflicts.append({
                "kind": kind,
                "value": value,
                "profile_ids": [pid for pid, _ in members],
                "profile_names": [pname for _, pname in members],
            })

    return {"conflicts": conflicts}


# ---------------------------------------------------------------------------
# 3. Dynamic Extracting-IP Proxy Resolver
# ---------------------------------------------------------------------------

def _parse_json_proxy_object(obj: Any, default_type: str) -> dict[str, Any] | None:
    if isinstance(obj, str):
        return _parse_single_proxy_candidate(obj, default_type)
    if isinstance(obj, list):
        for elem in obj:
            parsed = _parse_json_proxy_object(elem, default_type)
            if parsed is not None:
                return parsed
        return None
    if isinstance(obj, dict):
        # Direct string proxy field
        for key in ("proxy", "proxy_url", "url", "addr", "address"):
            val = obj.get(key)
            if isinstance(val, str) and val.strip():
                parsed = _parse_single_proxy_candidate(val, default_type)
                if parsed is not None:
                    return parsed

        # Structured host/ip + port fields
        host = obj.get("ip") or obj.get("host") or obj.get("server")
        port = obj.get("port")
        if host and port is not None:
            try:
                port_int = int(port)
            except (TypeError, ValueError):
                port_int = 0
            if 1 <= port_int <= 65535:
                ptype = str(
                    obj.get("proxy_type") or obj.get("type") or obj.get("protocol") or default_type
                ).strip().lower()
                if ptype == "socks5h":
                    ptype = "socks5"
                if ptype not in VALID_PROXY_SCHEMES:
                    ptype = default_type
                username = str(obj.get("username") or obj.get("user") or "")
                password = str(obj.get("password") or obj.get("pass") or obj.get("pwd") or "")
                host_str = str(host).strip()
                host_fmt = f"[{host_str}]" if ":" in host_str and not host_str.startswith("[") else host_str
                if username:
                    u = quote(username, safe="")
                    p = quote(password, safe="")
                    auth = f"{u}:{p}@" if password else f"{u}@"
                else:
                    auth = ""
                proxy_url = normalize_proxy_url(f"{ptype}://{auth}{host_fmt}:{port_int}", default_type=default_type)
                return {
                    "proxy_url": proxy_url,
                    "proxy_type": ptype,
                    "host": host_str,
                    "port": port_int,
                    "username": username,
                    "password": password,
                    "raw": json.dumps(obj, ensure_ascii=False),
                }

        # Nested container fields commonly used by proxy APIs
        for key in ("data", "list", "proxies", "result", "results", "items"):
            if key in obj:
                parsed = _parse_json_proxy_object(obj[key], default_type)
                if parsed is not None:
                    return parsed
    return None


def _parse_single_proxy_candidate(line: str, default_type: str) -> dict[str, Any] | None:
    s = line.strip()
    if not s or s.startswith("#"):
        return None
    if " #" in s:
        s = s.split(" #", 1)[0].strip()

    parsed: dict[str, Any] | None = None
    # Handle `host:port:user:pass` explicitly before `@`-splitting so passwords
    # containing `@` or `:` (e.g. `1.2.3.4:8080:alice:p@ss!`) parse reliably.
    if "://" not in s and not s.startswith("["):
        parts4 = s.split(":", 3)
        if len(parts4) == 4 and parts4[0] and parts4[1].isdigit() and "@" not in parts4[0]:
            parsed = {
                "proxy_type": default_type,
                "host": parts4[0].strip(),
                "port": int(parts4[1]),
                "username": parts4[2],
                "password": parts4[3],
            }

    if parsed is None:
        try:
            parsed = parse_proxy_line(s, default_type=default_type)
        except (ValueError, TypeError):
            return None
    if not parsed:
        return None
    host = str(parsed.get("host") or "").strip()
    try:
        port = int(parsed.get("port", 0))
    except (TypeError, ValueError):
        return None
    if not host or not (1 <= port <= 65535):
        return None

    ptype = str(parsed.get("proxy_type") or default_type).strip().lower()
    if ptype == "socks5h":
        ptype = "socks5"
    if ptype not in VALID_PROXY_SCHEMES:
        return None

    username = str(parsed.get("username") or "")
    password = str(parsed.get("password") or "")
    host_fmt = f"[{host}]" if ":" in host and not host.startswith("[") else host
    if username:
        u = quote(username, safe="")
        p = quote(password, safe="")
        auth = f"{u}:{p}@" if password else f"{u}@"
    else:
        auth = ""
    proxy_url = normalize_proxy_url(f"{ptype}://{auth}{host_fmt}:{port}", default_type=default_type)
    return {
        "proxy_url": proxy_url,
        "proxy_type": ptype,
        "host": host,
        "port": port,
        "username": username,
        "password": password,
        "raw": s,
    }


def parse_extracted_proxy(payload: str, *, default_type: str = "socks5") -> dict[str, Any]:
    """Parse the first valid proxy from a dynamic extraction API response.

    Supports plain-text lines (``ip:port``, ``ip:port:user:pass``,
    ``user:pass@ip:port``, ``socks5://...``, ``http://...``) and JSON payloads.
    """
    scheme_default = (default_type or "socks5").strip().lower()
    if scheme_default == "socks5h":
        scheme_default = "socks5"
    if scheme_default not in VALID_PROXY_SCHEMES:
        raise ValueError(f"Unsupported default_type: {default_type!r}")

    text = (payload or "").strip()
    if not text:
        raise ValueError("Dynamic proxy extraction API returned an empty response")

    # 1. Try JSON payload if it looks like JSON
    if text[0] in ("{", "["):
        try:
            obj = json.loads(text)
            parsed_json = _parse_json_proxy_object(obj, scheme_default)
            if parsed_json is not None:
                return parsed_json
        except json.JSONDecodeError:
            pass

    # 2. Scan plain-text lines and parse the first valid proxy line
    for line in text.splitlines():
        parsed = _parse_single_proxy_candidate(line, scheme_default)
        if parsed is not None:
            return parsed

    snippet = text[:160].replace("\n", " ")
    raise ValueError(f"Could not parse a valid proxy from extraction response: {snippet!r}")


def _render_extract_url(extract_url: str, template_vars: dict[str, Any] | None) -> str:
    url = (extract_url or "").strip()
    if not url:
        raise ValueError("extract_url is required")
    if template_vars:
        safe_vars = {k: quote(str(v), safe="") for k, v in template_vars.items() if v is not None}
        try:
            url = url.format_map(_DefaultFormatDict(safe_vars))
        except Exception as exc:
            raise ValueError(f"Invalid extract_url template: {exc}") from exc

    parsed = urlparse(url)
    if parsed.scheme.lower() not in ("http", "https") or not parsed.netloc:
        raise ValueError(f"extract_url must be a valid http(s) URL, got {url!r}")
    return url


class _DefaultFormatDict(dict):
    def __missing__(self, key: str) -> str:
        return "{" + key + "}"


def extract_dynamic_proxy(
    extract_url: str,
    *,
    default_type: str = "socks5",
    timeout: float = 10.0,
    template_vars: dict[str, Any] | None = None,
    trust_env: bool = False,
) -> dict[str, Any]:
    """Fetch a fresh proxy from a dynamic IP extraction API endpoint."""
    final_url = _render_extract_url(extract_url, template_vars)
    eff_timeout = max(0.1, float(timeout))
    sanitize_no_proxy_env()

    with httpx.Client(
        trust_env=trust_env,
        follow_redirects=True,
        timeout=httpx.Timeout(eff_timeout),
    ) as client:
        resp = client.get(final_url)
        resp.raise_for_status()
        body = resp.text

    parsed = parse_extracted_proxy(body, default_type=default_type)
    parsed["extract_url"] = final_url
    return parsed


async def async_extract_dynamic_proxy(
    extract_url: str,
    *,
    default_type: str = "socks5",
    timeout: float = 10.0,
    template_vars: dict[str, Any] | None = None,
    trust_env: bool = False,
) -> dict[str, Any]:
    """Async wrapper around :func:`extract_dynamic_proxy`."""
    return await asyncio.to_thread(
        extract_dynamic_proxy,
        extract_url,
        default_type=default_type,
        timeout=timeout,
        template_vars=template_vars,
        trust_env=trust_env,
    )


# ---------------------------------------------------------------------------
# 4. IP Purity / Anti-Bot Risk Scoring & Clean Residential Proxy Optimizer
# ---------------------------------------------------------------------------

def _query_ip_purity_batch(ips: list[str], timeout: float = 10.0) -> dict[str, dict[str, Any]]:
    """Query public IP ISP/Proxy/Hosting classification in batches of up to 100 IPs."""
    sanitize_no_proxy_env()
    unique_ips = list(dict.fromkeys(ip.strip() for ip in ips if _is_valid_ip(ip)))
    if not unique_ips or timeout <= 0:
        return {}
    out: dict[str, dict[str, Any]] = {}
    url = "http://ip-api.com/batch?fields=status,query,country,isp,org,as,hosting,proxy,mobile"

    def query(chunk: list[str], proxy: str | None = None) -> list:
        kwargs = {"proxy": proxy} if proxy else {}
        with httpx.Client(trust_env=False, timeout=min(5.0, timeout), **kwargs) as client:
            resp = client.post(url, json=chunk)
            resp.raise_for_status()
            rows = resp.json()
        if not isinstance(rows, list):
            raise ValueError("Expected IP classification list")
        return rows

    for idx in range(0, len(unique_ips), 100):
        chunk = unique_ips[idx : idx + 100]
        try:
            try:
                rows = query(chunk)
            except (httpx.TransportError, OSError):
                front, _ = proxy_relay.resolve_front_dialer("ip-api.com")
                if not front or front.scheme not in ("http", "https"):
                    raise
                rows = query(chunk, front.raw_url)
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ValueError) as exc:
            logger.warning("IP classification batch %d failed (%s)", idx // 100 + 1, type(exc).__name__)
            continue
        for row in rows:
            if isinstance(row, dict) and row.get("query") in chunk:
                out[row["query"]] = row
    return out


async def check_proxies_purity(
    proxy_store: ProxyStore,
    settings_store: Any | None = None,
    *,
    timeout: float = 10.0,
    ip_lookup_fn: Callable[[list[str], float], dict[str, dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Evaluate anti-bot IP purity (clean residential ISP vs flagged proxy/datacenter)."""
    proxies = proxy_store.list()
    target_ips: list[str] = []
    for px in proxies:
        cand = px.last_exit_ip or px.host
        if _is_valid_ip(cand):
            target_ips.append(cand)

    lookup = ip_lookup_fn or _query_ip_purity_batch
    ip_meta = await asyncio.to_thread(lookup, target_ips, timeout)

    purity_map: dict[str, dict[str, Any]] = {}
    counts = {"clean_isp": 0, "flagged_proxy": 0, "datacenter": 0, "dead": 0, "unknown": 0}
    for px in proxies:
        ip_key = px.last_exit_ip or px.host
        meta = ip_meta.get(ip_key, {})
        if px.last_check_ok is False:
            tier = "dead"
        elif not meta or meta.get("status") == "fail":
            tier = "unknown"
        elif bool(meta.get("hosting")):
            tier = "datacenter"
        elif bool(meta.get("proxy")):
            tier = "flagged_proxy"
        else:
            tier = "clean_isp"
        counts[tier] = counts.get(tier, 0) + 1
        purity_map[px.id] = {
            "tier": tier,
            "ip": ip_key,
            "country": str(meta.get("country") or ""),
            "isp": str(meta.get("isp") or ""),
            "proxy": bool(meta.get("proxy")),
            "hosting": bool(meta.get("hosting")),
            "mobile": bool(meta.get("mobile")),
        }

    if settings_store is not None and hasattr(settings_store, "set"):
        await asyncio.to_thread(settings_store.set, "proxy_purity_map", purity_map)

    return {
        "total": len(proxies),
        "counts": counts,
        "purity_map": purity_map,
    }


def _profile_has_business_identity(p: Any) -> bool:
    if (getattr(p, "account_user", "") or "").strip():
        return True
    if (getattr(p, "site_url", "") or "").strip():
        return True
    if getattr(p, "startup_urls", None):
        return True
    notes = (getattr(p, "notes", "") or "").strip()
    if "http://" in notes.lower() or "https://" in notes.lower():
        return True
    return False


def optimize_clean_proxies(
    profile_store: ProfileStore,
    proxy_store: ProxyStore,
    purity_map: dict[str, dict[str, Any]],
    *,
    running_ids: set[str] | None = None,
    rotate_seed: bool = True,
    clear_cookies: bool = True,
) -> dict[str, Any]:
    """Swap flagged/dead proxies on business accounts with spare clean-ISP proxies."""
    active_running = running_ids or set()
    all_profiles = sorted(profile_store.list(), key=lambda x: (x.seq_no or 999999, x.id))
    px_by_id = {px.id: px for px in proxy_store.list()}

    # 1. Identify business profiles needing a clean ISP proxy
    needs_clean: list[Any] = []
    used_proxy_ids: set[str] = set()
    donor_profiles_by_px: dict[str, Any] = {}

    for p in all_profiles:
        if p.proxy_id:
            used_proxy_ids.add(p.proxy_id)
        if p.id in active_running:
            continue
        is_biz = _profile_has_business_identity(p)
        tier = purity_map.get(p.proxy_id or "", {}).get("tier", "unknown")
        px_obj = px_by_id.get(p.proxy_id or "")
        is_bad = (not px_obj) or (px_obj.last_check_ok is False) or (tier in ("flagged_proxy", "datacenter", "dead"))
        if is_biz and is_bad:
            needs_clean.append(p)
        elif (not is_biz) and p.proxy_id and tier == "clean_isp" and px_obj and px_obj.last_check_ok is not False:
            donor_profiles_by_px[p.proxy_id] = p

    # 2. Collect spare clean_isp proxies: completely unassigned first, then placeholder profiles
    spare_clean_px: list[str] = []
    for px in proxy_store.list():
        if px.id not in used_proxy_ids and purity_map.get(px.id, {}).get("tier") == "clean_isp" and px.last_check_ok is not False:
            spare_clean_px.append(px.id)
    for px_id in donor_profiles_by_px:
        if px_id not in spare_clean_px:
            spare_clean_px.append(px_id)

    swapped: list[dict[str, Any]] = []
    for prof, new_px_id in zip(needs_clean, spare_clean_px):
        old_px_id = prof.proxy_id
        donor = donor_profiles_by_px.get(new_px_id)
        if donor is not None:
            # Swap proxy_id with placeholder donor so 1-to-1 proxy mapping stays intact
            profile_store.update(donor.id, proxy_id=old_px_id)
        update_fields: dict[str, Any] = {"proxy_id": new_px_id, "webrtc_ip": None}
        if getattr(prof, "geoip", True):
            update_fields["timezone"] = None
            update_fields["locale"] = None
        profile_store.update(prof.id, **update_fields)
        if rotate_seed:
            profile_store.rotate_seed(prof.id)
        if clear_cookies:
            try:
                profile_store.clear_cache(prof.id, ["cookies", "local_storage", "indexeddb", "cache"])
            except Exception:
                pass
        new_meta = purity_map.get(new_px_id, {})
        swapped.append({
            "profile_id": prof.id,
            "profile_name": prof.name,
            "old_proxy_id": old_px_id,
            "new_proxy_id": new_px_id,
            "new_ip": new_meta.get("ip"),
            "country": new_meta.get("country"),
            "isp": new_meta.get("isp"),
        })

    return {
        "needed_count": len(needs_clean),
        "swapped_count": len(swapped),
        "remaining_unfixed": max(0, len(needs_clean) - len(swapped)),
        "swapped": swapped,
    }
