"""Offline C20B console contracts: run the real renderers, polling and event handlers."""

import re

from test_c10b_adspower_ui import HTML, run_js
from test_c8c_flagship_console import Console


def test_proxy_center_and_settings_dom():
    dom = Console()
    panel = HTML.split('id="view-proxies"', 1)[1].split("</section>", 1)[0]
    assert re.findall(r'data-ptier="(\w+)"', panel) == [
        "all", "clean_isp", "flagged_proxy", "datacenter", "dead", "unused", "dup_ip",
    ]
    assert panel.index('id="proxy-tier-filter"') < panel.index("<table") < panel.index('id="proxies-pagination"')
    for key in ("proxy-search", "btn-proxy-filter-reset", "btn-proxy-check-selected", "btn-proxy-clean-dead",
                "proxy-filter-summary", "btn-proxy-batch-delete", "proxy-page-info", "btn-proxy-prev", "btn-proxy-next"):
        assert f'id="{key}"' in panel
    assert dom.ids["proxy-check-all"]["aria-label"] == "全选本页代理"
    sizes = panel.split('id="proxy-page-size"', 1)[1].split("</select>", 1)[0]
    assert re.findall(r'option value="(\d+)"', sizes) == ["50", "100", "200"]
    assert 'value="50" selected' in sizes
    networks = HTML.split('id="profile-network-filter"', 1)[1].split("</select>", 1)[0]
    assert all(f'value="{key}"' in networks for key in ("static", "clash", "clean_isp", "risky_proxy"))
    guard = dom.ids["set-dwm-guard-mb"]
    assert [guard[k] for k in ("type", "min", "max", "step", "value")] == ["number", "900", "16384", "50", "900"]
    assert "required" in guard and "checked" in dom.ids["set-screencast-wake"]
    ai = HTML.split('id="view-ai"', 1)[1].split("</section>", 1)[0]
    assert all(key in ai for key in ("api-openapi-url", "btn-copy-openapi-url", "GET /profiles/{id}/status"))


DOM = r"""
    const fields = new Map(), notices = [];
    const element = () => ({
      dataset: {}, value: "", checked: false, options: [], disabled: false,
      classList: {add(){}, remove(){}, toggle(){}},
      addEventListener(type, fn) {this[type] = fn;},
      setAttribute(k,v) {this[k] = v;}, removeAttribute(k) {delete this[k];},
      hasAttribute(k) {return k in this;}, closest() {return null;},
      get valueAsNumber() {return Number(this.value);}, reportValidity() {return true;},
    });
    document.documentElement = element();
    document.addEventListener = () => {};
    document.querySelector = key => {
      if (!fields.has(key)) fields.set(key, Object.assign(element(), {id:key.slice(1)}));
      return fields.get(key);
    };
    const table = $("#proxies-tbody");
    let rows = [];
    Object.defineProperty(table, "innerHTML", {
      get() {return this.html;},
      set(html) {
        this.html = html;
        rows = [...html.matchAll(/class="proxy-row-check" data-pid="([^"]+)"/g)]
          .map(m => ({dataset:{pid:m[1]}, matches:sel=>sel===".proxy-row-check"}));
      }
    });
    table.querySelectorAll = sel => sel === ".proxy-row-check" ? rows : [];
    document.querySelectorAll = sel => sel === "#proxies-tbody .proxy-row-check" ? rows : [];
    const tiers = ["all","clean_isp","flagged_proxy","datacenter","dead","unused","dup_ip"].map(ptier => ({
      ...element(), dataset:{ptier}, count:{}, querySelector(){return this.count;}, closest(){return this;}
    }));
    $("#proxy-tier-filter").querySelectorAll = () => tiers;
    const choose = ptier => $("#proxy-tier-filter").click({target:tiers.find(b=>b.dataset.ptier===ptier)});
    const search = value => { $("#proxy-search").value = value; $("#proxy-search").input(); };
    const ids = () => rows.map(r => r.dataset.pid);
    const selectAll = checked => $("#proxy-check-all").change({target:{checked}});
    const proxy = i => ({id:String(i), name:"Item "+i, host:"192.0.2."+i, port:8000+i,
                         proxy_type:"http", used_by_count:1, last_check_ok:null});
    toast = (...args) => notices.push(args);
    global.window = {location:{origin:"http://127.0.0.1:19344"}};
    global.CSS = {supports:()=>false};
    initDesktopControls = initTablePreferences = initWindowSwitcher = initScreenWall =
      initCommandPalette = initStudio = initAiDesk = () => {};
    initEvents();
"""


def check(script):
    run_js(DOM + "\n(async () => {\n" + script +
           "\n})().catch(e => {console.error(e); process.exitCode = 1;});")


