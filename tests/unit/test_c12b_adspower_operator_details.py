"""Offline operator regressions: run the console's actual helpers with synthetic profiles."""

from test_c10b_adspower_ui import HTML, JS, run_js


def test_numbered_badges_and_running_row_actions():
    run_js("""
        const palette = ["#2B5AED", "#00A870", "#E37318", "#7B61FF",
                         "#0284C7", "#D946EF", "#DC2626", "#0D9488"];
        for (const seq_no of [undefined, -1, 0, 1, 2, 3, 4, 5, 6, 7, 8, 9, 38, 102, "102"]) {
          const p = {id:'a"b', seq_no, running:true};
          const expected = palette[(Math.max(1, Number(seq_no) || 1) - 1) % 8];
          assert.equal(profileColor(p), expected);
          assert.ok(sequenceBadge(p).includes(expected));
          assert.ok(sequenceBadge(p).includes("seq-badge active"));
          assert.ok(!sequenceBadge({...p, running:false}).includes("active"));
          const actions = windowButtons(p);
          assert.deepEqual([...actions.matchAll(/data-act="([^"]+)"/g)].map(m => m[1]), ["focus","stop"]);
          assert.ok(actions.includes('data-id="a&quot;b"'));
          assert.ok(actions.includes("前置并闪烁定位该浏览器窗口"));
        }
    """)
    assert 'popovertarget="running-windows-popover"' in HTML
    assert 'id="running-windows-popover" popover' in HTML
    assert 'data-act="copy-info"' in JS and ">定位窗口</button>" in JS


def test_cross_page_switcher_is_sorted_and_does_not_cache_sensitive_details():
    run_js("""
        (async () => {
          const sparse = n => ({id:String(n),seq_no:n,name:"Store <"+n+">",running:true});
          state.allProfilesCache = [sparse(38), {...sparse(2),running:false}, sparse(1)];
          state.profiles = [{...sparse(38), account_user:"38", runtime:{rss_mb:147.6}}];
          assert.deepEqual(runningProfiles().map(p => p.seq_no), [1,38]);
          assert.equal(state.allProfilesCache[0].seq_no, 38);
          const row = () => ({info:{},memory:{},querySelector(s) {
            return s === ".window-memory" ? this.memory : this.info;
          }});
          const list = {children:[row(),row()]};
          document.querySelector = () => list;
          let resolve;
          safeApi = path => {
            assert.equal(path, "/profiles?status=running");
            return new Promise(r => {resolve = r;});
          };
          const pending = renderRunningWindows();
          assert.ok(list.innerHTML.includes("Store &lt;1&gt;"));
          assert.ok(list.innerHTML.indexOf('data-id="1"') < list.innerHTML.indexOf('data-id="38"'));
          assert.equal(list.children[1].memory.textContent, "148 MB");
          const offPage = {...sparse(1), account_user:"operator", proxy:"http://demo:private@192.0.2.5:80",
                           notes:"internal",runtime:{rss_mb:95}};
          resolve({profiles:[offPage]});
          await pending;
          assert.equal(list.children[0].info.textContent, "operator / 192.0.2.5");
          assert.equal(list.children[0].memory.textContent, "95 MB");
          assert.equal(state.allProfilesCache[2].account_user, undefined);
          assert.doesNotMatch(profileSummary(offPage), /private|internal|demo/);
          assert.ok(profileSummary(offPage).includes("序号：1"));
          const old = renderRunningWindows();
          state.profiles.push({...offPage, account_user:"new"});
          await renderRunningWindows();
          resolve({profiles:[offPage]});
          await old;
          assert.equal(list.children[0].info.textContent, "new / 192.0.2.5");
        })().catch(e => {console.error(e); process.exitCode = 1;});
    """)


def test_focus_and_command_jump_use_profile_id_not_sequence_or_matching_name():
    run_js("""
        (async () => {
          const requests = [], errors = [], events = {};
          let hidden = 0;
          const el = {children:[], addEventListener(key, fn){events[key] = fn;},
                      removeAttribute(){}, hidePopover(){hidden++;}};
          document.querySelector = () => el;
          document.querySelectorAll = () => [];
          document.addEventListener = () => {};
          closeModal = () => {};
          toast = (msg,type) => errors.push([msg,type]);
          api = async (path,opts) => {
            requests.push([path,opts.method]);
            return {ok:true,focused:1};
          };
          state.allProfilesCache = [
            {id:"a",seq_no:1,name:"Acct-02",running:true},
            {id:"b/c",seq_no:2,name:"Demo",running:true},
            {id:"c",seq_no:3,name:"stopped",running:false},
          ];
          initCommandPalette();
          for (const [query,id] of [["2","b%2Fc"],["DEMO","b%2Fc"],["定位","a"],["Acct-02","a"]]) {
            el.value=query;
            events.input();
            events.keydown({key:"Enter",isComposing:true});
            events.keydown({key:"Enter",preventDefault(){}});
            assert.deepEqual(requests.pop(), ["/profiles/"+id+"/focus","POST"]);
            assert.equal(requests.length,0);
          }
          await Promise.resolve();
          assert.equal(hidden,4);
          api = async () => {throw Object.assign(new Error("404"),{routeMissing:true});};
          await focusWindow("a");
          assert.match(errors.pop()[0], /不支持窗口定位/);
          api = async () => ({ok:true,focused:0});
          await focusWindow("a");
          assert.equal(errors.pop()[1],"err");
          assert.equal(hidden,4);
        })().catch(e => {console.error(e); process.exitCode = 1;});
    """)


