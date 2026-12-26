"""Offline workflow tests: disposable SQLite and a loopback CDP target only."""

from __future__ import annotations

import asyncio
import json
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from fpbrowser import workflow_recorder as studio
from fpbrowser.rpa import RPAStore

META = {"name": "Demo", "site_url": "https://example.invalid/", "account_user": "demo@example.invalid"}


def test_no_browser_automation_import(tmp_fp_home):
    # Other tests may already have imported browser dependencies in this process.
    subprocess.run(
        [sys.executable, "-c", "import sys, fpbrowser.workflow_recorder; "
         "assert not any(m.split('.')[0] == 'playwright' for m in sys.modules)"],
        check=True,
    )


def test_normalization_is_pure_and_store_compatible(tmp_db_path):
    raw = [
        {"type": "goto", "url": META["site_url"]},
        {"type": "goto", "url": META["site_url"]},
        {"type": "click", "tag": "input", "selector": "#one"},
        {"type": "type", "selector": "#one", "text": "a"},
        {"type": "type", "selector": "#one", "text": "ab"},
        {"type": "click", "selector": "#two"},
        {"type": "type", "selector": "#three", "text": "c"},
        {"type": "scroll", "delta_x": 4, "delta_y": 30},
        {"type": "scroll", "delta_x": -3, "delta_y": -15},
        {"type": "press_key", "key": "Enter"},
        {"type": "scroll", "delta_y": 12},
        {"type": "scroll", "delta_y": -12},
        {"type": "wait", "ms": 50},
        {"type": "extract", "selector": "#three"},
        {"type": "unknown"}, {"type": "eval_js"},
    ]
    original = json.dumps(raw)
    steps = studio.normalize_recorded_steps(raw)
    assert steps == [
        raw[0], raw[4], raw[5], raw[6], {"type": "scroll", "delta_x": 1, "delta_y": 15},
        raw[9], raw[12], raw[13],
    ]
    assert json.dumps(raw) == original
    store = RPAStore(tmp_db_path, seed_templates=False)
    assert store.create_workflow("Demo", steps)["steps"] == steps


def test_exact_parameterization():
    for field, value in {**META, "email_local": "demo"}.items():
        assert studio._parameterize_text(value, META, True) == "{{profile." + field + "}}"
        assert studio._parameterize_text(value, META, False) == value
        assert studio._parameterize_text(value, None, True) == value
        assert studio._parameterize_text("x" + value, META, True) == "x" + value
    for text in ("", "abc", "XY"):
        assert studio._parameterize_text(text, {"name": "XY", "account_user": "abc@x"}, True) == text


@pytest.mark.skipif(not shutil.which("node"), reason="Optional JS listener smoke test needs Node")
def test_installed_listener_masks_before_binding_and_tears_down():
    # Execute the actual injected JS against a minimal DOM, not just a string check.
    js = r"""
const bindings = [], handlers = {};
global.window = global;
window.top = window;
window.scrollX = window.scrollY = 0;
window.__fpStudioRecord = data => bindings.push(JSON.parse(data));
window.addEventListener = (name, fn, opts) => {
  if (handlers[name]) throw Error('duplicate listener');
  handlers[name] = fn;
  opts.signal.addEventListener('abort', () => delete handlers[name]);
};
global.CSS = {escape: s => s};
global.Element = class {
  constructor(type, id) { this.localName = 'input'; this.type = type; this.id = id; }
  getAttribute(key) { return ({'data-qa':'field', 'name':'entry', 'placeholder':'Text'})[key]; }
  matches() { return true; }
};
const fire = (name, target, isTrusted=true) => handlers[name]({target, isTrusted, key:'Enter'});
const password = new Element('password', 'random123456');
Object.defineProperty(password, 'value', {get() { throw Error('password value read'); }});
const user = new Element('text', 'user');
user.value = '';
""" + studio._RECORD_JS + ";\n" + studio._RECORD_JS + r""";
fire('click', user, false);
fire('click', user);
fire('focus', user);
user.value = 'changed';
fire('blur', user);
fire('focus', password);
fire('input', password);
password.type = 'text';
fire('change', password);
fire('blur', password);
fire('keydown', user, false);
fire('keydown', user);
window.scrollY += 15;
fire('scroll', window);
window.__fpStudioCleanup();
if (Object.keys(handlers).length || window.__fpStudioInstalled) throw Error('not cleaned');
console.log(JSON.stringify(bindings));
"""
    proc = subprocess.run(["node", "-"], input=js, encoding="utf-8", capture_output=True, check=True)
    items = json.loads(proc.stdout)
    assert [s["type"] for s in items] == ["click", "type", "type", "press_key", "scroll"]
    assert items[0]["selector"] == "#user" and items[1]["text"] == "changed"
    assert items[2]["text"] == "{{var.password}}" and items[2]["selector"] == '[data-qa="field"]'
    for step in items[:3]:
        assert step["selector"] == step["selectors"][0]
        assert 1 <= len(set(step["selectors"])) == len(step["selectors"]) <= 5
    assert items[-1]["delta_y"] == 15


