"""Per-browser loopback relays with optional local front-hop proxy chaining.

Only the configured proxy sees its credentials. When dialing a public remote
SOCKS5/HTTP proxy from a network running a local encrypted front-hop tunnel
(such as Clash on ``127.0.0.1:1080``), outbound connections to the remote proxy
automatically tunnel through the local front-hop (with direct TCP fallback if
unavailable) so plaintext SOCKS5/HTTP handshakes and TLS SNI are protected in
transit while preserving each profile's dedicated static exit IP and remote DNS.
"""

from __future__ import annotations

import asyncio
import base64
import ipaddress
import os
import socket
import ssl
import sys
import time
from contextlib import suppress
from dataclasses import dataclass, field
from urllib.parse import quote_from_bytes, unquote, urlsplit

PROBE_TIMEOUT = 3.5
FRONT_CONNECT_TIMEOUT = 2.0
_PORTS = {"socks5": 1080, "socks4": 1080, "http": 80, "https": 443}
_COMMON_LOCAL_TUNNEL_PORTS = (1080, 7890, 7897, 10809, 10808, 2080)
_LOCAL_PROBE_CACHE: tuple[float, Upstream | None] = (0.0, None)


class ProxyError(Exception):
    """A fixed, safe reason suitable for display in a browser."""


def is_local_or_private_host(host: str) -> bool:
    """Return True if *host* is loopback, private LAN, or test-reserved."""
    low = (host or "").strip().strip("[]").lower()
    if not low or low == "localhost" or low.endswith((".localhost", ".local", ".invalid", ".test")):
        return True
    try:
        ip = ipaddress.ip_address(low)
        return ip.is_loopback or ip.is_private or ip.is_link_local or ip.is_unspecified
    except ValueError:
        return False


def is_loopback_host(host: str) -> bool:
    low = (host or "").strip().strip("[]").lower()
    if low == "localhost" or low.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(low).is_loopback
    except ValueError:
        return False


def _normalize_dialer_raw(raw: str) -> str:
    val = (raw or "").strip()
    if not val:
        return ""
    if "://" not in val:
        val = f"http://{val}"
    if val.lower().startswith("socks5h://"):
        val = "socks5://" + val[len("socks5h://") :]
    return val


def _is_local_port_listening(host: str, port: int, timeout: float = 0.05) -> bool:
    try:
        with socket.create_connection((host, int(port)), timeout=timeout):
            return True
    except OSError:
        return False


def _read_win32_registry_proxy_candidates() -> list[str]:
    """Read HKCU\\Environment and WinInet ProxyServer when Explorer lacks env vars."""
    if sys.platform != "win32":
        return []
    out: list[str] = []
    try:
        import winreg

        with suppress(OSError):
            with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Environment") as key:
                for name in ("FPBROWSER_DIALER_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
                             "http_proxy", "https_proxy", "all_proxy"):
                    with suppress(OSError):
                        val, _ = winreg.QueryValueEx(key, name)
                        if isinstance(val, str) and val.strip():
                            out.append(val.strip())

        with suppress(OSError):
            with winreg.OpenKey(
                winreg.HKEY_CURRENT_USER,
                r"Software\Microsoft\Windows\CurrentVersion\Internet Settings",
            ) as key:
                val, _ = winreg.QueryValueEx(key, "ProxyServer")
                if isinstance(val, str) and val.strip():
                    for part in val.split(";"):
                        part = part.strip()
                        if not part:
                            continue
                        if "=" in part:
                            k, v = part.split("=", 1)
                            k_low = k.strip().lower()
                            if k_low in ("http", "https"):
                                out.append(f"http://{v.strip()}")
                            elif k_low.startswith("socks"):
                                out.append(f"socks5://{v.strip()}")
                        else:
                            out.append(f"http://{part}")
    except Exception:
        pass
    return out


