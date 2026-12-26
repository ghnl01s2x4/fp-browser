"""Run the console's real profile renderer and editor against disposable data."""

import re

from test_c10b_adspower_ui import HTML, run_js


DOM = """
    const crypto = require("node:crypto").webcrypto;
    const fields = new Map();
    document.querySelector = key => {
      if (key.includes(":focus") || key.includes(":checked")) return null;
      if (!fields.has(key)) fields.set(key, {
        value: "", options: [], classList: {toggle(){}, contains(){return false;}},
        addEventListener(key, fn){this["on" + key] = fn;},
        querySelectorAll(){return [];}, checkValidity(){return true;},
      });
      return fields.get(key);
    };
    document.querySelectorAll = () => [];
    document.documentElement = {dataset:{}};
    document.addEventListener = initDesktopControls = initTablePreferences =
      initWindowSwitcher = initCommandPalette = initStudio = () => {};
    openModal = closeModal = refreshAll = scheduleFpPreview = () => {};
"""


def test_seed_tags_use_the_entire_seed_not_row_order_or_profile_id():
    run_js("""
        const seeds = Array.from({length:200}, (_,i) => "fp-0123456789ab" + String(i).padStart(4, "0"));
        const tags = seeds.map(seedTag);
        assert.equal(new Set(tags).size, seeds.length);
        for (const tag of tags) assert.match(tag, /^#[A-Z0-9]{6}$/);
        assert.deepEqual(seeds.reverse().map(seedTag), tags.reverse());
        const profile = {seed: seeds[0], platform:"windows"};
        const html = renderFingerprint(profile);
        assert.equal(html, renderFingerprint({...profile, id:"another", seq_no:20}));
        assert.ok(html.includes("Win") && html.includes(tags[0]));
        assert.ok(!html.includes(profile.seed));
        assert.match(renderFingerprint({}), /未设置种子/);
    """)


def test_badge_respects_profile_or_global_setting_and_escapes_overrides():
    run_js("""
        const p = {seed:'custom-secret', platform:'linux', gpu_renderer:'"<gpu>&',
                   hardware_concurrency:8, screen_width:1920, screen_height:1080};
        state.settings = undefined;
        const html = renderFingerprint(p);
        assert.doesNotMatch(html, /自动换指纹|custom-secret|<gpu>/);
        assert.ok(html.includes("&quot;&lt;gpu&gt;&amp;"));
        assert.match(html, /8 核/);
        assert.match(html, /1920×1080/);
        for (const global of [false, true]) {
          state.settings = {default_auto_rotate_fingerprint:global};
          for (const local of [false, true]) {
            const cell = renderFingerprint({...p, auto_rotate_fingerprint:local});
            assert.equal(cell.includes("pill-accent"), local || global);
          }
        }
    """)


def test_running_row_disables_seed_change_and_stopped_row_keeps_it_available():
    run_js(DOM + r"""
        state.profiles = [{id:"running", running:true, seed:"a"}, {id:"stopped", seed:"b"}];
        updateProfileDetails = updateProfileSelection = renderSharingNotice = () => {};
        renderProfileProxy = () => "";
        buildConflictMaps = () => ({byProfile:new Map()});
        renderProfiles();
        const rows = $("#profiles-tbody").innerHTML;
        assert.ok(rows.includes(seedTag("a")) && rows.includes(seedTag("b")));
        const buttons = rows.match(/<button [^>]*data-act="new-fp"[^>]*>/g);
        assert.equal(buttons.length, 2);
        assert.match(buttons[0], /disabled title="请先关闭窗口再更换指纹"/);
        assert.doesNotMatch(buttons[1], /disabled/);
    """)


def test_locale_editor_round_trip_blank_override_and_clear():
    run_js(DOM + """
        (async () => {
          const requests = [];
          api = async (path, {method,body}) => requests.push([path,method,body.locale,body.geoip]);
          toast = () => {};
          populateSelectsInEditor();
          assert.equal($("#pf-locale").value, "");
          assert.equal($("#pf-geoip").checked, true);
          await saveProfile();
          populateSelectsInEditor({id:"existing", geoip:true, locale:"fr-CA"});
          assert.equal($("#pf-locale").value, "fr-CA");
          await saveProfile();
          $("#pf-locale").value = "   ";
          await saveProfile();
          populateSelectsInEditor({id:"manual", geoip:false, locale:null});
          $("#pf-locale").value = " ja-JP ";
          await saveProfile();
          assert.deepEqual(requests, [
            ["/profiles","POST",null,true],
            ["/profiles/existing","PATCH","fr-CA",true],
            ["/profiles/existing","PATCH",null,true],
            ["/profiles/manual","PATCH","ja-JP",false],
          ]);
        })().catch(e => {console.error(e); process.exitCode = 1;});
    """)


