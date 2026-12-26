"""Clash / Mihomo subscription manager & multi-listener per-profile proxy router.

Architecture:
- Parses Clash YAML subscriptions (URL or local file/content) AND Base64 URI lists
  (ss://, ssr://, vmess://, vless://, trojan://, hysteria2://, tuic://, socks5://, http://).
- Runs ONE isolated Mihomo (Clash.Meta) subprocess using `listeners:` (`type: mixed`)
  so every browser profile gets its own dedicated `127.0.0.1:<port>` pointing to a
  specific Clash node — true concurrent multi-node isolation without touching the
  host OS proxy or colliding with any user Clash GUI.
- Supports hot-reloading listeners via Mihomo's authenticated loopback REST API
  (`PUT /configs?force=true`) so adding/stopping one profile never drops others.
"""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import secrets
import signal
import socket
import ssl
import subprocess
import sys
import threading
import time
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, quote, unquote, urlparse

import aiohttp
import httpx
import yaml

from . import proxy_relay
from .child_process import GROUP_FLAGS
from .config import BASE_CLASH_PORT, CLASH_CTRL_PORT_BASE, get_clash_dir, get_mihomo_path
from .logging_setup import sanitize_no_proxy_env

logger = logging.getLogger("fpbrowser.clash")

SAFE_SUB_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,47}$")

# Airport metadata dummy node names to skip during automatic node selection
INFO_NODE_RE = re.compile(
    r"(剩余流量|套餐到期|距离下次重置|过期时间|官网|更新订阅|失联|联系|频道|通知|Traffic|Expire|Reset|Website)",
    re.I,
)

DEFAULT_TEST_URL = "https://www.gstatic.com/generate_204"
SUB_USER_AGENT = "clash.meta/1.19.35 (clash-verge/v2.0.0; Mihomo)"


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _safe_b64decode(raw: str) -> str:
    s = "".join(raw.split()).replace("-", "+").replace("_", "/")
    pad = (-len(s)) % 4
    if pad:
        s += "=" * pad
    return base64.b64decode(s, validate=True).decode("utf-8-sig")


# ---------------------------------------------------------------------------
# Subscription Parser (Clash YAML + Base64 URI list fallback)
# ---------------------------------------------------------------------------

def _clean_node(value: Any) -> dict[str, Any] | None:
    """Use the same checks for fresh imports and previously persisted nodes."""
    if not isinstance(value, dict):
        return None
    node = {k: v for k, v in value.items() if isinstance(k, str)}
    for field in ("name", "type", "server"):
        if not isinstance(node.get(field), str) or not node[field].strip():
            return None
        node[field] = node[field].strip()
    if node["name"] in {"DIRECT", "REJECT", "GLOBAL"}:
        return None
    if "port" in node:
        port = node["port"]
        if type(port) not in (str, int) or not re.fullmatch(r"[0-9]{1,5}", str(port).strip()):
            return None
        node["port"] = int(port)
        if not 1 <= node["port"] <= 65535:
            return None
    elif node["type"] in {"ss", "ssr", "vmess", "vless", "trojan", "hysteria2", "tuic", "socks5", "http"}:
        return None
    return node


def _transport(proxy: dict[str, Any], net: str, options: dict[str, Any]) -> None:
    net = (net or "tcp").lower()
    if net in ("tcp", "raw"):
        return
    if net in ("ws", "httpupgrade", "http-upgrade"):
        proxy["network"] = "ws"
        ws: dict[str, Any] = {"path": options.get("path") or "/"}
        if options.get("host"):
            ws["headers"] = {"Host": options["host"]}
        if net != "ws":
            ws["v2ray-http-upgrade"] = True
        proxy["ws-opts"] = ws
    else:
        proxy["network"] = net
        if net == "grpc":
            service = options.get("serviceName") or options.get("path") or ""
            proxy["grpc-opts"] = {"grpc-service-name": service}