def test_purity_is_independent_of_connectivity_and_filters_are_pool_wide():
    check(r"""
        state.proxies = [proxy(1), {...proxy(2),last_check_ok:undefined,remark:"office"},
          {...proxy(3),last_check_ok:true,last_exit_ip:"198.51.100.7",last_timezone:"UTC",last_latency_ms:55},
          proxy(4), {...proxy(5),last_check_ok:false}, {...proxy(6),used_by_count:0}];
        state.settings.proxy_purity_map = {
          1:{tier:"clean_isp",ip:"198.51.100.7",country:"JP",isp:"Fiber <ISP>"},
          2:{tier:"flagged_proxy",ip:"198.51.100.8",country:"US",isp:"Carrier"},
          3:{tier:"datacenter"}, 4:{tier:"dead"}, 5:{tier:"flagged_proxy"}
        };
        renderProxies();
        const html = table.innerHTML;
        assert.match(html, /data-copy-text="198.51.100.7"/);
        assert.match(html, /class="cell-sub">JP · Fiber &lt;ISP&gt;/);
        assert.doesNotMatch(html, /<ISP>/);
        for (const text of ["住宅纯净","共享代理","机房代理","检测失败","不可用","55 ms","UTC"])
          assert.ok(html.includes(text),text);
        assert.match(html, /不可用.*共享代理/);
        assert.equal(html.match(/未检测/g).length,1);
        assert.equal(html.match(/重复出口 IP/g).length,2);
        assert.deepEqual(tiers.map(b=>b.count.textContent),["6","1","1","1","2","1","2"]);
        for (const [tier, expected] of Object.entries({
          clean_isp:["1"],flagged_proxy:["2"],datacenter:["3"],dead:["4","5"],unused:["6"],dup_ip:["1","3"]
        })) {
          choose(tier);
          assert.deepEqual(ids(),expected);
          assert.deepEqual(tiers.filter(b=>b["aria-pressed"]==="true").map(b=>b.dataset.ptier),[tier]);
        }
        search("  fIBer  ");
        assert.deepEqual(ids(),["1"]);
        assert.match(table.innerHTML,/重复出口 IP/);
        $("#btn-proxy-filter-reset").click();
        for (const q of ["item 2","192.0.2.2","8002","198.51.100.8","us","carrier","Office"]) {
          search(q);
          assert.deepEqual(ids(),["2"],q);
        }
        search("absent");
        assert.deepEqual(ids(),[]);
        assert.ok($("#proxy-check-all").disabled);
        $("#btn-proxy-filter-reset").click();
        assert.equal(rows.length,6);
    """)


def test_page_scoped_selection_and_confirmed_batch_actions():
    check(r"""
        state.proxies = Array.from({length:120},(_,i)=>proxy(i));
        state.settings.proxy_purity_map = {119:{tier:"dead"}};
        renderProxies();
        assert.equal(rows.length,50);
        assert.equal(ids()[0],"0");
        assert.match($("#proxy-page-info").textContent,/120 .*1 \/ 3/);
        assert.ok($("#btn-proxy-prev").disabled && $("#btn-proxy-batch-delete").disabled);
        assert.ok($("#btn-proxy-check-selected").disabled);
        const row = rows[0];
        row.checked = true;
        table.change({target:row});
        assert.ok($("#proxy-check-all").indeterminate);
        $("#btn-proxy-next").click();
        assert.equal(ids()[0],"50");
        assert.ok(!$("#proxy-check-all").indeterminate);
        selectAll(true);
        assert.equal(state.selectedProxyIds.size,51);
        assert.ok($("#proxy-check-all").checked);
        selectAll(false);
        $("#btn-proxy-next").click();
        assert.equal(rows.length,20);
        assert.ok($("#btn-proxy-next").disabled);
        rows[1].checked = true;
        table.change({target:rows[1]});
        $("#btn-proxy-prev").click();
        $("#btn-proxy-prev").click();
        assert.ok(rows[0].checked);
        assert.deepEqual([...state.selectedProxyIds],["0","101"]);
        const calls = [];
        api = async (url,opts) => {
          calls.push([url,opts.method,opts.body]);
          if (url.endsWith("check")) return {ok_count:1,checked:2};
          const deleted = opts.body.proxy_ids || ["119"];
          state.proxies = state.proxies.filter(p => !deleted.includes(p.id));
          return {deleted,unbound_profiles:3};
        };
        refreshAll = renderProxies;
        await $("#btn-proxy-check-selected").click();
        assert.deepEqual(calls.shift(),["/proxies/batch-check","POST",{proxy_ids:["0","101"]}]);
        global.confirm = () => false;
        await $("#btn-proxy-batch-delete").click();
        await $("#btn-proxy-clean-dead").click();
        assert.equal(calls.length,0);
        global.confirm = () => true;
        await Promise.all([$("#btn-proxy-batch-delete").click(),$("#btn-proxy-batch-delete").click()]);
        assert.deepEqual(calls.splice(0),[["/proxies/batch-delete","POST",{
          proxy_ids:["0","101"],unbind_stopped_profiles:true}]]);
        assert.equal(state.selectedProxyIds.size,0);
        assert.ok($("#btn-proxy-batch-delete").disabled && $("#btn-proxy-check-selected").disabled);
        search("nothing");
        await $("#btn-proxy-clean-dead").click();
        assert.deepEqual(calls.shift(),["/proxies/batch-delete","POST",{tiers:["dead"],unbind_stopped_profiles:true}]);
        assert.match(notices.at(-1)[0],/删除 1 .*解除 3/);
        assert.ok($("#btn-proxy-clean-dead").disabled);
        $("#btn-proxy-filter-reset").click();
        $("#proxy-page-size").change({target:{value:"100"}});
        assert.equal(rows.length,100);
        $("#btn-proxy-next").click();
        assert.equal(rows.length,17);
        state.proxies = state.proxies.slice(0,10);
        renderProxies();
        assert.equal(state.proxyPage,1);
        assert.equal(rows.length,10);
    """)