class LocalCDP:
    def __init__(self):
        app = web.Application()
        app.router.add_get("/json/list", self.targets)
        app.router.add_get("/tab", self.socket)
        self.server = TestServer(app)
        self.sessions = []
        self.sockets = []
        self.closed = []
        self.no_page = False
        self.fail_method = None
        self.visible = True

    async def targets(self, request):
        ws = str(self.server.make_url("/tab").with_scheme("ws"))
        targets = [
            {"type": "worker", "url": "about:blank", "webSocketDebuggerUrl": ws + "-bad"},
            {"type": "page", "url": "devtools://tools", "webSocketDebuggerUrl": ws + "-bad"},
            {"type": "page", "url": "chrome-extension://x", "webSocketDebuggerUrl": ws + "-bad"},
            {"type": "page", "url": "https://missing.invalid/"},
        ]
        if not self.no_page:
            targets.append({"type": "page", "url": "https://start.invalid/", "webSocketDebuggerUrl": ws})
        return web.json_response(targets)

    async def socket(self, request):
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        self.sockets.append(ws)
        commands = []
        self.sessions.append(commands)
        async for msg in ws:
            cmd = msg.json()
            method, params = cmd["method"], cmd.get("params", {})
            commands.append((method, params))
            reply = {}
            if method == self.fail_method:
                await ws.send_json({"id": cmd["id"], "error": {"code": -1, "message": "rejected"}})
                continue
            if method == "Page.addScriptToEvaluateOnNewDocument":
                reply = {"identifier": "script-42"}
            elif method == "Runtime.evaluate":
                expr = params["expression"]
                if expr == "document.readyState":
                    value = "interactive"
                elif "getBoundingClientRect" in expr:
                    value = {"x": 24, "y": 36} if self.visible else None
                elif "getAttribute(attr)" in expr:
                    value = "Sample"
                else:
                    value = True
                reply = {"result": {"value": value}}
            await ws.send_json({"id": cmd["id"], "result": reply})
        self.closed.append(commands[-1][0] if commands else None)
        return ws

    async def emit(self, method, **params):
        await self.sockets[-1].send_json({"method": method, "params": params})

    async def record(self, **step):
        await self.emit("Runtime.bindingCalled", name="__fpStudioRecord", payload=json.dumps(step))


async def eventually(condition):
    async with asyncio.timeout(3):
        while not condition():
            await asyncio.sleep(0.01)


