"""Offline regressions for the desktop console; use the actual JS, not a second pager."""

import re
from pathlib import Path

from test_c10b_adspower_ui import run_js


WEB = Path(__file__).resolve().parents[2] / "fpbrowser" / "web"


def test_scroll_owners_batch_placement_and_theme_contrast():
    html = (WEB / "index.html").read_text(encoding="utf-8")
    css = (WEB / "styles.css").read_text(encoding="utf-8")
    assert html.index('id="profiles-table"') < html.index('id="profile-batch-bar"') < html.index('id="profiles-pagination"')
    assert "data-clear-selection" in html
    assert re.search(r"\.view\s*\{[^}]*min-height:\s*0;[^}]*overflow-y:\s*auto", css)
    assert re.search(r"\.profile-scroll\s*\{[^}]*overflow:\s*auto", css)
    assert re.search(r"\.etab-pane\.active\s*\{[^}]*overflow-y:\s*auto", css)
    assert re.search(r"\.fp-card-body\s*\{[^}]*overflow-y:\s*auto", css)

    # Solid buttons retain white text in both themes. Check the actual colors.
    def contrast_on_white(hex_color):
        rgb = [channel / 255 for channel in bytes.fromhex(hex_color)]
        linear = [x / 12.92 if x <= 0.04045 else ((x + 0.055) / 1.055) ** 2.4 for x in rgb]
        luminance = sum(k * v for k, v in zip((0.2126, 0.7152, 0.0722), linear))
        return 1.05 / (luminance + 0.05)

    dark = css.split('[data-theme="dark"] {', 1)[1].split("}", 1)[0]
    for token in ("accent-solid", "accent-hover"):
        color = re.search(rf"--{token}:\s*#([0-9a-fA-F]{{6}});", dark)
        assert color and contrast_on_white(color[1]) >= 4.5


def test_page_shrink_selection_and_network_filter():
    run_js("""
        (async () => {
          document.activeElement = {matches: () => true}; // checked row still has focus
          document.querySelector = () => null;
          const errors = [], offsets = [];
          toast = message => errors.push(message);
          schedulePoll = renderShell = renderProfiles = renderGroups = renderProxies =
            refreshClashFilter = renderExtensions = renderBookmarks = renderSync =
            renderRPA = renderAI = renderSettings = renderRecycle = () => {};
          const inventory = Array.from({length:6}, (_, i) => ({id:String(i), proxy_id: i < 2 ? "test" : ""}));
          state.sysInfo = {counts:{profiles:6}};
          api = async path => {
            if (path === "/system/info") return state.sysInfo;
            if (!path.startsWith("/profiles?")) return {};
            const query = new URL(path, "http://local.invalid").searchParams;
            const offset = Number(query.get("offset"));
            offsets.push(query.get("offset"));
            return {profiles:inventory.slice(offset), total:inventory.length, index:inventory};
          };
          state.page = 3;
          state.selectedIds = new Set(["gone", "1"]);
          await refreshAll({background:true});
          assert.deepEqual(errors, []);
          assert.deepEqual(offsets, ["100", "0"]);
          assert.equal(state.page, 1);
          assert.equal(state.profiles.length, 6);
          assert.deepEqual([...state.selectedIds], ["1"]);
          state.networkFilter = "static";
          state.page = 3;
          state.selectedIds.add("4");
          await refreshAll({background:true});
          assert.equal(offsets.at(-1), null);
          assert.equal(state.page, 1);
          assert.equal(state.totalProfiles, 2);
          assert.deepEqual([...state.selectedIds], ["1"]);
          inventory[1] = {id:"replacement", proxy_id:"test"};
          await refreshAll({background:true});
          assert.deepEqual(errors, []);
          assert.equal(state.selectedIds.size, 0);
        })().catch(e => { console.error(e); process.exitCode = 1; });
    """)


