"""C6A: isolated networking regression tests; no outside services or real profiles."""

import asyncio
import base64
import ipaddress
import json
import logging
import os
import ssl
import sys
import textwrap
import threading
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from unittest.mock import AsyncMock, MagicMock, Mock, patch

import aiohttp
import httpx
import pytest
import yaml

from fpbrowser import clash, geoip, installer, proxy_relay, proxy_service
from fpbrowser.clash import ClashManager, ProfileListenerBinding, SubscriptionStore, parse_clash_content
from fpbrowser.daemon_client import DaemonClient
from fpbrowser.logging_setup import install_asyncio_exception_filter, sanitize_no_proxy_env
from fpbrowser.manager import BrowserManager

YAML_NODE = 'proxies: [{name: "[US-East]", type: http, server: 127.0.0.1, port: "8800"}]'
SUB_URL = "https://panel.test/subscribe?token=synthetic-private&auth=fake-auth&key=fake-key&passwd=fake-pw"


@pytest.fixture(autouse=True)
def isolated_network_env(monkeypatch):
    for key in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(key, "[::1],localhost,example.test:8080,[::1], [2001:db8::1]:8443")
    monkeypatch.delenv("FPBROWSER_SUBSCRIPTION_CA_FILE", raising=False)


def test_no_proxy_sanitization_idempotent_and_httpx_safe():
    cleaned = sanitize_no_proxy_env()
    assert cleaned == sanitize_no_proxy_env() == os.environ["NO_PROXY"] == os.environ["no_proxy"]
    entries = cleaned.split(",")
    assert set(entries) >= {"localhost", "::1", "127.0.0.1", "example.test:8080", "all://[2001:db8::1]:8443"}
    assert "[::1]" not in entries and len(set(entries)) == len(entries)
    with httpx.Client(trust_env=True), installer._make_http_client():
        pass