def _parse_ss(line: str) -> dict[str, Any]:
    raw, _, fragment = line[5:].partition("#")
    raw, _, query = raw.partition("?")
    if "@" not in raw:
        raw = _safe_b64decode(unquote(raw))
        credentials, hostport = raw.rsplit("@", 1)
    else:
        credentials, hostport = raw.rsplit("@", 1)
        credentials = unquote(credentials)
        if ":" not in credentials:
            credentials = _safe_b64decode(credentials)
    cipher, password = credentials.split(":", 1)
    endpoint = urlparse("//" + hostport)
    proxy = {
        "name": unquote(fragment) or f"ss-{endpoint.hostname}:{endpoint.port}",
        "type": "ss", "server": endpoint.hostname, "port": endpoint.port,
        "cipher": cipher, "password": password, "udp": True,
    }
    plugin = parse_qs(query).get("plugin", [""])[0]
    if plugin:
        kind, *params = plugin.split(";")
        opts = {}
        for param in params:
            key, sep, value = param.partition("=")
            if key:
                opts[key] = value if sep else True
        if kind in ("obfs-local", "simple-obfs", "obfs"):
            kind = "obfs"
            for src, dst in (("obfs", "mode"), ("obfs-host", "host")):
                if src in opts:
                    opts[dst] = opts.pop(src)
        proxy.update({"plugin": kind, "plugin-opts": opts})
    return proxy


def _parse_ssr(line: str) -> dict[str, Any]:
    raw, _, query = _safe_b64decode(line[6:].split("#", 1)[0]).partition("?")
    host, port, protocol, cipher, obfs, password = raw.removesuffix("/").rsplit(":", 5)
    proxy = {
        "name": f"ssr-{host}:{port}", "type": "ssr", "server": host.strip("[]"),
        "port": port, "protocol": protocol, "cipher": cipher, "obfs": obfs,
        "password": _safe_b64decode(password), "udp": True,
    }
    qs = parse_qs(query)
    for src, dst in (("remarks", "name"), ("obfsparam", "obfs-param"), ("protoparam", "protocol-param")):
        if src in qs:
            proxy[dst] = _safe_b64decode(qs[src][0])
    return proxy


def _parse_uri_line(line: str) -> dict[str, Any] | None:
    """Convert share URIs without including credentials or parser input in errors."""
    line = line.strip()
    scheme, sep, rest = line.partition("://")
    if not sep:
        return None
    scheme = scheme.lower()
    try:
        if scheme == "ss":
            return _clean_node(_parse_ss(line))
        if scheme == "ssr":
            return _clean_node(_parse_ssr(line))
        if scheme == "vmess":
            cfg = json.loads(_safe_b64decode(rest.split("#", 1)[0]))
            if not isinstance(cfg, dict):
                return None
            proxy: dict[str, Any] = {
                "name": cfg.get("ps") or f"vmess-{cfg['add']}:{cfg['port']}",
                "type": "vmess", "server": cfg["add"], "port": cfg["port"],
                "uuid": cfg["id"], "alterId": int(cfg.get("aid") or 0),
                "cipher": cfg.get("scy") or "auto", "udp": True,
            }
            if str(cfg.get("tls", "")).lower() in ("tls", "1", "true"):
                proxy["tls"] = True
                if cfg.get("sni"):
                    proxy["servername"] = cfg["sni"]
            _transport(proxy, cfg.get("net"), cfg)
            return _clean_node(proxy)

        kind = {"hy2": "hysteria2", "socks": "socks5", "https": "http"}.get(scheme, scheme)
        if kind not in {"vless", "trojan", "hysteria2", "tuic", "socks5", "http"}:
            return None
        p = urlparse(line)
        qs = {k: v[0] for k, v in parse_qs(p.query).items()}
        default_port = {"socks5": 1080, "socks": 1080, "http": 8080}.get(scheme, 443)
        # Hysteria 2 clients also export the port list in the URI authority.
        port_list = p.netloc.rsplit("@", 1)[-1].rpartition(":")[2]
        if kind == "hysteria2" and re.fullmatch(r"\d+(?:[,-]\d+)+", port_list):
            qs.setdefault("ports", port_list)
            port = int(re.split("[,-]", port_list, 1)[0])
        else:
            port = p.port if p.port is not None else default_port
        proxy = {
            "name": unquote(p.fragment) or f"{scheme}-{p.hostname}:{port}",
            "type": kind, "server": p.hostname, "port": port, "udp": True,
        }
        user = unquote(p.username or "")
        if kind in ("http", "socks5"):
            if user:
                proxy["username"] = user
            if p.password:
                proxy["password"] = unquote(p.password)
            if scheme == "https":
                proxy["tls"] = True
            return _clean_node(proxy)
        if not user:
            return None
        if qs.get("sni"):
            proxy["servername" if kind == "vless" else "sni"] = qs["sni"]
        if qs.get("alpn"):
            proxy["alpn"] = qs["alpn"].split(",")
        if kind in ("trojan", "hysteria2") and any(
            qs.get(k, "").lower() in ("1", "true") for k in ("insecure", "allowInsecure")
        ):
            proxy["skip-cert-verify"] = True
        if kind in ("vless", "trojan"):
            _transport(proxy, qs.get("type", "tcp"), qs)
            if qs.get("fp"):
                proxy["client-fingerprint"] = qs["fp"]
        if kind == "vless":
            proxy["uuid"] = user
            if qs.get("flow"):
                proxy["flow"] = qs["flow"]
            if qs.get("security") in ("tls", "reality"):
                proxy["tls"] = True
            if qs.get("security") == "reality":
                proxy["reality-opts"] = {
                    dst: qs[src] for src, dst in (("pbk", "public-key"), ("sid", "short-id")) if src in qs
                }
        elif kind == "tuic":
            if p.password is None:
                proxy["token"] = user
            else:
                proxy.update(uuid=user, password=unquote(p.password))
            for option in ("congestion-controller", "udp-relay-mode"):
                value = qs.get(option) or qs.get(option.replace("-", "_"))
                if option == "congestion-controller":
                    value = value or qs.get("congestion_control")
                if value:
                    proxy[option] = value
        else:
            proxy["password"] = unquote(p.netloc.rsplit("@", 1)[0])
            if kind == "hysteria2":
                for key in ("obfs", "obfs-password"):
                    if qs.get(key):
                        proxy[key] = qs[key]
                ports = qs.get("mport") or qs.get("ports")
                if ports:
                    proxy["ports"] = ports
        return _clean_node(proxy)
    except (ValueError, KeyError, TypeError, AttributeError, OverflowError):
        logger.debug("Skipped malformed proxy URI")
        return None


