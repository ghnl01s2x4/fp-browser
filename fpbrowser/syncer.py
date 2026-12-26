"""Cross-DPI Master-Slave Window Synchronizer over raw CDP WebSockets.

Captures pointer, scroll, keyboard, IME composition, blur, and optional
navigation events from a master browser profile's active page target using an
isolated CDP world (`Runtime.addBinding` + `Page.addScriptToEvaluateOnNewDocument`
+ immediate `Runtime.evaluate`), and concurrently replays them across slave
profiles via native CDP `Input.dispatchMouseEvent`, `Input.dispatchKeyEvent`,
`Input.insertText`, and `Page.navigate`.

Because coordinates are transmitted in viewport-normalized ratios
(`rx = clientX / innerWidth`, `ry = clientY / innerHeight`) and mapped back to
each slave's CSS viewport pixels, replay produces `isTrusted === true` events
and is immune to multi-monitor DPI scaling and window size differences.
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
from collections import deque
from dataclasses import asdict, dataclass, field
from typing import Any, Callable, Protocol, Sequence

import aiohttp
import websockets

logger = logging.getLogger("fpbrowser.syncer")

SYNC_BINDING_NAME = "__fpSyncEmit"
SYNC_WORLD_NAME = "__fp_sync_isolated_world"
MAX_JITTER_MS = 45

# CDP modifier bitmask constants
MOD_ALT = 1
MOD_CTRL = 2
MOD_META = 4
MOD_SHIFT = 8

MOUSE_BUTTON_MAP: dict[int, str] = {
    0: "left",
    1: "middle",
    2: "right",
    3: "back",
    4: "forward",
}

MODIFIER_KEY_TO_BIT: dict[str, int] = {
    "Alt": MOD_ALT,
    "Control": MOD_CTRL,
    "Meta": MOD_META,
    "Shift": MOD_SHIFT,
}

# Comprehensive Windows Virtual Key (VK) mapping for KeyboardEvent.key / code
VK_CODE_MAP: dict[str, int] = {
    "Backspace": 8,
    "Tab": 9,
    "Clear": 12,
    "Enter": 13,
    "Shift": 16,
    "ShiftLeft": 16,
    "ShiftRight": 16,
    "Control": 17,
    "ControlLeft": 17,
    "ControlRight": 17,
    "Alt": 18,
    "AltLeft": 18,
    "AltRight": 18,
    "Pause": 19,
    "CapsLock": 20,
    "Escape": 27,
    " ": 32,
    "Space": 32,
    "Spacebar": 32,
    "PageUp": 33,
    "PageDown": 34,
    "End": 35,
    "Home": 36,
    "ArrowLeft": 37,
    "ArrowUp": 38,
    "ArrowRight": 39,
    "ArrowDown": 40,
    "PrintScreen": 44,
    "Insert": 45,
    "Delete": 46,
    "Meta": 91,
    "MetaLeft": 91,
    "MetaRight": 92,
    "ContextMenu": 93,
    "NumLock": 144,
    "ScrollLock": 145,
    "Semicolon": 186,
    ";": 186,
    ":": 186,
    "Equal": 187,
    "=": 187,
    "+": 187,
    "Comma": 188,
    ",": 188,
    "<": 188,
    "Minus": 189,
    "-": 189,
    "_": 189,
    "Period": 190,
    ".": 190,
    ">": 190,
    "Slash": 191,
    "/": 191,
    "?": 191,
    "Backquote": 192,
    "`": 192,
    "~": 192,
    "BracketLeft": 219,
    "[": 219,
    "{": 219,
    "Backslash": 220,
    "\\": 220,
    "|": 220,
    "BracketRight": 221,
    "]": 221,
    "}": 221,
    "Quote": 222,
    "'": 222,
    '"': 222,
}
for _i in range(1, 25):
    VK_CODE_MAP[f"F{_i}"] = 111 + _i
for _d in range(10):
    VK_CODE_MAP[str(_d)] = 48 + _d
    VK_CODE_MAP[f"Digit{_d}"] = 48 + _d
    VK_CODE_MAP[f"Numpad{_d}"] = 96 + _d
for _ch_ord in range(ord("A"), ord("Z") + 1):
    _ch = chr(_ch_ord)
    VK_CODE_MAP[_ch] = _ch_ord
    VK_CODE_MAP[_ch.lower()] = _ch_ord
    VK_CODE_MAP[f"Key{_ch}"] = _ch_ord


# JavaScript injected into the master page's isolated world to capture user input.
MASTER_CAPTURE_JS = r"""(() => {
  if (window.__fpSyncInstalled) return 'already_installed';
  window.__fpSyncInstalled = true;

  const emit = (payload) => {
    // A trailing timer must not deliver pre-click movement after the click.
    if (payload.type !== 'mousemove' && pendingMove) flushMove();
    try {
      if (typeof window.__fpSyncEmit === 'function') {
        window.__fpSyncEmit(JSON.stringify(payload));
      }
    } catch (_e) {}
  };

  const getModifiers = (e) => (
    (e.altKey ? 1 : 0) |
    (e.ctrlKey ? 2 : 0) |
    (e.metaKey ? 4 : 0) |
    (e.shiftKey ? 8 : 0)
  );

  const norm = (e) => ({
    rx: Math.min(1, Math.max(0, (e.clientX || 0) / Math.max(1, window.innerWidth))),
    ry: Math.min(1, Math.max(0, (e.clientY || 0) / Math.max(1, window.innerHeight))),
  });

  // Coalesce mousemove to <= 50 Hz (20 ms interval) with trailing flush
  let lastMoveTs = 0;
  let pendingMove = null;
  let moveTimer = null;

  const flushMove = () => {
    if (moveTimer) clearTimeout(moveTimer);
    moveTimer = null;
    if (!pendingMove) return;
    lastMoveTs = Date.now();
    const payload = pendingMove;
    pendingMove = null;
    emit(payload);
  };

  window.addEventListener('mousemove', (e) => {
    const p = norm(e);
    const now = Date.now();
    const payload = {
      type: 'mousemove',
      rx: p.rx,
      ry: p.ry,
      buttons: e.buttons || 0,
      modifiers: getModifiers(e),
      ts: now,
    };
    const elapsed = now - lastMoveTs;
    if (elapsed >= 20) {
      if (moveTimer) {
        clearTimeout(moveTimer);
        moveTimer = null;
      }
      pendingMove = null;
      lastMoveTs = now;
      emit(payload);
    } else {
      pendingMove = payload;
      if (!moveTimer) {
        moveTimer = setTimeout(flushMove, Math.max(1, 20 - elapsed));
      }
    }
  }, true);

  window.addEventListener('mousedown', (e) => {
    const p = norm(e);
    emit({
      type: 'mousedown',
      rx: p.rx,
      ry: p.ry,
      button: e.button,
      buttons: e.buttons || 0,
      clickCount: Math.max(1, e.detail || 1),
      modifiers: getModifiers(e),
      ts: Date.now(),
    });
  }, true);

  window.addEventListener('mouseup', (e) => {
    const p = norm(e);
    emit({
      type: 'mouseup',
      rx: p.rx,
      ry: p.ry,
      button: e.button,
      buttons: e.buttons || 0,
      clickCount: Math.max(1, e.detail || 1),
      modifiers: getModifiers(e),
      ts: Date.now(),
    });
  }, true);

  window.addEventListener('wheel', (e) => {
    const p = norm(e);
    emit({
      type: 'wheel',
      rx: p.rx,
      ry: p.ry,
      deltaX: e.deltaX || 0,
      deltaY: e.deltaY || 0,
      modifiers: getModifiers(e),
      ts: Date.now(),
    });
  }, { capture: true, passive: true });

  window.addEventListener('keydown', (e) => {
    if (e.isComposing || e.key === 'Process' || e.keyCode === 229) return;
    emit({
      type: 'keydown',
      key: e.key || '',
      code: e.code || '',
      keyCode: e.keyCode || e.which || 0,
      modifiers: getModifiers(e),
      repeat: Boolean(e.repeat),
      location: e.location || 0,
      isComposing: false,
      ts: Date.now(),
    });
  }, true);

  window.addEventListener('keyup', (e) => {
    if (e.isComposing || e.key === 'Process' || e.keyCode === 229) return;
    emit({
      type: 'keyup',
      key: e.key || '',
      code: e.code || '',
      keyCode: e.keyCode || e.which || 0,
      modifiers: getModifiers(e),
      location: e.location || 0,
      isComposing: false,
      ts: Date.now(),
    });
  }, true);

  window.addEventListener('compositionend', (e) => {
    if (e.data) {
      emit({
        type: 'ime_text',
        text: String(e.data),
        ts: Date.now(),
      });
    }
  }, true);

  window.addEventListener('blur', () => {
    emit({ type: 'blur', ts: Date.now() });
  }, true);
  window.addEventListener('pagehide', flushMove, true);

  return 'installed';
})();"""


# ---------------------------------------------------------------------------
# Pure Coordinate, Modifier, VK Mapping, and CDP Payload Builders
# ---------------------------------------------------------------------------

def clamp01(value: float) -> float:
    if value < 0.0:
        return 0.0
    if value > 1.0:
        return 1.0
    return float(value)


def normalize_point(
    client_x: float,
    client_y: float,
    viewport_width: float,
    viewport_height: float,
) -> tuple[float, float]:
    """Convert master CSS viewport coordinates to normalized `[0.0, 1.0]` ratios."""
    w = max(1.0, float(viewport_width))
    h = max(1.0, float(viewport_height))
    return clamp01(float(client_x) / w), clamp01(float(client_y) / h)


def denormalize_point(
    rx: float,
    ry: float,
    slave_width: float,
    slave_height: float,
) -> tuple[float, float]:
    """Map normalized ratios `(rx, ry)` to a slave viewport's CSS pixels."""
    w = max(1.0, float(slave_width))
    h = max(1.0, float(slave_height))
    x = round(clamp01(float(rx)) * w, 1)
    y = round(clamp01(float(ry)) * h, 1)
    return x, y