def test_recorder_cdp_lifecycle(tmp_fp_home):
    async def run():
        mock = LocalCDP()
        recorder = studio.WorkflowMacroRecorder()
        async with mock.server as server:
            url = str(server.make_url("/"))
            live = await recorder.start_recording(url, profile_id="demo", profile_meta=META)
            assert live["recording"] and live["target_url"] == "https://start.invalid/"
            assert live["step_count"] == 0
            with pytest.raises(ValueError, match="already active"):
                await recorder.start_recording(url, profile_id="other")
            session = mock.sessions[0]
            assert [name for name, _ in session] == [
                "Page.enable", "Runtime.enable", "Runtime.addBinding",
                "Page.addScriptToEvaluateOnNewDocument", "Runtime.evaluate",
            ]
            assert session[2][1]["name"] == "__fpStudioRecord"
            assert session[3][1]["source"] == session[4][1]["expression"]
            await mock.emit("Page.frameNavigated", frame={"url": live["target_url"]})
            await mock.emit("Page.frameNavigated", frame={"url": "about:blank"})
            await mock.emit("Page.frameNavigated", frame={"url": "https://frame.invalid", "parentId": "p"})
            await mock.emit("Runtime.bindingCalled", name="other", payload="{}")
            await mock.emit("Runtime.bindingCalled", name="__fpStudioRecord", payload="{")
            await mock.record(type="eval_js", expression="ignored")
            await mock.record(type="click", selector="#account", tag="input")
            await mock.record(type="type", selector="#account", text=META["account_user"])
            await mock.record(type="type", selectors=["#secret"], inputType="password",
                              text="SYNTHETIC-MUST-NOT-LEAK", value="SYNTHETIC-MUST-NOT-LEAK")
            await mock.emit("Page.frameNavigated", frame={"url": META["site_url"]})
            await eventually(lambda: recorder.status()["target_url"] == META["site_url"])
            status = recorder.status()
            assert status["step_count"] == 4 and "SYNTHETIC" not in json.dumps(status)
            status["steps"][1]["selectors"].clear()
            result = await recorder.stop_recording()
            assert result["step_count"] == 3 and not result["recording"]
            assert result["profile_id"] == "demo" and result["started_at"] == live["started_at"]
            assert result["steps"][0]["selectors"] == ["#account"]
            assert result["steps"][0]["text"] == "{{profile.account_user}}"
            assert result["steps"][1]["text"] == "{{var.password}}"
            assert result["steps"][2]["url"] == "{{profile.site_url}}"
            assert ("Page.removeScriptToEvaluateOnNewDocument", {"identifier": "script-42"}) in session
            assert any("__fpStudioCleanup()" in p.get("expression", "") for _, p in session)
            assert session[-1][0] == "Runtime.disable"
            assert not recorder.status()["recording"]
            await recorder.start_recording(url, profile_id="demo")
            await mock.sockets[-1].close()
            await eventually(lambda: not recorder.status()["recording"])
            assert (await recorder.stop_recording())["step_count"] == 0
            mock.no_page = True
            with pytest.raises(ValueError, match="No active browser tab found for recording"):
                await recorder.start_recording(url, profile_id="demo")
            mock.no_page, mock.fail_method = False, "Runtime.evaluate"
            with pytest.raises(RuntimeError, match="rejected"):
                await recorder.start_recording(url, profile_id="demo")
            assert mock.sessions[-1][-1][0] == "Runtime.disable"
            assert not recorder.status()["recording"]

    asyncio.run(run())


def test_same_profile_restart_resets_state_and_respects_opt_out(tmp_fp_home):
    async def run():
        recorder = studio.WorkflowMacroRecorder()
        mock = LocalCDP()
        async with mock.server as server:
            url = str(server.make_url("/"))
            await recorder.start_recording(url, profile_id="a", profile_meta=META)
            await mock.record(type="type", selector="#first", text=META["account_user"])
            await eventually(lambda: recorder.status()["step_count"] == 1)
            fresh = await recorder.start_recording(
                url, profile_id="a", profile_meta=META, parameterize=False,
            )
            assert fresh["steps"] == [] and mock.sessions[0][-1][0] == "Runtime.disable"
            await mock.record(type="type", selector="#second", text=META["name"])
            await mock.emit("Page.frameNavigated", frame={"url": META["site_url"]})
            await eventually(lambda: recorder.status()["step_count"] == 2)
            steps = (await recorder.stop_recording())["steps"]
            assert steps[0]["text"] == META["name"] and steps[1]["url"] == META["site_url"]

    asyncio.run(run())


class Manager:
    def __init__(self, port):
        self.port, self.peak = port, 0
        self.active, self.started, self.stopped = set(), [], []
        self.store = SimpleNamespace(get=self.get)

    def get(self, pid):
        if pid != "missing":
            return SimpleNamespace(name="Test " + pid, account_user=f"{pid}@example.invalid",
                                   site_url=META["site_url"])

    def get_running(self, pid):
        if pid in self.active:
            return SimpleNamespace(cdp_port=self.port)

    async def start(self, pid):
        self.active.add(pid)
        self.started.append(pid)
        self.peak = max(self.peak, len(self.active))
        await asyncio.sleep(0.01)
        return {"cdp_port": self.port, "already_running": pid == "race"}

    async def stop(self, pid):
        await asyncio.sleep(0.01)
        self.active.remove(pid)
        self.stopped.append(pid)


