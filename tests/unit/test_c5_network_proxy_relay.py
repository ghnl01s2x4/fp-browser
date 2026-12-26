"""C5: real loopback transports, fake browser processes, no Internet or personal data."""

import asyncio
import base64
import os
import socket
import sys
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, Mock, patch
from urllib.parse import quote, urlsplit

import aiohttp
import pytest
from aiohttp.test_utils import TestServer

from fpbrowser import proxy_relay
from fpbrowser.daemon_client import DaemonClient
from fpbrowser.manager import BrowserManager
from fpbrowser.proxy_relay import ProxyRelay, Upstream
from fpbrowser.server import create_app

HOST = "127.0.0.1"
USER = b"test @user"
PASSWORD = "demo#:/@%? 中文".encode()
AUTH = ":".join(quote(x, safe="") for x in (USER, PASSWORD))
BASIC = b"Proxy-Authorization: Basic " + base64.b64encode(USER + b":" + PASSWORD)


@asynccontextmanager
async def listener(handler):
    errors = []
    tasks = set()

    async def accept(reader, writer):
        tasks.add(asyncio.current_task())
        try:
            await handler(reader, writer)
        except Exception as exc:
            errors.append(exc)
        finally:
            writer.close()
            tasks.discard(asyncio.current_task())

    async with await asyncio.start_server(accept, HOST, 0) as server:
        async with asyncio.timeout(8):
            yield server.sockets[0].getsockname()[1]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)
    if errors:
        raise errors[0]


async def assert_released(port):
    # An unused loopback port must be bindable immediately after close.
    with socket.socket() as sock:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind((HOST, port))


def test_socks5_auth_domain_and_shutdown():
    async def proxy(reader, writer):
        assert await reader.readexactly(3) == b"\x05\x01\x02"
        writer.write(b"\x05\x02")
        auth = b"\x01" + bytes([len(USER)]) + USER + bytes([len(PASSWORD)]) + PASSWORD
        assert await reader.readexactly(len(auth)) == auth
        writer.write(b"\x01\x00")
        first = await reader.read(1)
        if not first:
            return  # upstream.probe() closes cleanly right after auth login
        target = b"\x05\x01\x00\x03\x0drelay.invalid\x01\xbb"
        assert first + await reader.readexactly(len(target) - 1) == target
        writer.write(b"\x05\x00\x00\x01" + bytes(6))
        writer.write(await reader.readexactly(4))
        await reader.read()

    async def run():
        async with listener(proxy) as port:
            relay = ProxyRelay(Upstream.parse(f"socks5://{AUTH}@{HOST}:{port}"))
            endpoint = urlsplit(await relay.start())
            assert endpoint.scheme == "socks5" and endpoint.hostname == HOST and not endpoint.username
            reader, writer = await asyncio.open_connection(HOST, endpoint.port)
            writer.write(b"\x05\x01\x00")
            assert await reader.readexactly(2) == b"\x05\x00"
            writer.write(b"\x05\x01\x00\x03\x0drelay.invalid\x01\xbbping")
            assert (await reader.readexactly(10))[:2] == b"\x05\x00"
            assert await reader.readexactly(4) == b"ping"
            await relay.close()
            assert await reader.read() == b""
            assert not relay._clients
            writer.close()
            await assert_released(endpoint.port)

    asyncio.run(run())


