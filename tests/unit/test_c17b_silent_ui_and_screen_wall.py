"""C17B front-end contracts, evaluated offline against the real console JS."""

from test_c10b_adspower_ui import HTML, JS, run_js


def test_screen_wall_entry_points_and_defaults():
    for key in ("btn-screen-wall", "modal-screen-wall", "btn-all-silent", "btn-all-show",
                "btn-batch-start-silent", "btn-batch-hide-silent", "btn-batch-show-win"):
        assert HTML.count(f'id="{key}"') == 1
    for key in ("set-ai-default-silent", "studio-silent-run", "wall-auto"):
        assert f'id="{key}" checked' in HTML
    for asset in ("app.js", "styles.css"):
        assert f'"/static/{asset}?v=2.0.19"' in HTML
    assert 'silent: $("#studio-silent-run").checked' in JS
    assert 'ai_default_silent: $("#set-ai-default-silent").checked' in JS
    run_js("""
        const fields = {};
        document.querySelector = key => fields[key] ??= {};
        assert.equal(state.settings.ai_default_silent, true);
        const toggle = $("#set-ai-default-silent");
        state.settings = {};
        renderSettings();
        assert.equal(toggle.checked, true);
        toggle.checked = false;
        dirtySettings.add(toggle);
        renderSettings();
        assert.equal(toggle.checked, false);
        dirtySettings.clear();
        state.settings.ai_default_silent = false;
        toggle.checked = true;
        renderSettings();
        assert.equal(toggle.checked, false);
    """)


def test_render_profile_rows_and_headless_restrictions():
    run_js(r"""
        const memory = {}, field = {classList:{toggle(){}}, querySelectorAll(){ return []; }};
        field.querySelector = sel => sel === ".profile-memory" ? memory : field;
        const table = {rows:[field], querySelectorAll(){ return []; }};
        document.querySelector = s => s === "#profiles-tbody" ? table : s.endsWith(":focus") ? null : field;
        document.querySelectorAll = () => [];
        function row(runtime, running = true) {
          state.profiles = [{id:"p1", name:"Shop <1>", running, runtime}];
          renderProfiles();
          return table.innerHTML;
        }
        const silent = row({silent:true, rss_mb:180});
        assert.match(silent, /state-pill silent.*静默运行/);
        assert.match(silent, /data-act="show-win"[^>]*>显示</);
        assert.doesNotMatch(silent, /data-act="hide-win"/);
        assert.equal(memory.textContent, "180 MB");
        const visible = row({silent:false, rss_mb:180});
        assert.match(visible, /state-pill visible.*运行中/);
        assert.match(visible, /data-act="hide-win"[^>]*>隐藏</);
        assert.match(visible, /data-act="focus"/);
        assert.doesNotMatch(visible, /data-act="show-win"/);
        const headless = row({headless:true, silent:false});
        assert.match(headless, /无头模式/);
        assert.match(headless, /data-act="stop"/);
        assert.doesNotMatch(headless, /data-act="(show-win|hide-win|focus)"/);
        const stopped = row(null,false);
        assert.match(stopped, /data-act="start"/);
        assert.match(stopped.split('class="profile-more"')[1].trim(), /^popover>\s*<button [^>]*data-act="start-silent"/);
    """)


def test_start_visibility_and_replay_wire_contracts():
    run_js("""
        (async () => {
          const calls = [];
          api = async (path, opts) => { calls.push([path, opts.method, opts.body]); return {}; };
          toast = () => {};
          const ids = ["a/b","other"];
          for (const flag of [true,false]) {
            await startProfile(ids[0], flag);
            await startProfiles(ids, flag);
            await setWindowVisibility(flag, ids[0]);
            await setWindowVisibility(flag, null, ids);
            await setWindowVisibility(flag);
            await submitStudioReplay({silent:flag});
            assert.deepEqual(calls.splice(0), [
              ["/profiles/a%2Fb/start", "POST", {silent:flag}],
              ["/profiles/batch/start", "POST", {ids, silent:flag}],
              ["/profiles/a%2Fb/visibility", "POST", {visible:flag, focus:flag}],
              ["/profiles/batch/visibility", "POST", {ids, visible:flag, focus:false}],
              ["/profiles/batch/visibility", "POST", {ids:null, visible:flag, focus:false}],
              ["/studio/fast-run", "POST", {silent:flag}],
            ]);
          }
          api = async path => { calls.push(path); throw Object.assign(new Error("404"), {routeMissing:true}); };
          await assert.rejects(submitStudioReplay({silent:true}), /不支持静默回放/);
          assert.deepEqual(calls.splice(0), ["/studio/fast-run"]);
          api = async path => { calls.push(path); throw new Error("timeout"); };
          await assert.rejects(submitStudioReplay({silent:false}), /timeout/);
          assert.deepEqual(calls, ["/studio/fast-run"]);
        })().catch(e => { console.error(e); process.exitCode = 1; });
    """)


