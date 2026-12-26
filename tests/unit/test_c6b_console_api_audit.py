"""C6B console contracts and offline regressions; no shared profiles or proxy traffic."""

import asyncio
import io
import json
import re
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from aiohttp.test_utils import TestClient, TestServer, make_mocked_request

from fpbrowser import context as ctx, logging_setup
from fpbrowser.bookmarks import inject_bookmarks_to_profile_dir
from fpbrowser.routes_sync_rpa import DISABLE_SCHEDULER_KEY
from fpbrowser.rpa import RPAEngine, RPAStore
from fpbrowser.server import create_app
from fpbrowser.syncer import WebSocketCDPSession, WindowSyncer
from fpbrowser.transfer import import_profile_bundle, import_profiles_csv, import_profiles_json

WEB = Path(__file__).resolve().parents[2] / "fpbrowser" / "web"
JS = (WEB / "app.js").read_text(encoding="utf-8")


class ConsoleDOM(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = set()
        self.refs = set()

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if "id" in attr:
            assert attr["id"] not in self.ids, attr["id"]
            self.ids.add(attr["id"])
        for key in ("data-close", "data-input", "aria-labelledby", "aria-describedby"):
            if key in attr:
                self.refs.update(attr[key].split())
        for key, prefix in (("data-view", "view-"), ("data-etab", "etab-"), ("data-rtab", "rtab-")):
            if key in attr:
                self.refs.add(prefix + attr[key])


def test_static_dom_contract():
    dom = ConsoleDOM()
    dom.feed((WEB / "index.html").read_text(encoding="utf-8"))
    selectors = re.findall(r"""(?:\${1,2}|onBusyClick|onBusyRow)\(\s*["'`]#([\w-]+)(?![\w$-])""", JS)
    dialogs = re.findall(r"""(?:openModal|closeModal)\(["']([\w-]+)["']\)""", JS)
    assert len(set(selectors)) > 200
    assert not (set(selectors) | set(dialogs) | dom.refs) - dom.ids


def console_requests():
    # Fail on new indirect calls, rather than silently skipping unrecognized syntax.
    for call in re.finditer(r"\b(?:api|safeApi|fetch)\(\s*", JS):
        tail = JS[call.end():]
        if tail.startswith("path,"):  # helper declarations and forwarding calls
            continue
        path = re.match(r"""(["'`])(/.*?)\1""", tail)
        assert path, tail[:120]
        value = path[2].split("?", 1)[0].removesuffix("${query}")
        url = re.sub(r"\$\{[^}]+\}", "fixture-id", value)
        options = tail[path.end():].lstrip()
        method = "GET"
        if options.startswith(",") and call[0].startswith("api("):
            opts = re.match(r",\s*\{([^{}]*)", options)
            assert opts, options[:100]
            verb = re.search(r"""\bmethod:\s*["']([A-Z]+)["']""", opts[1])
            if verb:
                method = verb[1]
            else:
                assert "rawResponse" in opts[1], options[:100]
        yield method, url


def test_static_route_contract(tmp_fp_home):
    async def run():
        app = create_app(api_token="")
        routes = set(console_requests())
        assert len(routes) >= 70
        for method, url in sorted(routes):
            match = await app.router.resolve(make_mocked_request(method, url, app=app))
            assert match.http_exception is None, (method, url, match.http_exception)
            assert match.route.method == method
            # A missing static GET must not silently match a generic /{id} route.
            assert all(value == "fixture-id" for value in match.values()), (method, url, match)

    asyncio.run(run())


def app_for_test():
    app = create_app(api_token="")
    app[DISABLE_SCHEDULER_KEY] = True
    return app


@pytest.mark.parametrize("url", [
    "/groups", "/proxies", "/kernels/register", "/bookmarks", "/extensions/import",
    "/transfer/profiles/import", "/rpa/workflows", "/sync/start", "/clash/subscriptions",
    "/window-layout/control", "/browser/list",
])
def test_optional_and_invalid_bodies(tmp_fp_home, url):
    async def run():
        async with TestClient(TestServer(app_for_test())) as client:
            for raw in (b"", b" \n", b"{", b"[]", b"null", b"false", b'"text"', b"1"):
                response = await client.post(url, data=raw, headers={"Content-Type": "application/json"})
                data = await response.json()
                if url == "/browser/list":
                    assert response.status == 200
                    assert data["success"] == (not raw.strip())
                else:
                    assert response.status == 400, (url, raw, response.status, data)
                    assert data["error"]

    asyncio.run(run())


def test_error_mapping_and_startup(tmp_fp_home, monkeypatch):
    install = Mock()
    monkeypatch.setattr(logging_setup, "install_asyncio_exception_filter", install, raising=False)

    async def run():
        async with TestClient(TestServer(app_for_test())) as client:
            install.assert_called_once_with(asyncio.get_running_loop())
            for url in ("/profiles/missing", "/bookmarks/missing", "/extensions/missing",
                        "/rpa/workflows/missing", "/rpa/runs/missing"):
                assert (await client.get(url)).status == 404
            for url in ("/groups/missing", "/proxies/missing", "/profiles/missing", "/kernels/missing"):
                assert (await client.delete(url)).status == 404
            assert (await client.get("/clash/nodes", params={"filter": "[US"})).status == 200
            assert (await client.post("/clash/test", json={"timeout_ms": "bad"})).status == 400
            assert (await client.post("/clash/subscriptions", json={
                "file_path": str(tmp_fp_home / "missing.yaml"),
            })).status == 404
            assert (await client.put("/profiles")).status == 405
            assert (await client.post("/profiles/batch/stop", data=b"")).status == 200

    asyncio.run(run())


def test_stop_reassign_unbind_restore_and_purge(tmp_fp_home, monkeypatch):
    async def run():
        app = app_for_test()
        manager = ctx.get_manager(app)
        group = manager.groups.create("Group")
        proxy = manager.proxies.create(host="localhost", port=9876)
        first, second, active = [
            manager.store.create(name=str(i), group_id=group.id, proxy_id=proxy.id).id for i in range(3)
        ]
        running = {first, second}
        stopped = []

        async def stop(pid):
            if pid in running:
                assert manager.store.get(pid) is not None  # not soft-deleted yet
                stopped.append(pid)
                running.remove(pid)
                return True
            return False

        monkeypatch.setattr(manager, "stop", stop)
        async with TestClient(TestServer(app)) as client:
            assert (await client.delete(f"/profiles/{first}?permanent=false")).status == 200
            assert (await client.post("/profiles/batch/delete", json={"ids": [second]})).status == 200
            assert stopped == [first, second]
            assert manager.store.get(first) is None and manager.store.get(second) is None
            assert (await client.delete("/groups/default")).status == 400
            assert (await (await client.delete(f"/groups/{group.id}")).json())["reassigned_profiles"] == 3
            result = await (await client.delete(f"/proxies/{proxy.id}")).json()
            assert result["unbound_profiles"] == 3
            for pid in (first, second, active):
                stored = manager.store.get(pid, include_deleted=True)
                assert stored.proxy_id is None and stored.group_id == "default"
            assert (await client.post("/recycle-bin/restore", json={"ids": [first]})).status == 200
            assert manager.store.get(first).proxy_id is None
            for ids in ([active], [second, first], "bad", None, [[]]):
                assert (await client.post("/recycle-bin/empty", json={"ids": ids})).status == 400
            assert (await (await client.post("/recycle-bin/empty", json={"ids": []})).json())["purged"] == []
            assert (await (await client.post("/recycle-bin/empty", json={})).json())["purged"] == [second]
            assert manager.store.get(active) and manager.store.get(first)

    asyncio.run(run())


def test_profile_page_and_nullable_fields(tmp_fp_home):
    async def run():
        app = app_for_test()
        manager = ctx.get_manager(app)
        manager.store.create(name="Other", tags=["hidden"])
        item = manager.store.create(name="Visible", tags=["show"], screen_width=1200)
        async with TestClient(TestServer(app)) as client:
            result = await (await client.get("/profiles?limit=1&tag=show&include_index=1")).json()
            assert result["total"] == 1
            assert {p["name"] for p in result["index"]} == {"Other", "Visible"}
            assert all("account_pass" not in p for p in result["index"])
            path = f"/profiles/{item.id}"
            for bad in (0, -1, 1.5, False, "NaN"):
                assert (await client.patch(path, json={"screen_width": bad})).status == 400
            fields = ("screen_width", "screen_height", "hardware_concurrency", "device_memory",
                      "anchor", "locale", "timezone", "kernel_id", "geolocation", "webrtc_ip")
            saved = await (await client.patch(path, json=dict.fromkeys(fields))).json()
            assert all(saved[field] is None for field in fields)

    asyncio.run(run())


def test_offline_proxy_formats_and_subscription(tmp_fp_home):
    async def run():
        async with TestClient(TestServer(app_for_test())) as client:
            text = "localhost:1234:u:p\nu:p@localhost:1235\nsocks5://localhost:1236\nhttp://localhost:1237"
            batch = await (await client.post("/proxies/batch", json={"text": text})).json()
            assert batch["imported"] == 4
            assert [px["port"] for px in batch["proxies"]] == [1234, 1235, 1236, 1237]
            sid = "local"
            url = f"/clash/subscriptions/{sid}"
            sub = {"name": "Test", "sub_id": sid,
                   "yaml_content": "proxies:\n  - {name: Example, type: http, server: localhost, port: 9999}"}
            assert (await client.post("/clash/subscriptions", json=sub)).status == 201
            nodes = await (await client.get("/clash/nodes")).json()
            assert nodes["nodes"][0]["sub_id"] == sid
            assert (await (await client.post(url + "/refresh")).json())["refreshed"][0]["skipped"]
            assert (await client.delete(url)).status == 200
            assert not (await (await client.get("/clash/nodes")).json())["nodes"]

    asyncio.run(run())


def test_import_validation_and_unicode(profile_store, tmp_path):
    imported = import_profiles_csv(profile_store, "\ufeffname,notes\n中文,正常\n,extra,column\n")
    assert imported["imported"] == 1 and imported["errors"][0]["row"] == 3
    with pytest.raises(ValueError):
        import_profiles_csv(profile_store, "wrong,header\n1,2")
    data = import_profiles_json(profile_store, '\ufeff[{"name":"测试"}, {}, false]')
    assert data["imported"] == 1 and len(data["errors"]) == 2
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("bundle_manifest.json", json.dumps({"profiles": [{"id": "dup"}] * 2}))
    with pytest.raises(ValueError):
        import_profile_bundle(profile_store, buf.getvalue())
    assert profile_store.get("dup") is None
    directory = tmp_path / "测试目录"
    bookmarks = directory / "Default" / "Bookmarks"
    bookmarks.parent.mkdir(parents=True)
    bookmarks.write_bytes(b"unfinished")
    with pytest.raises(ValueError):
        inject_bookmarks_to_profile_dir(directory, [], merge=True)
    assert bookmarks.read_bytes() == b"unfinished"


def test_failed_follower_and_closed_socket_cleanup():
    async def run():
        session = WebSocketCDPSession("ws://localhost")
        session._ws = SimpleNamespace(send=AsyncMock(side_effect=ConnectionError), close=AsyncMock())
        with pytest.raises(ConnectionError):
            await session.send("Page.enable")
        assert not session._pending
        await session.close()
        sessions = {name: SimpleNamespace(connected=True, close=AsyncMock(), send=AsyncMock(return_value={}))
                    for name in ("master", "closed", "open")}
        sessions["closed"].send.side_effect = ConnectionError("closed")

        async def factory(pid):
            return sessions[pid]

        syncer = WindowSyncer(None, session_factory=factory)
        syncer._setup_master = AsyncMock()
        status = await syncer.start("master", ["closed", "open"])
        assert status["connected_slaves"] == ["open"]
        sessions["closed"].close.assert_awaited_once()
        await syncer.detach_profile("open")
        assert not syncer.status()["running"]
        for sess in sessions.values():
            sess.close.assert_awaited_once()

    asyncio.run(run())


def test_rpa_target_closes(tmp_fp_home):
    async def run():
        store = RPAStore(seed_templates=False)
        manager = SimpleNamespace(goto=AsyncMock(side_effect=ConnectionError("window closed")))
        engine = RPAEngine(manager, store)
        wf = store.create_workflow("Local", [{"type": "goto", "url": "about:blank"}])
        result = await engine.start_run(wf["id"], ["sample"], wait=True)
        assert result["status"] == "failed"
        assert "window closed" in result["results"]["sample"]["error"]
        await engine.shutdown()
        assert not engine.list_active_run_ids()

    asyncio.run(run())


def test_disconnect_and_input_errors(tmp_fp_home, monkeypatch):
    async def run():
        app = app_for_test()
        mgr = ctx.get_manager(app)
        monkeypatch.setattr(mgr.syncer, "start", AsyncMock(side_effect=ConnectionError("closed")))
        with_file = tmp_fp_home / "测试.zip"
        with_file.write_bytes(b"not a zip file")
        async with TestClient(TestServer(app)) as client:
            for url, body, expected in [
                ("/sync/start", {"master_id": "a", "slave_ids": ["b"]}, 409),
                ("/profiles", {"proxy_id": "missing"}, 404),
                ("/profiles", {"clash_filter": ["x"]}, 400),
                ("/profiles", {"deleted_at": "never"}, 400),
                ("/extensions/import", {"source_path": str(with_file)}, 400),
                ("/transfer/bundle/import", {"zip_path": str(with_file)}, 400),
                ("/rpa/workflows", {"name": "w", "steps": [], "variables": []}, 400),
                ("/rpa/workflows", {"name": "w", "schedule": {"profile_ids": "sample"}}, 400),
            ]:
                resp = await client.post(url, json=body)
                assert resp.status == expected, (url, await resp.text())

    asyncio.run(run())


def test_sync_start_cancellation_cleanup():
    async def run():
        connecting = asyncio.Event()
        sessions = {name: SimpleNamespace(connected=True, close=AsyncMock())
                    for name in ("master", "open", "busy")}

        async def factory(pid):
            return sessions[pid]

        async def setup(pid, session):
            if pid == "busy":
                connecting.set()
                await asyncio.Event().wait()
            return SimpleNamespace(session=session)

        syncer = WindowSyncer(None, session_factory=factory)
        syncer._setup_master = AsyncMock()
        syncer._setup_slave = setup
        task = asyncio.create_task(syncer.start("master", ["open", "busy"]))
        await asyncio.wait_for(connecting.wait(), timeout=2)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert not syncer.status()["running"]
        for session in sessions.values():
            session.close.assert_awaited_once()

    asyncio.run(run())
