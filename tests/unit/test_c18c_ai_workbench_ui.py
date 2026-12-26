"""C18C console contracts. Run the real JS offline, with disposable API responses."""

import re

from test_c10b_adspower_ui import HTML, JS, run_js


DOM = """
    const fields = new Map();
    document.querySelector = key => {
      if (!fields.has(key)) fields.set(key, {
        value: "", checked: false, options: [], dataset: {},
        checkValidity() {return true;}, querySelectorAll() {return [];},
        classList: {toggle(){}, add(){}, remove(){}},
        addEventListener(name, fn) {this[name] = fn;},
      });
      return fields.get(key);
    };
    document.querySelectorAll = () => [];
    toast = () => {};
"""


def check_async(body):
    run_js(DOM + "\n(async () => {\n" + body + "\n})().catch(e => {console.error(e); process.exitCode = 1;});")


def test_desk_placement_existing_panels_and_assets():
    ai = HTML.split('id="view-ai"', 1)[1].split("</section>", 1)[0]
    ids = [
        "ai-provider-card", "ai-cfg-base", "ai-cfg-model", "ai-cfg-key", "ai-cfg-self-heal",
        "btn-ai-test-conn", "btn-ai-save-cfg", "ai-planner-card", "ai-goal-input",
        "ai-target-url", "ai-pioneer-profile", "ai-use-live-dom", "ai-auto-save-wf",
        "btn-ai-plan", "btn-ai-explore", "btn-ai-explore-cancel", "ai-plan-result-box",
        "btn-ai-load-to-studio", "compat-bit-status-pill", "code-mcp-json", "code-cdp-py",
        "debug-profile-select",
    ]
    offsets = [ai.index(f'id="{name}"') for name in ids]
    assert offsets == sorted(offsets)
    assert re.search(r'<input type="password"[^>]*id="ai-cfg-key"', ai)
    assert 'id="ai-auto-save-wf" checked' in ai
    assert HTML.index('id="view-rpa"') < HTML.index('id="btn-rpa-goto-ai"') < HTML.index('id="studio-teach-panel"')
    assert re.findall(r'(?:src|href)="(/static/[^"]+)"', HTML) == [
        "/static/styles.css?v=2.0.19", "/static/app.js?v=2.0.19",
    ]
    for name in ("profile-health-filter", "pf-email-api-url", "btn-batch-health",
                 "set-same-ip-stagger", "wall-sort"):
        assert HTML.count(f'id="{name}"') == 1
    assert 'data-act="set-health"' in JS and 'data-act="fetch-otp"' in JS


def test_provider_mask_draft_and_explicit_key_changes():
    check_async("""
        const calls = [], key = $("#ai-cfg-key");
        api = async () => assert.fail("do not write to legacy plaintext settings");
        await assert.rejects(submitAiConfig(true), /密钥保护/);
        state.settings = {ai_api_base:"https://provider.test/v1", ai_model:"demo",
          ai_api_key_configured:true, ai_api_key:"****abcd", ai_self_heal_enabled:false};
        initAiDesk();
        renderAiConfig();
        assert.equal(key.value, "****abcd");
        assert.equal($("#ai-cfg-self-heal").checked, false);
        api = async (path, opts) => {
          calls.push([path, opts.method, opts.body]);
          if (path === "/settings") return {ok:true, settings:{...state.settings,
            ai_api_key_configured:!!opts.body.ai_api_key, ai_api_key:opts.body.ai_api_key ? "****demo" : ""}};
          return {ok:true, model:"demo", latency_ms:37};
        };
        await submitAiConfig(false);
        assert.deepEqual(calls.shift(), ["/ai/test-connection", "POST",
          {api_base:"https://provider.test/v1", model:"demo"}]);
        assert.match($("#ai-connection-result").textContent, /37 ms/);
        $("#ai-cfg-base").value = "https://another.test";
        await assert.rejects(submitAiConfig(false), /重新输入/);
        assert.equal(calls.length, 0);
        for (const next of ["fixture-demo", ""]) {
          key.value = next;
          $("#ai-provider-card").input({target:key});
          renderAiConfig();
          assert.equal(key.value, next);
          await submitAiConfig(true);
          assert.deepEqual(calls.shift(), ["/settings", "PATCH", {ai_api_base:"https://provider.test/v1",
            ai_model:"demo", ai_self_heal_enabled:false, ai_api_key:next}]);
          assert.equal(key.value, next ? "****demo" : "");
        }
    """)