def test_rolling_waves_50_real_sockets(tmp_db_path):
    async def run():
        mock = LocalCDP()
        async with mock.server as server:
            manager = Manager(server.port)
            store = RPAStore(tmp_db_path, seed_templates=False)
            runner = studio.FastCDPWorkflowRunner(manager, store)
            pids = [f"user-{i}" for i in range(50)]
            result = await runner.start_fast_run(
                profile_ids=pids, concurrency=10, auto_start=True, auto_stop=True, wait=True,
                steps=[{"type": "type", "selector": "#email", "text": "{{profile.account_user}}"}],
            )
            assert manager.peak == 10 and not manager.active
            assert sorted(manager.started) == sorted(manager.stopped) == sorted(pids)
            await eventually(lambda: len(mock.closed) == 50)
            assert mock.closed == ["Runtime.disable"] * 50
            typed = [p["text"] for calls in mock.sessions for method, p in calls if method == "Input.insertText"]
            assert sorted(typed) == sorted(f"{pid}@example.invalid" for pid in pids)
            assert result == store.get_run(result["id"]) == store.list_runs()[0]
            assert result["status"] == "succeeded" and result["trigger"] == "fast_cdp"
            assert result["finished_at"] and len(result["results"]) == 50
            assert all(item["status"] == "succeeded" for item in result["results"].values())
            assert "@example.invalid" not in json.dumps(result)
            await runner.shutdown()

    asyncio.run(run())


def test_stored_workflow_and_partial_run(tmp_db_path):
    async def run():
        mock = LocalCDP()
        async with mock.server as server:
            manager = Manager(server.port)
            manager.active.add("open")
            store = RPAStore(tmp_db_path, seed_templates=False)
            runner = studio.FastCDPWorkflowRunner(manager, store)
            wf = store.create_workflow("Stored", [
                {"type": "goto", "url": "{{profile.site_url}}"},
                {"type": "wait", "min_ms": 1, "max_ms": 2},
                {"type": "click", "selector": "#bad", "selectors": ["#bad", ".fallback"]},
                {"type": "scroll", "delta_x": -2, "delta_y": 100},
                {"type": "extract", "selector": "h1", "attribute": "title", "save_as": "heading"},
                {"type": "type", "selector": "#message",
                 "text": "{{profile.id}} {{profile.name}} {{profile.email_local}} {{heading}} {{var.one}} {{two}}"},
                *({"type": "press_key", "key": key} for key in ["Enter", "Tab", "Escape", "Backspace", "Space"]),
            ], variables={"one": "first", "two": "old"})
            result = await runner.start_fast_run(
                workflow_id=wf["id"], profile_ids=["missing", "open", "closed"], auto_stop=True,
                variables={"two": "second"}, concurrency=99, wait=True,
            )
            assert result["workflow_name"] == "Stored" and result["concurrency"] == 30
            assert result["status"] == "partial" and store.get_workflow(wf["id"])["last_run_at"]
            profiles = result["results"]
            assert profiles["missing"]["error"] == "profile_not_found"
            assert profiles["closed"]["error"] == "Profile is not running (enable auto_start to launch automatically)"
            assert profiles["open"]["extracted"] == {"heading": "Sample"}
            assert all(log["ok"] for log in profiles["open"]["steps"])
            calls = mock.sessions[0]
            assert ("Page.navigate", {"url": META["site_url"]}) in calls
            assert any(".fallback" in p.get("expression", "") for _, p in calls)
            mouse = [p for method, p in calls if method == "Input.dispatchMouseEvent"]
            assert [p["type"] for p in mouse] == ["mouseMoved", "mousePressed", "mouseReleased", "mouseWheel"]
            assert mouse[1] == {"type": "mousePressed", "x": 24, "y": 36, "button": "left", "clickCount": 1}
            assert (mouse[-1]["deltaX"], mouse[-1]["deltaY"]) == (-2, 100)
            assert ("Input.insertText", {"text": "open Test open open Sample first second"}) in calls
            assert any("dispatchEvent" in p.get("expression", "") for _, p in calls)
            keys = [p for method, p in calls if method == "Input.dispatchKeyEvent"]
            assert [k["type"] for k in keys] == ["keyDown", "keyUp"] * 5
            assert [k["windowsVirtualKeyCode"] for k in keys[::2]] == [13, 9, 27, 8, 32]
            assert not manager.stopped and not manager.started
            assert await runner.cancel_run(result["id"]) == result

    asyncio.run(run())


