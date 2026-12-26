"""Offline screen-wall and memory guard regressions using the console's Node harness."""

from test_c10b_adspower_ui import HTML, JS, run_js


def test_panel_and_guard_dom_contract():
    wall = HTML.split('id="modal-screen-wall"', 1)[1].split('id="modal-task-drawer"', 1)[0]
    for key in ("panel", "box", "img", "title", "close", "show", "hide", "refresh", "stale"):
        assert wall.count(f'id="wall-zoom-{key}"') == 1
    assert 'id="wall-zoom-panel" class="hidden"' in wall
    assert 'aria-controls="wall-zoom-panel"' in JS
    settings = HTML.split('id="view-settings"', 1)[1].split('id="btn-save-settings"', 1)[0]
    assert 'id="memory-guard-alert" class="hidden"' in settings
    assert 'id="btn-restore-memory-guard"' in settings
    assert 'onBusyClick("#btn-restore-memory-guard", restoreMemoryGuard)' in JS


DOM = r"""
    const fields = {}, released = [];
    function element() {
      const classes = new Set();
      return {
        dataset:{}, classList:{
          contains:c => classes.has(c), add:c => classes.add(c), remove:c => classes.delete(c),
          toggle(c,on) { if (on) classes.add(c); else classes.delete(c); },
        },
        focus(){ document.activeElement = this; },
        addEventListener(type, fn){ this[type] = fn; },
        setAttribute(k,v){ this[k] = v; }, getAttribute(k){ return this[k]; },
        removeAttribute(k){ delete this[k]; }, hasAttribute(k){return k in this;},
        closest(){return null;},
      };
    }
    document.querySelector = key => fields[key] ??= element();
    document.addEventListener = () => {};
    const grid = $("#wall-grid"), panel = $("#wall-zoom-panel"), zoom = $("#wall-zoom-img");
    panel.classList.add("hidden");
    $("#wall-zoom-show").dataset.act = "show-win";
    $("#wall-zoom-hide").dataset.act = "hide-win";
    $("#wall-filter").value = "all";
    grid.children = [];
    grid.querySelectorAll = () => grid.children.map(card => card.querySelector("img"));
    function addCard(id) {
      const card = element(), frame = element(), img = element(), hint = element();
      img.hidden = frame.disabled = true;
      card.dataset.id = id;
      const parts = {"img": img, ".wall-frame": frame, ".wall-frame span": hint,
                     "strong": {textContent:"Shop <1>"}, "small": element()};
      card.querySelector = key => parts[key];
      img.closest = key => key === ".wall-frame" ? frame : null;
      frame.closest = key => key === ".wall-card" ? card : null;
      grid.children.push(card);
      return {card, id, frame, img, hint, parts};
    }
    let seq = 0;
    URL.createObjectURL = () => "blob:" + ++seq;
    URL.revokeObjectURL = url => released.push(url);
    const png = () => ({ok:true, blob:async () => new Blob(["frame"],{type:"image/png"})});
    const tick = () => new Promise(setImmediate);
    initScreenWall();
"""


def check_console(checks):
    run_js(DOM + "\n(async () => {\n" + checks +
           "\n})().catch(e => {console.error(e); process.exitCode = 1;});")


def test_preview_failure_zoom_refresh_recovery_and_release():
    check_console(r"""
        const {card, img, hint, frame, parts} = addCard("a/b");
        const running = [{profile_id:"a/b", name:"Shop <1>", silent:true}];
        parts['[data-act="show-win"]'] = element();
        let fail = true, offline = false;
        global.fetch = async path => {
          if (offline) throw new Error("health down");
          if (path === "/health") return Response.json({running});
          if (fail) throw new Error("timeout");
          return png();
        };
        const inspect = () => grid.click({target:img});
        await refreshScreenWall(true);
        assert.equal(hint.textContent,"预览暂不可用");
        assert.ok(img.hidden && frame.disabled);
        inspect();
        assert.ok(panel.classList.contains("hidden"));
        fail = false;
        await refreshScreenWall(true);
        assert.ok(!img.hidden && !frame.disabled);
        inspect();
        assert.equal(zoom.src,"blob:1");
        assert.equal($("#wall-zoom-title").textContent,"Shop <1>");
        assert.equal($("#wall-zoom-show").dataset.id,"a/b");
        assert.ok(!$("#wall-zoom-show").classList.contains("hidden"));
        assert.ok($("#wall-zoom-hide").classList.contains("hidden"));
        assert.ok(!panel.classList.contains("hidden"));
        fail = true;
        await refreshScreenWall(true);
        assert.equal(card.dataset.previewStale,"1");
        assert.ok(!img.hidden && !hint.hidden && hint.classList.contains("wall-stale-pill"));
        assert.match(hint.title,/timeout/);
        assert.ok(!$("#wall-zoom-stale").hidden);
        assert.match($("#wall-status").textContent,/1 个画面保持中/);
        offline = true;
        await refreshScreenWall(true);
        assert.equal(img.src,"blob:1");
        assert.equal(zoom.src,img.src);
        assert.deepEqual(released,[]);
        fail = offline = false;
        await $("#wall-zoom-refresh").click();
        assert.equal(img.src,"blob:2");
        assert.equal(zoom.src,img.src);
        assert.equal(card.dataset.previewStale,undefined);
        assert.ok(hint.hidden && !hint.classList.contains("wall-stale-pill"));
        assert.ok($("#wall-zoom-stale").hidden);
        assert.deepEqual(released,["blob:1"]);
        $("#wall-zoom-close").click();
        assert.ok(panel.classList.contains("hidden"));
        assert.equal(document.activeElement,frame);
        assert.equal(zoom.src,undefined);
        assert.equal(img.src,"blob:2");
        delete parts['[data-act="show-win"]']; // Headless: no desktop controls.
        inspect();
        assert.ok($("#wall-zoom-show").classList.contains("hidden"));
        assert.ok($("#wall-zoom-hide").classList.contains("hidden"));
        clearWallGrid();
        assert.ok(panel.classList.contains("hidden"));
        assert.equal(zoom.src,undefined);
        assert.equal(img.src,undefined);
        assert.deepEqual(released,["blob:1","blob:2"]);
    """)