@pytest.mark.parametrize("tunnel", [False, True])
def test_http_auth_ordinary_and_connect(tunnel):
    async def proxy(reader, writer):
        head = await reader.readuntil(b"\r\n\r\n")
        assert head.count(BASIC) == 1
        assert b"untrusted" not in head
        if tunnel:
            assert head.startswith(b"CONNECT relay.invalid:443 ")
            writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
            writer.write(await reader.readexactly(5))
        else:
            assert head.startswith(b"GET http://relay.invalid/test ")
            assert b"Connection: close\r\n" in head
            writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 5\r\n\r\nhello")

    async def run():
        async with listener(proxy) as port:
            relay = ProxyRelay(Upstream.parse(f"http://{AUTH}@{HOST}:{port}"))
            endpoint = urlsplit(await relay.start())
            reader, writer = await asyncio.open_connection(HOST, endpoint.port)
            target = b"CONNECT relay.invalid:443" if tunnel else b"GET http://relay.invalid/test"
            writer.write(target + b" HTTP/1.1\r\nHost: relay.invalid\r\nproxy-authorization: untrusted\r\n\r\n")
            assert (await reader.readuntil(b"\r\n\r\n")).startswith(b"HTTP/1.1 200 ")
            if tunnel:
                writer.write(b"hello")
            assert await reader.readexactly(5) == b"hello"
            writer.close()
            await relay.close()
            await assert_released(endpoint.port)

    asyncio.run(run())


@pytest.fixture
def manager(tmp_fp_home, monkeypatch):
    mgr = BrowserManager(binary_override=sys.executable)
    proc = Mock(pid=os.getpid(), stderr=None)
    proc.poll.return_value = None
    launch = Mock(return_value=proc)
    monkeypatch.setattr("fpbrowser.manager.subprocess.Popen", launch)
    monkeypatch.setattr(mgr, "_wait_for_cdp", AsyncMock(return_value={"Browser": "fixture"}))

    async def stop(pid, *args, **kwargs):
        proc.poll.return_value = 0
        mgr.process_guard.release_profile(pid)
        return {}

    monkeypatch.setattr(mgr.process_guard, "stop_profile_tree", stop)
    return mgr, launch


@pytest.mark.parametrize(("case", "reason"), [
    ("refused", "连接被拒绝"), ("timeout", "握手超时"),
    ("socks5", "认证失败"), ("http", "407"),
])
def test_start_warning_diagnostic_and_stop(manager, monkeypatch, case, reason):
    mgr, launch = manager
    monkeypatch.setattr(proxy_relay, "PROBE_TIMEOUT", 0.35 if case == "timeout" else 2.8)

    async def proxy(reader, writer):
        if case == "timeout":
            await reader.read()
        elif case == "http":
            head = await reader.readuntil(b"\r\n\r\n")
            assert head.startswith(b"OPTIONS * ") and BASIC in head
            writer.write(b"HTTP/1.1 407 Proxy Authentication Required\r\n\r\n")
        else:
            assert await reader.readexactly(3) == b"\x05\x01\x02"
            writer.write(b"\x05\x02")
            await reader.readexactly(3 + len(USER) + len(PASSWORD))
            writer.write(b"\x01\x01")

    async def run():
        async with listener(proxy) as port:
            with socket.socket() as closed:
                if case == "refused":
                    closed.bind((HOST, 0))
                    port = closed.getsockname()[1]
                scheme = "http" if case == "http" else "socks5"
                p = mgr.store.create(name="<script>lab</script>", geoip=True, webrtc_ip="auto",
                                     proxy=f"{scheme}://{AUTH}@{HOST}:{port}")
                with patch("fpbrowser.engine.resolve_geo_with_ip", side_effect=AssertionError), \
                     patch("fpbrowser.engine.resolve_exit_ip", side_effect=AssertionError):
                    info = await mgr.start(p.id)
                warning = info["proxy_warning"]
                assert reason in warning and f"{HOST}:{port}" in warning
                assert mgr.list_running()[0]["proxy_warning"] == warning
                assert (await mgr.start(p.id))["proxy_warning"] == warning
                args = launch.call_args.args[0]
                assert "demo" not in str(info) + str(args) and "@" not in info["proxy"]
                assert "--disable-quic" in args and "--no-proxy-server" not in args
                if scheme == "socks5":
                    assert any(a.startswith("--host-resolver-rules=MAP * ~NOTFOUND") for a in args)
                endpoint = urlsplit(next(a.split("=", 1)[1] for a in args if a.startswith("--proxy-server=")))
                assert endpoint.hostname == HOST and endpoint.port != port
                async with TestServer(create_app(manager=mgr, api_token="fixture")) as server:
                    url = server.make_url(f"/network-diagnostic?profile_id={p.id}&reason=untrusted")
                    async with aiohttp.ClientSession(trust_env=False) as client:
                        assert (await client.get(url)).status == 401
                        headers = {"Authorization": "Bearer fixture"}
                        response = await client.get(url, headers=headers)
                        assert response.status == 200
                        assert "default-src 'none'" in response.headers["Content-Security-Policy"]
                        html = await response.text()
                        assert reason in html and "&lt;script&gt;lab" in html
                        assert not any(t in html for t in ("<script", "demo", "untrusted", "src=", "href="))
                        assert await mgr.stop(p.id)
                        assert (await client.get(url, headers=headers)).status == 404
                await assert_released(endpoint.port)

    asyncio.run(run())