def test_cancel_shutdown_and_failure_cleanup(tmp_db_path):
    async def run():
        mock = LocalCDP()
        async with mock.server as server:
            manager = Manager(server.port)
            store = RPAStore(tmp_db_path, seed_templates=False)
            runner = studio.FastCDPWorkflowRunner(manager, store)
            for pid in ("cancel", "shutdown"):
                pending = await runner.start_fast_run(
                    profile_ids=[pid, "queued"], concurrency=0, auto_start=True, auto_stop=True,
                    steps=[{"type": "scroll"}, {"type": "wait", "ms": 60000}, {"type": "press_key", "key": "Tab"}],
                )
                assert pending["status"] == "running" and pending["concurrency"] == 1
                await eventually(lambda: len(mock.sessions) > len(manager.stopped) and mock.sessions[-1])
                if pid == "cancel":
                    await asyncio.wait_for(runner.cancel_run(pending["id"]), timeout=2)
                else:
                    await asyncio.wait_for(runner.shutdown(), timeout=2)
                final = store.get_run(pending["id"])
                assert final["status"] == "cancelled" and final["finished_at"]
                assert {r["status"] for r in final["results"].values()} == {"cancelled"}
                assert [m for m, _ in mock.sessions[-1]] == ["Input.dispatchMouseEvent", "Runtime.disable"]
                assert pid in manager.stopped and "queued" not in manager.started
            mock.visible = False
            failed = await runner.start_fast_run(
                profile_ids=["race", "new"], auto_start=True, auto_stop=True, wait=True,
                steps=[{"type": "click", "selector": "missing", "timeout_ms": 40}],
            )
            assert failed["status"] == "failed" and manager.active == {"race"}
            assert failed["results"]["new"]["steps"][0]["ok"] is False
            assert all(calls[-1][0] == "Runtime.disable" for calls in mock.sessions)
            mock.no_page = True
            failed = await runner.start_fast_run(profile_ids=["no-tab"], steps=[{"type": "wait"}],
                                                 auto_start=True, auto_stop=True, wait=True)
            assert failed["status"] == "failed" and "no-tab" in manager.stopped

    asyncio.run(run())


def test_invalid_inputs_create_no_runs(tmp_db_path):
    async def run():
        store = RPAStore(tmp_db_path, seed_templates=False)
        runner = studio.FastCDPWorkflowRunner(None, store)
        for ids in ([], ["../invalid"], ["valid"] * 201, "not-a-list"):
            with pytest.raises(ValueError):
                await runner.start_fast_run(profile_ids=ids, steps=[{"type": "wait"}])
        for steps in ([], [{}], [{"type": "eval_js"}], [{"type": "wait"}] * 201):
            with pytest.raises(ValueError):
                await runner.start_fast_run(profile_ids=["p"], steps=steps)
        with pytest.raises(KeyError):
            await runner.start_fast_run(profile_ids=["p"], workflow_id="unknown")
        with pytest.raises(KeyError):
            await runner.cancel_run("unknown")
        assert not store.list_runs()

    asyncio.run(run())


def test_unresolved_password_and_replaced_window(tmp_db_path):
    async def run():
        mock = LocalCDP()
        async with mock.server as server:
            manager = Manager(server.port)

            async def start(pid):
                manager.get_running = lambda _pid: SimpleNamespace(process=SimpleNamespace(pid=2))
                return {"pid": 1, "cdp_port": server.port}

            manager.start = start
            runner = studio.FastCDPWorkflowRunner(manager, RPAStore(tmp_db_path, seed_templates=False))
            result = await runner.start_fast_run(
                profile_ids=["p"], wait=True, auto_start=True, auto_stop=True,
                steps=[{"type": "type", "selector": "#secret", "text": "{{var.password}}"}],
            )
            assert result["status"] == "failed" and not manager.stopped
            assert "password variable" in result["results"]["p"]["error"]
            assert [method for method, _ in mock.sessions[0]] == ["Runtime.disable"]

    asyncio.run(run())


