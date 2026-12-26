"""Offline contracts for the flagship console and its sibling Studio API."""

import re
from html.parser import HTMLParser
from pathlib import Path


WEB = Path(__file__).resolve().parents[2] / "fpbrowser" / "web"
HTML = (WEB / "index.html").read_text(encoding="utf-8")
JS = (WEB / "app.js").read_text(encoding="utf-8")


class Console(HTMLParser):
    def __init__(self):
        super().__init__()
        self.ids = {}
        self.refs = set()
        self.views = []
        self.feed(HTML)

    def handle_starttag(self, tag, attrs):
        attr = dict(attrs)
        if "id" in attr:
            assert attr["id"] not in self.ids, attr["id"]
            self.ids[attr["id"]] = attr
        if "nav-item" in attr.get("class", "").split() and "data-view" in attr:
            self.views.append(attr["data-view"])
        for key in ("data-close", "data-input", "aria-labelledby", "aria-describedby", "aria-controls", "for"):
            self.refs.update(attr.get(key, "").split())
        for key, prefix in (("data-view", "view-"), ("data-etab", "etab-"), ("data-rtab", "rtab-")):
            if key in attr:
                self.refs.add(prefix + attr[key])


def test_flagship_static_dom_and_module_contract():
    dom = Console()
    selectors = re.findall(r"""(?:\${1,2}|onBusyClick|onBusyRow)\(\s*["'`]#([\w-]+)(?![\w$-])""", JS)
    dialogs = re.findall(r"""(?:openModal|closeModal)\(["']([\w-]+)["']\)""", JS)
    assert len(set(selectors)) > 200
    assert not (set(selectors) | set(dialogs) | dom.refs) - dom.ids.keys()
    assert len(dom.views) == 11 and dom.views.count("recycle") == 1
    assert set(dom.views) - {"recycle"} == {
        "profiles", "groups", "proxies", "clash", "extensions",
        "bookmarks", "sync", "rpa", "ai", "settings",
    }
    assert "data-view" not in dom.ids["btn-open-studio"]
    assert HTML.index('id="view-rpa"') < HTML.index('id="studio-teach-panel"') < HTML.index('id="rpa-workflows-tbody"')
    for name in ("platform", "seed", "anchor", "locale", "timezone", "cpu", "ram", "screen-width",
                 "screen-height", "gpu-vendor", "gpu-renderer", "gpu-host", "webrtc-ip", "webrtc-udp",
                 "geolocation", "noise"):
        assert f"pf-{name}" in dom.ids


def test_launchers_selection_and_dialogs_are_wired():
    dom = Console()
    for name in ("cmd-palette", "col-density", "task-drawer"):
        assert f"btn-{name}" in dom.ids and f"modal-{name}" in dom.ids
        assert f'$("#btn-{name}").addEventListener("click"' in JS
        assert f'openModal("modal-{name}")' in JS
    for button, action, modal in (("open-url", "open-url", "url"), ("tags", "tags", "tags"),
                                  ("fast-replay", "replay", None)):
        assert dom.ids[f"btn-batch-{button}"]["data-batch"] == action
        assert f'op === "{action}"' in JS
        if modal:
            assert f"modal-batch-{modal}" in dom.ids
            assert f'openModal("modal-batch-{modal}")' in JS
            assert f'onBusyClick("#btn-submit-batch-{modal}"' in JS
    assert '$("#btn-open-studio").addEventListener("click", openStudio)' in JS
    assert 'switchView("rpa")' in JS and '$("#studio-teach-panel")' in JS
    assert 'state.studioTargetIds = ids' in JS
    for control in ("btn-studio-rec-start", "btn-studio-rec-stop", "btn-studio-fast-run",
                    "btn-task-drawer-refresh", "btn-studio-clear-steps", "studio-target-group",
                    "studio-load-wf", "studio-steps-list", "profile-quick-pills", "btn-reset-filters",
                    "filter-status", "studio-target-mode", "studio-teach-profile", "studio-live-run-box"):
        assert control in dom.ids and control in JS
    for control in ("studio-auto-start", "studio-auto-stop", "studio-param-vars"):
        assert "checked" in dom.ids[control]
    concurrency = dom.ids["studio-concurrency"]
    assert [concurrency[k] for k in ("min", "max", "value")] == ["1", "30", "8"]
    for key in ("fp_ui_density_v1", "fp_ui_columns_v1"):
        assert f'localStorage.getItem("{key}")' in JS and f'localStorage.setItem("{key}"' in JS


def test_studio_route_literals_and_verbs():
    # C8B registers the router. Check literal paths even before the branches merge.
    paths = re.findall(r"""["'`](/studio/[^"'`]+)["'`]""", JS)
    status = "/studio/recorder/status"
    cancel = "/studio/runs/${encodeURIComponent(rid)}/cancel"
    posts = {"/studio/recorder/start", "/studio/recorder/stop", "/studio/fast-replay",
             "/studio/profile-tags", "/studio/batch-open-url", cancel}
    assert set(paths) == posts | {status}
    assert f'safeApi("{status}")' in JS
    for path in posts:
        quote = "`" if path == cancel else '"'
        assert f'api({quote}{path}{quote}, {{ method: "POST", body:' in JS
    for limit in (20, 50):
        assert f'api("/rpa/runs?limit={limit}")' in JS
    for delay in (1500, 2000, 3000):
        assert f"studioPoll({delay}," in JS