def test_loopback_clients_direct_and_child_env(manager, monkeypatch):
    mgr, launch = manager
    for key in ("HTTP_PROXY", "https_proxy", "ALL_PROXY"):
        monkeypatch.setenv(key, "http://127.0.0.1:1")
    for key in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(key, "internal.invalid")

    async def run():
        async with TestServer(create_app(manager=mgr, api_token="")) as server:
            daemon = DaemonClient(str(server.make_url("/")), token="")
            assert (await daemon.request("GET", "/health"))["running_count"] == 0
            p = mgr.store.create(name="direct", humanize=False)
            info = await mgr.start(p.id)
            assert not info["proxy_warning"]
            env = launch.call_args.kwargs["env"]
            assert not {"http_proxy", "https_proxy", "all_proxy"} & {k.lower() for k in env}
            assert "--no-proxy-server" in launch.call_args.args[0]
            pw = Mock()
            pw.chromium.connect_over_cdp = AsyncMock(side_effect=RuntimeError("driver fixture"))
            pw.stop = AsyncMock()

            async def start():
                for key in ("NO_PROXY", "no_proxy"):
                    for mapping in (os.environ, env):
                        assert {"internal.invalid", HOST, "localhost", "::1"} <= set(mapping[key].split(","))
                return pw

            with patch("playwright.async_api.async_playwright") as factory:
                factory.return_value.start = start
                with pytest.raises(RuntimeError, match="driver fixture"):
                    await mgr._ensure_page(p.id)
                pw.chromium.connect_over_cdp.assert_awaited_once_with(info["cdp_url"])
                pw.stop.assert_awaited_once()
            await mgr.stop(p.id)

    asyncio.run(run())


def test_unexpected_exit_releases_listener():
    async def run():
        relay = ProxyRelay(Upstream.parse(f"http://{AUTH}@{HOST}:1"))
        endpoint = urlsplit(await relay.start())
        relay.watch(Mock(poll=Mock(return_value=0)))
        await asyncio.wait_for(relay._watcher, 2)
        await assert_released(endpoint.port)

    asyncio.run(run())


def test_launch_failure_releases_relay(manager):
    mgr, launch = manager

    async def run():
        with socket.socket() as closed:
            closed.bind((HOST, 0))
            p = mgr.store.create(proxy=f"http://{AUTH}@{HOST}:{closed.getsockname()[1]}")
            launch.side_effect = OSError("launch failed")
            with pytest.raises(OSError, match="launch failed"):
                await mgr.start(p.id)
            proxy_arg = next(a for a in launch.call_args.args[0] if a.startswith("--proxy-server="))
            await assert_released(urlsplit(proxy_arg.split("=", 1)[1]).port)
            assert not mgr.list_running()

    asyncio.run(run())