def _discover_local_front_tunnel() -> Upstream | None:
    """Auto-discover a live local loopback tunnel (Clash / Mihomo / V2Ray / Sing-box)."""
    global _LOCAL_PROBE_CACHE
    now = time.monotonic()
    cached_at, cached_up = _LOCAL_PROBE_CACHE
    if now - cached_at < 8.0 and (cached_up is None or _is_local_port_listening(cached_up.host, cached_up.port)):
        return cached_up

    raw_candidates: list[str] = []
    for env_key in (
        "FPBROWSER_DIALER_PROXY",
        "HTTP_PROXY",
        "http_proxy",
        "HTTPS_PROXY",
        "https_proxy",
        "ALL_PROXY",
        "all_proxy",
    ):
        val = (os.environ.get(env_key) or "").strip()
        if val:
            raw_candidates.append(val)

    raw_candidates.extend(_read_win32_registry_proxy_candidates())
    for p in _COMMON_LOCAL_TUNNEL_PORTS:
        raw_candidates.append(f"http://127.0.0.1:{p}")

    seen: set[tuple[str, str, int]] = set()
    for raw in raw_candidates:
        try:
            cand = Upstream.parse(_normalize_dialer_raw(raw))
        except ValueError:
            continue
        if not cand.is_loopback or cand.scheme not in ("http", "https", "socks5"):
            continue
        sig = (cand.scheme, cand.host.lower(), cand.port)
        if sig in seen:
            continue
        seen.add(sig)
        if _is_local_port_listening(cand.host, cand.port):
            _LOCAL_PROBE_CACHE = (now, cand)
            return cand

    _LOCAL_PROBE_CACHE = (now, None)
    return None


def resolve_front_dialer(target_host: str, explicit_dialer: str | None = None) -> tuple[Upstream | None, bool]:
    """Resolve optional local front-hop proxy for dialing *target_host*.

    Returns ``(front_upstream, is_explicit)``:
      - Never chains local/private targets (``127.0.0.1``, ``10.x``, ``.invalid``),
        unless ``explicit_dialer`` is an explicit proxy URL passed directly.
      - In ``auto`` (default) mode, discovers active local loopback tunnels via
        process env, Windows HKCU Registry (Explorer double-click safe), and common
        local Clash/V2Ray mixed ports.
    """
    mode = (explicit_dialer or "").strip()
    if mode.lower() in ("off", "false", "0", "direct", "none"):
        return None, False

    if mode and mode.lower() != "auto":
        cand = Upstream.parse(_normalize_dialer_raw(mode))
        if cand.host.lower() == target_host.strip("[]").lower():
            return None, True
        return cand, True

    # Auto mode: only chain public remote proxy hosts through a local loopback tunnel
    if is_local_or_private_host(target_host):
        return None, False

    return _discover_local_front_tunnel(), False


def _close_writer(writer: asyncio.StreamWriter) -> None:
    with suppress(OSError):
        writer.close()


async def _finish_writer(writer: asyncio.StreamWriter) -> None:
    _close_writer(writer)
    with suppress(OSError, TimeoutError):
        async with asyncio.timeout(1.0):
            await writer.wait_closed()


async def _dial_via_front_proxy(front: Upstream, target_host: str, target_port: int):
    reader, writer = await asyncio.wait_for(
        asyncio.open_connection(front.host, front.port, ssl=(front.scheme == "https")),
        timeout=FRONT_CONNECT_TIMEOUT,
    )
    try:
        host_clean = target_host.strip("[]")
        host_fmt = f"[{host_clean}]" if ":" in host_clean else host_clean
        if front.scheme in ("http", "https"):
            req = (
                f"CONNECT {host_fmt}:{target_port} HTTP/1.1\r\n"
                f"Host: {host_fmt}:{target_port}\r\n".encode()
                + front.http_auth()
                + b"\r\n"
            )
            writer.write(req)
            await writer.drain()
            head = await reader.readuntil(b"\r\n\r\n")
            status = _http_status(head)
            if status != 200:
                raise ProxyError(f"前置代理 CONNECT 失败 ({status})")
        elif front.scheme == "socks5":
            await front.socks_login(reader, writer)
            try:
                ip_obj = ipaddress.ip_address(host_clean)
                addr_bytes = (b"\x01" if ip_obj.version == 4 else b"\x04") + ip_obj.packed
            except ValueError:
                hb = host_clean.encode("idna")
                addr_bytes = b"\x03" + bytes([len(hb)]) + hb
            writer.write(b"\x05\x01\x00" + addr_bytes + int(target_port).to_bytes(2, "big"))
            await writer.drain()
            rep = await reader.readexactly(3)
            if rep[:2] != b"\x05\x00":
                raise ProxyError("前置 SOCKS5 代理连接目标节点失败")
            await _socks_address(reader)
        else:
            raise ProxyError(f"不支持的前置代理协议: {front.scheme}")
        return reader, writer
    except BaseException:
        await _finish_writer(writer)
        raise