def parse_clash_content(raw_text: str) -> list[dict[str, Any]]:
    """Decode at most one subscription envelope, then parse YAML or URI lines."""
    text = raw_text.strip().lstrip("\ufeff").strip()
    if not text:
        return []
    if re.fullmatch(r"[A-Za-z0-9+/=_\s-]+", text):
        try:
            text = _safe_b64decode(text).strip()
        except ValueError:
            pass
    try:
        doc = yaml.safe_load(text)
    except (yaml.YAMLError, ValueError):
        doc = None
    if isinstance(doc, dict):
        doc = doc.get("proxies")
    if isinstance(doc, list):
        return [node for p in doc if (node := _clean_node(p)) is not None]
    return [node for line in text.splitlines() if (node := _parse_uri_line(line)) is not None]


# ---------------------------------------------------------------------------
# Subscription Store (persisted in data/clash/subscriptions.json)
# ---------------------------------------------------------------------------

_fetching_subscription = ContextVar("fetching_subscription", default=False)


def _public_http_record(_record: logging.LogRecord) -> bool:
    return not _fetching_subscription.get()


@contextmanager
def _private_http_logs():
    """HTTPX logs complete URLs at INFO; httpcore can also log redirect headers."""
    # addFilter deduplicates the same callable. Concurrent fetches must not
    # remove each other's filters or silence unrelated requests.
    for name in (
        "httpx", "httpcore.http11", "httpcore.http2", "httpcore.connection",
        "httpcore.proxy", "httpcore.socks",
    ):
        logging.getLogger(name).addFilter(_public_http_record)
    token = _fetching_subscription.set(True)
    try:
        yield
    finally:
        _fetching_subscription.reset(token)


def _certificate_error(exc: BaseException) -> bool:
    while exc:
        if isinstance(exc, ssl.SSLCertVerificationError) or any(
            marker in str(exc).lower() for marker in (
                "certificate verify failed", "certificate_verify_failed", "hostname mismatch",
                "self-signed certificate", "ip address mismatch",
            )
        ):
            return True
        exc = exc.__cause__
    return False


def _subscription_get(url: str, proxy: str | None) -> httpx.Response:
    kwargs: dict[str, Any] = {
        "headers": {"User-Agent": SUB_USER_AGENT, "Accept": "*/*"},
        "timeout": 15.0, "trust_env": False, "follow_redirects": True,
    }
    if proxy:
        kwargs["proxy"] = proxy

    def get(verify: bool | ssl.SSLContext) -> httpx.Response:
        try:
            return httpx.get(url, verify=verify, **kwargs)
        except ssl.SSLError:
            raise
        except (ValueError, httpx.InvalidURL):
            raise ValueError("Invalid subscription or fetch proxy URL") from None

    with _private_http_logs():
        try:
            return get(True)
        except (ssl.SSLError, httpx.ConnectError) as exc:
            if not _certificate_error(exc):
                raise
            # Private panels may use an operator-trusted CA/self-signed leaf.
            # Keep hostname/IP verification enabled before sending the token.
            ca_file = os.getenv("FPBROWSER_SUBSCRIPTION_CA_FILE")
            if not ca_file:
                raise ValueError(
                    "Subscription TLS certificate verification failed. Check the server name "
                    "or set FPBROWSER_SUBSCRIPTION_CA_FILE to a trusted PEM file."
                ) from None
            try:
                context = ssl.create_default_context(cafile=ca_file)
            except (OSError, ValueError):
                raise ValueError("Cannot load FPBROWSER_SUBSCRIPTION_CA_FILE") from None
            return get(context)