def _tls_context(tmp_path):
    pytest.importorskip("cryptography")
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec

    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(x509.NameOID.COMMON_NAME, "local fixture")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder().subject_name(name).issuer_name(name)
        .public_key(key.public_key()).serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(minutes=5)).not_valid_after(now + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address("127.0.0.1"))]), False)
        .sign(key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    cert_file, key_file = tmp_path / "local.pem", tmp_path / "key.pem"
    cert_file.write_bytes(cert.public_bytes(pem))
    key_file.write_bytes(key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert_file, key_file)
    return ctx, cert_file


def test_raw_ip_https_requires_trust_and_strips_bom(tmp_path, monkeypatch, caplog):
    ctx, cert_file = _tls_context(tmp_path)
    requests = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            requests.append((self.headers["User-Agent"], self.headers["Accept"]))
            self.send_response(200)
            self.end_headers()
            self.wfile.write(YAML_NODE.encode("utf-8-sig"))

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        server.socket = ctx.wrap_socket(server.socket, server_side=True)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            caplog.set_level(logging.DEBUG)
            store = SubscriptionStore(tmp_path / "clash")
            url = f"https://127.0.0.1:{server.server_port}/subscribe?token=synthetic-private"
            with pytest.raises(ValueError, match="certificate verification") as err:
                store.add_or_update("fixture", url=url)
            assert not requests and "synthetic-private" not in str(err.value)
            monkeypatch.setenv("FPBROWSER_SUBSCRIPTION_CA_FILE", str(cert_file))
            result = store.add_or_update("fixture", url=f' "{url}" ')
            assert result["node_count"] == 1
            assert store.list_subscriptions()[0]["url"] == url
            assert requests == [("clash.meta/1.19.35 (clash-verge/v2.0.0; Mihomo)", "*/*")]
            with pytest.raises(ValueError, match="certificate verification"):
                store.add_or_update("mismatch", url=url.replace("127.0.0.1", "localhost"))
            assert len(requests) == 1
            assert "synthetic-private" not in caplog.text
        finally:
            server.shutdown()
            thread.join(3)


def test_http_front_hop_with_real_loopback_requests(monkeypatch, caplog):
    paths = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            # A direct request uses origin-form, a forward proxy receives absolute-form.
            paths.append(self.path.partition("?")[0])
            through_proxy = self.path.startswith("http://")
            self.send_response(200 if through_proxy else 403)
            self.end_headers()
            if through_proxy:
                self.wfile.write(YAML_NODE.encode("utf-8-sig"))

        def log_message(self, *args):
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        try:
            caplog.set_level(logging.DEBUG)
            address = f"http://127.0.0.1:{server.server_port}"
            front = proxy_relay.Upstream.parse(address)
            monkeypatch.setattr(proxy_relay, "resolve_front_dialer", lambda _: (front, False))
            result = SubscriptionStore._fetch_subscription_url(address + "/sub?auth=local-fixture")
            assert result == YAML_NODE and paths == ["/sub", address + "/sub"]
            assert "local-fixture" not in caplog.text
            logging.getLogger("httpx").info("ordinary request")
            assert "ordinary request" in caplog.text
        finally:
            server.shutdown()
            thread.join(3)


@pytest.mark.parametrize("scheme", ["http", "socks5"])
@pytest.mark.parametrize("failure", [403, 502, 503, 504, httpx.ConnectTimeout("offline"), ConnectionResetError()])
def test_front_hop_only_after_direct_failure(monkeypatch, scheme, failure):
    front = proxy_relay.Upstream.parse(f"{scheme}://mock:p%40ss@127.0.0.1:8000")
    resolve = Mock(return_value=(front, False))
    monkeypatch.setattr(proxy_relay, "resolve_front_dialer", resolve)
    initial = httpx.Response(failure) if isinstance(failure, int) else failure
    get = Mock(side_effect=[initial, httpx.Response(200, content=YAML_NODE.encode("utf-8-sig"))])
    monkeypatch.setattr(httpx, "get", get)
    assert SubscriptionStore._fetch_subscription_url(SUB_URL) == YAML_NODE
    resolve.assert_called_once_with("panel.test")
    direct, retry = get.call_args_list
    assert not direct.kwargs.get("proxy")
    assert retry.kwargs["proxy"] == f"{scheme}://mock:p%40ss@127.0.0.1:8000"
    for call in (direct, retry):
        assert call.kwargs["trust_env"] is False and call.kwargs["verify"] is True
        assert call.kwargs["timeout"] == 15.0
    assert "p%40ss" not in repr(front) + front.address


@pytest.mark.parametrize("response,reason", [
    (httpx.Response(200, text=" <!DOCTYPE HTML>synthetic-private"), "HTML"),
    (httpx.Response(200, text="<html>fake-auth"), "HTML"),
    (httpx.Response(200, json={"message": "fake-key"}), "JSON"),
    (httpx.Response(200, json={"ret": 0, "msg": "fake-pw"}), "JSON"),
    (httpx.Response(401, text=SUB_URL), "401"),
    (httpx.ConnectError(SUB_URL), "ConnectError"),
    (ValueError(SUB_URL), "Invalid"),
])
def test_explicit_proxy_never_bypassed_and_errors_are_private(monkeypatch, caplog, response, reason):
    caplog.set_level(logging.DEBUG)
    explicit = "http://127.0.0.1:8001"
    resolve = Mock(side_effect=AssertionError)
    monkeypatch.setattr(proxy_relay, "resolve_front_dialer", resolve)
    get = Mock(side_effect=[response])
    monkeypatch.setattr(httpx, "get", get)
    with pytest.raises(ValueError, match=reason) as exc:
        SubscriptionStore._fetch_subscription_url(SUB_URL, explicit)
    assert get.call_count == 1 and get.call_args.kwargs["proxy"] == explicit
    for value in ("synthetic-private", "fake-auth", "fake-key", "fake-pw"):
        assert value not in caplog.text + str(exc.value)


@pytest.mark.parametrize("url", ["ftp://panel.test", "https://", "http://host:bad/", "file:///local"])
def test_reject_invalid_url_before_request(url):
    with patch.object(httpx, "get", side_effect=AssertionError), pytest.raises(ValueError, match="URL"):
        SubscriptionStore._fetch_subscription_url(url)


def _b64(text):
    return base64.urlsafe_b64encode(text.encode()).decode().rstrip("=")


@pytest.mark.parametrize("width", [64, 76])
@pytest.mark.parametrize("data", [YAML_NODE, "http://user:pw@localhost:8800#%5BUS-East%5D\n" * 3])
def test_wrapped_base64_with_bom(width, data):
    wrapped = textwrap.fill(_b64("\ufeff" + data), width, break_on_hyphens=False)
    assert "\n" in wrapped
    nodes = parse_clash_content("\ufeff" + wrapped)
    assert nodes == parse_clash_content(data)
    assert nodes[0]["name"] == "[US-East]" and nodes[0]["port"] == 8800


def test_ss_sip002_legacy_and_ssr():
    ss = _b64("aes-256-gcm:one@two")
    old = _b64("aes-128-gcm:abc@host.test:1234")
    ssr = _b64("server.test:1234:origin:aes-256-cfb:plain:" + _b64("pw") + "/?remarks=" + _b64("ssr-node"))
    a, b, c, d = parse_clash_content("\n".join([
        f"ss://{ss}@[::1]:8388/?plugin=obfs-local%3Bobfs%3Dtls%3Bobfs-host%3Dhost.test#one",
        f"ss://{old}#two",
        "ss://aes-128-gcm:p%40ss%3A%2F@host.test:8388#three",
        f"ssr://{ssr}",
    ]))
    assert a["password"] == "one@two" and a["server"] == "::1"
    assert a["plugin"] == "obfs" and a["plugin-opts"] == {"mode": "tls", "host": "host.test"}
    assert b["password"] == "abc" and b["port"] == 1234
    assert c["password"] == "p@ss:/"
    assert d["type"] == "ssr" and d["name"] == "ssr-node" and d["password"] == "pw"


def test_modern_share_uri_options():
    vm = _b64(json.dumps({"add": "a.test", "port": "443", "id": "id", "net": "ws", "path": "/x"}))
    vmess, vless, trojan, hy, tuic, socks, https = parse_clash_content("\n".join([
        "vmess://" + vm,
        "vless://id@a.test:443?security=reality&pbk=pub&sid=01&flow=xtls-rprx-vision&type=httpupgrade&path=%2Fa",
        "trojan://pass@a.test?type=grpc&serviceName=test&sni=b.test",
        "hy2://p%40ss@a.test?mport=1000-2000&obfs=salamander&obfs-password=demo&sni=b.test",
        "tuic://id:pwd@a.test:443?alpn=h3&congestion_control=bbr&udp_relay_mode=native",
        "socks5://user:p%40ss@a.test:1080",
        "https://a.test",
    ]))
    assert vmess["ws-opts"]["path"] == "/x"
    assert vless["reality-opts"] == {"public-key": "pub", "short-id": "01"}
    assert vless["flow"] == "xtls-rprx-vision"
    assert vless["network"] == "ws" and vless["ws-opts"]["v2ray-http-upgrade"]
    assert trojan["grpc-opts"] == {"grpc-service-name": "test"} and trojan["sni"] == "b.test"
    assert hy["ports"] == "1000-2000" and hy["password"] == "p@ss" and hy["obfs-password"] == "demo"
    assert tuic["uuid"] == "id" and tuic["password"] == "pwd" and tuic["udp-relay-mode"] == "native"
    assert tuic["congestion-controller"] == "bbr"
    assert socks["password"] == "p@ss" and https["tls"] and https["port"] == 443


def test_hysteria_port_list_in_authority():
    node, = parse_clash_content("hysteria2://fixture@[::1]:443,8443-8445#local")
    assert (node["server"], node["port"], node["ports"]) == ("::1", 443, "443,8443-8445")


def test_malformed_nodes_filtered_at_import_and_runtime(tmp_path):
    node = {"type": "http", "name": " valid ", "server": " local.test ", "port": "1234"}
    nodes = [None, {}, "bad", node, dict(node, name=" "), dict(node, server=None), dict(node, name=42)]
    nodes += [dict(node, port=p) for p in (None, "", True, 1.5, -1, "0", "65536", "x")]
    clean = {"type": "http", "name": "valid", "server": "local.test", "port": 1234}
    assert parse_clash_content(yaml.safe_dump({"proxies": nodes})) == [clean]
    assert not parse_clash_content("http://:80\nhttp://a.test:0\nhttp://a.test:99999\nvmess://??")
    mgr = ClashManager(clash_dir=tmp_path)
    mgr.store._save({"s": {"proxies": nodes}})
    assert mgr.store.all_proxies() == [{**clean, "_sub_id": "s"}]
    mgr.store.all_proxies = Mock(return_value=nodes)
    assert yaml.safe_load(mgr._write_runtime_config().read_text(encoding="utf-8"))["proxies"] == [clean]


def test_incomplete_regex_is_literal_for_list_and_latency(tmp_path):
    mgr = ClashManager(clash_dir=tmp_path)
    mgr.store.add_or_update("fixture", yaml_content=YAML_NODE)
    assert mgr.list_nodes(pattern="[us")[0]["name"] == "[US-East]"
    assert mgr.list_nodes(pattern="east|jp")
    assert asyncio.run(mgr.test_nodes(pattern="[xyz")) == []


@pytest.mark.parametrize("ready", [True, False])
def test_lost_controller_restarts_once_and_checks_readiness(tmp_path, monkeypatch, ready):
    mgr = ClashManager(clash_dir=tmp_path)
    mgr._ctrl_port = 24100
    mgr._bindings["test"] = ProfileListenerBinding("test", "DIRECT", 24101)
    mgr._process = old = Mock(stderr=None)
    old.poll.return_value = None
    new = Mock(pid=321, stderr=None)
    new.poll.return_value = None
    session = MagicMock()
    session.__aenter__.return_value = session
    session.put.side_effect = aiohttp.ServerDisconnectedError()
    monkeypatch.setattr(aiohttp, "ClientSession", Mock(return_value=session))
    monkeypatch.setattr(clash, "get_mihomo_path", lambda _: "fixture")
    launch = Mock(return_value=new)
    monkeypatch.setattr(clash.subprocess, "Popen", launch)
    mgr._wait_for_controller = AsyncMock(return_value=ready)
    if ready:
        result = asyncio.run(mgr.ensure_running_and_sync())
        assert result["pid"] == 321 and not result["reloaded"]
        assert mgr._bindings["test"].port == 24101
    else:
        with pytest.raises(RuntimeError, match="failed to start"):
            asyncio.run(mgr.ensure_running_and_sync())
        assert mgr._process is None
        new.wait.assert_called_once()
    old.wait.assert_called_once()
    launch.assert_called_once()
    mgr._wait_for_controller.assert_awaited_once()


def test_rejected_config_is_not_a_transport_failure(tmp_path, monkeypatch):
    mgr = ClashManager(clash_dir=tmp_path)
    mgr._process = old = Mock()
    old.poll.return_value = None
    session = MagicMock()
    session.__aenter__.return_value = session
    session.put.return_value.__aenter__.return_value.status = 400
    monkeypatch.setattr(aiohttp, "ClientSession", Mock(return_value=session))
    with pytest.raises(RuntimeError, match="400"):
        asyncio.run(mgr.ensure_running_and_sync())
    assert mgr._process is old
    old.wait.assert_not_called()


def test_failed_listener_allocation_does_not_leave_stale_binding(tmp_path):
    mgr = ClashManager(clash_dir=tmp_path)
    mgr.ensure_running_and_sync = AsyncMock(side_effect=RuntimeError("failed to start"))
    with pytest.raises(RuntimeError):
        asyncio.run(mgr.allocate_for_profile("test", clash_node="DIRECT"))
    assert not mgr._bindings


@pytest.mark.parametrize("selector", [{"clash_filter": "US"}, {"clash_node": "US"}])
def test_clash_precedes_stale_proxy_and_geoip_uses_mixed_port(tmp_fp_home, selector, monkeypatch):
    mgr = BrowserManager(binary_override=sys.executable)
    mgr.settings.set("proxy_chain_dialer", "http://127.0.0.1:2")
    profile = mgr.store.create(name="fixture", geoip=True, webrtc_ip="auto", timezone=None, locale=None,
                               proxy_id="deleted", proxy="http://127.0.0.1:1", **selector)
    binding = ProfileListenerBinding(profile.id, "US", 24666)
    mgr.clash.allocate_for_profile = AsyncMock(return_value=binding)
    mgr.clash.release_for_profile = AsyncMock()
    mgr.proxies.get = Mock(side_effect=AssertionError)
    probe = AsyncMock(return_value=None)
    monkeypatch.setattr(proxy_relay.Upstream, "probe", probe)
    monkeypatch.setattr("fpbrowser.manager.ProxyRelay", Mock(side_effect=AssertionError))
    lookup = Mock(return_value=("America/Chicago", "en-US", "192.0.2.7"))
    monkeypatch.setattr("fpbrowser.engine.resolve_geo_with_ip", lookup)
    mgr._wait_for_cdp = AsyncMock(return_value={"Browser": "mock"})
    process = Mock(pid=os.getpid(), stderr=None)
    process.poll.return_value = None
    launch = Mock(return_value=process)
    monkeypatch.setattr("fpbrowser.manager.subprocess.Popen", launch)

    async def stop(*args, **kwargs):
        process.poll.return_value = 0
        mgr.process_guard.release_profile(profile.id)
        return {}

    monkeypatch.setattr(mgr.process_guard, "stop_profile_tree", stop)

    async def run():
        info = await mgr.start(profile.id)
        try:
            assert info["proxy"] == binding.proxy_url and info["webrtc_ip"] == "192.0.2.7"
            assert info["timezone"] == "America/Chicago" and info["locale"] == "en-US"
            assert f"--proxy-server={binding.proxy_url}" in launch.call_args.args[0]
            probe.assert_awaited_once_with(dialer="direct")
            lookup.assert_called_once_with(binding.proxy_url)
        finally:
            await mgr.stop(profile.id)
        mgr.clash.release_for_profile.assert_awaited_once_with(profile.id)

    asyncio.run(run())


def test_only_transport_teardown_noise_suppressed():
    loop = asyncio.new_event_loop()
    previous = Mock()
    loop.set_exception_handler(previous)
    try:
        install_asyncio_exception_filter(loop)
        installed = loop.get_exception_handler()
        install_asyncio_exception_filter(loop)
        assert loop.get_exception_handler() is installed
        message = "Exception in callback _ProactorBasePipeTransport._call_connection_lost(None)"
        for err in (ConnectionResetError(), ConnectionAbortedError(), BrokenPipeError(), OSError()):
            err.winerror = 10054
            loop.call_exception_handler({"message": message, "exception": err})
        previous.assert_not_called()
        for msg, exc in [(message, RuntimeError("real failure")), ("worker", ConnectionResetError())]:
            context = {"message": msg, "exception": exc}
            loop.call_exception_handler(context)
            previous.assert_called_with(loop, context)
    finally:
        loop.close()


def test_default_handler_receives_real_errors(caplog):
    async def run():
        install_asyncio_exception_filter()
        asyncio.get_running_loop().call_exception_handler({"message": "real failure", "exception": RuntimeError()})

    asyncio.run(run())
    assert "real failure" in caplog.text


def test_relay_close_tolerates_reset():
    writer = Mock()
    writer.close.side_effect = BrokenPipeError()
    writer.wait_closed = AsyncMock(side_effect=ConnectionResetError())
    asyncio.run(proxy_relay._finish_writer(writer))
    writer.wait_closed.assert_awaited_once()


def test_ip_purity_fallback_and_partial_results(monkeypatch, caplog):
    front = proxy_relay.Upstream.parse("http://127.0.0.1:8080")
    resolve = Mock(return_value=(front, False))
    monkeypatch.setattr(proxy_relay, "resolve_front_dialer", resolve)
    ips = [f"192.0.2.{i}" for i in range(1, 102)]
    row = {"query": ips[0], "status": "success"}
    result = httpx.Response(200, json=[row], request=httpx.Request("POST", "http://example.test"))
    client = MagicMock()
    client.return_value.__enter__.return_value.post.side_effect = [
        httpx.ReadTimeout("one"), result, httpx.ConnectError("two"), httpx.ConnectError("three")
    ]
    monkeypatch.setattr(httpx, "Client", client)
    assert proxy_service._query_ip_purity_batch(ips) == {ips[0]: row}
    assert resolve.call_count == 2
    resolve.assert_called_with("ip-api.com")
    assert [c.kwargs.get("proxy") for c in client.call_args_list] == [None, front.address] * 2
    assert all(not c.kwargs["trust_env"] and c.kwargs["timeout"] == 5 for c in client.call_args_list)
    assert "batch 2 failed" in caplog.text
    assert "[::1]" not in os.environ["NO_PROXY"]


def test_geoip_failed_download_closes_temp_file(tmp_path, monkeypatch):
    monkeypatch.setattr(httpx, "stream", Mock(side_effect=httpx.ConnectError("offline")))
    with pytest.raises(httpx.ConnectError):
        geoip._download_geoip_db(tmp_path / "fixture.mmdb")
    assert not list(tmp_path.iterdir())


def test_invalid_daemon_url_is_an_input_error():
    with pytest.raises(ValueError, match="FPBROWSER_API_URL"):
        DaemonClient("http://127.0.0.1:invalid")