def compute_modifiers(
    *,
    alt: bool = False,
    ctrl: bool = False,
    meta: bool = False,
    shift: bool = False,
) -> int:
    """Compute CDP modifier bitmask (Alt=1, Ctrl=2, Meta=4, Shift=8)."""
    mask = 0
    if alt:
        mask |= MOD_ALT
    if ctrl:
        mask |= MOD_CTRL
    if meta:
        mask |= MOD_META
    if shift:
        mask |= MOD_SHIFT
    return mask


def resolve_vk_code(key: str = "", code: str = "", key_code: int = 0) -> int:
    """Resolve Windows Virtual Key code from explicit keyCode, DOM code, or key."""
    if isinstance(key_code, int) and key_code > 0:
        return key_code
    if code and code in VK_CODE_MAP:
        return VK_CODE_MAP[code]
    if key and key in VK_CODE_MAP:
        return VK_CODE_MAP[key]
    if len(key) == 1:
        upper = key.upper()
        if upper in VK_CODE_MAP:
            return VK_CODE_MAP[upper]
        return ord(upper) & 0xFF
    return 0


def map_mouse_button(button: int | str | None) -> str:
    if isinstance(button, str):
        low = button.strip().lower()
        if low in ("none", "left", "middle", "right", "back", "forward"):
            return low
        return "left"
    if button is None:
        return "none"
    return MOUSE_BUTTON_MAP.get(int(button), "left")