def test_delete_fallback_only_for_missing_route_and_not_running_bindings():
    check(r"""
        state.proxies = [{...proxy(0),id:"a/b"}, proxy(1), proxy(2)];
        state.sysInfo = {counts:{running:1}};
        renderProxies();
        selectAll(true);
        global.confirm = () => true;
        refreshAll = () => {};
        const calls = [];
        let error, deleting = false;
        api = async (url,opts) => {
          calls.push(url);
          if (url === "/proxies/batch-delete") throw Object.assign(new Error("failed"),error);
          if (url === "/profiles?status=running") return {profiles:[{proxy_id:"1"}]};
          assert.equal(opts.method,"DELETE");
          assert.equal(deleting,false);
          deleting = true;
          await Promise.resolve();
          deleting = false;
          return {unbound_profiles:1};
        };
        for (error of [{status:500},{status:404,routeMissing:false},{status:405},{}]) {
          await $("#btn-proxy-batch-delete").click();
          assert.deepEqual(calls.splice(0),["/proxies/batch-delete"]);
        }
        error = {status:404,routeMissing:true};
        await $("#btn-proxy-batch-delete").click();
        assert.deepEqual(calls,["/proxies/batch-delete","/profiles?status=running","/proxies/a%2Fb","/proxies/2"]);
        assert.match(notices.at(-1)[0],/删除 2 .*解除 2 .*跳过 1/);
        $("#btn-proxy-clear-selection").click();
        assert.equal(state.selectedProxyIds.size,0);
    """)


REFRESH = r"""
    const calls = [];
    const counts = {proxies:301,groups:1,profiles:371,running:0,clash_nodes:2};
    let profiles = [], purity = {};
    schedulePoll = renderShell = renderProfiles = renderGroups = renderProxies = refreshClashFilter =
      renderExtensions = renderBookmarks = renderSync = renderRPA = renderAI = renderSettings =
      renderRecycle = refreshAuditLogs = () => {};
    api = async path => {
      calls.push(path);
      if (path === "/system/info") return {counts:{...counts}, running_rss_mb:12};
      if (path.startsWith("/profiles?")) return {profiles,index:profiles.map(p=>({id:p.id}))};
      if (path === "/groups") return {groups:[{id:"default"}]};
      if (path === "/kernels") return {kernels:[{id:"fixture"}]};
      if (path === "/settings") return {settings:{proxy_purity_map:purity}};
      if (path === "/proxies/conflicts") return {conflicts:[{kind:"exit_ip"}]};
      return {};
    };
"""