def test_front_hop_http_dialer_chains_into_authenticated_socks5():
    seen_front_connect = []

    async def remote_socks5(reader, writer):
        assert await reader.readexactly(3) == b"\x05\x01\x02"
        writer.write(b"\x05\x02")
        auth = b"\x01" + bytes([len(USER)]) + USER + bytes([len(PASSWORD)]) + PASSWORD
        assert await reader.readexactly(len(auth)) == auth
        writer.write(b"\x01\x00")
        first = await reader.read(1)
        if not first:
            return  # upstream.probe() closes cleanly right after auth login
        target = b"\x05\x01\x00\x03\x0drelay.invalid\x01\xbb"
        assert first + await reader.readexactly(len(target) - 1) == target
        writer.write(b"\x05\x00\x00\x01" + bytes(6))
        writer.write(await reader.readexactly(6))
        await reader.read()

    async def run():
        async with listener(remote_socks5) as socks_port:
            async def front_http_clash(reader, writer):
                head = await reader.readuntil(b"\r\n\r\n")
                first_line = head.split(b"\r\n", 1)[0].decode()
                seen_front_connect.append(first_line)
                assert first_line == f"CONNECT {HOST}:{socks_port} HTTP/1.1"
                writer.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await writer.drain()
                r2, w2 = await asyncio.open_connection(HOST, socks_port)
                t1 = asyncio.create_task(proxy_relay._copy(reader, w2))
                t2 = asyncio.create_task(proxy_relay._copy(r2, writer))
                await asyncio.wait((t1, t2), return_when=asyncio.FIRST_COMPLETED)
                for t in (t1, t2):
                    t.cancel()
                await asyncio.gather(t1, t2, return_exceptions=True)
                w2.close()

            # Force explicit front-hop dialer even against loopback test listener
            orig_is_loopback = proxy_relay.is_loopback_host
            with patch.object(proxy_relay, "is_loopback_host", lambda h: False if h == "127.0.0.2" else orig_is_loopback(h)):
                pass

            async with listener(front_http_clash) as front_port:
                upstream = Upstream.parse(f"socks5://{AUTH}@{HOST}:{socks_port}")
                # Patch resolve_front_dialer to route this test upstream through front_port
                front_up = Upstream.parse(f"http://{HOST}:{front_port}")
                with patch.object(proxy_relay, "resolve_front_dialer", return_value=(front_up, True)):
                    assert await upstream.probe(dialer=f"http://{HOST}:{front_port}") is None
                    relay = ProxyRelay(upstream, dialer=f"http://{HOST}:{front_port}")
                    endpoint = urlsplit(await relay.start())
                    c_r, c_w = await asyncio.open_connection(HOST, endpoint.port)
                    c_w.write(b"\x05\x01\x00")
                    assert await c_r.readexactly(2) == b"\x05\x00"
                    c_w.write(b"\x05\x01\x00\x03\x0drelay.invalid\x01\xbbchained"[:26])
                    assert (await c_r.readexactly(10))[:2] == b"\x05\x00"
                    assert await c_r.readexactly(6) == b"chaine"
                    c_w.close()
                    await relay.close()
                    await assert_released(endpoint.port)
                assert len(seen_front_connect) == 2  # 1 probe + 1 traffic tunnel

    asyncio.run(run())