def _is_printable_key(key: str, modifiers: int) -> bool:
    if len(key) != 1:
        return False
    # Ctrl / Alt / Meta shortcuts should not inject literal characters
    if modifiers & (MOD_CTRL | MOD_ALT | MOD_META):
        return False
    return ord(key) >= 32


def build_modifier_reset_commands(held_modifiers: Sequence[str]) -> list[tuple[str, dict[str, Any]]]:
    """Generate `Input.dispatchKeyEvent` keyUp commands for every still-held modifier."""
    cmds: list[tuple[str, dict[str, Any]]] = []
    code_lookup = {
        "Alt": "AltLeft",
        "Control": "ControlLeft",
        "Meta": "MetaLeft",
        "Shift": "ShiftLeft",
    }
    for mod in held_modifiers:
        if mod not in MODIFIER_KEY_TO_BIT:
            continue
        vk = resolve_vk_code(mod, code_lookup[mod])
        cmds.append((
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": mod,
                "code": code_lookup[mod],
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
                "modifiers": 0,
            },
        ))
    return cmds


def build_cdp_commands(
    event: dict[str, Any],
    slave_viewport: tuple[float, float],
    *,
    held_modifiers: Sequence[str] = (),
) -> list[tuple[str, dict[str, Any]]]:
    """Translate a captured master event into CDP `(method, params)` command(s)."""
    etype = str(event.get("type") or "").strip().lower()
    sw, sh = slave_viewport
    modifiers = int(event.get("modifiers") or 0)

    if etype == "click":
        return [
            cmd
            for kind in ("mousedown", "mouseup")
            for cmd in build_cdp_commands({**event, "type": kind}, slave_viewport)
        ]

    if etype in ("mousedown", "mouseup", "mousemove"):
        x, y = denormalize_point(
            float(event.get("rx", 0.0)),
            float(event.get("ry", 0.0)),
            sw,
            sh,
        )
        if etype == "mousemove":
            return [(
                "Input.dispatchMouseEvent",
                {
                    "type": "mouseMoved",
                    "x": x,
                    "y": y,
                    "button": "none",
                    "buttons": int(event.get("buttons") or 0),
                    "modifiers": modifiers,
                },
            )]
        cdp_type = "mousePressed" if etype == "mousedown" else "mouseReleased"
        return [(
            "Input.dispatchMouseEvent",
            {
                "type": cdp_type,
                "x": x,
                "y": y,
                "button": map_mouse_button(event.get("button", 0)),
                "buttons": int(event.get("buttons") or 0),
                "clickCount": max(1, int(event.get("clickCount") or 1)),
                "modifiers": modifiers,
            },
        )]

    if etype == "wheel":
        x, y = denormalize_point(
            float(event.get("rx", 0.5)),
            float(event.get("ry", 0.5)),
            sw,
            sh,
        )
        return [(
            "Input.dispatchMouseEvent",
            {
                "type": "mouseWheel",
                "x": x,
                "y": y,
                "deltaX": float(event.get("deltaX") or 0.0),
                "deltaY": float(event.get("deltaY") or 0.0),
                "modifiers": modifiers,
            },
        )]

    if etype in ("keydown", "keyup"):
        if bool(event.get("isComposing")):
            return []
        key = str(event.get("key") or "")
        code = str(event.get("code") or "")
        raw_vk = int(event.get("windowsVirtualKeyCode") or event.get("keyCode") or 0)
        if key == "Process" or raw_vk == 229:
            return []
        vk = resolve_vk_code(key=key, code=code, key_code=raw_vk)
        if etype == "keydown":
            printable = _is_printable_key(key, modifiers)
            params: dict[str, Any] = {
                "type": "keyDown" if printable else "rawKeyDown",
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
                "modifiers": modifiers,
                "autoRepeat": bool(event.get("repeat", False)),
                "location": int(event.get("location") or 0),
            }
            if printable:
                params["text"] = key
                params["unmodifiedText"] = key
            return [("Input.dispatchKeyEvent", params)]
        return [(
            "Input.dispatchKeyEvent",
            {
                "type": "keyUp",
                "key": key,
                "code": code,
                "windowsVirtualKeyCode": vk,
                "nativeVirtualKeyCode": vk,
                "modifiers": modifiers,
                "location": int(event.get("location") or 0),
            },
        )]

    if etype in ("ime_text", "input", "change", "char"):
        # Only replay explicit text deltas, never append the whole field value.
        text = str(event.get("text") or event.get("data") or "")
        if not text:
            return []
        return [("Input.insertText", {"text": text})]

    if etype == "blur":
        return build_modifier_reset_commands(held_modifiers)

    if etype == "navigate":
        url = str(event.get("url") or "").strip()
        if not url:
            return []
        return [("Page.navigate", {"url": url})]

    return []