def test_corrupt_and_aborted_decodes_cannot_replace_last_frame():
    check_console(r"""
        const item = addCard("p");
        const ctrl = new AbortController();
        global.fetch = async () => png();
        await loadWallPreview(item,1,ctrl.signal);
        global.Image = class { async decode() { throw new Error("corrupt"); } };
        await loadWallPreview(item,2,ctrl.signal);
        assert.equal(item.img.src,"blob:1");
        assert.equal(item.hint.title,"corrupt");
        global.Image = class { async decode() { ctrl.abort(); } };
        await loadWallPreview(item,3,ctrl.signal);
        assert.equal(item.img.src,"blob:1");
        assert.equal(item.card.dataset.previewStale,"1");
        assert.deepEqual(released,["blob:2","blob:3"]);
    """)


def test_wall_four_worker_limit_progress_pagination_and_cancellation():
    check_console(r"""
        const running = Array.from({length:13}, (_,i) => ({profile_id:"p"+i}));
        const cards = running.slice(0,12).map(p => addCard(p.profile_id));
        const queue = [], paths = [];
        api = async path => {
          if (path === "/health") return {running};
          paths.push(path);
          return new Promise(resolve => queue.push(() => resolve(png())));
        };
        const first = refreshScreenWall(true);
        await tick();
        assert.equal(queue.length,4);
        assert.equal($("#wall-page").textContent,"1 / 2");
        for (let i=1;i<=12;i++) {
          queue.shift()();
          await tick();
          assert.equal(queue.length,Math.min(4,12-i));
          if (i === 1) assert.match($("#wall-status").textContent,/1\/12/);
        }
        await first;
        assert.equal(new Set(paths).size,12);
        assert.ok(!paths.some(path => path.includes("/p12/")));
        openWallZoom(cards[11].card);
        const interrupted = refreshScreenWall(true);
        await tick();
        assert.ok(paths[12].includes("/p11/"));
        stopScreenWall(true);
        queue.splice(0).forEach(finish => finish());
        await interrupted;
        assert.equal(paths.length,16);
        assert.equal(seq,12);
        assert.equal(new Set(released).size,12);
    """)


def test_split_brain_diagnostic_only_when_unfiltered_and_confirmed():
    check_console(r"""
        api = async () => ({running:[]});
        state.sysInfo = {split_brain_owner_port:9322,split_brain_running_count:3};
        await refreshScreenWall();
        const empty = $("#wall-empty");
        assert.match(empty.textContent,/9322 .*3 个运行中窗口.*备用端口.*http:\/\/127\.0\.0\.1:9322\//);
        $("#wall-filter").value = "silent";
        await refreshScreenWall();
        assert.equal(empty.textContent,"没有符合筛选条件的窗口");
        $("#wall-filter").value = "all";
        state.sysInfo.split_brain_running_count = 0;
        await refreshScreenWall();
        assert.equal(empty.textContent,"暂无运行中的窗口");
    """)


def test_guard_thresholds_patch_and_failure_feedback():
    check_console(r"""
        const alert = $("#memory-guard-alert"), btn = $("#btn-restore-memory-guard");
        for (const s of [null,{}, {min_free_commit_mb:2500}]) assert.equal(memoryGuardDegraded(s),false);
        for (const s of [{high_density_mode:false},{auto_memory_trim:false},{min_free_commit_mb:"2499"}])
          assert.equal(memoryGuardDegraded(s),true);
        state.settings = {high_density_mode:false,auto_memory_trim:false,min_free_commit_mb:2000,
                          max_concurrent_launches:7};
        renderSettings();
        assert.ok(!alert.classList.contains("hidden"));
        assert.match($("#memory-guard-reason").textContent,/多窗口.*后台自动回收.*2000 MB/);
        dirtySettings.add($("#set-min-free-commit"));
        const calls = [], notices = [];
        toast = (...args) => notices.push(args);
        onBusyClick("#btn-restore-memory-guard", restoreMemoryGuard);
        api = async () => { throw new Error("offline"); };
        await btn.click();
        assert.deepEqual(notices.shift(),["offline","err"]);
        assert.ok(!btn.disabled && dirtySettings.size === 1 && !alert.classList.contains("hidden"));
        api = async () => ({settings:{}});
        await btn.click();
        assert.equal(notices.shift()[1],"err");
        assert.ok(dirtySettings.size === 1 && !alert.classList.contains("hidden"));
        api = async (path,opts) => { calls.push([path,opts]); return {settings:opts.body}; };
        await Promise.all([btn.click(),btn.click()]);
        assert.deepEqual(calls,[["/settings",{method:"PATCH",body:{
          high_density_mode:true,auto_memory_trim:true,min_free_commit_mb:3800}}]]);
        assert.equal(dirtySettings.size,0);
        assert.ok(alert.classList.contains("hidden"));
        assert.equal(state.settings.max_concurrent_launches,7);
        assert.equal($("#set-min-free-commit").value,3800);
        assert.ok($("#set-high-density-mode").checked && $("#set-auto-memory-trim").checked);
        assert.deepEqual(notices,[["已恢复防黑屏内存保护策略"]]);
    """)