def test_explorer_clean_env_still_discovers_local_front_tunnel(monkeypatch):
    # Simulate Explorer double-click where process os.environ has NO HTTP_PROXY/ALL_PROXY
    for k in ("FPBROWSER_DIALER_PROXY", "HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY",
              "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(proxy_relay, "_LOCAL_PROBE_CACHE", (0.0, None))

    with socket.socket() as fake_clash:
        fake_clash.bind((HOST, 0))
        fake_clash.listen(1)
        clash_port = fake_clash.getsockname()[1]
        monkeypatch.setattr(proxy_relay, "_read_win32_registry_proxy_candidates",
                            lambda: [f"http://127.0.0.1:{clash_port}"])
        # Loopback/private targets still never chain
        assert proxy_relay.resolve_front_dialer("127.0.0.1") == (None, False)
        assert proxy_relay.resolve_front_dialer("10.0.0.5") == (None, False)
        # Public remote proxy automatically discovers the local front tunnel
        front, is_exp = proxy_relay.resolve_front_dialer("proxy.example.org")
        assert front is not None and front.port == clash_port and not is_exp
        # Explicit 'off' disables chaining
        assert proxy_relay.resolve_front_dialer("proxy.example.org", "off") == (None, False)


def test_webrtc_udp_block_clean_flags_and_clean_proxy_optimizer(tmp_fp_home, monkeypatch):
    import httpx
    from fpbrowser.engine import build_launch_args, loopback_bypass
    from fpbrowser.profiles import BrowserProfile, ProfileStore, ProxyStore
    from fpbrowser.proxy_service import check_proxies_purity, optimize_clean_proxies
    from fpbrowser.settings import SettingsStore

    # 0. loopback_bypass must strip IPv6 brackets so httpx.Client(trust_env=True) never fails
    monkeypatch.setenv("NO_PROXY", "localhost,[::1]")
    monkeypatch.setenv("no_proxy", "localhost,[::1]")
    bypass = loopback_bypass()
    assert "[::1]" not in bypass and "::1" in bypass
    monkeypatch.setenv("NO_PROXY", bypass)
    monkeypatch.setenv("no_proxy", bypass)
    with httpx.Client(trust_env=True) as client:
        assert client is not None

    # 1. Proxy launches block non-proxied WebRTC UDP and omit Puppeteer telltale flags
    fake_bin = tmp_fp_home / "chrome.exe"
    fake_bin.write_bytes(b"MZ")
    prof = BrowserProfile(id="st1", name="Stealth", proxy="socks5://127.0.0.1:1080", geoip=False)
    plan = build_launch_args(prof, cdp_port=19333, binary_override=str(fake_bin))
    assert "--fingerprint-webrtc-udp=block" in plan.args
    assert "--metrics-recording-only" not in plan.args
    assert "--password-store=basic" not in plan.args

    # 2. Purity classification + clean residential proxy optimizer
    ps = ProfileStore()
    pxs = ProxyStore()
    ss = SettingsStore()
    px_bad = pxs.create(name="bad-us", proxy_type="socks5", host="198.51.100.10", port=6000)
    pxs.record_check(px_bad.id, {"ok": True, "exit_ip": "198.51.100.10", "latency_ms": 50})
    px_clean = pxs.create(name="clean-de", proxy_type="socks5", host="203.0.113.20", port=7000)
    pxs.record_check(px_clean.id, {"ok": True, "exit_ip": "203.0.113.20", "latency_ms": 40})

    biz = ps.create(name="Acct-Biz", proxy_id=px_bad.id, account_user="user@163.com", notes="https://mail.example.test")
    donor = ps.create(name="Acct-Spare", proxy_id=px_clean.id, notes="待补邮箱")
    old_seed = biz.seed

    def fake_lookup(ips, _timeout):
        return {
            "198.51.100.10": {"status": "success", "query": "198.51.100.10", "country": "US", "isp": "SharedPool", "proxy": True, "hosting": False},
            "203.0.113.20": {"status": "success", "query": "203.0.113.20", "country": "DE", "isp": "1&1 Versatel", "proxy": False, "hosting": False},
        }

    rep = asyncio.run(check_proxies_purity(pxs, ss, ip_lookup_fn=fake_lookup))
    assert rep["counts"]["clean_isp"] == 1 and rep["counts"]["flagged_proxy"] == 1

    opt = optimize_clean_proxies(ps, pxs, rep["purity_map"])
    assert opt["swapped_count"] == 1
    assert ps.get(biz.id).proxy_id == px_clean.id
    assert ps.get(biz.id).seed != old_seed
    assert ps.get(donor.id).proxy_id == px_bad.id