def test_audit_page_clamps_and_ignores_late_responses():
    run_js("""
        (async () => {
          document.querySelector = () => ({value: ""});
          const offsets = [];
          renderAuditLogs = () => {};
          state.auditPage = 2;
          safeApi = async path => {
            const n = new URL(path, "http://local.invalid").searchParams.get("offset");
            offsets.push(n);
            return {entries:n === "0" ? [1,2,3,4,5,6] : [], total:6};
          };
          await refreshAuditLogs();
          assert.deepEqual(offsets, ["100","0"]);
          assert.equal(state.auditPage, 0);
          assert.equal(state.auditLogs.length, 6);
          let resolveOld;
          safeApi = () => new Promise(resolve => {resolveOld = resolve;});
          const pending = refreshAuditLogs();
          safeApi = async () => ({entries:[], total:0});
          await refreshAuditLogs();
          resolveOld({entries:["stale"], total:1});
          await pending;
          assert.equal(state.auditTotal, 0);
          assert.deepEqual(state.auditLogs, []);
        })().catch(e => { console.error(e); process.exitCode = 1; });
    """)


def test_popover_bounds_respect_table_footer():
    run_js("""
        global.innerWidth = 1280;
        global.innerHeight = 800;
        document.querySelector = () => ({getBoundingClientRect: () => ({bottom:690})});
        let focused = false;
        const menu = {offsetWidth:180, offsetHeight:130, style:{},
          querySelector:() => ({focus(){focused = true;}})};
        for (const [top,right] of [[650,1250],[100,100],[600,1350]]) {
          positionProfileMenu({getBoundingClientRect:()=>({top,bottom:top+26,right})}, menu);
          const x = parseFloat(menu.style.left), y = parseFloat(menu.style.top);
          assert.ok(x >= 4 && x + menu.offsetWidth <= innerWidth - 4);
          assert.ok(y >= 4 && y + menu.offsetHeight <= 690);
          assert.ok(top > 500 ? y + menu.offsetHeight < top : y > top+26);
          assert.ok(focused);
        }
    """)


def test_api_translates_known_errors_without_losing_context_or_cancellation():
    run_js("""
        (async () => {
          for (const [detail,hint] of [
            ["Failed to fetch", "本地服务"],
            ["No active browser tab found for recording", "标签页"],
            ["Recorder is already active; stop current recording first", "停止当前录制"],
            ["Profile is not running", "环境未运行"],
            ["Profile 'example' is not running", "环境未运行"],
          ]) {
            const text = friendlyError(detail);
            assert.ok(text.includes(detail) && text.includes(hint));
            assert.equal(friendlyError(text), text);
          }
          assert.equal(friendlyError("自定义错误"), "自定义错误");
          global.fetch = async () => {throw new TypeError("Failed to fetch");};
          await assert.rejects(api("/local"), /本地服务.*Failed to fetch/);
          const aborted = Object.assign(new Error("cancelled"), {name:"AbortError"});
          global.fetch = async () => {throw aborted;};
          await assert.rejects(api("/local"), err => err === aborted);
          global.fetch = async () => ({ok:false, status:404, headers:{get:()=>"application/json"},
            json:async () => ({error:"Profile is not running"})});
          await assert.rejects(api("/local"), e => e.status === 404 && !e.routeMissing && /环境未运行/.test(e.message));
          await assert.rejects(api("/local",{rawResponse:true}), /环境未运行/);
        })().catch(e => { console.error(e); process.exitCode = 1; });
    """)


def test_proxy_feedback_and_countdown():
    run_js("""
        const table = {}, empty = {classList:{add(){}}};
        document.querySelector = sel => sel === "#proxies-tbody" ? table : empty;
        state.proxies = [60,300,801,null].map((ms,i) => ({
          id:String(i), host:"192.0.2.1", port:8080, proxy_type:"http", username:"demo",
          password:"not-for-display", last_check_ok:true, last_latency_ms:ms, last_exit_ip:"192.0.2.2"
        }));
        renderProxies();
        const html = table.innerHTML;
        assert.ok(html.includes('data-copy-text="http://192.0.2.1:8080"'));
        assert.ok(html.includes('data-copy-text="192.0.2.2"'));
        assert.doesNotMatch(html, /not-for-display|demo@|null ms|undefined/);
        for (const [tone,ms] of [["green",60],["amber",300],["red",801]]) {
          assert.ok(html.includes('pill-' + tone + '">' + ms + ' ms'));
        }
        let tick;
        global.setTimeout = fn => { tick = fn; };
        Date.now = () => 1000;
        const button = {isConnected:true};
        showCodeCountdown(button, 3500);
        assert.equal(button.textContent, "3s");
        Date.now = () => 4000;
        tick();
        assert.equal(button.textContent, "2FA");
    """)