def test_wall_pauses_aborts_and_releases_previews():
    run_js(r"""
        (async () => {
          const events = {}, fields = {}, requests = [], released = [];
          let hidden = false, pending, next = 0;
          global.setTimeout = fn => pending = fn;
          global.clearTimeout = timer => { if (timer === pending) pending = null; };
          document.addEventListener = (key, fn) => { events[key] = fn; };
          document.dispatchEvent = event => events[event.type]();
          document.querySelector = key => fields[key] ??= {
            addEventListener(type, fn) { this[type] = fn; },
            classList:{contains:() => hidden, add(){hidden = true;}, toggle(){}},
          };
          const img = {getAttribute(){return this.src;},removeAttribute(){delete this.src;}};
          const card = {querySelector:key => key === "img" ? img : {}};
          Object.assign($("#wall-grid"), {children:[card], querySelectorAll:() => [img]});
          $("#wall-auto").checked = true;
          $("#wall-filter").value = "all";
          URL.createObjectURL = () => "blob:" + ++next;
          URL.revokeObjectURL = url => released.push(url);
          refreshAll = () => {};
          state.apiToken = "fixture";
          const running = [{profile_id:"a/b", name:"<shop>", silent:true, rss_mb:180}];
          global.fetch = async (url, opts) => {
            requests.push([url,opts]);
            if (url === "/health") return Response.json({running});
            return {ok:true, blob:async () => new Blob(["frame"], {type:"image/png"})};
          };
          initScreenWall();
          await refreshScreenWall();
          assert.match(requests[1][0], /^\/profiles\/a%2Fb\/screenshot-live\?t=\d+$/);
          assert.equal(requests[1][1].headers.Authorization,"Bearer fixture");
          assert.equal(img.src,"blob:1");
          assert.ok($("#wall-grid").innerHTML.includes("&lt;shop&gt;"));
          state.apiToken = "";
          await refreshScreenWall();
          assert.equal(requests[3][1].headers.Authorization,undefined);
          assert.deepEqual(released,["blob:1"]);
          const queued = pending;
          globalThis.__fpSetHostHidden(true);
          assert.equal(pending,null);
          assert.deepEqual(released,["blob:1","blob:2"]);
          queued();
          await refreshScreenWall();
          assert.equal(requests.length,4);
          globalThis.__fpSetHostHidden(false);
          await new Promise(setImmediate);
          assert.equal(img.src,"blob:3");
          $("#wall-auto").checked = false;
          $("#wall-auto").change({target:$("#wall-auto")});
          assert.equal(pending,null);
          await refreshScreenWall(true);
          assert.equal(img.src,"blob:4");
          assert.equal(pending,null);
          $("#wall-auto").checked = true;
          await refreshScreenWall();
          const stale = pending;
          closeModal("modal-screen-wall");
          assert.equal(pending,null);
          assert.deepEqual(released,["blob:1","blob:2","blob:3","blob:4","blob:5"]);
          const count = requests.length;
          stale();
          assert.equal(requests.length,count);
          hidden = false;
          let resolve, signal;
          global.fetch = (url, opts) => {
            if (url === "/health") return Promise.resolve(Response.json({running}));
            signal = opts.signal;
            return new Promise(r => { resolve = r; });
          };
          const late = refreshScreenWall();
          await new Promise(setImmediate);
          closeModal("modal-screen-wall");
          assert.ok(signal.aborted);
          resolve(new Response(new Blob(["late"], {type:"image/png"})));
          await late;
          assert.equal(next,5);
          assert.equal(pending,null);
        })().catch(e => {console.error(e); process.exitCode = 1;});
    """)


def test_wall_filters_use_live_runtime_across_pages():
    run_js("""
        state.allProfilesCache = [{id:"second",seq_no:2,name:"Two"}];
        const raw = [{profile_id:"second",silent:true},
                     {id:"first",seq_no:1,runtime:{silent:false}},
                     {id:"third",seq_no:3,runtime:{silent:false,headless:true}}];
        assert.deepEqual(wallProfiles(raw,"all").map(p=>p.id), ["first","second","third"]);
        assert.deepEqual(wallProfiles(raw,"silent").map(p=>p.name), ["Two"]);
        assert.deepEqual(wallProfiles(raw,"visible").map(p=>p.id), ["first"]);
        assert.doesNotMatch(windowButtons(wallProfiles(raw,"all")[2],true), /focus|hide-win|show-win/);
    """)