def test_notes_keep_inbox_links_out_of_editor_and_preserve_original_on_noop():
    run_js(r"""
        const link="https://mail.example.test/api/email?token=demo&folder=1";
        for (const raw of [link, "主号 "+link, link+"\r\n主号", "主号\n"+link+"\n备注"]) {
          for (const inline of [true,false]) {
            const parts = remarkParts(raw,inline);
            assert.doesNotMatch(parts.text,/https|token|demo/);
            assert.equal(parts.merge(parts.text), raw);
            assert.equal(parts.merge(" 已注册 "), "已注册\n"+link);
            assert.equal(parts.merge(""),link);
          }
        }
        const both = link+"\nhttps://example.test/docs";
        assert.equal(remarkParts(both).merge("新"), "新\n"+both);
        assert.equal(remarkParts(both,false).text, "https://example.test/docs");
        assert.equal(remarkParts(null).merge("待确认"),"待确认");
    """)


def test_inline_edit_cancel_composition_blur_submit_and_failed_save():
    run_js(r"""
        (async () => {
          const profile = {id:"id/one",notes:"主号"};
          state.profiles=[profile];
          const button = {dataset:{id:profile.id}, after(){}, focus(){}, setAttribute(){},
                          removeAttribute(){},hasAttribute(){return false;},closest(){}};
          const calls=[], toasts=[];
          let input;
          document.createElement = () => input = {
            setAttribute(){}, addEventListener(k,fn){this["on"+k]=fn;},
            focus(){},select(){},remove(){},blur(){this.done=this.onblur();}
          };
          renderProfiles = () => {};
          toast = (msg,type) => toasts.push(type);
          api = async (path,opts) => {calls.push([path,opts]); return opts.body;};
          const key = (key,isComposing=false) => input.onkeydown({key,isComposing,preventDefault(){}});
          editRemark(button);
          input.value="改";
          key("Enter",true);
          assert.equal(input.done,undefined);
          key("Escape");
          await input.done;
          assert.equal(profile.notes,"主号");
          editRemark(button);
          await input.onblur();
          assert.equal(calls.length,0);
          editRemark(button);
          input.value="已注册";
          key("Enter");
          await input.done;
          assert.deepEqual(calls,[["/profiles/id%2Fone",{method:"PATCH",body:{notes:"已注册"}}]]);
          assert.equal(profile.notes,"已注册");
          editRemark(button);
          input.value="异常";
          await input.onblur();
          assert.equal(profile.notes,"异常");
          editRemark(button);
          profile.notes="已由其他操作更新";
          input.value="旧值";
          await input.onblur();
          assert.equal(calls.length,2);
          api = async () => {throw new Error("offline");};
          editRemark(button);
          input.value="未保存";
          await input.onblur();
          assert.equal(profile.notes,"已由其他操作更新");
          assert.equal(toasts.at(-1),"err");
          assert.ok(!button.hidden && !button.disabled);
        })().catch(e => {console.error(e); process.exitCode = 1;});
    """)


def test_profile_select_defaults_preserve_valid_choice_and_escape_names():
    run_js("""
        const select = {value:"stale"};
        const profiles = [{id:"a",seq_no:1,running:true,name:"<a>",account_user:"A&B"},
                          {id:"b",seq_no:2,running:true,name:"Shop"}];
        global.CSS = {supports:()=>true};
        profileOptions(select,profiles,"empty");
        assert.equal(select.value,"a");
        assert.ok(select.innerHTML.includes("[#1 运行中]"));
        assert.ok(select.innerHTML.includes("#2B5AED"));
        assert.ok(select.innerHTML.includes("&lt;a&gt; (A&amp;B)"));
        select.value="b";
        profileOptions(select,profiles,"empty");
        assert.equal(select.value,"b");
        profileOptions(select,profiles.slice(0,1),"empty");
        assert.equal(select.value,"a");
        profileOptions(select,[],"empty");
        assert.equal(select.value,"");
        assert.ok(select.innerHTML.includes("empty"));
    """)


def test_window_settings_default_enabled_and_respect_unsaved_changes():
    run_js("""
        const fields = {};
        document.querySelector = name => fields[name] ??= {};
        const icons = $("#set-separate-taskbar-icons"), tab = $("#set-open-workbench-tab");
        state.settings = {};
        renderSettings();
        assert.ok(icons.checked && tab.checked);
        dirtySettings.add(tab);
        state.settings = {separate_taskbar_icons:false, open_workbench_tab:false};
        renderSettings();
        assert.ok(!icons.checked && tab.checked);
        dirtySettings.clear();
        renderSettings();
        assert.ok(!icons.checked && !tab.checked);
    """)
    for key in ("separate_taskbar_icons", "open_workbench_tab"):
        element_id = "set-" + key.replace("_", "-")
        assert f'id="{element_id}" checked' in HTML
        assert f'{key}: $("#{element_id}").checked' in JS
