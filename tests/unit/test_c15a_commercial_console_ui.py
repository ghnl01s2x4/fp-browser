"""Offline layout contracts and real JS behavior for the window workspace."""

import json
import re

from test_c10b_adspower_ui import HTML, JS, WEB, run_js


CSS = (WEB / "styles.css").read_text(encoding="utf-8")
OPTIONAL = ["group", "proxy", "account", "tags", "remark", "fingerprint"]


def rule(selector):
    match = re.search(rf"^{re.escape(selector)}\s*\{{([^}}]+)\}}", CSS, re.M)
    assert match, selector
    return dict(re.findall(r"([\w-]+):\s*([^;]+);", match[1]))


def test_workspace_tiers_and_single_purpose_columns():
    view = HTML.split('id="view-profiles"', 1)[1].split("</section>", 1)[0]
    tiers = ["profiles-top-row", "filter-bar", "profiles-table", "profile-batch-bar", "profiles-pagination"]
    offsets = [view.index(f'"{name}"') for name in tiers]
    assert offsets == sorted(offsets)
    for control in ("btn-new-profile", "btn-batch-create", "group-filter", "profile-search"):
        assert f'id="{control}"' in view[offsets[0]:offsets[1]]
    columns = ["check", "seq", "group", "name", "proxy", "account", "tags", "remark",
               "fingerprint", "status", "actions"]
    assert re.findall(r'<th class="col-(\w+)"', view) == columns
    row = JS.split("function renderProfiles()", 1)[1].split("</tr>", 1)[0]
    cells = dict(re.findall(r'<td class="col-(\w+)">(.*?)</td>', row, re.S))
    assert list(cells) == columns
    assert "totpBtn" in cells["name"] and "tagsHtml" not in cells["name"]
    assert "tagsHtml" in cells["tags"] and "quick-remark" in cells["remark"]
    assert "quick-remark" not in cells["name"]
    assert rule("#profiles-table")["--row"] == "58px"
    assert rule('#profiles-table[data-density="compact"]')["--row"] == "44px"
    assert rule("#profiles-table .col-actions")["position"] == "sticky"


def test_column_preferences_round_trip_and_legacy_choices():
    assert re.findall(r'data-column="(\w+)" checked', HTML) == OPTIONAL
    for column in OPTIONAL:
        assert f"#profiles-table.hide-{column} .col-{column}" in CSS
        assert rule(f"#profiles-table.hide-{column}")[f"--{column}"] == "0px"
    run_js("""
        const names = """ + json.dumps(OPTIONAL) + """;
        const boxes = names.map(column => ({dataset:{column}, defaultChecked:true, checked:true}));
        const hidden = new Set();
        const table = {dataset:{}, classList:{toggle(name, on) {
          if (on) hidden.add(name); else hidden.delete(name);
        }}};
        const control = {value:"comfortable", addEventListener(){}};
        document.querySelector = sel => sel === "#profiles-table" ? table : control;
        document.querySelectorAll = sel => sel.includes("[data-column]") ? boxes : [];
        global.window = control;
        const saved = {fp_ui_columns_v1: JSON.stringify({version:2, fingerprint:false, group:false})};
        localStorage.getItem = key => saved[key];
        localStorage.setItem = (key, value) => saved[key] = value;
        initTablePreferences();
        assert.deepEqual(hidden, new Set(["hide-fingerprint", "hide-group"]));
        for (const box of boxes) box.checked = true;
        for (const box of boxes) {
          const col = box.dataset.column;
          box.checked = false;
          applyTablePreferences();
          assert.deepEqual([...hidden], ["hide-" + col]);
          assert.equal(JSON.parse(saved.fp_ui_columns_v1)[col], false);
          box.checked = true;
          applyTablePreferences();
          assert.equal(hidden.size, 0);
          assert.equal(JSON.parse(saved.fp_ui_columns_v1)[col], true);
        }
    """)


def test_protocol_and_platform_icons_with_safe_display_values():
    run_js("""
        const render = p => renderProfileProxy(p, [], new Map());
        for (const [profile, kind, label] of [
          [{proxy:"socks5://192.0.2.1:7339"}, "socks", "S"],
          [{proxy:"https://192.0.2.2:8443"}, "http", "H"],
          [{clash_node:"Test <node>"}, "clash", "C"],
          [{dynamic_proxy_url:"https://example.test/private"}, "dynamic", "D"],
          [{}, "direct", "直"],
        ]) {
          const html = render(profile);
          assert.ok(html.includes("protocol-"+kind) && html.includes(">"+label+"<"));
          assert.doesNotMatch(html, /private|<node>/);
        }
        const proxy = new URL("socks5://192.0.2.1:7339");
        proxy.username = "example-user";
        proxy.password = "example-pass";
        const row = render({proxy:proxy.href});
        assert.doesNotMatch(row, /example-user|example-pass/);
        assert.match(row, /SOCKS5 · 端口 7339/);
        for (const [platform, sprite] of [["windows","win"],["macos","mac"],["linux","linux"]]) {
          const cell = renderFingerprint({platform,seed:"sample"});
          assert.ok(cell.includes("#i-os-"+sprite) && cell.includes(seedTag("sample")));
        }
    """)


def test_status_tabs_and_solid_open_button_in_both_themes():
    tab = rule('.quick-set button[aria-pressed="true"]')
    assert tab["background"] == "transparent"
    assert tab["box-shadow"] == "inset 0 -2px 0 var(--accent)"
    button = rule(".btn-open-profile")
    assert button["background"] == "var(--accent-solid)" and button["color"].lower() == "#ffffff"
    assert rule(".btn-open-profile:hover:not(:disabled)")["background"] == "var(--accent-hover)"
    for selector, colors in (
        (":root", ["#EDF2FA", "#FFFFFF", "#F6F8FC", "#E6ECF5", "#1E66FF", "#1552D6"]),
        ('[data-theme="dark"]', ["#0F131A", "#171C26", "#1D2330", "#273041", "#1D5BD6", "#174AB3"]),
    ):
        theme = rule(selector)
        tokens = ["bg", "bg-card", "bg-table-head", "border", "accent-solid", "accent-hover"]
        assert [theme["--" + token].upper() for token in tokens] == colors
        for color in colors[-2:]:
            channels = [v / 255 for v in bytes.fromhex(color[1:])]
            linear = [v / 12.92 if v <= .04045 else ((v + .055) / 1.055) ** 2.4 for v in channels]
            luminance = sum(k * v for k, v in zip((.2126, .7152, .0722), linear))
            assert 1.05 / (luminance + .05) >= 4.5