class SubscriptionStore:
    def __init__(self, clash_dir: Path | None = None):
        self._dir = clash_dir or get_clash_dir()
        self._dir.mkdir(parents=True, exist_ok=True)
        self._file = self._dir / "subscriptions.json"
        self._lock = threading.RLock()

    def _load(self) -> dict[str, dict[str, Any]]:
        if not self._file.exists():
            return {}
        try:
            data = json.loads(self._file.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                return data
        except (OSError, json.JSONDecodeError):
            pass
        return {}

    def _save(self, data: dict[str, dict[str, Any]]) -> None:
        tmp = self._file.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        os.replace(tmp, self._file)

    def list_subscriptions(self) -> list[dict[str, Any]]:
        with self._lock:
            subs = self._load()
            out = []
            for s in subs.values():
                out.append({
                    "id": s["id"],
                    "name": s["name"],
                    "url": s.get("url"),
                    "source": s.get("source", "url" if s.get("url") else "inline"),
                    "node_count": len(s.get("proxies", [])),
                    "updated_at": s.get("updated_at"),
                })
            return out

    @staticmethod
    def _fetch_subscription_url(url: str, fetch_proxy: str | None = None) -> str:
        sanitize_no_proxy_env()
        url = url.strip().strip("'\"").strip()
        try:
            parsed = httpx.URL(url)
        except httpx.InvalidURL:
            raise ValueError("Subscription URL must be a valid HTTP or HTTPS URL") from None
        if parsed.scheme not in ("http", "https") or not parsed.host:
            raise ValueError("Subscription URL must start with http:// or https:// and include a host")

        proxy = (fetch_proxy or "").strip() or None
        try:
            try:
                response = _subscription_get(url, proxy)
            except (httpx.TransportError, OSError) as exc:
                if _certificate_error(exc):
                    raise ValueError("Subscription TLS certificate verification failed") from None
                if proxy:
                    raise
                response = None
            if not proxy and (response is None or response.status_code in (403, 502, 503, 504)):
                front, _ = proxy_relay.resolve_front_dialer(parsed.host)
                if front and front.scheme in ("http", "https", "socks5"):
                    # socksio is bundled; HTTPX speaks SOCKS5 natively.
                    response = _subscription_get(url, front.raw_url)
        except (httpx.HTTPError, httpx.InvalidURL, OSError, ImportError) as exc:
            if _certificate_error(exc):
                raise ValueError("Subscription TLS certificate verification failed") from None
            raise ValueError(f"Subscription download failed ({type(exc).__name__})") from None
        if response is None:
            raise ValueError("Could not connect to subscription server; check your network or fetch proxy")
        if not 200 <= response.status_code < 300:
            raise ValueError(f"Subscription server returned HTTP {response.status_code}")

        text = response.content.decode("utf-8-sig", errors="replace").strip()
        if text.lower().startswith(("<!doctype html", "<html")):
            raise ValueError("Subscription returned HTML instead of nodes; check the link or sign-in page")
        if text.startswith("{"):
            try:
                doc = json.loads(text)
            except ValueError:
                doc = None
            if isinstance(doc, dict) and not doc.get("proxies") and ("message" in doc or "msg" in doc):
                raise ValueError("Subscription returned a JSON error instead of nodes; check link and expiry")
        return text

    def add_or_update(
        self,
        name: str,
        *,
        sub_id: str | None = None,
        url: str | None = None,
        yaml_content: str | None = None,
        file_path: str | None = None,
        fetch_proxy: str | None = None,
    ) -> dict[str, Any]:
        sid = (sub_id or f"sub-{secrets.token_hex(3)}").strip()
        if not SAFE_SUB_ID_RE.match(sid):
            raise ValueError(f"Invalid subscription id {sid!r}")

        source = "inline"
        if url:
            source = "url"
            url = url.strip().strip("'\"").strip()
            raw_text = self._fetch_subscription_url(url, fetch_proxy)
        elif file_path:
            source = "file"
            raw_text = Path(file_path).read_text(encoding="utf-8")
        elif yaml_content:
            raw_text = yaml_content
        else:
            raise ValueError("Must provide one of: `url`, `yaml_content`, or `file_path`")

        proxies = parse_clash_content(raw_text)
        if not proxies:
            raise ValueError("No valid proxy nodes found in subscription content")

        with self._lock:
            subs = self._load()
            subs[sid] = {
                "id": sid,
                "name": name.strip() or sid,
                "url": url,
                "file_path": file_path,
                "source": source,
                "updated_at": _now_iso(),
                "proxies": proxies,
            }
            self._save(subs)

        return {
            "id": sid,
            "name": name.strip() or sid,
            "source": source,
            "node_count": len(proxies),
            "sample_nodes": [p["name"] for p in proxies[:10]],
        }

    def refresh(self, sub_id: str | None = None, *, fetch_proxy: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            subs = self._load()
            targets = [subs[sub_id]] if sub_id else list(subs.values())
        if sub_id and not targets:
            raise KeyError(f"Subscription {sub_id!r} not found")

        results = []
        for s in targets:
            if s.get("url"):
                res = self.add_or_update(
                    s["name"], sub_id=s["id"], url=s["url"], fetch_proxy=fetch_proxy
                )
                results.append(res)
            elif s.get("file_path") and Path(s["file_path"]).is_file():
                res = self.add_or_update(
                    s["name"], sub_id=s["id"], file_path=s["file_path"]
                )
                results.append(res)
            else:
                results.append({
                    "id": s["id"],
                    "name": s["name"],
                    "skipped": "inline subscription has no remote URL/file to refresh",
                    "node_count": len(s.get("proxies", [])),
                })
        return results

    def remove(self, sub_id: str) -> bool:
        with self._lock:
            subs = self._load()
            if sub_id not in subs:
                return False
            del subs[sub_id]
            self._save(subs)
            return True

    def all_proxies(self, sub_id: str | None = None) -> list[dict[str, Any]]:
        """Return deduplicated list of Mihomo proxy dicts (with `_sub_id` metadata stripped on export)."""
        with self._lock:
            subs = self._load()
        seen_names: set[str] = set()
        out: list[dict[str, Any]] = []
        for sid, s in subs.items():
            for p in s.get("proxies", []):
                item = _clean_node(p)
                if item is None:
                    continue
                base_name = item["name"]
                name = base_name
                if name in seen_names:
                    name = f"[{sid}] {base_name}"
                idx = 2
                while name in seen_names:
                    name = f"[{sid}] {base_name} #{idx}"
                    idx += 1
                seen_names.add(name)
                # Runtime YAML has one namespace across all subscriptions.
                # Filtering earlier can silently select a namesake in another sub.
                if sub_id and sid != sub_id:
                    continue
                item["name"] = name
                item["_sub_id"] = sid
                out.append(item)
        return out


# ---------------------------------------------------------------------------
# Mihomo Multi-Listener Runtime Manager
# ---------------------------------------------------------------------------

@dataclass
class ProfileListenerBinding:
    profile_id: str
    node_name: str
    port: int
    sub_id: str | None = None

    @property
    def proxy_url(self) -> str:
        # Mixed listener supports both HTTP and SOCKS5 (with UDP!); socks5:// enables UDP relay in Chromium 159
        return f"socks5://127.0.0.1:{self.port}"


class ClashManager:
    """Runs one isolated Mihomo instance serving dedicated per-profile mixed proxy ports."""

    def __init__(
        self,
        store: SubscriptionStore | None = None,
        *,
        clash_dir: Path | None = None,
        ctrl_port_base: int = CLASH_CTRL_PORT_BASE,
        listener_port_base: int = BASE_CLASH_PORT,
        mihomo_override: str | None = None,
    ):
        self._dir = clash_dir or get_clash_dir()
        self._dir.mkdir(parents=True, exist_ok=True)
        self.store = store or SubscriptionStore(self._dir)
        self._ctrl_port_base = ctrl_port_base
        self._next_listener_port = listener_port_base
        self._mihomo_override = mihomo_override

        self._process: subprocess.Popen | None = None
        self._ctrl_port: int | None = None
        self._secret: str = secrets.token_hex(16)
        self._config_path: Path = self._dir / "runtime_config.yaml"
        self._bindings: dict[str, ProfileListenerBinding] = {}
        self._delays: dict[str, int] = {}  # node_name -> ms (-1 = failed)
        self._rr_cursor: int = 0
        self._lock = asyncio.Lock()

    def is_running(self) -> bool:
        return self._process is not None and self._process.poll() is None

    @staticmethod
    def _find_free_port(start: int, used: set[int]) -> int:
        port = start
        for _ in range(500):
            if port not in used:
                try:
                    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                        s.bind(("127.0.0.1", port))
                    return port
                except OSError:
                    pass
            port += 1
        raise RuntimeError(f"No free loopback port available starting at {start}")

    def _allocate_listener_port(self) -> int:
        used = {b.port for b in self._bindings.values()}
        if self._ctrl_port:
            used.add(self._ctrl_port)
        port = self._find_free_port(self._next_listener_port, used)
        self._next_listener_port = port + 1
        if self._next_listener_port > 24999:
            self._next_listener_port = BASE_CLASH_PORT
        return port

    def _write_runtime_config(self) -> Path:
        all_p = self.store.all_proxies()
        clean_proxies = []
        valid_names = {"DIRECT", "REJECT"}
        for p in all_p:
            node = _clean_node(p)
            if node is None:
                continue
            cp = {k: v for k, v in node.items() if not k.startswith("_")}
            clean_proxies.append(cp)
            valid_names.add(cp["name"])

        listeners = []
        for b in self._bindings.values():
            if b.node_name not in valid_names:
                logger.warning("Node %r missing from subscriptions; skipping listener for %s", b.node_name, b.profile_id)
                continue
            listeners.append({
                "name": f"fp-{b.profile_id}",
                "type": "mixed",
                "port": b.port,
                "listen": "127.0.0.1",
                "proxy": b.node_name,
                "udp": True,
            })

        cfg: dict[str, Any] = {
            "allow-lan": False,
            "bind-address": "127.0.0.1",
            "mode": "rule",
            "log-level": "warning",
            "ipv6": False,
            "external-controller": f"127.0.0.1:{self._ctrl_port}",
            "secret": self._secret,
            "proxies": clean_proxies,
            "listeners": listeners,
            "rules": ["MATCH,DIRECT"],
        }
        tmp = self._config_path.with_suffix(".yaml.tmp")
        tmp.write_text(yaml.safe_dump(cfg, allow_unicode=True, sort_keys=False), encoding="utf-8")
        os.replace(tmp, self._config_path)
        return self._config_path

    async def _wait_for_controller(self, timeout: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout
        headers = {"Authorization": f"Bearer {self._secret}"}
        async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=1.5)) as s:
            while time.monotonic() < deadline:
                if self._process and self._process.poll() is not None:
                    return False
                try:
                    async with s.get(f"http://127.0.0.1:{self._ctrl_port}/version", headers=headers) as r:
                        if r.status == 200:
                            return True
                except Exception:
                    pass
                await asyncio.sleep(0.15)
        return False

    async def _start_unlocked(self) -> dict[str, Any]:
        mihomo_bin = get_mihomo_path(self._mihomo_override)
        used = {b.port for b in self._bindings.values()}
        self._ctrl_port = self._find_free_port(self._ctrl_port_base, used)
        self._secret = secrets.token_hex(16)
        self._write_runtime_config()

        cmd = [str(mihomo_bin), "-d", str(self._dir), "-f", str(self._config_path)]
        logger.info("Starting Mihomo controller on 127.0.0.1:%d", self._ctrl_port)
        # An unread stderr pipe can fill up or block read() forever on startup timeout.
        self._process = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, creationflags=GROUP_FLAGS,
        )
        try:
            if not await self._wait_for_controller(timeout=12.0):
                raise RuntimeError("Mihomo failed to start or its controller did not become ready")
        except (Exception, asyncio.CancelledError):
            await self._kill_process_unlocked()
            raise
        return {"reloaded": False, "pid": self._process.pid, "ctrl_port": self._ctrl_port}

    async def ensure_running_and_sync(self) -> dict[str, Any]:
        """Restart a lost controller at most once; never retry a rejected config."""
        async with self._lock:
            if self.is_running():
                self._write_runtime_config()
                headers = {"Authorization": f"Bearer {self._secret}"}
                try:
                    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=8.0)) as s:
                        async with s.put(
                            f"http://127.0.0.1:{self._ctrl_port}/configs?force=true",
                            headers=headers,
                            json={"path": str(self._config_path.resolve())},
                        ) as resp:
                            if resp.status not in (200, 204):
                                raise RuntimeError(f"Mihomo hot-reload failed (HTTP {resp.status})")
                    if self.is_running():
                        return {"reloaded": True, "pid": self._process.pid, "ctrl_port": self._ctrl_port}
                except (aiohttp.ClientConnectionError, OSError, TimeoutError):
                    logger.warning("Mihomo controller unavailable during reload; restarting once")
            if self._process is not None:
                await self._kill_process_unlocked()
            return await self._start_unlocked()

    async def _kill_process_unlocked(self) -> None:
        proc = self._process
        if proc is None:
            return
        if proc.poll() is None:
            try:
                if sys.platform == "win32":
                    proc.terminate()
                else:
                    proc.send_signal(signal.SIGINT)
                await asyncio.to_thread(proc.wait, timeout=5)
            except subprocess.TimeoutExpired:
                proc.kill()
                await asyncio.to_thread(proc.wait, timeout=3)
            except OSError:
                if proc.poll() is None:
                    raise
        self._process = None
        if proc.stderr:
            try:
                proc.stderr.close()
            except Exception:
                pass

    async def stop(self) -> None:
        async with self._lock:
            self._bindings.clear()
            await self._kill_process_unlocked()

    def status(self) -> dict[str, Any]:
        try:
            mihomo_bin = str(get_mihomo_path(self._mihomo_override))
        except FileNotFoundError as exc:
            mihomo_bin = f"MISSING ({exc})"
        return {
            "running": self.is_running(),
            "pid": self._process.pid if self.is_running() and self._process else None,
            "ctrl_port": self._ctrl_port if self.is_running() else None,
            "mihomo_binary": mihomo_bin,
            "subscriptions": self.store.list_subscriptions(),
            "total_nodes": len(self.store.all_proxies()),
            "active_listeners": [
                {
                    "profile_id": b.profile_id,
                    "node_name": b.node_name,
                    "port": b.port,
                    "proxy_url": b.proxy_url,
                }
                for b in self._bindings.values()
            ],
        }

    def list_nodes(
        self,
        *,
        pattern: str | None = None,
        sub_id: str | None = None,
        include_info: bool = False,
    ) -> list[dict[str, Any]]:
        try:
            rx = re.compile(pattern, re.I) if pattern else None
        except re.error:
            rx = re.compile(re.escape(pattern), re.I)
        out = []
        for p in self.store.all_proxies(sub_id=sub_id):
            name = p["name"]
            if not include_info and INFO_NODE_RE.search(name):
                continue
            if rx and not rx.search(name):
                continue
            out.append({
                "name": name,
                "type": p.get("type"),
                "server": p.get("server"),
                "port": p.get("port"),
                "sub_id": p.get("_sub_id"),
                "delay_ms": self._delays.get(name),
            })
        return out

    async def test_nodes(
        self,
        *,
        pattern: str | None = None,
        sub_id: str | None = None,
        test_url: str = DEFAULT_TEST_URL,
        timeout_ms: int = 5000,
        limit: int = 30,
        concurrency: int = 10,
    ) -> list[dict[str, Any]]:
        """Run real HTTP latency tests through Mihomo for matching nodes."""
        nodes = self.list_nodes(pattern=pattern, sub_id=sub_id, include_info=False)[:limit]
        if not nodes:
            return []
        await self.ensure_running_and_sync()

        sem = asyncio.Semaphore(max(1, concurrency))
        headers = {"Authorization": f"Bearer {self._secret}"}

        async def probe(node: dict[str, Any], session: aiohttp.ClientSession) -> dict[str, Any]:
            name = node["name"]
            enc = quote(name, safe="")
            url = (
                f"http://127.0.0.1:{self._ctrl_port}/proxies/{enc}/delay"
                f"?timeout={int(timeout_ms)}&url={quote(test_url, safe='')}"
            )
            async with sem:
                try:
                    async with session.get(url, headers=headers) as resp:
                        if resp.status == 200:
                            data = await resp.json()
                            delay = int(data.get("delay", -1))
                            self._delays[name] = delay
                            return {**node, "delay_ms": delay, "alive": delay > 0}
                except Exception:
                    pass
            self._delays[name] = -1
            return {**node, "delay_ms": -1, "alive": False}

        async with aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=(timeout_ms / 1000.0) + 5.0)
        ) as session:
            results = await asyncio.gather(*(probe(n, session) for n in nodes))

        results.sort(key=lambda r: (0 if r["alive"] else 1, r["delay_ms"] if r["alive"] else 999999))
        return results

    def _select_node(
        self,
        *,
        clash_node: str | None = None,
        clash_filter: str | None = None,
        clash_sub: str | None = None,
    ) -> str:
        # Allow explicit DIRECT/REJECT for testing or direct bypass
        if clash_node and clash_node.strip().upper() in ("DIRECT", "REJECT"):
            return clash_node.strip().upper()

        all_nodes = self.list_nodes(sub_id=clash_sub, include_info=True)
        if not all_nodes:
            raise RuntimeError("No Clash nodes available. Add a subscription first.")

        # 1. Exact or substring match for clash_node
        if clash_node:
            exact = [n["name"] for n in all_nodes if n["name"] == clash_node]
            if exact:
                return exact[0]
            if clash_sub:
                scoped = f"[{clash_sub}] {clash_node}"
                if any(n["name"] == scoped for n in all_nodes):
                    return scoped
            sub_matches = [n["name"] for n in all_nodes if clash_node.lower() in n["name"].lower()]
            if sub_matches:
                return sub_matches[0]
            raise ValueError(f"Clash node {clash_node!r} not found in loaded subscriptions")

        # 2. Filter-based selection (prefers tested-alive nodes, avoids nodes already in use)
        candidates = self.list_nodes(pattern=clash_filter, sub_id=clash_sub, include_info=False)
        if not candidates:
            raise ValueError(f"No Clash nodes match filter={clash_filter!r} sub={clash_sub!r}")

        used_nodes = {b.node_name for b in self._bindings.values()}
        unused = [c for c in candidates if c["name"] not in used_nodes]
        pool = unused or candidates

        # Prefer nodes with positive measured latency, sorted fastest first
        alive = [c for c in pool if isinstance(c.get("delay_ms"), int) and c["delay_ms"] > 0]
        if alive:
            alive.sort(key=lambda c: c["delay_ms"])
            return alive[0]["name"]

        # Skip nodes explicitly known to be dead (-1) if untested ones exist
        non_dead = [c for c in pool if c.get("delay_ms") != -1]
        pick_pool = non_dead or pool
        choice = pick_pool[self._rr_cursor % len(pick_pool)]
        self._rr_cursor += 1
        return choice["name"]

    async def allocate_for_profile(
        self,
        profile_id: str,
        *,
        clash_node: str | None = None,
        clash_filter: str | None = None,
        clash_sub: str | None = None,
    ) -> ProfileListenerBinding:
        """Bind a dedicated local Mihomo mixed port to a Clash node for `profile_id`."""
        node_name = self._select_node(
            clash_node=clash_node, clash_filter=clash_filter, clash_sub=clash_sub
        )
        existing = self._bindings.get(profile_id)
        if existing and existing.node_name == node_name and self.is_running():
            return existing

        port = existing.port if existing else self._allocate_listener_port()
        binding = ProfileListenerBinding(
            profile_id=profile_id,
            node_name=node_name,
            port=port,
            sub_id=clash_sub,
        )
        self._bindings[profile_id] = binding
        applied = False
        try:
            await self.ensure_running_and_sync()
            applied = True
            deadline = time.monotonic() + 5.0
            while time.monotonic() < deadline:
                try:
                    async with asyncio.timeout(0.3):
                        _, writer = await asyncio.open_connection("127.0.0.1", port)
                        writer.close()
                        await writer.wait_closed()
                    break
                except OSError:
                    await asyncio.sleep(0.1)
            else:
                raise RuntimeError(f"Mihomo listener 127.0.0.1:{port} did not become ready")
        except (Exception, asyncio.CancelledError):
            if self._bindings.get(profile_id) is binding:
                if existing:
                    self._bindings[profile_id] = existing
                else:
                    self._bindings.pop(profile_id)
                # The controller may already have installed the listener before
                # the readiness check was cancelled or timed out.
                if applied and self.is_running():
                    try:
                        await self.ensure_running_and_sync()
                    except Exception:
                        logger.exception("Could not roll back listener for %s", profile_id)
            raise

        logger.info("Bound profile=%s -> node=%r @ %s", profile_id, node_name, binding.proxy_url)
        return binding

    async def release_for_profile(self, profile_id: str) -> None:
        if profile_id not in self._bindings:
            return
        self._bindings.pop(profile_id, None)
        if self.is_running():
            try:
                await self.ensure_running_and_sync()
            except Exception as exc:
                logger.debug("Failed to hot-reload Mihomo after release: %s", exc)
