"""Offline Chromium profile artwork, local workbench and owned Win32 windows only."""

from __future__ import annotations

import ctypes
import json
import logging
import re
import threading
from collections.abc import Callable
from contextlib import contextmanager, suppress
from functools import cache
from html import escape
from io import BytesIO
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Any
from urllib.parse import quote, unquote, urlsplit
from uuid import UUID

from . import window_layout
from .profiles import BrowserProfile

logger = logging.getLogger(__name__)

PROFILE_BADGE_PALETTE: tuple[str, ...] = (
    "#2B5AED", "#00A870", "#E37318", "#7B61FF",
    "#0284C7", "#D946EF", "#DC2626", "#0D9488",
)
_ICON_SIZES = (16, 24, 32, 48, 64, 256)


def badge_color(seq_no: int) -> str:
    return PROFILE_BADGE_PALETTE[(max(1, int(seq_no or 1)) - 1) % 8]


def _atomic_write(path: Path, data: bytes) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = NamedTemporaryFile(dir=path.parent, prefix=".fp-", delete=False)
    tmp = Path(temp.name)
    try:
        with temp:
            temp.write(data)
        tmp.replace(path)
    finally:
        tmp.unlink(missing_ok=True)


def _badge_image(number: str, color: str):
    # Pillow is a desktop extra. Keep CLI, headless launches and cache hits import-free.
    from PIL import Image, ImageDraw, ImageFont

    size = 512
    image = Image.new("RGBA", (size, size))
    draw = ImageDraw.Draw(image)
    draw.rounded_rectangle((0, 0, 511, 511), radius=123, fill=color)
    light = tuple(int(c + (255 - c) * .42) for c in image.getpixel((256, 0))[:3])
    draw.line((118, 3, 394, 3), fill=light, width=7)
    for family in ("segoeuib.ttf", "arialbd.ttf", "msyhbd.ttc", "DejaVuSans-Bold.ttf", "segoeui.ttf"):
        try:
            font = ImageFont.truetype(family, size)
            break
        except OSError:
            continue
    else:
        try:
            font = ImageFont.load_default(size=size)
        except TypeError:  # Pillow 10.0
            font = ImageFont.load_default()

    left, top, right, bottom = font.getbbox(number)
    glyph = Image.new("L", (right - left, bottom - top))
    ImageDraw.Draw(glyph).text((-left, -top), number, fill=255, font=font)
    glyph = glyph.crop(glyph.getbbox())  # Remove asymmetric side bearings (especially "1").
    height = (.68 if len(number) == 1 else .54 if len(number) == 2 else .40) * size
    scale = min(height / glyph.height, .88 * size / glyph.width)
    mask = glyph.resize((max(1, round(glyph.width * scale)), round(glyph.height * scale)), Image.Resampling.LANCZOS)
    image.paste("white", ((size - mask.width) // 2, (size - mask.height) // 2), mask)
    return image.resize((256, 256), Image.Resampling.LANCZOS)


def ensure_badge(root: Path, seq_no: int) -> Path:
    number = str(max(1, int(seq_no or 1)))
    color = badge_color(seq_no)
    icon = root / "fp_badge.ico"
    avatar = root / "Default" / "Google Profile.ico"
    picture = avatar.with_name("Google Profile Picture.png")
    stamp = root / "fp_badge.cache"
    key = f"2:{number}:{color}"
    with suppress(OSError, UnicodeError):
        if stamp.read_text("ascii") == key and all(p.stat().st_size for p in (icon, avatar, picture)):
            return icon

    image = _badge_image(number, color)
    ico, png = BytesIO(), BytesIO()
    image.save(ico, format="ICO", sizes=[(n, n) for n in _ICON_SIZES])
    image.resize((128, 128)).save(png, format="PNG")
    stamp.unlink(missing_ok=True)
    _atomic_write(icon, ico.getvalue())
    _atomic_write(avatar, ico.getvalue())
    _atomic_write(picture, png.getvalue())
    _atomic_write(stamp, key.encode("ascii"))
    return icon


def _merge_json(path: Path, update: Callable[[dict], bool]) -> None:
    """Never replace a malformed, locked or unexpectedly structured Chromium file."""
    try:
        try:
            data = json.loads(path.read_bytes())
        except FileNotFoundError:
            data = {}
        if not isinstance(data, dict):
            return
        if update(data):
            _atomic_write(path, json.dumps(data, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode())
    except (OSError, ValueError, AttributeError, TypeError, RecursionError):
        logger.debug("Skipping unavailable Chromium state: %s", path.name)


def prepare_frame(root: Path, profile: BrowserProfile) -> None:
    number = max(1, profile.seq_no)
    name = f"#{number} {profile.name}"
    try:
        ensure_badge(root, number)
    except (ImportError, OSError, ValueError):
        logger.debug("Profile artwork unavailable", exc_info=True)

    def label(data: dict) -> bool:
        entry = data.setdefault("profile", {}).setdefault("info_cache", {}).setdefault("Default", {})
        fields = dict(name=name, shortcut_name=name, is_using_default_name=False, is_using_default_avatar=False)
        if all(entry.get(k) == v for k, v in fields.items()):
            return False
        entry.update(fields)
        return True

    def tint(data: dict) -> bool:
        installed = data.get("extensions", {}).get("theme", {})
        theme = data.setdefault("browser", {}).setdefault("theme", {})
        auto = data.setdefault("autogenerated", {}).setdefault("theme", {})
        if (installed.get("id") or installed.get("pack") or installed.get("system_theme")
                or auto.get("color") or any(theme.get(k) for k in (
                    "id", "user_color", "user_color2", "color_variant", "color_variant2",
                    "follows_system_colors", "is_grayscale2",
                ))):
            return False
        # Signed opaque SkColor. Chromium 159 uses the versioned Refresh prefs.
        color = int(badge_color(number)[1:], 16) - (1 << 24)
        theme.update(color_variant=1, color_variant2=1, user_color2=color)
        auto["color"] = color
        return True

    _merge_json(root / "Local State", label)
    _merge_json(root / "Default" / "Preferences", tint)


def is_workbench(url: str) -> bool:
    return url.startswith("file:") and url.partition("?")[0].partition("#")[0].endswith("/fp_workbench.html")


def _safe_link(url: str) -> str:
    """Startup keeps the exact URL; never persist credentials or signed parameters here."""
    try:
        parts = urlsplit(url)
        if (parts.scheme not in ("http", "https") or not parts.hostname
                or parts.username is not None or "\\" in url or any(ord(c) < 32 for c in url)):
            return ""
        # Preserve common mailbox anchors without carrying OAuth fragments onto disk.
        anchor = parts.fragment if parts.fragment in ("inbox", "starred", "sent", "drafts") else ""
        return parts._replace(query="", fragment=anchor).geturl()
    except ValueError:
        return ""


def _proxy_label(proxy: str | None, node: str | None, profile: BrowserProfile) -> str:
    if node:
        return f"Clash · {node}"
    if not proxy:
        return "直连"
    try:
        parsed = urlsplit(proxy if "://" in proxy else "http://" + proxy)
        host = parsed.hostname
        if not host or not parsed.port:
            return "代理"
        mode = "动态代理" if profile.dynamic_proxy_url else "代理池" if profile.proxy_id else parsed.scheme.upper()
        return f"{mode} · {'[' + host + ']' if ':' in host else host}:{parsed.port}"
    except ValueError:
        return "代理"


_STYLE = """
:root {
  color-scheme:light; --canvas:light-dark(#EDF2FA,#0F131A); --card:light-dark(#FFFFFF,#171C26);
  --text:light-dark(#17243C,#EDF3FF); --muted:light-dark(#5B6B84,#AAB8CF);
  --line:light-dark(#E6ECF5,#2A3445); --soft:light-dark(#F6F8FC,#202836);
  --blue:light-dark(#1858D7,#93B9FF); --tint:light-dark(#ECF3FF,#203456);
  --green:light-dark(#097551,#66DEB5); --ready:light-dark(#E8F9F2,#153A33);
}
@media (prefers-color-scheme: dark) { :root { color-scheme:dark } }
:root[data-theme="light"] { color-scheme:light }
:root[data-theme="dark"] { color-scheme:dark }
* { box-sizing:border-box }
body { margin:0; background:var(--canvas); color:var(--text); font:14px/1.55 "Segoe UI","Microsoft YaHei",sans-serif;
  font-variant-numeric:tabular-nums; overflow-wrap:anywhere }
main { max-width:1120px; padding:clamp(22px,5vh,56px) clamp(14px,3vw,32px); margin:auto }
.brand,header,.chips,.ready,h2,.account,a { display:flex; align-items:center }
.brand { gap:10px; margin:0 4px 16px; color:var(--muted); font-size:13px }
.brand strong { color:var(--text); font-size:17px; letter-spacing:-.4px }
.brand span { border-left:1px solid var(--muted); padding-left:12px; line-height:1 }
svg { width:20px; height:20px; fill:none; stroke:currentColor; stroke-width:1.8;
  stroke-linecap:round; stroke-linejoin:round; flex:none }
.brand svg { width:24px; height:24px; color:#1E66FF }
header,section { padding:24px 26px; background:var(--card); border:1px solid var(--line);
  border-radius:16px; box-shadow:0 4px 16px #182E5408,0 1px 3px #182E5406; min-width:0 }
header { gap:18px; margin-bottom:20px }
.badge { flex:none; display:grid; place-items:center; min-width:68px; height:68px; padding:0 12px;
  background:var(--accent); color:white; border-radius:16px; font-size:26px; font-weight:700;
  box-shadow:inset 0 -12px 18px #0001,inset 0 2px #FFFFFF38 }
.identity { min-width:0; flex:1 }
h1,h2,dl,dd,p { margin:0 }
h1 { font-size:24px; line-height:1.35 }
.chips { gap:6px; flex-wrap:wrap; margin-top:9px }
.chips span,.ready { background:var(--soft); color:var(--muted); border-radius:6px; padding:3px 9px; font-size:12px }
.chips .group { background:var(--tint); color:var(--blue); font-weight:600 }
.ready { background:var(--ready); color:var(--green); border-radius:99px; gap:6px; padding:6px 12px; font-weight:600 }
.ready svg { width:16px; height:16px }
.grid { display:grid; grid-template-columns:1.15fr 1fr; gap:20px }
h2 { gap:10px; font-size:17px; line-height:1.4; margin-bottom:12px }
h2 svg { color:var(--blue); background:var(--tint); border-radius:9px; padding:6px; width:32px; height:32px }
dl { display:grid; grid-template-columns:max-content minmax(0,1fr) }
dt,dd { padding:8px 0; border-bottom:1px solid var(--line) }
dt { color:var(--muted); padding-right:18px }
dd { text-align:right; font-weight:500 }
dt:last-of-type,dd:last-of-type { border:0 }
code { display:inline-block; max-width:100%; background:var(--soft); border-radius:6px; padding:2px 7px;
  font:13px/1.5 Consolas,ui-monospace,monospace }
.live code { background:var(--tint); color:var(--blue) }
hr { margin:18px 0 22px; border:0; border-top:1px solid var(--line) }
.account,p { background:var(--soft); border:1px solid var(--line); border-radius:12px; padding:14px 16px }
.account { justify-content:space-between; gap:12px; font-weight:600; font-size:15px }
#account { user-select:all; min-width:0 }
button,a { cursor:pointer; font:inherit; font-weight:600; border-radius:9px; border:0 }
button { padding:6px 13px; background:var(--card); border:1px solid var(--line); color:var(--blue);
  font-size:13px; white-space:nowrap }
button:hover { background:var(--tint) }
a { gap:8px; justify-content:center; padding:12px; background:#1E66FF; color:#FFFFFF; text-decoration:none;
  margin-top:16px; box-shadow:0 3px 8px #1E66FF24 }
a:hover { background:#1354DC }
a:focus-visible,button:focus-visible { outline:3px solid var(--blue); outline-offset:3px }
small { display:block; color:var(--muted); font-size:12px; margin-top:10px }
p { white-space:pre-wrap; line-height:1.8; min-height:108px }
@media (max-width:760px) {
  .grid { grid-template-columns:1fr }
  header,section { padding:18px }
  header { flex-wrap:wrap; gap:12px }
  .identity { flex-basis:55% }
  h1 { font-size:20px }
  .badge { min-width:56px; height:56px; font-size:22px; border-radius:13px }
  dt { padding-right:10px; font-size:13px }
}
"""
_SCRIPT = """
const theme = new URLSearchParams(location.search).get('theme');
if (theme === 'light' || theme === 'dark') document.documentElement.dataset.theme = theme;
const el = id => document.getElementById(id);
el('locale').textContent = navigator.language;
el('zone').textContent = Intl.DateTimeFormat().resolvedOptions().timeZone;
el('screen').textContent = screen.width + ' × ' + screen.height;
const copy = el('copy');
if (copy) copy.onclick = async () => {
  try { await navigator.clipboard.writeText(el('account').textContent); copy.textContent = '已复制'; }
  catch { copy.textContent = '请手动复制'; }
};
const gl = document.createElement('canvas').getContext('webgl');
if (gl) {
  const ext = gl.getExtension('WEBGL_debug_renderer_info');
  if (ext) el('gpu').textContent = gl.getParameter(ext.UNMASKED_RENDERER_WEBGL);
  gl.getExtension('WEBGL_lose_context')?.loseContext();
}
"""


def write_workbench(
    root: Path, profile: BrowserProfile, urls: list[str], *, group_name: str | None = None,
    proxy: str | None = None, node: str | None = None, webrtc_ip: str | None = None,
    timezone: str | None = None, locale: str | None = None, kernel: str | None = None,
) -> str:
    number = max(1, profile.seq_no)
    color = badge_color(number)
    secrets = [profile.account_pass, profile.totp_secret, profile.dynamic_proxy_url]
    for address in (profile.proxy, proxy):
        if address:
            with suppress(ValueError):
                password = urlsplit(address if "://" in address else "//" + address).password
                if password:
                    secrets.extend((password, unquote(password)))

    def display(value: Any) -> str:
        text = str(value or "—")
        for secret in secrets:
            if secret:
                text = text.replace(secret, "•••")
        text = re.sub(r"(?i)(?:https?|socks5h?)://[^\s<>\"']+",
                      lambda m: _safe_link(m[0]) or "[链接已隐藏]", text)
        text = re.sub(r"""(?i)(?:\bbearer\s+|(?:token|password|secret|api[_ -]?key|密码)["']?\s*[:=：]\s*)[^\s,;]+""",
                      "•••", text)
        return escape(text)

    target = next((link for u in urls if (link := _safe_link(u))
                   and not any(s and s in unquote(link) for s in secrets)), "")
    launch = ""
    if target:
        launch = (
            f'<a href="{escape(target)}" target="_blank" rel="noreferrer noopener">打开目标网站 / 收件箱'
            '<svg viewBox="0 0 24 24" aria-hidden="true"><path d="M6 18 18 6M6 6h12v12"/></svg></a>'
        )
        if target not in urls:
            launch += "<small>为保护隐私，此快捷入口不含网址参数。完整链接请使用启动标签页。</small>"
    name = display(profile.name)
    account = display(profile.account_user)
    title = f"[#{number}] {name}" + (f" ({account})" if profile.account_user else "")
    size = 71 if number < 10 else 56 if number < 100 else max(14, 135 // len(str(number)))
    svg = (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">'
           f'<rect width="100" height="100" rx="24" fill="{color}"/>'
           f'<text x="50" y="51" dominant-baseline="central" fill="white" text-anchor="middle" '
           f'font-family="Segoe UI, sans-serif" font-weight="bold" font-size="{size}">{number}</text></svg>')
    rows = (
        ("网络", _proxy_label(proxy or profile.proxy, node or profile.clash_node, profile)),
        ("WebRTC / 出口 IP", webrtc_ip), ("时区", timezone), ("语言", locale),
        ("平台", profile.platform), ("内核", kernel or profile.kernel_id),
    )
    details = "".join(
        f"<dt>{k}</dt><dd><code>{display(v)}</code></dd>" if k == "WebRTC / 出口 IP"
        else f"<dt>{k}</dt><dd>{display(v)}</dd>" for k, v in rows
    )
    copy = '<button type="button" id="copy" aria-live="polite">复制</button>' if profile.account_user else ""
    group = display(group_name or profile.group_id)
    tags = "".join(f"<span>{display(tag)}</span>" for tag in profile.tags)
    page = f"""<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; img-src data:; style-src 'unsafe-inline'; script-src 'unsafe-inline'">
<meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="x-dns-prefetch-control" content="off">
<title>{title}</title><link rel="icon" href="data:image/svg+xml,{quote(svg, safe='')}">
<style>:root{{--accent:{color}}}{_STYLE}</style></head><body><main>
<div class="brand"><svg viewBox="0 0 24 24" aria-hidden="true"><rect x="3" y="3" width="18" height="14" rx="3"/>
<path d="M3 8h18M7 5.5h.1M10 5.5h.1M8 21h8m-4-4v4"/></svg><strong>FPBrowser</strong><span>环境工作台</span></div>
<header>
  <div class="badge">#{number}</div>
  <div class="identity"><h1>{name}</h1><div class="chips"><span class="group">{group}</span>{tags}</div></div>
  <div class="ready"><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/>
    <path d="m8 12 3 3 5-6"/></svg>环境就绪 · 独立指纹隔离</div>
</header>
<div class="grid">
  <section>
    <h2><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="12" r="9"/>
      <path d="M3 12h18M12 3c-6 5-6 13 0 18 6-5 6-13 0-18Z"/></svg>网络与内核配置</h2>
    <dl>{details}</dl><hr>
    <h2><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M2 12h5l3-8 4 16 3-8h5"/></svg>浏览器实时检测</h2>
    <dl class="live"><dt>时区</dt><dd id="zone">—</dd><dt>语言</dt><dd id="locale">—</dd>
      <dt>屏幕</dt><dd id="screen">—</dd><dt>WebGL</dt><dd><code id="gpu">不可用</code></dd></dl>
  </section>
  <section>
    <h2><svg viewBox="0 0 24 24" aria-hidden="true"><circle cx="12" cy="8" r="4"/>
      <path d="M4 21v-2a6 6 0 0 1 6-5h4a6 6 0 0 1 6 5v2"/></svg>账号信息与快捷直达</h2>
    <div class="account"><span id="account">{account}</span>{copy}</div>
    {launch}<hr>
    <h2><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M5 3h14v13l-5 5H5zM14 21v-5h5M9 8h6m-6 4h4"/></svg>环境备注</h2>
    <p>{display(profile.notes)}</p>
  </section>
</div>
</main><script>{_SCRIPT}</script></body></html>"""
    path = root / "fp_workbench.html"
    _atomic_write(path, page.encode())
    return path.absolute().as_uri()


# SHGetPropertyStoreForWindow: keep the GUID and PROPVARIANT ABI pointer-width safe.
_GUID = ctypes.c_ubyte * 16
_APP_MODEL = _GUID.from_buffer_copy(UUID("9F4C2855-9F79-4B39-A8D0-E1D42DE1D5F3").bytes_le)
_STORE_IID = _GUID.from_buffer_copy(UUID("886D8EEB-8CF2-4446-8D02-CDBA1DBDCF99").bytes_le)


class _PropertyKey(ctypes.Structure):
    _fields_ = [("fmtid", _GUID), ("pid", ctypes.c_uint32)]


class _PropVariant(ctypes.Structure):
    _fields_ = [("vt", ctypes.c_ushort), ("reserved", ctypes.c_ushort * 3),
                ("value", ctypes.c_void_p), ("padding", ctypes.c_void_p)]


class _FlashInfo(ctypes.Structure):
    _fields_ = [("cbSize", ctypes.c_uint), ("hwnd", ctypes.c_void_p), ("flags", ctypes.c_uint),
                ("count", ctypes.c_uint), ("timeout", ctypes.c_uint)]


@contextmanager
def _property_store(hwnd: int):
    ole = ctypes.windll.ole32
    result = ole.CoInitializeEx(None, 0)
    if result < 0 and result != -2147417850:  # RPC_E_CHANGED_MODE: already initialized as STA
        raise OSError(result, "CoInitializeEx")
    store = ctypes.c_void_p()
    try:
        hr = ctypes.windll.shell32.SHGetPropertyStoreForWindow(
            ctypes.c_void_p(hwnd), ctypes.byref(_STORE_IID), ctypes.byref(store),
        )
        if hr < 0 or not store:
            raise OSError(hr, "SHGetPropertyStoreForWindow")
        table = ctypes.cast(store, ctypes.POINTER(ctypes.POINTER(ctypes.c_void_p))).contents
        try:
            yield store, table
        finally:
            ctypes.WINFUNCTYPE(ctypes.c_ulong, ctypes.c_void_p)(table[2])(store)  # IUnknown::Release
    finally:
        if result >= 0:
            ole.CoUninitialize()


def _set_properties(hwnd: int, app_id: str | None, label: str | None) -> None:
    with _property_store(hwnd) as (store, table):
        set_value = ctypes.WINFUNCTYPE(ctypes.c_long, ctypes.c_void_p, ctypes.POINTER(_PropertyKey),
                                      ctypes.POINTER(_PropVariant))(table[6])
        # Set relaunch metadata before the AppID. The window store applies immediately.
        for pid, text in ((4, label), (5, app_id)):
            key = _PropertyKey(_APP_MODEL, pid)
            value = _PropVariant()  # VT_EMPTY removes the property before graceful close.
            if text is not None:
                buf = ctypes.create_unicode_buffer(text)
                value.vt, value.value = 31, ctypes.addressof(buf)  # VT_LPWSTR, borrowed until SetValue returns
            hr = set_value(store, ctypes.byref(key), ctypes.byref(value))
            if hr < 0:
                raise OSError(hr, "IPropertyStore.SetValue")


@cache
def _user32():
    from ctypes import wintypes as w

    # Private DLL wrapper: do not mutate other modules' ctypes signatures.
    api = ctypes.WinDLL("user32", use_last_error=True)
    api.GetWindowThreadProcessId.argtypes = [w.HWND, ctypes.POINTER(w.DWORD)]
    api.LoadImageW.argtypes = [w.HINSTANCE, w.LPCWSTR, w.UINT, ctypes.c_int, ctypes.c_int, w.UINT]
    api.LoadImageW.restype = w.HICON
    api.DestroyIcon.argtypes = [w.HICON]
    api.SendMessageTimeoutW.argtypes = [w.HWND, w.UINT, w.WPARAM, w.LPARAM, w.UINT, w.UINT,
                                        ctypes.POINTER(ctypes.c_size_t)]
    api.SendMessageTimeoutW.restype = w.LPARAM
    api.ShowWindowAsync.argtypes = [w.HWND, ctypes.c_int]
    api.SetWindowPos.argtypes = [w.HWND, w.HWND, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_int, w.UINT]
    api.GetWindowLongW.argtypes = [w.HWND, ctypes.c_int]
    api.IsIconic.argtypes = api.SetForegroundWindow.argtypes = [w.HWND]
    api.GetForegroundWindow.restype = w.HWND
    api.FlashWindowEx.argtypes = [ctypes.POINTER(_FlashInfo)]
    return api


def _focus_window(api, hwnd: int) -> bool:
    restored = False
    if api.IsIconic(hwnd):
        restored = bool(api.ShowWindowAsync(hwnd, 9))  # SW_RESTORE, never wait on a hung renderer.
    raised = bool(api.GetWindowLongW(hwnd, -20) & 8)  # Preserve an existing WS_EX_TOPMOST.
    if not raised:
        flags = 0x4000 | 0x03  # ASYNCWINDOWPOS | NOMOVE | NOSIZE
        try:
            raised = bool(api.SetWindowPos(hwnd, -1, 0, 0, 0, 0, flags))
        finally:
            api.SetWindowPos(hwnd, -2, 0, 0, 0, 0, flags)
    foreground = api.SetForegroundWindow(hwnd) or api.GetForegroundWindow() == hwnd
    flash = _FlashInfo(ctypes.sizeof(_FlashInfo), hwnd, 3, 2, 0)
    api.FlashWindowEx(ctypes.byref(flash))
    return bool(foreground or raised or restored)


class WindowIdentity:
    """One pair of owned HICONs shared by a single browser generation's HWNDs."""

    def __init__(self, pid: int, profile: BrowserProfile, root: Path, *, separate: bool):
        self.pid = pid
        self.icon = root / "fp_badge.ico"
        self.app_id = f"FPBrowser.Profile.{profile.seq_no}.{profile.id}"
        self.label = f"#{profile.seq_no} {profile.name}"
        self.separate = separate
        self.handles: dict[int, int] = {}
        self._branded: dict[int, bool] = {}
        self._lock = threading.Lock()  # Cancelling asyncio.to_thread doesn't cancel the worker.
        self._closed = False
        self._api = _user32()

    def _send_icon(self, hwnd: int, kind: int, handle: int) -> bool:
        result = ctypes.c_size_t()
        return bool(self._api.SendMessageTimeoutW(
            hwnd, 0x0080, kind, handle, 0x0002, 150, ctypes.byref(result),  # WM_SETICON, SMTO_ABORTIFHUNG
        ))

    def _brand(self, hwnd: int) -> bool:
        complete = True
        try:
            _set_properties(hwnd, self.app_id, self.label)
        except OSError:
            complete = False
            logger.debug("Shell window properties unavailable", exc_info=True)
        self._load_icons()
        for kind, handle in self.handles.items():
            if not window_layout._still_owned(self._api, hwnd, self.pid):
                return False
            if not self._send_icon(hwnd, kind, handle):
                complete = False
        return complete and len(self.handles) == 2

    def _load_icons(self) -> None:
        for kind, size in ((1, 48), (0, 24)):
            if kind not in self.handles:
                handle = self._api.LoadImageW(None, str(self.icon), 1, size, size, 0x10)
                if handle:
                    self.handles[kind] = handle

    def refresh(self, *, focus: bool = False) -> int:
        with self._lock:
            if self._closed:
                return 0
            # Layout already uses browser_window_threads + birth-checked owns_browser_windows,
            # excludes owner/tool windows and filters visible Chrome_WidgetWin_ frames.
            windows = window_layout._find_windows_for_pids([self.pid])
            count = 0
            for hwnd, pid in windows:
                if pid != self.pid or not window_layout._still_owned(self._api, hwnd, self.pid):
                    continue
                if self.separate and (focus or not self._branded.get(hwnd)):
                    self._branded[hwnd] = self._brand(hwnd)
                if focus and window_layout._still_owned(self._api, hwnd, self.pid):
                    count += _focus_window(self._api, hwnd)
            return count

    def close(self) -> None:
        with self._lock:
            self._closed = True
            try:
                for hwnd in self._branded:
                    if window_layout._still_owned(self._api, hwnd, self.pid):
                        with suppress(OSError):
                            _set_properties(hwnd, None, None)
                        for kind in self.handles:
                            self._send_icon(hwnd, kind, 0)
            finally:
                for handle in self.handles.values():
                    self._api.DestroyIcon(handle)
                self.handles.clear()
                self._branded.clear()