# ---------------------------------------------------------------------------
# CDP Session Abstraction & Raw WebSocket Implementation
# ---------------------------------------------------------------------------

class CDPSession(Protocol):
    """Minimal async CDP target session interface (mockable in unit tests)."""

    @property
    def connected(self) -> bool: ...

    async def connect(self) -> None: ...

    async def close(self) -> None: ...

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]: ...

    def on_event(self, method: str, handler: Callable[[dict[str, Any]], Any]) -> None: ...


async def discover_active_page_ws(cdp_http_url: str, *, timeout: float = 5.0) -> str:
    """Query `<cdp_url>/json/list` and return the active `type == "page"` WS URL."""
    base = cdp_http_url.rstrip("/")
    async with aiohttp.ClientSession(
        trust_env=False,
        timeout=aiohttp.ClientTimeout(total=timeout),
    ) as session:
        async with session.get(f"{base}/json/list") as resp:
            if resp.status != 200:
                raise RuntimeError(f"CDP /json/list returned HTTP {resp.status} for {base}")
            targets = await resp.json()

    if not isinstance(targets, list):
        raise RuntimeError(f"Unexpected /json/list payload from {base}")

    pages = [
        t for t in targets
        if isinstance(t, dict) and t.get("type") == "page" and t.get("webSocketDebuggerUrl")
    ]
    if not pages:
        raise RuntimeError(f"No attachable page targets found at {base}")

    # Prefer normal web pages over devtools / extension / chrome internal pages
    for t in pages:
        url = str(t.get("url") or "")
        if url.startswith(("http://", "https://", "file://")):
            return str(t["webSocketDebuggerUrl"])
    for t in pages:
        url = str(t.get("url") or "")
        if not url.startswith(("devtools://", "chrome-extension://")):
            return str(t["webSocketDebuggerUrl"])
    return str(pages[0]["webSocketDebuggerUrl"])


class WebSocketCDPSession:
    """Raw asyncio CDP client built directly on `websockets`."""

    def __init__(self, ws_url: str, *, command_timeout: float = 10.0):
        self._ws_url = ws_url
        self._command_timeout = command_timeout
        self._ws: Any = None
        self._recv_task: asyncio.Task[None] | None = None
        self._next_id = 1
        self._pending: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._handlers: dict[str, list[Callable[[dict[str, Any]], Any]]] = {}
        self._closed = False

    @property
    def connected(self) -> bool:
        return self._ws is not None and not self._closed

    def on_event(self, method: str, handler: Callable[[dict[str, Any]], Any]) -> None:
        self._handlers.setdefault(method, []).append(handler)

    async def connect(self) -> None:
        if self._ws is not None:
            return
        self._closed = False
        self._ws = await websockets.connect(
            self._ws_url,
            max_size=None,
            ping_interval=20,
            ping_timeout=20,
        )
        self._recv_task = asyncio.create_task(self._recv_loop())

    async def _recv_loop(self) -> None:
        ws = self._ws
        try:
            async for raw in ws:
                if not isinstance(raw, str):
                    continue
                try:
                    msg = json.loads(raw)
                except json.JSONDecodeError:
                    continue
                if "id" in msg:
                    fut = self._pending.pop(int(msg["id"]), None)
                    if fut and not fut.done():
                        if "error" in msg:
                            err = msg["error"]
                            fut.set_exception(
                                RuntimeError(f"CDP error {err.get('code')}: {err.get('message')}")
                            )
                        else:
                            fut.set_result(msg.get("result") or {})
                elif "method" in msg:
                    method = str(msg["method"])
                    params = msg.get("params") or {}
                    for cb in list(self._handlers.get(method, ())):
                        try:
                            res = cb(params)
                            if asyncio.iscoroutine(res):
                                asyncio.create_task(res)
                        except Exception:
                            logger.debug("CDP event handler error on %s", method, exc_info=True)
        except asyncio.CancelledError:
            pass
        except Exception as exc:
            logger.debug("CDP websocket loop ended for %s: %s", self._ws_url, exc)
        finally:
            self._closed = True
            for fut in list(self._pending.values()):
                if not fut.done():
                    fut.set_exception(ConnectionError("CDP WebSocket closed"))
            self._pending.clear()

    async def send(self, method: str, params: dict[str, Any] | None = None) -> dict[str, Any]:
        if not self.connected or self._ws is None:
            raise ConnectionError("CDP session is not connected")
        cmd_id = self._next_id
        self._next_id += 1
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending[cmd_id] = fut
        payload: dict[str, Any] = {"id": cmd_id, "method": method}
        if params is not None:
            payload["params"] = params
        try:
            await self._ws.send(json.dumps(payload, separators=(",", ":")))
            return await asyncio.wait_for(fut, timeout=self._command_timeout)
        finally:
            self._pending.pop(cmd_id, None)
            if not fut.done():
                fut.cancel()
            elif not fut.cancelled():
                # The receiver may have failed while send() was still awaiting I/O.
                fut.exception()

    async def close(self) -> None:
        self._closed = True
        if self._recv_task is not None:
            self._recv_task.cancel()
            try:
                await self._recv_task
            except BaseException:
                pass
            self._recv_task = None
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:
                pass
            self._ws = None
        for fut in list(self._pending.values()):
            if not fut.done():
                fut.cancel()
        self._pending.clear()