def test_offline_preview_does_not_claim_it_already_resolved_geoip():
    run_js(DOM + """
        (async () => {
          api = async (_, {body}) => ({surfaces:{
            "locale.application":{value:body.locale || "en-US"},
            "locale.timezone":{value:body.timezone || "UTC"},
          }});
          populateSelectsInEditor();
          await fetchFpPreview();
          const preview = () => $("#fp-overview-list").innerHTML;
          assert.equal(preview().match(/启动时跟随 GeoIP/g).length, 2);
          assert.doesNotMatch(preview(), /en-US|UTC/);
          $("#pf-locale").value = "ja-JP";
          await fetchFpPreview();
          assert.match(preview(), /ja-JP/);
          assert.equal(preview().match(/启动时跟随 GeoIP/g).length, 1);
          $("#pf-geoip").checked = false;
          await fetchFpPreview();
          assert.doesNotMatch(preview(), /跟随 GeoIP/);
          assert.match(preview(), /UTC/);
        })().catch(e => {console.error(e); process.exitCode = 1;});
    """)


def test_new_profile_forms_have_matching_locale_hints_and_no_forced_language():
    for field in ("pf-locale", "bc-locale"):
        inputs = re.findall(rf'<input [^>]*id="{field}"[^>]*>', HTML)
        assert len(inputs) == 1
        assert 'value=' not in inputs[0]
        assert "留空则跟随代理 GeoIP 自动匹配当地语言" in inputs[0]
    for toggle in ("pf-auto-rotate-fp", "bc-auto-rotate-fp", "set-default-auto-rotate-fp"):
        assert HTML.count(f'id="{toggle}"') == 1


def test_manual_seed_buttons_change_only_the_draft_and_reschedule_preview():
    for control in ("btn-random-seed", "btn-rand-seed", "btn-fp-refresh"):
        assert HTML.count(f'id="{control}"') == 1
    run_js(DOM + """
        const original = {id:"a", seed:"custom-seed"};
        const previews = [];
        scheduleFpPreview = () => previews.push($("#pf-seed").value);
        api = () => assert.fail("Editing a draft must not save it");
        initEvents();
        populateSelectsInEditor(original);
        assert.deepEqual(previews, ["custom-seed"]);
        $("#btn-random-seed").onclick();
        $("#btn-fp-refresh").onclick();
        assert.equal(previews.length, 3);
        for (const seed of previews.slice(1)) assert.match(seed, /^fp-[0-9a-f]{16}$/);
        assert.notEqual(previews[1], previews[2]);
        assert.equal(original.seed, "custom-seed");
        assert.equal($("#pf-seed").value, previews[2]);
    """)


def test_running_selection_is_not_modified_and_feedback_counts_confirmed_changes():
    run_js(DOM + """
        (async () => {
          const actions = {}, messages = [], requests = [];
          onBusyRow = (parent, selector, key, action) => actions[parent + selector] = action;
          toast = (msg, type) => messages.push([msg, type]);
          api = async (path, opts) => {
            requests.push(opts.body.ids);
            return {updated:[{profile_id:"a", seed:"sample-seed"}]};
          };
          initEvents();
          state.profiles = [{id:"a", running:true}, {id:"b", running:false}];
          state.selectedIds = new Set(["a","b"]);
          const row = id => actions["#profiles-tbody[data-act]"]({dataset:{id, act:"new-fp"}});
          const batch = () => actions["#profile-batch-bar[data-batch]"]({dataset:{batch:"fingerprint"}});
          await row("a");
          await batch();
          assert.equal(requests.length, 0);
          assert.equal(messages.length, 2);
          assert.ok(messages.every(([msg, type]) => msg.includes("请先关闭窗口") && type === "err"));
          state.profiles[0].running = false;
          await batch();
          assert.ok(messages.at(-1)[0].includes("1 / 2"));
          assert.equal(messages.at(-1)[1], "err");
          await row("a");
          assert.ok(messages.at(-1)[0].includes(seedTag("sample-seed")));
          await row("b");
          assert.equal(messages.at(-1)[1], "err");
          assert.deepEqual(requests, [["a","b"],["a"],["b"]]);
        })().catch(e => {console.error(e); process.exitCode = 1;});
    """)