def test_plan_preview_and_deterministic_handoff_do_not_execute_steps():
    check_async("""
        const requests = [];
        const workflow = {name:"库存", steps:[{type:"assert",kind:"text_contains",expected:"<stock>"}]};
        api = async (path, opts) => {
          requests.push([path,opts]);
          return {ok:true, workflow, usage:{prompt_tokens:10,completion_tokens:9}};
        };
        $("#ai-goal-input").value = "  核对库存 ";
        $("#ai-target-url").value = "https://shop.test/";
        $("#ai-use-live-dom").checked = true;
        await assert.rejects(submitAiTask(false), /先锋环境/);
        $("#ai-pioneer-profile").value = "a";
        await submitAiTask(false);
        assert.deepEqual(requests, [["/ai/plan-workflow", {method:"POST",body:{
          goal:"核对库存", profile_id:"a", target_url:"https://shop.test/",
          use_live_snapshot:true,save_workflow:false,
        }}]]);
        assert.match($("#ai-plan-steps").innerHTML, /&lt;stock&gt;/);
        assert.match($("#ai-result-detail").textContent, /19 tokens/);
        let opens = 0;
        openStudio = () => {opens++;};
        state.studioRecorder.recording = true;
        loadAiToStudio();
        assert.equal(opens, 0);
        state.studioRecorder.recording = false;
        loadAiToStudio();
        assert.equal(opens, 1);
        assert.deepEqual(state.studioSteps, workflow.steps);
        state.studioSteps[0].expected = "changed";
        assert.equal(workflow.steps[0].expected, "<stock>");
        assert.equal(requests.length, 1);
    """)


def test_pioneer_poll_cancel_supersedes_pending_read_and_blocks_human_gate():
    check_async("""
        let pending, resolveRead;
        global.setTimeout = fn => pending = fn;
        global.clearTimeout = () => {pending = null;};
        const running = {id:"run/a",status:"running",steps_trace:[{type:"click"}]};
        const calls = [];
        api = async (path, {method = "GET",body}) => {
          calls.push([method,path,body]);
          if (path === "/ai/explore-and-solidify") return running;
          if (path.endsWith("/cancel")) return {...running, status:"cancelled"};
          return new Promise(resolve => {resolveRead = resolve;});
        };
        $("#ai-goal-input").value = "check";
        $("#ai-pioneer-profile").value = "a";
        $("#ai-max-steps").valueAsNumber = 12;
        await submitAiTask(true);
        assert.deepEqual(calls.shift(), ["POST","/ai/explore-and-solidify",
          {goal:"check",profile_id:"a",max_steps:12,save_workflow:true,wait:false}]);
        assert.equal($("#btn-ai-explore-cancel").disabled, false);
        assert.equal($("#btn-ai-load-to-studio").disabled, true);
        const late = pending();
        assert.equal(calls.shift()[1], "/ai/explorations/run%2Fa");
        await cancelAiExploration();
        assert.deepEqual(calls.shift(), ["POST", "/ai/explorations/run%2Fa/cancel", {}]);
        resolveRead(running);
        await late;
        assert.equal(state.aiTask.status, "cancelled");
        assert.equal(pending, null);
        const stopped = {...running, status:"stopped", stop_reason:"human_verification_required",
          solidified_steps:[{type:"wait",ms:30}]};
        showAiTask(stopped);
        assert.match($("#ai-result-detail").textContent, /手动完成验证/);
        assert.equal($("#btn-ai-load-to-studio").disabled, true);
        showAiTask({...stopped, status:"completed", stop_reason:"goal_verified"});
        assert.equal($("#btn-ai-load-to-studio").disabled, false);
        openStudio = () => {};
        loadAiToStudio();
        assert.deepEqual(state.studioSteps, stopped.solidified_steps);
    """)


def test_health_filter_fallback_and_batch_update():
    check_async("""
        state.sysInfo = {counts:{profiles:3}};
        state.healthFilter = "needs_login";
        state.pageSize = 1;
        const profiles = [{id:"one"}, {id:"two",health_status:"needs_login"}, {id:"three"}];
        let path, write;
        api = async (url, opts) => {
          if (url === "/system/info") return state.sysInfo;
          if (url.startsWith("/profiles?")) {path = url; return {profiles,total:3};}
          if (opts?.method === "POST") write = [url,opts.body];
          return {};
        };
        renderShell = renderProfiles = schedulePoll = () => {};
        await refreshAll({background:true});
        const query = new URL(path,"http://local.test").searchParams;
        assert.equal(query.get("health"), "needs_login");
        assert.equal(query.has("limit"), false);
        assert.deepEqual(state.profiles, [profiles[1]]);
        assert.equal(state.totalProfiles, 1);
        refreshAll = () => {};
        openInputDialog = async ({options}) => {
          assert.deepEqual(options.map(o => o.value), ["healthy","needs_login","needs_review","cooldown","restricted"]);
          return "needs_review";
        };
        $("#mi-note").value = "  核对库存 ";
        await setProfileHealth(["one","two"]);
        assert.deepEqual(write, ["/profiles/batch/health",
          {ids:["one","two"], health_status:"needs_review", health_note:"核对库存"}]);
        state.settings.same_ip_stagger_ms = 0;
        renderSettings();
        assert.equal($("#set-same-ip-stagger").value, 0);
    """)