def test_zero_tab_auto_recovery_and_multi_tab_recording(tmp_fp_home):
    """Regression test: 0-tab browser auto-creates a tab, and newly opened '+' tabs attach live."""
    async def run():
        created_urls: list[str] = []
        tabs: list[dict] = []

        app = web.Application()
        sockets: dict[str, web.WebSocketResponse] = {}

        async def handle_list(_request):
            return web.json_response(tabs)

        async def handle_new(request):
            raw_q = request.query_string or "about:blank"
            created_urls.append(raw_q)
            tid = f"tab-{len(tabs) + 1}"
            ws_url = str(server.make_url(f"/ws/{tid}").with_scheme("ws"))
            entry = {"id": tid, "type": "page", "url": raw_q, "webSocketDebuggerUrl": ws_url}
            tabs.append(entry)
            return web.json_response(entry)

        async def handle_ws(request):
            tid = request.match_info["tid"]
            ws = web.WebSocketResponse()
            await ws.prepare(request)
            sockets[tid] = ws
            async for msg in ws:
                cmd = msg.json()
                method = cmd["method"]
                reply = {"identifier": f"s-{tid}"} if method == "Page.addScriptToEvaluateOnNewDocument" else {"result": {"value": True}}
                await ws.send_json({"id": cmd["id"], "result": reply})
            return ws

        app.router.add_get("/json/list", handle_list)
        app.router.add_put("/json/new", handle_new)
        app.router.add_get("/ws/{tid}", handle_ws)

        recorder = studio.WorkflowMacroRecorder()
        async with TestServer(app) as server:
            cdp_base = str(server.make_url("/"))
            # Starts with 0 tabs -> must auto-open via PUT /json/new instead of raising!
            st = await recorder.start_recording(
                cdp_base,
                profile_id="p-zero",
                profile_meta={**META, "open_url": "https://inbox.invalid/"},
            )
            assert st["recording"] is True
            assert created_urls == ["https://inbox.invalid/"]
            assert "tab-1" in sockets

            # User opens a second '+' tab to register on wb.invalid
            ws2_url = str(server.make_url("/ws/tab-2").with_scheme("ws"))
            tabs.append({"id": "tab-2", "type": "page", "url": "https://wb.invalid/signup", "webSocketDebuggerUrl": ws2_url})
            await eventually(lambda: "tab-2" in recorder._pages)

            # Emit input & click on Tab 2
            await sockets["tab-2"].send_json({
                "method": "Runtime.bindingCalled",
                "params": {
                    "name": "__fpStudioRecord",
                    "payload": json.dumps({"type": "type", "selector": "#email", "text": META["account_user"]}),
                },
            })
            await sockets["tab-2"].send_json({
                "method": "Runtime.bindingCalled",
                "params": {
                    "name": "__fpStudioRecord",
                    "payload": json.dumps({"type": "click", "selector": "button#submit", "tag": "button", "label": "注册"}),
                },
            })
            await eventually(lambda: recorder.status()["step_count"] >= 3)
            res = await recorder.stop_recording()
            assert res["steps"] == [
                {"type": "goto", "url": "https://wb.invalid/signup", "wait_until": "domcontentloaded", "label": "打开新标签页"},
                {"type": "type", "label": "", "selector": "#email", "selectors": ["#email"], "text": "{{profile.account_user}}", "clear": True},
                {"type": "click", "label": "注册", "selector": "button#submit", "selectors": ["button#submit"], "tag": "button"},
            ]

    asyncio.run(run())


def test_gui_launch_omits_keep_alive_zombie_flag(tmp_path):
    from fpbrowser.engine import build_launch_args
    from fpbrowser.profiles import BrowserProfile

    fake_chrome = tmp_path / "chrome.exe"
    fake_chrome.write_bytes(b"MZ")
    prof = BrowserProfile(id="p-gui", name="GUI Test")
    gui_args = build_launch_args(
        prof,
        binary_override=str(fake_chrome),
        cdp_port=19201,
        headless=False,
        skip_network_lookup=True,
        settings={"high_density_mode": False},
    ).args
    headless_args = build_launch_args(
        prof,
        binary_override=str(fake_chrome),
        cdp_port=19201,
        headless=True,
        skip_network_lookup=True,
        settings={"high_density_mode": False},
    ).args
    assert "--aliasmode-keep-alive" not in gui_args
    assert "--aliasmode-keep-alive" in headless_args

