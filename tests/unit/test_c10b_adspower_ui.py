"""Offline desktop console contracts; run the actual render helpers without a browser."""

import os
import shutil
import subprocess
from pathlib import Path

import playwright


WEB = Path(__file__).resolve().parents[2] / "fpbrowser" / "web"
HTML = (WEB / "index.html").read_text(encoding="utf-8")
JS = (WEB / "app.js").read_text(encoding="utf-8")


def test_profile_workspace_and_column_defaults():
    sidebar = HTML.split("<aside", 1)[1].split("</aside>", 1)[0]
    hero = HTML.split('id="view-profiles"', 1)[1].split('class="filter-bar"', 1)[0]
    for action in ("btn-new-profile", "btn-batch-create"):
        assert f'id="{action}"' in hero
        assert f'id="{action}"' not in sidebar
    for asset in ("app.js", "styles.css"):
        assert f'"/static/{asset}?v=2.0.19"' in HTML
    toolbar = HTML.split('id="view-profiles"', 1)[1].split('class="table-wrap', 1)[0]
    for control in ("profile-status-filter", "group-filter", "profile-network-filter",
                    "profile-tag-filter", "profile-search", "btn-col-density", "btn-row-density"):
        assert f'id="{control}"' in toolbar
    assert 'data-column="fingerprint" checked' in HTML
    assert 'data-column="fingerprint"' in HTML


def run_js(checks):
    # Playwright ships a Node runtime even on machines without a system Node.
    bundled = Path(playwright.__file__).parent / "driver" / ("node.exe" if os.name == "nt" else "node")
    program = """
        const assert = require('node:assert/strict');
        const localStorage = { getItem() { return null; } };
        const document = { hidden: false };
    """ + JS.split("\ninitEvents();", 1)[0] + "\n" + checks
    subprocess.run([shutil.which("node") or str(bundled), "-"], input=program, encoding="utf-8", check=True)


def test_poll_activity_and_dom_identity():
    run_js("""
        let delay, pending;
        global.setTimeout = (fn, ms) => { delay = ms; return pending = fn; };
        global.clearTimeout = id => { if (id === pending) pending = null; };
        for (const [running, expected] of [[0,12000], [1,4000], [39,4000], [40,7000]]) {
          state.sysInfo = {counts: {running}};
          schedulePoll();
          assert.equal(delay, expected);
        }
        state.sysInfo.counts.running = 0;
        for (const [key, active] of [["rpaRuns", [{status:"queued"}]], ["syncStatus", {running:true}],
                                     ["installProgress", {status:"running"}], ["studioRun", {status:"running"}]]) {
          const original = state[key];
          state[key] = active;
          schedulePoll();
          assert.equal(delay, 4000);
          state[key] = original;
        }
        let refreshes = 0;
        refreshAll = () => { refreshes++; };
        const queued = pending;
        globalThis.__fpSetHostHidden(true);
        assert.equal(state.hostHidden, true);
        assert.equal(pending, null);
        queued(); // A callback already queued before hide must also be inert.
        schedulePoll();
        assert.equal(pending, null);
        assert.equal(refreshes, 0);
        globalThis.__fpSetHostHidden(false);
        globalThis.__fpSetHostHidden(false);
        assert.equal(state.hostHidden, false);
        assert.equal(refreshes, 1);
        document.hidden = true;
        globalThis.__fpSetHostHidden(true);
        globalThis.__fpSetHostHidden(false);
        assert.equal(refreshes, 1);

        let writes = 0;
        const table = {set innerHTML(value) { writes++; }};
        for (const html of ["a", "a", "b", "", ""]) setHtmlIfChanged(table, html);
        assert.equal(writes, 3);
    """)


def test_cross_page_sharing_thresholds_and_safe_labels():
    run_js("""
        const ip = "192.0.2.4";
        const profile = {id:"a", proxy_pool_item:{host:ip, last_exit_ip:ip, port:7339, proxy_type:"socks5"}};
        state.profiles = state.allProfilesCache = [profile];
        const banner = {classList:{toggle(_, hide){banner.hidden = hide;}}, querySelector(){return this;}};
        document.querySelectorAll = () => [banner];
        for (const n of [2,3,4,5]) {
          const ids = ["a","b","c","d","e"].slice(0,n);
          state.conflicts = [{kind:"exit_ip",value:ip,profile_ids:[...ids,"a"]}];
          const {sharing, byProfile} = buildConflictMaps();
          renderSharingNotice(sharing);
          assert.equal(banner.hidden, n < 5);
          const row = renderProfileProxy(profile, byProfile.get("a"), sharing);
          assert.equal(row.includes("同IP·" + n), n >= 4);
          assert.ok(row.includes("SOCKS5 · 端口 7339"));
          assert.equal(row.split(">" + ip + "<").length, 2);
        }
        banner.hidden = true;
        renderSharingNotice(buildConflictMaps().sharing);
        assert.ok(banner.hidden);
        renderSharingNotice(new Map([["clash_node:node", new Set("abcde")]]));
        assert.ok(!banner.hidden);
        const account = ["demo", "163.com"].join("@");
        assert.equal(platformLabel("https://mail.example.test/api/email/inbox", account), "网易邮箱 · 收件箱");
        assert.equal(platformLabel("https://github.com/", ""), "github.com");
        assert.equal(proxyEndpoint({proxy:"http://example.test:1234"}).host, "example.test");
    """)