# ---------------------------------------------------------------------------
# Master-Slave Window Synchronizer
# ---------------------------------------------------------------------------

@dataclass
class SyncOptions:
    jitter_ms: int = 0
    sync_mouse_move: bool = True
    sync_scroll: bool = True
    sync_keyboard: bool = True
    sync_navigation: bool = False
    stale_mousemove_ms: int = 120

    def __post_init__(self) -> None:
        self.jitter_ms = max(0, min(MAX_JITTER_MS, int(self.jitter_ms)))
        self.sync_mouse_move = bool(self.sync_mouse_move)
        self.sync_scroll = bool(self.sync_scroll)
        self.sync_keyboard = bool(self.sync_keyboard)
        self.sync_navigation = bool(self.sync_navigation)
        self.stale_mousemove_ms = max(20, int(self.stale_mousemove_ms))


_CONTINUOUS = ("mousemove", "wheel")
_EVENT_ALIASES = {
    "mousemoved": "mousemove", "mousepressed": "mousedown", "mousereleased": "mouseup",
    "mousewheel": "wheel", "scroll": "wheel",
}


@dataclass(slots=True)
class _Replay:
    event: dict[str, Any]
    # Only explicit dispatch_event callers wait for discrete acknowledgements.
    done: asyncio.Future[tuple[int, int]] | None = None


@dataclass
class _SlaveHandle:
    profile_id: str
    session: CDPSession
    viewport: tuple[float, float] = (1280.0, 800.0)
    last_viewport_refresh: float = 0.0
    events_dispatched: int = 0
    events_dropped: int = 0
    events_coalesced: int = 0
    last_error: str | None = None
    held_modifiers: set[str] = field(default_factory=set)
    queue: deque[_Replay] = field(default_factory=deque)
    worker: asyncio.Task[None] | None = None


SessionFactory = Callable[[str], Any]  # async (profile_id) -> CDPSession