def test_wall_priority_is_not_sequence_or_completed_run_history():
    assert re.search(r'id="wall-sort"[^>]*>\s*<option value="priority" selected', HTML)
    run_js("""
        state.allProfilesCache = [{id:"login", seq_no:9, health_status:"needs_login", health_note:'"<x>'}];
        state.rpaRuns = [
          {status:"running", results:{flagged:{verification_status:"needs_review"}}},
          {status:"completed", results:{first:{status:"failed"}}},
        ];
        const items = [{id:"silent",seq_no:2,silent:true}, {profile_id:"login"},
          {id:"review",seq_no:8,health_status:"needs_review"}, {id:"first",seq_no:1,health_status:"healthy"},
          {id:"flagged",seq_no:5}];
        const priority = wallProfiles(items,"all","priority");
        assert.deepEqual(priority.map(p=>p.id), ["flagged","review","login","silent","first"]);
        assert.deepEqual(wallProfiles(items,"all","seq").map(p=>p.id), ["first","silent","flagged","review","login"]);
        assert.match(healthBadge(priority[2]), /pill-red.*&quot;&lt;x&gt;/);
        assert.equal(healthBadge(priority[4]), "");
    """)


def test_visual_assertions_and_studio_labels():
    run_js(DOM + """
        const fieldsByKind = {url_contains:"expected", text_contains:"expected",
          selector_exists:"selector", selector_not_exists:"selector", extracted_nonempty:"key"};
        for (const [kind,field] of Object.entries(fieldsByKind)) {
          state.rpaEditorSteps = [{type:"assert",kind,[field]:'"<x>'}];
          renderRpaStepBuilder();
          const html = $("#rpa-steps-builder").innerHTML;
          assert.ok(html.includes('value="'+kind+'" selected'));
          assert.ok(html.includes('data-skey="'+field+'"'));
          assert.match(html, /&quot;&lt;x&gt;/);
        }
        state.studioTargetIds = ["fixture"];
        $("#studio-target-mode").value = "selected";
        state.studioSteps = [{type:"fetch_email_code"}, defaultStepForType("assert")];
        renderStudioSteps();
        const html = $("#studio-steps-list").innerHTML;
        assert.match(html, /邮箱验证/);
        assert.match(html, /结果断言/);
        assert.doesNotMatch(html, /pill-red/);
        assert.equal($("#btn-studio-fast-run").disabled, true);
        assert.match($("#studio-step-hint").textContent, /人工/);
        state.studioSteps.shift();
        renderStudioSteps();
        assert.equal($("#btn-studio-fast-run").disabled, false);
    """)


def test_inbox_action_requires_configured_profile_and_keeps_code_out_of_feedback():
    check_async("""
        state.profiles = [{id:"not-configured",site_url:"https://shop.test/?token=unrelated"},
          {id:"configured",has_email_api:true}];
        const calls = [], messages = [];
        copyText = async (_,message) => messages.push(message);
        toast = message => messages.push(message);
        api = async (path, opts) => {
          calls.push([path,opts]);
          return {ok:true,mode:"otp",value:"fixture-code",subject:"fixture-subject"};
        };
        await copyProfileOtp("not-configured");
        assert.equal(calls.length, 0);
        await copyProfileOtp("configured");
        assert.deepEqual(calls, [["/profiles/configured/fetch-email-code",
          {method:"POST",body:{mode:"otp",timeout_ms:8000}}]]);
        assert.equal(messages.length, 1);
        assert.doesNotMatch(messages[0], /fixture-code|fixture-subject/);
    """)


def test_verification_is_independent_and_download_preserves_content():
    check_async("""
        const run = {id:"a/b", status:"completed", results:{
          a:{status:"completed",verification_status:"verified",assertions_passed:2},
          b:{status:"completed",verification_status:"needs_review",ignored_errors:1},
          c:{status:"failed",verification_status:"failed"},
        }};
        state.rpaRuns = [run];
        renderRPA();
        renderTasks({runs:[run]});
        for (const html of [runSummary(run), $("#rpa-runs-tbody").innerHTML, $("#task-drawer-list").innerHTML]) {
          assert.match(html, /pill-green">已验证 1/);
          assert.match(html, /pill-amber">待复核 1/);
          assert.match(html, /pill-red">失败 1/);
          for (const fmt of ["csv","json"]) assert.ok(html.includes('data-export-run="a/b" data-format="'+fmt+'"'));
        }
        assert.match(runSummary(run), /成功 2/);
        assert.doesNotMatch(runSummary({id:"old", results:{a:{ok:true}}}), /已验证/);
        for (const fmt of ["csv","json"]) {
          const blob = new Blob(["fixture"]);
          api = async (url, opts) => {
            assert.equal(url, "/rpa/runs/a%2Fb/export?format="+fmt);
            assert.equal(opts.rawResponse, true);
            return {blob:async () => blob};
          };
          let saved;
          downloadOrSaveFile = async (name, b) => {saved = [name,b];};
          await exportRun(run.id, fmt);
          assert.deepEqual(saved, ["fpbrowser_run_a_b."+fmt,blob]);
        }
        await assert.rejects(exportRun(run.id,"other"), /格式/);
    """)
