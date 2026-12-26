"""Offline UI contracts for the desktop console (no engine required)."""

import re
from html.parser import HTMLParser
from pathlib import Path


WEB = Path(__file__).resolve().parents[2] / "fpbrowser" / "web"
HTML = (WEB / "index.html").read_text(encoding="utf-8")
JS = (WEB / "app.js").read_text(encoding="utf-8")
CSS = (WEB / "styles.css").read_text(encoding="utf-8")


class Console(HTMLParser):
    def __init__(self):
        super().__init__()
        self.by_id = {}
        self.views = []
        self.icons = []
        self.feed(HTML)

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if "id" in attrs:
            self.by_id[attrs["id"]] = attrs
        if "nav-item" in attrs.get("class", "").split():
            self.views.append(attrs["data-view"])
        if tag == "use":
            self.icons.append(attrs["href"])


def test_navigation_and_local_sprites():
    page = Console()
    assert page.views == [
        "profiles", "groups", "proxies", "clash", "extensions", "bookmarks",
        "sync", "rpa", "ai", "settings", "recycle",
    ]
    assert all(f"view-{name}" in page.by_id for name in page.views)
    nav = HTML.split("<nav ", 1)[1].split("</nav>", 1)[0]
    assert nav.count("<use ") == len(page.views)
    assert all(ref.startswith("#") and ref[1:] in page.by_id for ref in page.icons)
    assert all(f"i-{name}" in page.by_id for name in re.findall(r'icon\("([\w-]+)"\)', JS))


def test_runtime_strip_and_preferences():
    page = Console()
    assert 'data-theme="light"' in HTML and '[data-theme="dark"]' in CSS
    assert 'localStorage.getItem("fp_theme")' in JS and 'localStorage.setItem("fp_theme"' in JS
    for name in ("total", "running", "ram", "proxies", "clash"):
        assert {f"kpi-{name}", f"stat-{name}"} <= page.by_id.keys()
    for control in ("btn-theme", "btn-row-density", "btn-col-density", "filter-status",
                    "profile-group-tabs", "profile-quick-pills", "profile-batch-bar"):
        assert control in page.by_id and f"#{control}" in JS
    assert "kpi-card" not in HTML
    assert "backdrop-filter" not in CSS and "gradient(" not in CSS


def test_profile_actions_and_recording_language():
    assert re.search(r'btn-primary[^>]*data-act="start"[^>]*>打开</button>', JS)
    assert re.search(r'btn-danger-outline[^>]*data-act="stop"[^>]*>关闭</button>', JS)
    for action in ("edit", "clone", "trash", "open-url"):
        assert f'data-act="{action}"' in JS
    for state in ("on", "off"):
        assert f'status-dot {state}' in JS and f".status-dot.{state}" in CSS
    for label in ("操作录制与批量回放", "录制操作", "流程步骤", "批量执行", "开始录制", "停止并保存", "任务队列"):
        assert label in HTML
    assert not re.search(r"[\U0001F300-\U0001FAFF\u2600-\u27BF\uFE0F]|零内存|极速复刻|百窗|Fast-CDP", HTML + JS)