def test_profile_tiers_use_current_settings_before_local_pagination():
    check(REFRESH + r"""
        profiles = Array.from({length:365},(_,i)=>({id:String(i)}));
        profiles.push({id:"home",proxy_id:"a"}, {id:"shared",proxy_pool_item:{id:"b"}},
          {id:"dc",proxy_id:"c"}, {id:"dead",proxy_id:"d"},
          {id:"down",proxy_pool_item:{id:"a",last_check_ok:false}}, {id:"unknown",proxy_id:"e"});
        purity = {a:{tier:"clean_isp"},b:{tier:"flagged_proxy"},c:{tier:"datacenter"},d:{tier:"dead"}};
        state.networkFilter = "risky_proxy";
        state.pageSize = 2;
        state.search = "fixture";
        state.tagFilter = "active";
        await refreshAll();
        assert.equal(state.totalProfiles,4);
        assert.deepEqual(state.profiles.map(p=>p.id),["shared","dc"]);
        assert.equal(state.allProfilesCache.length,371);
        assert.match(renderProfileProxy(state.profiles[0],[],new Map()),/proxy-tag warn.*共享/);
        state.page = 2;
        await refreshAll({background:true});
        assert.deepEqual(state.profiles.map(p=>p.id),["dead","down"]);
        for (const p of state.profiles) assert.match(renderProfileProxy(p,[],new Map()),/proxy-tag danger.*失效/);
        const original = refreshAll;
        let update;
        refreshAll = () => update = original();
        $("#profile-network-filter").change({target:{value:"clean_isp"}});
        await update;
        assert.equal(state.page,1);
        assert.deepEqual(state.profiles.map(p=>p.id),["home"]);
        for (const path of calls.filter(p=>p.startsWith("/profiles?"))) {
          const query = new URLSearchParams(path.split("?")[1]);
          assert.equal(query.get("search"),"fixture");
          assert.equal(query.get("tag"),"active");
          for (const key of ["limit","offset","network"]) assert.ok(!query.has(key));
        }
        assert.deepEqual(notices,[]);
    """)


def test_poll_keeps_fast_reads_but_invalidates_inventory_by_tick_and_counts():
    check(REFRESH + r"""
        const slow = ["/groups","/proxies","/proxies/conflicts","/kernels","/clash/nodes",
                      "/extensions","/bookmarks","/settings"];
        async function poll(full, options = {background:true}) {
          calls.length = 0;
          await refreshAll(options);
          assert.deepEqual(notices,[]);
          assert.equal(calls.filter(p=>p==="/system/info").length,1);
          assert.equal(calls.filter(p=>p.startsWith("/profiles?")).length,1);
          assert.ok(calls.includes("/sync/status"));
          for (const url of slow) assert.equal(calls.filter(p=>p===url).length,Number(full),url);
          assert.equal(state.conflicts.length,1);
        }
        await poll(true); // Cold start.
        await poll(false,{silent:true});
        await poll(false);
        await poll(true);
        await poll(false);
        for (const key of Object.keys(counts)) {
          counts[key]++;
          await poll(true);
        }
        await poll(false);
        await poll(true,{silent:false});
        await poll(false);
        state.kernels = [];
        await poll(true);
        for (const view of ["proxies","settings","clash"]) {
          state.view = view;
          await poll(true);
        }
    """)


def test_dwm_and_wake_dirty_roundtrip_and_live_openapi_copy():
    check(r"""
        const dwm = $("#set-dwm-guard-mb"), wake = $("#set-screencast-wake");
        renderSettings();
        assert.equal(dwm.value,900);
        assert.equal(wake.checked,true);
        state.settings = {dwm_guard_mb:2050,screencast_wake_enabled:false};
        renderSettings();
        assert.equal(dwm.value,2050);
        assert.equal(wake.checked,false);
        dwm.value = "2500";
        wake.checked = true;
        for (const target of [dwm,wake]) $("#view-settings").input({target});
        renderSettings();
        assert.equal(dwm.value,"2500");
        assert.equal(wake.checked,true);
        const writes = [];
        api = async (path,opts) => {writes.push([path,opts]); return {settings:opts.body};};
        refreshAll = renderSettings;
        dwm.reportValidity = () => false;
        await $("#btn-save-settings").click();
        assert.equal(writes.length,0);
        dwm.reportValidity = () => true;
        await $("#btn-save-settings").click();
        assert.equal(writes.length,1);
        const [path,{method,body}] = writes[0];
        assert.deepEqual([path,method,body.dwm_guard_mb,body.screencast_wake_enabled,body.min_free_commit_mb],
          ["/settings","PATCH",2500,true,3800]);
        assert.equal(dirtySettings.size,0);
        dwm.value = "16384";
        dwm.validity = {stepMismatch:true};
        dwm.reportValidity = () => false;
        await $("#btn-save-settings").click();
        assert.equal(writes[1][1].body.dwm_guard_mb,16384);
        dwm.value = "16385";
        dwm.validity.rangeOverflow = true;
        await $("#btn-save-settings").click();
        assert.equal(writes.length,2);
        let clipboard;
        copyText = text => clipboard = text;
        for (const base of ["http://127.0.0.1:19355/",""]) {
          state.sysInfo = {api_base:base};
          renderAI();
          $("#btn-copy-openapi-url").click();
          assert.equal(clipboard,(base || window.location.origin+"/")+"openapi.json");
          assert.equal($("#api-openapi-url").textContent,clipboard);
        }
    """)