@dataclass(frozen=True)
class Upstream:
    scheme: str
    host: str
    port: int
    user: bytes | None = field(default=None, repr=False)
    password: bytes = field(default=b"", repr=False)

    @classmethod
    def parse(cls, url: str) -> Upstream:
        try:
            parsed = urlsplit(url)
            host = parsed.hostname
            port = parsed.port if parsed.port is not None else _PORTS[parsed.scheme]
            if (not host or not port or parsed.scheme not in _PORTS or
                    parsed.path not in ("", "/") or parsed.query or parsed.fragment or
                    any(c.isspace() or c in ",;\\*" for c in host)):
                raise ValueError
            user = unquote(parsed.username).encode() if parsed.username is not None else None
            password = unquote(parsed.password or "").encode()
        except (KeyError, ValueError):
            raise ValueError("代理地址无效，请检查协议、主机、端口及账号密码的 URL 编码") from None
        if user is not None:
            if parsed.scheme == "socks4":
                raise ValueError("带账号的代理请选择 SOCKS5、HTTP 或 HTTPS")
            if parsed.scheme == "socks5" and not (1 <= len(user) <= 255 and 1 <= len(password) <= 255):
                raise ValueError("SOCKS5 账号和密码必须分别为 1–255 字节")
        return cls(parsed.scheme, host, port, user, password)

    @property
    def is_loopback(self) -> bool:
        return is_loopback_host(self.host)

    @property
    def address(self) -> str:
        host = f"[{self.host}]" if ":" in self.host else self.host
        return f"{self.scheme}://{host}:{self.port}"

    @property
    def raw_url(self) -> str:
        """For HTTP client configuration only; use address for display/logging."""
        if self.user is None:
            return self.address
        auth = f"{quote_from_bytes(self.user, safe='')}:{quote_from_bytes(self.password, safe='')}"
        return self.address.replace("://", f"://{auth}@", 1)

    async def connect(self, *, dialer: str | None = None):
        front, is_explicit = resolve_front_dialer(self.host, dialer)
        tunneled = False
        reader = writer = None
        if front is not None and (front.host.lower(), front.port) != (self.host.lower(), self.port):
            try:
                reader, writer = await _dial_via_front_proxy(front, self.host, self.port)
                tunneled = True
            except (OSError, TimeoutError, asyncio.IncompleteReadError, ProxyError):
                if is_explicit:
                    raise
                reader = writer = None

        if reader is None or writer is None:
            reader, writer = await asyncio.open_connection(
                self.host, self.port, ssl=(self.scheme == "https")
            )
        elif tunneled and self.scheme == "https":
            try:
                loop = asyncio.get_running_loop()
                tls_ctx = ssl.create_default_context()
                transport = writer.transport
                protocol = transport.get_protocol()
                new_transport = await loop.start_tls(
                    transport, protocol, tls_ctx, server_hostname=self.host
                )
                writer._transport = new_transport  # type: ignore[attr-defined]
            except BaseException:
                await _finish_writer(writer)
                raise
        return reader, writer

    def http_auth(self) -> bytes:
        if self.user is None:
            return b""
        token = base64.b64encode(self.user + b":" + self.password)
        return b"Proxy-Authorization: Basic " + token + b"\r\n"

    async def socks_login(self, reader, writer) -> None:
        method = b"\x00" if self.user is None else b"\x02"
        writer.write(b"\x05\x01" + method)
        await writer.drain()
        if await reader.readexactly(2) != b"\x05" + method:
            raise ProxyError("SOCKS5 认证方式不匹配")
        if self.user is not None:
            writer.write(b"\x01" + bytes([len(self.user)]) + self.user +
                         bytes([len(self.password)]) + self.password)
            await writer.drain()
            if await reader.readexactly(2) != b"\x01\x00":
                raise ProxyError("SOCKS5 认证失败，请检查账号密码或有效期")

    async def probe(self, timeout: float | None = None, *, dialer: str | None = None) -> str | None:
        """Do not use an external website as a proxy health oracle."""
        stage = "连接"
        try:
            async with asyncio.timeout(PROBE_TIMEOUT if timeout is None else timeout):
                reader, writer = await self.connect(dialer=dialer)
                try:
                    stage = "握手"
                    if self.scheme == "socks5":
                        await self.socks_login(reader, writer)
                    elif self.scheme in ("http", "https"):
                        writer.write(b"OPTIONS * HTTP/1.1\r\nHost: localhost\r\nMax-Forwards: 0\r\n" +
                                     self.http_auth() + b"Connection: close\r\n\r\n")
                        await writer.drain()
                        _http_status(await reader.readuntil(b"\r\n\r\n"))
                    return None
                finally:
                    await _finish_writer(writer)
        except TimeoutError:
            reason = f"{stage}超时"
        except ConnectionRefusedError:
            reason = "连接被拒绝"
        except ssl.SSLError:
            reason = "TLS 握手失败，请检查代理协议或证书"
        except ProxyError as exc:
            reason = str(exc)
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError):
            reason = f"{stage}失败，请检查地址、端口或协议"
        return f"代理 {self.address} {reason}。请检查节点，或更换代理后重新启动环境。"