class WindowSyncer:
    """Coordinates real-time Master -> N Slaves CDP input synchronization."""

    def __init__(
        self,
        manager: Any,
        *,
        session_factory: SessionFactory | None = None,
    ):
        self._manager = manager
        self._session_factory = session_factory or self._default_session_factory
        self._lock = asyncio.Lock()

        self._running = False
        self._paused = False
        self._master_id: str | None = None
        self._master_session: CDPSession | None = None
        self._slaves: dict[str, _SlaveHandle] = {}
        self._options = SyncOptions()

        self._events_coalesced = 0
        self._events_received = 0
        self._events_dispatched = 0
        self._events_dropped = 0
        self._started_at: float | None = None
        self._recent_errors: list[dict[str, Any]] = []
        self._pending_tasks: set[asyncio.Task[Any]] = set()
        self._last_nav_url: str | None = None

    async def _default_session_factory(self, profile_id: str) -> WebSocketCDPSession:
        rb = self._manager.get_running(profile_id)
        if rb is None:
            raise ValueError(f"Profile {profile_id!r} is not running")
        ws_url = await discover_active_page_ws(rb.cdp_url)
        sess = WebSocketCDPSession(ws_url)
        await sess.connect()
        return sess

    async def _query_viewport(self, session: CDPSession) -> tuple[float, float]:
        try:
            res = await session.send(
                "Runtime.evaluate",
                {
                    "expression": "({w: window.innerWidth, h: window.innerHeight})",
                    "returnByValue": True,
                },
            )
            val = (res.get("result") or {}).get("value")
            if isinstance(val, dict):
                w = float(val.get("w") or 0)
                h = float(val.get("h") or 0)
                if w > 0 and h > 0 and math.isfinite(w) and math.isfinite(h):
                    return (w, h)
        except Exception as exc:
            logger.debug("Failed querying viewport size: %s", exc)
        # A minimized tab or destroyed context has no usable pointer target.
        return (0.0, 0.0)

    async def _setup_master(self, session: CDPSession) -> None:
        await session.send("Page.enable")
        await session.send("Runtime.enable")

        # Bind emission callback into isolated world so host page JS never sees it
        try:
            await session.send(
                "Runtime.addBinding",
                {"name": SYNC_BINDING_NAME, "executionContextName": SYNC_WORLD_NAME},
            )
        except Exception:
            await session.send("Runtime.addBinding", {"name": SYNC_BINDING_NAME})

        # Persist across navigations in the isolated world
        try:
            await session.send(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": MASTER_CAPTURE_JS, "worldName": SYNC_WORLD_NAME},
            )
        except Exception:
            await session.send(
                "Page.addScriptToEvaluateOnNewDocument",
                {"source": MASTER_CAPTURE_JS},
            )

        # Immediately inject into the currently loaded document (no page refresh required)
        injected = False
        try:
            tree = await session.send("Page.getFrameTree")
            frame_id = ((tree.get("frameTree") or {}).get("frame") or {}).get("id")
            if frame_id:
                world = await session.send(
                    "Page.createIsolatedWorld",
                    {
                        "frameId": frame_id,
                        "worldName": SYNC_WORLD_NAME,
                        "grantUniveralAccess": False,
                    },
                )
                ctx_id = world.get("executionContextId")
                if ctx_id is not None:
                    await session.send(
                        "Runtime.evaluate",
                        {"expression": MASTER_CAPTURE_JS, "contextId": ctx_id},
                    )
                    injected = True
        except Exception:
            injected = False

        if not injected:
            await session.send("Runtime.evaluate", {"expression": MASTER_CAPTURE_JS})

        session.on_event("Runtime.bindingCalled", self._on_binding_called)
        session.on_event("Page.frameNavigated", self._on_frame_navigated)

    async def _setup_slave(self, profile_id: str, session: CDPSession) -> _SlaveHandle:
        await session.send("Emulation.setFocusEmulationEnabled", {"enabled": True})
        handle = _SlaveHandle(profile_id=profile_id, session=session)

        def invalidate(params: dict) -> None:
            if not (params.get("frame") or {}).get("parentId"):
                handle.last_viewport_refresh = 0.0

        if hasattr(session, "on_event"):
            session.on_event("Page.frameNavigated", invalidate)
            session.on_event("Page.frameResized", invalidate)
            await session.send("Page.enable")
        handle.last_viewport_refresh = time.monotonic()
        handle.viewport = await self._query_viewport(session)
        return handle

    def _watch_disconnect(self, pid: str, session: CDPSession) -> None:
        """A page can disappear even though the owning browser is still alive."""
        if not isinstance(session, WebSocketCDPSession) or session._recv_task is None:
            return

        def ended(_task: asyncio.Task) -> None:
            if self._running:
                task = asyncio.create_task(self.detach_profile(pid, expected_session=session))
                self._pending_tasks.add(task)
                task.add_done_callback(self._pending_tasks.discard)

        session._recv_task.add_done_callback(ended)

    async def start(
        self,
        master_id: str,
        slave_ids: Sequence[str],
        *,
        jitter_ms: int = 0,
        sync_mouse_move: bool = True,
        sync_scroll: bool = True,
        sync_keyboard: bool = True,
        sync_navigation: bool = False,
        stale_mousemove_ms: int = 120,
    ) -> dict[str, Any]:
        """Attach to master & slave profiles and begin real-time synchronization."""
        master_clean = str(master_id or "").strip()
        if not master_clean:
            raise ValueError("master_id is required")

        unique_slaves: list[str] = []
        seen: set[str] = {master_clean}
        for sid in slave_ids:
            s = str(sid or "").strip()
            if s and s not in seen:
                seen.add(s)
                unique_slaves.append(s)

        if not unique_slaves:
            raise ValueError("At least one slave profile distinct from master_id is required")

        opts = SyncOptions(
            jitter_ms=jitter_ms,
            sync_mouse_move=sync_mouse_move,
            sync_scroll=sync_scroll,
            sync_keyboard=sync_keyboard,
            sync_navigation=sync_navigation,
            stale_mousemove_ms=stale_mousemove_ms,
        )

        async with self._lock:
            if self._running:
                await self._stop_unlocked()

            master_sess: CDPSession | None = None
            slave_handles: dict[str, _SlaveHandle] = {}
            opening: dict[str, CDPSession] = {}
            try:
                master_sess = await self._session_factory(master_clean)
                if not master_sess.connected:
                    await master_sess.connect()
                await self._setup_master(master_sess)

                async def _connect_one(sid: str) -> _SlaveHandle:
                    sess = await self._session_factory(sid)
                    opening[sid] = sess
                    if not sess.connected:
                        await sess.connect()
                    handle = await self._setup_slave(sid, sess)
                    if not sess.connected:
                        raise ConnectionError("Follower closed during setup")
                    return handle

                results = await asyncio.gather(
                    *(_connect_one(sid) for sid in unique_slaves),
                    return_exceptions=True,
                )
                errors: list[dict[str, Any]] = []
                for sid, res in zip(unique_slaves, results):
                    if isinstance(res, BaseException):
                        errors.append({"profile_id": sid, "error": str(res)})
                        if sid in opening:
                            await asyncio.gather(opening[sid].close(), return_exceptions=True)
                            opening.pop(sid)
                    else:
                        slave_handles[sid] = res

                if not slave_handles:
                    err_summary = "; ".join(f"{e['profile_id']}: {e['error']}" for e in errors)
                    raise RuntimeError(f"Failed connecting to all slave profiles: {err_summary}")

                self._master_id = master_clean
                self._master_session = master_sess
                self._slaves = slave_handles
                self._options = opts
                self._running = True
                self._paused = False
                self._events_coalesced = 0
                self._events_received = 0
                self._events_dispatched = 0
                self._events_dropped = 0
                self._started_at = time.time()
                self._recent_errors = errors[-20:]
                self._last_nav_url = None
                self._watch_disconnect(master_clean, master_sess)
                for sid, handle in slave_handles.items():
                    self._watch_disconnect(sid, handle.session)
                return self.status()
            except BaseException:
                # Cancellation can interrupt gather before it returns any handles.
                sessions = list(opening.values())
                if master_sess is not None:
                    sessions.append(master_sess)
                await asyncio.gather(*(s.close() for s in sessions), return_exceptions=True)
                raise

    def pause(self) -> dict[str, Any]:
        if not self._running:
            raise ValueError("Window sync is not running")
        self._paused = True
        return self.status()

    def resume(self) -> dict[str, Any]:
        if not self._running:
            raise ValueError("Window sync is not running")
        self._paused = False
        return self.status()

    async def stop(self) -> dict[str, Any]:
        async with self._lock:
            await self._stop_unlocked()
            return self.status()

    async def detach_profile(
        self, profile_id: str, *, expected_session: CDPSession | None = None,
    ) -> dict[str, Any]:
        """Safely detach a stopping profile from an active sync session.

        - If *profile_id* is the master, stops the entire sync session.
        - If *profile_id* is a slave, cleanly closes its CDP session and removes it;
          if no slaves remain, stops the sync session.
        """
        pid = str(profile_id or "").strip()
        if not pid:
            return self.status()
        async with self._lock:
            if not self._running:
                return self.status()
            if expected_session is not None:
                # Ignore a late disconnect from a previous synchronization.
                follower = self._slaves.get(pid)
                current = self._master_session if pid == self._master_id else follower and follower.session
                if current is not expected_session:
                    return self.status()
            if pid == self._master_id:
                await self._stop_unlocked()
                return self.status()
            handle = self._slaves.pop(pid, None)
            if handle is not None:
                await self._close_slave(handle)
                if not self._slaves:
                    await self._stop_unlocked()
            return self.status()

    async def _close_slave(self, handle: _SlaveHandle) -> None:
        if handle.worker is not None:
            handle.worker.cancel()
            await asyncio.gather(handle.worker, return_exceptions=True)
        while handle.queue:
            self._finish(handle, handle.queue.popleft(), 0, 1)
        try:
            if handle.session.connected:
                for method, params in build_modifier_reset_commands(sorted(handle.held_modifiers)):
                    await handle.session.send(method, params)
                await handle.session.send("Emulation.setFocusEmulationEnabled", {"enabled": False})
        except Exception:
            pass
        finally:
            try:
                await handle.session.close()
            except Exception as exc:
                logger.debug("Follower close failed for %s: %s", handle.profile_id, exc)

    async def _stop_unlocked(self) -> None:
        self._running = False
        self._paused = False

        await asyncio.gather(
            *(self._close_slave(h) for h in self._slaves.values()), return_exceptions=True,
        )
        self._slaves.clear()

        if self._master_session is not None:
            try:
                await self._master_session.close()
            except Exception:
                pass
            self._master_session = None

        self._master_id = None
        self._started_at = None

    def status(self) -> dict[str, Any]:
        if not self._running:
            state = "idle"
        elif self._paused:
            state = "paused"
        else:
            state = "running"
        return {
            "running": self._running,
            "paused": self._paused,
            "state": state,
            "master_id": self._master_id,
            "slave_ids": list(self._slaves.keys()),
            "connected_slaves": [
                sid for sid, h in self._slaves.items() if h.session.connected
            ],
            "slaves": {
                sid: {
                    "connected": h.session.connected,
                    "viewport": [h.viewport[0], h.viewport[1]],
                    "events_dispatched": h.events_dispatched,
                    "events_dropped": h.events_dropped,
                    "events_coalesced": h.events_coalesced,
                    "last_error": h.last_error,
                }
                for sid, h in self._slaves.items()
            },
            "options": asdict(self._options),
            "events_received": self._events_received,
            "events_dispatched": self._events_dispatched,
            "events_dropped": self._events_dropped,
            "events_coalesced": self._events_coalesced,
            "started_at": self._started_at,
            "errors": list(self._recent_errors),
        }

    # ------------------------------------------------------------------
    # Event Ingestion & Concurrent Fan-out
    # ------------------------------------------------------------------

    def _on_binding_called(self, params: dict[str, Any]) -> None:
        if params.get("name") != SYNC_BINDING_NAME:
            return
        raw_payload = params.get("payload")
        if not isinstance(raw_payload, str):
            return
        try:
            event = json.loads(raw_payload)
        except json.JSONDecodeError:
            return
        if not isinstance(event, dict):
            return
        self._enqueue_event(event)

    def _on_frame_navigated(self, params: dict[str, Any]) -> None:
        if not self._running or self._paused or not self._options.sync_navigation:
            return
        frame = params.get("frame") or {}
        # Only replicate top-level frame navigations
        if frame.get("parentId"):
            return
        url = str(frame.get("url") or "").strip()
        if not url or url == self._last_nav_url or url.startswith(("about:", "chrome:", "devtools:")):
            return
        self._last_nav_url = url
        self._enqueue_event({"type": "navigate", "url": url, "ts": int(time.time() * 1000)})

    def _record_error(self, profile_id: str, error: str) -> None:
        self._recent_errors.append({
            "profile_id": profile_id,
            "error": error,
            "ts": round(time.time(), 3),
        })
        if len(self._recent_errors) > 50:
            self._recent_errors = self._recent_errors[-50:]

    def _should_forward(self, etype: str) -> bool:
        if etype == "mousemove" and not self._options.sync_mouse_move:
            return False
        if etype == "wheel" and not self._options.sync_scroll:
            return False
        if etype in ("keydown", "keyup", "ime_text", "input", "change", "char") and not self._options.sync_keyboard:
            return False
        if etype == "navigate" and not self._options.sync_navigation:
            return False
        return True

    def _queue_frame(self, handle: _SlaveHandle, event: dict[str, Any]) -> None:
        """Keep at most one pending move and one wheel update per discrete boundary."""
        queue = handle.queue
        kind = event["type"]
        # A wheel between two moves (or vice versa) must not grow the backlog.
        # Remove the earlier update and append the newest in arrival order.
        for offset in (1, 2):
            if len(queue) < offset:
                break
            previous = queue[-offset].event
            if previous["type"] not in _CONTINUOUS:
                break
            if previous["type"] != kind:
                continue
            if kind == "wheel":
                # Wheel events carry deltas, not absolute positions.
                event = {
                    **event,
                    "deltaX": previous["deltaX"] + event["deltaX"],
                    "deltaY": previous["deltaY"] + event["deltaY"],
                }
            del queue[-offset]
            handle.events_coalesced += 1
            self._events_coalesced += 1
            break
        queue.append(_Replay(event))

    def _enqueue_event(
        self,
        event: dict[str, Any],
        waiters: list[asyncio.Future[tuple[int, int]]] | None = None,
    ) -> dict[str, int]:
        """Queue synchronously in master receive order; never wait on a follower here."""
        if not self._running or self._paused:
            return {"dispatched": 0, "dropped": 0}

        kind = str(event.get("type") or "").strip().lower()
        kind = _EVENT_ALIASES.get(kind, kind)
        self._events_received += 1
        ts = event.get("ts")
        stale = (
            kind == "mousemove" and isinstance(ts, (float, int)) and ts > 0
            and time.time() * 1000 - ts > self._options.stale_mousemove_ms
        )
        if stale or not self._should_forward(kind):
            self._events_dropped += 1
            return {"dispatched": 0, "dropped": 1}

        event = {**event, "type": kind}
        if kind == "wheel":
            try:
                for axis in ("deltaX", "deltaY"):
                    event[axis] = float(event.get(axis) or 0)
            except (TypeError, ValueError, OverflowError):
                self._events_dropped += 1
                return {"dispatched": 0, "dropped": 1}

        loop = asyncio.get_running_loop()
        for handle in self._slaves.values():
            if kind in _CONTINUOUS:
                self._queue_frame(handle, event)
            else:
                done = None
                if waiters is not None:
                    done = loop.create_future()
                    waiters.append(done)
                handle.queue.append(_Replay(event, done))
            if handle.worker is None:
                handle.worker = loop.create_task(self._drain(handle))
                self._pending_tasks.add(handle.worker)
                handle.worker.add_done_callback(self._pending_tasks.discard)
        return {"dispatched": len(self._slaves), "dropped": 0}

    def _finish(self, handle: _SlaveHandle, item: _Replay, sent: int, dropped: int) -> None:
        handle.events_dispatched += sent
        handle.events_dropped += dropped
        self._events_dispatched += sent
        self._events_dropped += dropped
        if item.done is not None and not item.done.done():
            item.done.set_result((sent, dropped))

    async def _drain(self, handle: _SlaveHandle) -> None:
        """One serial writer per follower; no cross-follower latency barrier."""
        try:
            while self._running and handle.queue:
                item = handle.queue.popleft()
                try:
                    sent = await self._replay(handle, item.event)
                except asyncio.CancelledError:
                    self._finish(handle, item, 0, 1)
                    raise
                except Exception as exc:
                    handle.last_error = str(exc)
                    self._record_error(handle.profile_id, str(exc))
                    self._finish(handle, item, 0, 1)
                else:
                    handle.last_error = None
                    self._finish(handle, item, int(sent), 0)
        finally:
            handle.worker = None

    async def _replay(self, handle: _SlaveHandle, event: dict[str, Any]) -> bool:
        if not handle.session.connected:
            raise ConnectionError("Follower disconnected")

        kind = event["type"]
        if self._options.jitter_ms and kind != "blur":
            await asyncio.sleep(random.uniform(0.0, self._options.jitter_ms) / 1000.0)

        if kind in ("click", "mousedown", "mouseup", "wheel", "mousemove"):
            now = time.monotonic()
            if not handle.last_viewport_refresh or now - handle.last_viewport_refresh > 2.0 or not all(handle.viewport):
                handle.last_viewport_refresh = now
                handle.viewport = await self._query_viewport(handle.session)
            if not all(handle.viewport) or not handle.last_viewport_refresh:
                raise RuntimeError("Follower viewport unavailable")

        cmds = build_cdp_commands(event, handle.viewport, held_modifiers=sorted(handle.held_modifiers))
        for method, params in cmds:
            key = params.get("key")
            # A cancelled send may already have reached Chrome. Release any such
            # modifiers during detach, even if a queued keyUp never got a turn.
            if kind == "keydown" and key in MODIFIER_KEY_TO_BIT:
                handle.held_modifiers.add(key)
            await handle.session.send(method, params)
            if params.get("type") == "keyUp":
                handle.held_modifiers.discard(key)
        return bool(cmds)

    async def dispatch_event(self, event: dict[str, Any]) -> dict[str, int]:
        """Accept continuous frames immediately; acknowledge discrete events after replay.

        For moves/wheel, dispatched counts queued followers. Actual CDP completions
        and merged frames are reported separately by status().
        """
        waiters: list[asyncio.Future[tuple[int, int]]] = []
        result = self._enqueue_event(event, waiters)
        if not waiters:
            if result["dispatched"]:
                await asyncio.sleep(0)  # Let writers start even in a tight producer loop.
            return result
        results = await asyncio.gather(*waiters)
        return {"dispatched": sum(s for s, _ in results), "dropped": sum(d for _, d in results)}