def _http_status(head: bytes) -> int:
    parts = head.split(b"\r\n", 1)[0].split()
    if len(parts) < 2 or not parts[0].startswith(b"HTTP/") or not parts[1].isdigit() or len(parts[1]) != 3:
        raise ProxyError("HTTP 代理握手响应无效")
    if parts[1] == b"407":
        raise ProxyError("HTTP 代理认证失败（407），请检查账号密码")
    return int(parts[1])


async def _socks_address(reader) -> bytes:
    kind = await reader.readexactly(1)
    if kind == b"\x03":
        length = await reader.readexactly(1)
        if not length[0]:
            raise ProxyError("SOCKS5 域名为空")
        return kind + length + await reader.readexactly(length[0] + 2)
    if kind not in (b"\x01", b"\x04"):
        raise ProxyError("SOCKS5 地址类型无效")
    return kind + await reader.readexactly(6 if kind == b"\x01" else 18)


async def _copy(reader, writer):
    with suppress(OSError, asyncio.CancelledError):
        while data := await reader.read(65536):
            writer.write(data)
            await writer.drain()


class ProxyRelay:
    """One loopback listener, owned by one RunningBrowser and its event loop."""

    def __init__(self, upstream: Upstream, *, dialer: str | None = None):
        self.upstream = upstream
        self.dialer = dialer
        self._server: asyncio.Server | None = None
        self._clients: set[asyncio.Task] = set()
        self._watcher: asyncio.Task | None = None

    async def start(self) -> str:
        self._server = await asyncio.start_server(self._accept, "127.0.0.1", 0)
        port = self._server.sockets[0].getsockname()[1]
        scheme = "socks5" if self.upstream.scheme == "socks5" else "http"
        return f"{scheme}://127.0.0.1:{port}"

    def watch(self, process) -> None:
        async def monitor():
            while process.poll() is None:
                await asyncio.sleep(0.5)
            await self.close()

        self._watcher = asyncio.create_task(monitor())

    def _accept(self, reader, writer):
        if self._server is None or len(self._clients) >= 512:
            _close_writer(writer)
            return
        task = asyncio.create_task(self._serve(reader, writer))
        self._clients.add(task)
        task.add_done_callback(self._clients.discard)
        # A task cancelled before its first step never runs _serve's finally.
        task.add_done_callback(lambda _: _close_writer(writer))

    async def close(self) -> None:
        server, self._server = self._server, None
        if server:
            server.close()
        tasks = list(self._clients)
        if self._watcher and self._watcher is not asyncio.current_task():
            tasks.append(self._watcher)
        self._watcher = None
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        if server:
            await server.wait_closed()

    async def _serve(self, client, downstream):
        socks = self.upstream.scheme == "socks5"
        upstream = None
        upload = None
        established = False
        try:
            async with asyncio.timeout(20):
                if socks:
                    version, size = await client.readexactly(2)
                    if version != 5 or 0 not in await client.readexactly(size):
                        downstream.write(b"\x05\xff")
                        return
                    downstream.write(b"\x05\x00")
                    if await client.readexactly(3) != b"\x05\x01\x00":
                        raise ProxyError("仅支持 SOCKS5 CONNECT")
                    # Preserve ATYP=3 and the domain bytes; never resolve the
                    # destination on this computer. Literal IPs stay literal.
                    address = await _socks_address(client)
                else:
                    head = await client.readuntil(b"\r\n\r\n")
                remote, upstream = await self.upstream.connect(dialer=self.dialer)
                if socks:
                    await self.upstream.socks_login(remote, upstream)
                    upstream.write(b"\x05\x01\x00" + address)
                    await upstream.drain()
                    reply = await remote.readexactly(3)
                    if reply[:1] != b"\x05":
                        raise ProxyError("SOCKS5 响应无效")
                    downstream.write(reply + await _socks_address(remote))
                    await downstream.drain()
                    if reply[1]:
                        return
                else:
                    upstream.write(self._http_request(head))
                    await upstream.drain()
                upload = asyncio.create_task(_copy(client, upstream))
                if not socks:
                    while True:
                        response = await remote.readuntil(b"\r\n\r\n")
                        status = _http_status(response)
                        downstream.write(response)
                        await downstream.drain()
                        if status == 101 or status >= 200:
                            break
                established = True
            download = asyncio.create_task(_copy(remote, downstream))
            try:
                await asyncio.wait((upload, download), return_when=asyncio.FIRST_COMPLETED)
            finally:
                download.cancel()
                await asyncio.gather(download, return_exceptions=True)
        except (OSError, asyncio.IncompleteReadError, asyncio.LimitOverrunError, ProxyError, TimeoutError):
            if not established and not downstream.is_closing():
                with suppress(OSError):
                    downstream.write(b"\x05\x01\x00\x01" + bytes(6) if socks else
                                     b"HTTP/1.1 502 Bad Gateway\r\nConnection: close\r\nContent-Length: 0\r\n\r\n")
        finally:
            if upload:
                upload.cancel()
            closing = [_finish_writer(downstream)]
            if upstream:
                closing.append(_finish_writer(upstream))
            await asyncio.gather(*closing)
            if upload:
                await asyncio.gather(upload, return_exceptions=True)

    def _http_request(self, head: bytes) -> bytes:
        first, *headers = head[:-4].split(b"\r\n")
        parts = first.split()
        if len(parts) != 3 or not parts[2].startswith(b"HTTP/1."):
            raise ProxyError("HTTP 请求无效")
        tunnel = parts[0] == b"CONNECT"
        if not tunnel and not parts[1].lower().startswith(b"http://"):
            raise ProxyError("需要绝对代理地址")
        skip = {b"proxy-authorization", b"proxy-connection", b"connection"}
        clean = [h for h in headers if h.partition(b":")[0].strip().lower() not in skip]
        connection = b"" if tunnel else b"Connection: close\r\nProxy-Connection: close\r\n"
        return b"\r\n".join([first, *clean]) + b"\r\n" + self.upstream.http_auth() + connection + b"\r\n"
