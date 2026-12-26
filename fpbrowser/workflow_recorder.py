"""Record and replay declarative workflows on local browser targets over CDP."""

from __future__ import annotations

import asyncio
import inspect
import json
import logging
import random
import time
from collections.abc import Sequence
from contextlib import suppress
from copy import deepcopy
from functools import partial
from typing import Any
from urllib.parse import urlsplit

import aiohttp
import websockets

from .profiles import SAFE_ID_RE
from .rpa import (
    SameIPStaggerGate, _check_assertion, _now_iso, _profile_result,
    _record_profile_health, _run_logged_step, render_template, validate_steps,
)
from .security_http import is_loopback_host
from .syncer import WebSocketCDPSession, resolve_vk_code
from .window_identity import is_workbench

logger = logging.getLogger(__name__)

_STEP_TYPES = {"goto", "wait", "click", "type", "press_key", "scroll", "extract", "assert", "fetch_email_code"}
_BINDING = "__fpStudioRecord"
_PASSWORD = "{{var.password}}"


def _plain_page_url(url: str) -> bool:
    """Don't infer steps from browser internals, userinfo or URL parameters."""
    try:
        parts = urlsplit(url)
        return bool(
            parts.scheme in ("http", "https") and parts.hostname and parts.username is None
            and not parts.query and not any(c in parts.fragment for c in "=?&")
        )
    except ValueError:
        return False


def _parameterize_text(text: str, profile_meta: dict | None, enabled: bool) -> str:
    if not text or not enabled or not profile_meta:
        return text
    if text == profile_meta.get("site_url"):
        return "{{profile.site_url}}"
    user = profile_meta.get("account_user") or ""
    if text == user:
        return "{{profile.account_user}}"
    if "@" in user and len(text) >= 4 and text == user.split("@", 1)[0]:
        return "{{profile.email_local}}"
    if len(text) >= 3 and text == profile_meta.get("name"):
        return "{{profile.name}}"
    return text


def normalize_recorded_steps(raw_steps: Sequence[dict[str, Any]]) -> list[dict[str, Any]]:
    """Reduce adjacent edits without mutating the recording or reordering actions."""
    steps: list[dict[str, Any]] = []
    for raw in raw_steps:
        if not isinstance(raw, dict) or str(raw.get("type")) not in _STEP_TYPES:
            continue
        step = deepcopy(raw)
        kind = step["type"]
        prev = steps[-1] if steps else {}
        if kind == "goto" and prev.get("type") == kind and prev.get("url") == step.get("url"):
            continue
        if kind == "type" and step.get("selector") and prev.get("selector") == step["selector"]:
            # Older recordings don't carry a tag; a following edit implies a field.
            tag = str(prev.get("tag") or prev.get("tagName") or step.get("tag") or "").lower()
            if prev["type"] == "type" or (prev["type"] == "click" and tag in ("", "input", "textarea", "select")):
                steps.pop()
        if kind == "scroll":
            prior = steps.pop() if prev.get("type") == "scroll" else {}
            for axis in ("delta_x", "delta_y"):
                step[axis] = int(prior.get(axis) or 0) + int(step.get(axis) or 0)
            if not (step["delta_x"] or step["delta_y"]):
                continue
        steps.append(step)
    return steps


def _user_tab(url: str) -> bool:
    return bool(url) and not url.startswith(("about:blank", "chrome://new-tab-page")) and not is_workbench(url)


def _list_valid_page_targets(targets: Any) -> list[tuple[str, str, str]]:
    if not isinstance(targets, list):
        raise ValueError("Unexpected CDP target list")
    found: list[tuple[str, str, str]] = []
    for target in targets:
        if not isinstance(target, dict) or target.get("type") != "page":
            continue
        url = str(target.get("url") or "")
        ws = target.get("webSocketDebuggerUrl")
        tid = str(target.get("id") or ws or "")
        if not ws or url.startswith(("devtools://", "chrome-extension://")):
            continue
        address = urlsplit(ws)
        if address.scheme not in ("ws", "wss") or not is_loopback_host(address.hostname):
            raise ValueError("CDP WebSocket must use a loopback URL")
        found.append((tid, ws, url))
    # Keep workbenches attached for future navigation, but prefer even a blank tab to one.
    return sorted(found, key=lambda item: is_workbench(item[2]))


async def _create_new_page_target(cdp_url: str, open_url: str = "about:blank") -> bool:
    """Open a fresh browser tab/window when a keep-alive Chromium process has 0 page targets."""
    from urllib.parse import quote

    target_url = (open_url or "").strip() or "about:blank"
    base_url = cdp_url.rstrip("/")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as client:
        # 1. Try Chromium's standard PUT /json/new endpoint first
        with suppress(Exception):
            enc = quote(target_url, safe=":/?&=%#")
            async with client.put(f"{base_url}/json/new?{enc}", allow_redirects=False) as resp:
                if resp.status == 200:
                    return True
        # 2. Fallback to browser-level WebSocket Target.createTarget(newWindow=True)
        with suppress(Exception):
            async with client.get(f"{base_url}/json/version", allow_redirects=False) as vresp:
                if vresp.status == 200:
                    vdata = await vresp.json()
                    bws = vdata.get("webSocketDebuggerUrl")
                    if bws:
                        bpage = _Page(bws)
                        await bpage.connect()
                        try:
                            res = await bpage.send("Target.createTarget", {"url": target_url, "newWindow": True})
                            if isinstance(res, dict) and res.get("targetId"):
                                return True
                        finally:
                            await bpage.close()
    return False


async def _all_page_targets(cdp_url: str, *, auto_create_url: str | None = None) -> list[tuple[str, str, str]]:
    base = urlsplit(cdp_url)
    if base.scheme not in ("http", "https") or not is_loopback_host(base.hostname):
        raise ValueError("CDP must use a loopback URL")
    base_url = cdp_url.rstrip("/")
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=4)) as client:
        async with client.get(f"{base_url}/json/list", allow_redirects=False) as resp:
            resp.raise_for_status()
            targets = await resp.json()
    pages = _list_valid_page_targets(targets)
    if pages:
        return pages
    if auto_create_url is not None and await _create_new_page_target(base_url, auto_create_url):
        for _ in range(15):
            with suppress(Exception):
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=3)) as client:
                    async with client.get(f"{base_url}/json/list", allow_redirects=False) as resp:
                        if resp.status == 200:
                            pages = _list_valid_page_targets(await resp.json())
                            if pages:
                                return pages
            await asyncio.sleep(0.12)
    raise ValueError("No active browser tab found for recording")


async def _page_target(cdp_url: str, *, auto_create_url: str | None = "about:blank") -> tuple[str, str]:
    pages = await _all_page_targets(cdp_url, auto_create_url=auto_create_url)
    # Prefer non-blank / non-NTP user tab when multiple tabs exist
    for _tid, ws, url in pages:
        if _user_tab(url):
            return ws, url
    return pages[0][1], pages[0][2]


class _Page(WebSocketCDPSession):
    """Use the syncer's CDP demultiplexer with a bounded, local-only transport."""

    async def connect(self) -> None:
        # Newer versions default to system proxy discovery, even for local sockets.
        options = {"proxy": None} if "proxy" in inspect.signature(websockets.connect).parameters else {}
        self._ws = await websockets.connect(
            self._ws_url, max_size=8 * 1024 * 1024, max_queue=4, compression=None,
            open_timeout=4, close_timeout=1, **options,
        )
        self._recv_task = asyncio.create_task(self._recv_loop())

    async def evaluate(self, expression: str) -> Any:
        reply = await self.send("Runtime.evaluate", {"expression": expression, "returnByValue": True})
        if reply.get("exceptionDetails"):
            raise RuntimeError("Page evaluation failed")
        return reply.get("result", {}).get("value")

    async def cleanup(self, method: str, params: dict | None = None) -> None:
        with suppress(Exception):
            await asyncio.wait_for(self.send(method, params), timeout=1)

    async def close(self) -> None:
        try:
            await self.cleanup("Runtime.disable")
        finally:
            await super().close()


# Mask in the page, before JSON serialization. In particular, neither the focus
# snapshot nor the label reads a password value. A reveal toggle stays masked.
_RECORD_JS = r"""(() => {
  if (window !== window.top || window.__fpStudioInstalled) return;
  if (window.location?.protocol === 'file:' && location.pathname.endsWith('/fp_workbench.html')) return;
  window.__fpStudioInstalled = true;
  const events = new AbortController();
  const on = (name, handler) => window.addEventListener(name, handler,
    {capture: true, passive: true, signal: events.signal});
  const emit = step => window.__fpStudioRecord(JSON.stringify(step));
  const attr = (el, key) => '[' + key + '="' + CSS.escape(el.getAttribute(key)) + '"]';
  const describe = el => {
    const tag = el.localName, choices = new Set();
    if (el.id && el.id.replace(/\D/g, '').length < 6) choices.add('#' + CSS.escape(el.id));
    for (const name of ['data-testid', 'data-qa']) {
      if (el.getAttribute(name)) { choices.add(attr(el, name)); break; }
    }
    if (el.getAttribute('name')) choices.add(tag + attr(el, 'name'));
    for (const name of ['aria-label', 'placeholder']) {
      if (el.getAttribute(name)) { choices.add(tag + attr(el, name)); break; }
    }
    const path = [];
    for (let node = el; node && path.length < 5; node = node.parentElement) {
      const parent = node.parentElement;
      let part = node.localName;
      if (node === el && node.getAttribute('type')) part += attr(node, 'type');
      if (parent) {
        const peers = Array.from(parent.children).filter(s => s.localName === node.localName);
        if (peers.length > 1) part += ':nth-of-type(' + (peers.indexOf(node) + 1) + ')';
      }
      path.unshift(part);
      if (node.localName === 'form') break;
    }
    choices.add(path.join(' > '));
    const selectors = Array.from(choices).slice(0, 5);
    const label = (el.getAttribute('aria-label') || el.getAttribute('placeholder') ||
      el.getAttribute('name') || (tag === 'button' && el.innerText) || tag).trim().slice(0, 80);
    return {tag, selector: selectors[0], selectors, label};
  };
  const field = el => el && el.matches && el.matches('input, textarea, select') &&
    !['button', 'checkbox', 'file', 'hidden', 'image', 'radio', 'reset', 'submit'].includes(el.type);
  const before = new WeakMap(), masked = new WeakSet(), dirty = new WeakSet();
  const secret = el => {
    if (el.type === 'password' || /(?:current|new)-password/.test(el.autocomplete)) masked.add(el);
    return masked.has(el);
  };
  const commit = (el, changed = false) => {
    if (!field(el)) return;
    const sensitive = secret(el);
    if (!changed && !dirty.has(el) && !before.has(el)) return;
    if (sensitive && before.has(el) && !dirty.has(el)) return;
    const text = sensitive ? '{{var.password}}' : el.value;
    dirty.delete(el);
    if (!sensitive && before.get(el) === text) return;
    before.set(el, text);
    emit({type: 'type', ...describe(el), text, clear: true});
  };
  on('focus', e => {
    const el = e.target;
    if (field(el) && !secret(el)) before.set(el, el.value);
  });
  on('input', e => {
    if (field(e.target)) { secret(e.target); dirty.add(e.target); }
  });
  on('change', e => commit(e.target, true));
  on('blur', e => { commit(e.target); before.delete(e.target); });
  on('click', e => {
    if (!e.isTrusted || !(e.target instanceof Element)) return;
    const target = (typeof e.target.closest === 'function' && e.target.closest(
      'button, a, input, select, textarea, label, summary, [role="button"], [role="link"], [role="tab"], [role="menuitem"], [role="checkbox"], [role="option"]'
    )) || e.target;
    emit({type: 'click', ...describe(target)});
  });
  on('keydown', e => {
    if (!e.isTrusted || e.isComposing || e.key !== 'Enter' || e.target.localName === 'textarea') return;
    commit(e.target);
    emit({type: 'press_key', key: 'Enter', label: '按键 Enter'});
  });
  let x = window.scrollX, y = window.scrollY, timer;
  const flush = () => {
    clearTimeout(timer);
    const dx = Math.round(window.scrollX - x), dy = Math.round(window.scrollY - y);
    x = window.scrollX; y = window.scrollY;
    if (dx || dy) emit({type: 'scroll', delta_x: dx, delta_y: dy, label: '滚动页面'});
  };
  on('scroll', () => { clearTimeout(timer); timer = setTimeout(flush, 450); });
  window.__fpStudioCleanup = () => {
    events.abort();
    delete window.__fpStudioInstalled;
    delete window.__fpStudioCleanup;
    flush();
  };
})()"""


class WorkflowMacroRecorder:
    """Live multi-tab teaching session; auto-opens a tab if 0 exist and tracks newly opened tabs."""

    def __init__(self) -> None:
        self._lock = asyncio.Lock()
        self._pages: dict[str, tuple[_Page, str | None]] = {}
        self._watch_task: asyncio.Task | None = None
        self._cdp_url: str | None = None
        self._param: bool = True
        self._profile_id: str | None = None
        self._started_at: str | None = None
        self._target_url: str | None = None
        self._first_action_url: str | None = None
        self._steps: list[dict[str, Any]] = []
        self._meta: dict[str, Any] = {}

    def status(self) -> dict[str, Any]:
        alive = any(page.connected for page, _ in self._pages.values())
        return {
            "recording": alive,
            "profile_id": self._profile_id, "started_at": self._started_at,
            "target_url": self._target_url, "step_count": len(self._steps),
            "steps": deepcopy(self._steps),
        }

    def _navigation(self, params: dict[str, Any]) -> None:
        frame = params.get("frame") or {}
        url = frame.get("url")
        if (
            frame.get("parentId")
            or not _user_tab(url)
            or url == self._target_url
        ):
            return
        self._target_url = url
        self._steps.append({
            "type": "goto", "url": _parameterize_text(url, self._meta, self._param),
            "wait_until": "domcontentloaded", "label": "打开页面",
        })

    async def _attach_page_target(self, tid: str, ws_url: str, url: str, *, is_new_tab: bool) -> None:
        if tid in self._pages:
            return
        page = _Page(ws_url)
        await page.connect()
        script_id: str | None = None
        try:
            await page.send("Page.enable")
            await page.send("Runtime.enable")
            await page.send("Runtime.addBinding", {"name": _BINDING})
            script = await page.send("Page.addScriptToEvaluateOnNewDocument", {"source": _RECORD_JS})
            script_id = script.get("identifier")
            if url.startswith(("chrome://", "about:", "edge://")):
                with suppress(Exception):
                    await page.evaluate(_RECORD_JS)
            else:
                await page.evaluate(_RECORD_JS)
        except BaseException:
            await page.close()
            raise
        if is_new_tab and _user_tab(url):
            if url != self._target_url:
                self._target_url = url
                self._steps.append({
                    "type": "goto", "url": _parameterize_text(url, self._meta, self._param),
                    "wait_until": "domcontentloaded", "label": "打开新标签页",
                })
        # Track the top frame per tab. Same-document events don't carry a
        # parentId, and Chromium initially uses the page target ID for it.
        main_frame = tid

        def navigated(params: dict) -> None:
            nonlocal main_frame, url
            frame = params.get("frame") or {}
            if not frame.get("parentId"):
                main_frame = frame.get("id") or main_frame
                destination = frame.get("url") or ""
                if is_workbench(url) and not destination.startswith(("http://", "https://")):
                    return
                url = destination
            self._navigation(params)

        def same_document(params: dict) -> None:
            destination = params.get("url")
            if params.get("frameId") == main_frame and isinstance(destination, str) and _plain_page_url(destination):
                self._navigation({"frame": {"url": destination}})

        page.on_event("Runtime.bindingCalled", lambda params: self._binding(params, page_url=url))
        page.on_event("Page.frameNavigated", navigated)
        page.on_event("Page.navigatedWithinDocument", same_document)
        self._pages[tid] = (page, script_id)

    async def _watch_new_tabs(self, cdp_url: str) -> None:
        while True:
            await asyncio.sleep(0.35)
            for tid, (page, _) in list(self._pages.items()):
                if not page.connected:
                    await page.close()
                    self._pages.pop(tid, None)
            with suppress(Exception):
                pages = await _all_page_targets(cdp_url, auto_create_url=None)
                for tid, ws_url, url in pages:
                    if tid not in self._pages:
                        with suppress(Exception):
                            await self._attach_page_target(tid, ws_url, url, is_new_tab=True)
            if not self._pages:
                return

    def _binding(self, params: dict[str, Any], *, page_url: str | None = None) -> None:
        if params.get("name") != _BINDING or is_workbench(page_url or ""):
            return
        # A page can call the binding itself. Never accept arbitrary workflow
        # commands, extra fields or raw value mirrors from a binding payload.
        try:
            data = json.loads(params.get("payload", ""))
        except (ValueError, TypeError):
            return
        if not isinstance(data, dict):
            return
        kind = data.get("type")
        step = {"type": kind, "label": str(data.get("label") or "")[:80]}
        if kind in ("click", "type"):
            choices = data.get("selectors")
            primary = data.get("selector")
            candidates = [primary] + (choices if isinstance(choices, list) else [])
            selectors = list(dict.fromkeys(s for s in candidates if isinstance(s, str) and s))[:5]
            if not selectors:
                return
            step.update(selector=selectors[0], selectors=selectors)
            if data.get("tag"):
                step["tag"] = str(data["tag"])
            if kind == "type":
                text = str(data.get("text") or "")
                password = data.get("inputType") == "password" or data.get("input_type") == "password"
                if password or text == _PASSWORD:
                    step.update(text=_PASSWORD, label="密码")
                else:
                    step["text"] = _parameterize_text(text, self._meta, self._param)
                step["clear"] = True
        elif kind == "press_key" and data.get("key") == "Enter":
            step["key"] = "Enter"
        elif kind == "scroll":
            step.update(delta_x=int(data.get("delta_x") or 0), delta_y=int(data.get("delta_y") or 0))
        else:
            return
        if not self._steps:
            self._first_action_url = page_url
        self._steps.append(step)

    async def start_recording(
        self, cdp_url: str, *, profile_id: str, profile_meta: dict[str, Any] | None = None,
        parameterize: bool = True,
    ) -> dict[str, Any]:
        async with self._lock:
            if self._pages or self._watch_task is not None:
                if any(p.connected for p, _ in self._pages.values()) and profile_id != self._profile_id:
                    raise ValueError("Recorder is already active; stop current recording first")
                await self._stop()
            fallback_url = (
                str((profile_meta or {}).get("open_url") or (profile_meta or {}).get("site_url") or "").strip()
                or "about:blank"
            )
            pages = await _all_page_targets(cdp_url, auto_create_url=fallback_url)
            self._cdp_url = cdp_url
            self._param = bool(parameterize)
            self._profile_id, self._started_at = profile_id, _now_iso()
            self._meta = (
                {k: profile_meta.get(k) for k in ("name", "account_user", "site_url")}
                if parameterize and profile_meta else {}
            )
            # Pick primary non-blank URL as initial target_url
            primary_url = pages[0][2]
            for _tid, _ws, u in pages:
                if _user_tab(u):
                    primary_url = u
                    break
            self._target_url = primary_url
            try:
                for tid, ws_url, u in pages:
                    await self._attach_page_target(tid, ws_url, u, is_new_tab=False)
                self._watch_task = asyncio.create_task(self._watch_new_tabs(cdp_url))
            except BaseException:
                await self._stop()
                raise
            return self.status()

    async def stop_recording(self) -> dict[str, Any]:
        async with self._lock:
            return await self._stop()

    async def _stop(self) -> dict[str, Any]:
        if self._watch_task is not None:
            self._watch_task.cancel()
            with suppress(asyncio.CancelledError, Exception):
                await self._watch_task
            self._watch_task = None
        for page, script_id in list(self._pages.values()):
            try:
                if script_id:
                    await page.cleanup("Page.removeScriptToEvaluateOnNewDocument", {"identifier": script_id})
                await page.cleanup("Runtime.evaluate", {
                    "expression": "window.__fpStudioCleanup && window.__fpStudioCleanup()"
                })
                await page.cleanup("Runtime.removeBinding", {"name": _BINDING})
            finally:
                await page.close()
        steps = normalize_recorded_steps(self._steps)
        # Preserve live counts and existing explicit navigation sequences.
        url = self._first_action_url
        if steps and url and _plain_page_url(url) and not any(s["type"] == "goto" for s in steps):
            steps.insert(0, {
                "type": "goto", "url": _parameterize_text(url, self._meta, self._param),
                "wait_until": "domcontentloaded", "label": "打开页面",
            })
        result = {
            "recording": False, "profile_id": self._profile_id, "started_at": self._started_at,
            "step_count": len(steps), "steps": steps,
        }
        self._pages.clear()
        self._cdp_url = self._profile_id = self._started_at = self._target_url = None
        self._first_action_url = None
        self._steps, self._meta = [], {}
        return result


# Keep page scripts fixed; pass selectors/attributes as JSON, never as code.
_FIND_JS = r"""(selectors, focus, clear) => {
  for (const selector of selectors) {
    let el;
    try { el = document.querySelector(selector); } catch (_) { continue; }
    if (!el) continue;
    el.scrollIntoView({block: 'center', inline: 'center'});
    const rect = el.getBoundingClientRect();
    if (!(rect.width > 0 && rect.height > 0)) continue;
    if (focus) {
      el.focus();
      if (document.activeElement !== el || el.disabled || el.readOnly) continue;
      if (el.localName === 'select') return {select: true};
      if (clear) {
        if (el.isContentEditable) el.textContent = '';
        else el.value = '';
      }
    }
    return {x: rect.left + rect.width / 2, y: rect.top + rect.height / 2};
  }
  return null;
}"""

_NOTIFY_JS = r"""() => {
  const el = document.activeElement;
  el.dispatchEvent(new Event('input', {bubbles: true}));
  el.dispatchEvent(new Event('change', {bubbles: true}));
}"""


def _selectors(step: dict, context: dict) -> list[str]:
    selectors = step.get("selectors") or [step.get("selector")]
    if not isinstance(selectors, list) or not all(isinstance(s, str) and s for s in selectors):
        raise ValueError("Step requires a CSS selector")
    return [render_template(s, context) for s in selectors]


async def _pause(cancel: asyncio.Event, seconds: float) -> None:
    try:
        await asyncio.wait_for(cancel.wait(), timeout=seconds)
    except TimeoutError:
        return
    raise asyncio.CancelledError


async def _poll(page: _Page, expression: str, cancel: asyncio.Event, *, ready: bool = False) -> Any:
    while not cancel.is_set():
        try:
            value = await page.evaluate(expression)
        except RuntimeError as exc:
            # Navigation can destroy the execution context between two polls.
            if "context" not in str(exc).lower():
                raise
        else:
            matched = value in ("interactive", "complete") if ready else bool(value)
            if matched:
                return value
        await _pause(cancel, 0.08)
    raise asyncio.CancelledError


async def _press(page: _Page, key: str) -> None:
    if not key:
        raise ValueError("press_key requires a key")
    key = " " if key == "Space" else key
    params = {"key": key, "windowsVirtualKeyCode": resolve_vk_code(key)}
    if key == "Enter" or len(key) == 1:
        params["text"] = "\r" if key == "Enter" else key
    await page.send("Input.dispatchKeyEvent", {"type": "keyDown", **params})
    params.pop("text", None)
    await page.send("Input.dispatchKeyEvent", {"type": "keyUp", **params})


async def _execute_step(
    page: _Page, step: dict[str, Any], context: dict[str, Any],
    extracted: dict[str, Any], cancel: asyncio.Event,
) -> None:
    def field(name: str, default: Any = "") -> Any:
        return render_template(step.get(name, default), context)

    kind = step["type"]
    if cancel.is_set():
        raise asyncio.CancelledError
    if kind == "assert":
        await _check_assertion(step, context, extracted, page.evaluate)
    elif kind == "wait":
        if "min_ms" in step and "max_ms" in step:
            lo = max(0, int(field("min_ms")))
            ms = random.randint(lo, max(lo, int(field("max_ms"))))
        elif "seconds" in step:
            ms = float(field("seconds")) * 1000
        else:
            ms = int(field("ms", 500))
        if ms > 0:
            await _pause(cancel, ms / 1000)
    elif kind == "goto":
        url = field("url")
        if not url:
            raise ValueError("goto requires a URL")
        async with asyncio.timeout(int(field("timeout_ms", 12000)) / 1000):
            result = await page.send("Page.navigate", {"url": url})
            if result.get("errorText"):
                raise RuntimeError("Page navigation failed: " + result["errorText"])
            await _poll(page, "document.readyState", cancel, ready=True)
    elif kind in ("click", "type"):
        focus = kind == "type"
        text = str(field("text")) if focus else ""
        if _PASSWORD in text:
            raise ValueError("A password variable is required")
        clear = bool(step.get("clear", step.get("clear_first", True)))
        args = json.dumps([_selectors(step, context), focus, clear])
        async with asyncio.timeout(int(field("timeout_ms", 6000)) / 1000):
            point = await _poll(page, f"({_FIND_JS})(...{args})", cancel)
        if kind == "click":
            x, y = point.get("x", point.get("cx")), point.get("y", point.get("cy"))
            await page.send("Input.dispatchMouseEvent", {"type": "mouseMoved", "x": x, "y": y})
            for event in ("mousePressed", "mouseReleased"):
                await page.send("Input.dispatchMouseEvent", {
                    "type": event, "x": x, "y": y, "button": "left", "clickCount": 1,
                })
        else:
            if isinstance(point, dict) and point.get("select"):
                await page.evaluate(f"void (document.activeElement.value = {json.dumps(text)})")
            else:
                await page.send("Input.insertText", {"text": text})
            await page.evaluate(f"({_NOTIFY_JS})()")
            if step.get("press_enter"):
                await _press(page, "Enter")
    elif kind == "press_key":
        await _press(page, field("key"))
    elif kind == "scroll":
        await page.send("Input.dispatchMouseEvent", {
            "type": "mouseWheel", "x": 200, "y": 200,
            "deltaX": int(field("delta_x", 0)), "deltaY": int(field("delta_y", 500)),
        })
    elif kind == "extract":
        selectors = json.dumps(_selectors(step, context))
        attr = json.dumps(field("attribute") or field("attr") or "innerText")
        value = await page.evaluate(
            f"(() => {{ const attr = {attr}; for (const selector of {selectors}) {{"
            "const el = document.querySelector(selector); if (!el) continue;"
            "return attr === 'innerText' ? el.innerText : el.getAttribute(attr);"
            "} return null; })()"
        )
        key = str(step.get("save_as") or "extracted")
        extracted[key] = value
    elif kind == "fetch_email_code":
        from .email_code import fetch_profile_email_code

        prof_obj = context.get("_profile_obj")
        api_url = field("api_url") or None
        mode = str(field("mode") or "otp").strip().lower()
        fetched = await fetch_profile_email_code(
            prof_obj,
            api_url=api_url,
            mode=mode,
            pattern=step.get("pattern"),
            subject_contains=step.get("subject_contains"),
            sender_contains=step.get("sender_contains"),
            timeout_ms=int(field("timeout_ms", 25000)),
            poll_interval_ms=int(field("poll_interval_ms", 2500)),
            allow_loopback=bool(step.get("_allow_loopback", False)),
        )
        save_key = str(step.get("save_as") or "email_code").strip() or "email_code"
        val = fetched["value"]
        extracted[save_key] = val
        if step.get("selector") and mode == "otp":
            sub_step = {
                "type": "type",
                "selector": step["selector"],
                "text": val,
                "clear_first": step.get("clear_first", True),
                "press_enter": step.get("press_enter", False),
                "timeout_ms": step.get("timeout_ms", 6000),
            }
            await _execute_step(page, sub_step, context, extracted, cancel)
        elif step.get("open_link") and mode == "link":
            await _execute_step(page, {"type": "goto", "url": val}, context, extracted, cancel)


class FastCDPWorkflowRunner:
    """Run one profile per slot, including launch, CDP teardown and owned stop."""

    def __init__(self, manager: Any, rpa_store: Any):
        self._manager = manager
        self._store = rpa_store
        self._active: dict[str, tuple[asyncio.Task, asyncio.Event]] = {}

    async def start_fast_run(
        self, *, profile_ids: Sequence[str], workflow_id: str | None = None,
        steps: Sequence[dict[str, Any]] | None = None, name: str | None = None,
        concurrency: int = 8, auto_start: bool = False, auto_stop: bool = False,
        variables: dict[str, Any] | None = None, wait: bool = False,
        silent: bool | None = None,
    ) -> dict[str, Any]:
        if (
            not isinstance(profile_ids, Sequence) or isinstance(profile_ids, str)
            or not 1 <= len(profile_ids) <= 200
            or not all(isinstance(pid, str) and SAFE_ID_RE.fullmatch(pid) for pid in profile_ids)
        ):
            raise ValueError("Expected 1..200 valid profile IDs")
        pids = list(dict.fromkeys(profile_ids))
        if variables is not None and not isinstance(variables, dict):
            raise ValueError("variables must be an object")
        if silent is not None and not isinstance(silent, bool):
            raise ValueError("silent must be a boolean")
        context = {}
        if workflow_id is not None:
            workflow = self._store.get_workflow(workflow_id)
            if workflow is None:
                raise KeyError(f"Workflow {workflow_id!r} not found")
            steps = workflow["steps"]
            name = name or workflow["name"]
            context.update(workflow.get("variables") or {})
        context.update(variables or {})
        if not isinstance(steps, Sequence) or not 1 <= len(steps) <= 200:
            raise ValueError("Expected 1..200 workflow steps")
        actions = validate_steps(deepcopy(list(steps)))
        for action in actions:
            if action["type"] not in _STEP_TYPES:
                raise ValueError(f"Unsupported fast CDP step: {action['type']}")
        limit = max(1, min(int(concurrency), 30))
        if workflow_id is not None:
            self._store.mark_workflow_run(workflow_id)
        run = self._store.create_run(
            workflow_id=workflow_id or "fast-cdp", workflow_name=name or "Fast CDP",
            profile_ids=pids, concurrency=limit, trigger="fast_cdp", status="running",
        )
        run_id = run["id"]
        cancel = asyncio.Event()
        task = asyncio.create_task(self._run(run, actions, context, auto_start, auto_stop, cancel, silent))
        self._active[run_id] = task, cancel

        def finished(done: asyncio.Task) -> None:
            self._active.pop(run_id, None)
            if not done.cancelled() and done.exception() is not None:
                logger.error("Fast CDP run %s failed", run_id, exc_info=done.exception())

        task.add_done_callback(finished)
        return await asyncio.shield(task) if wait else run

    async def cancel_run(self, run_id: str) -> dict[str, Any]:
        entry = self._active.get(run_id)
        if entry:
            task, cancel = entry
            cancel.set()
            return await asyncio.shield(task)
        run = self._store.get_run(run_id)
        if run is None:
            raise KeyError(f"RPA run {run_id!r} not found")
        return run

    async def shutdown(self) -> None:
        active = list(self._active.values())
        for _, cancel in active:
            cancel.set()
        await asyncio.gather(*(asyncio.shield(task) for task, _ in active))

    async def _run(
        self, run: dict, actions: list[dict], variables: dict,
        auto_start: bool, auto_stop: bool, cancel: asyncio.Event, silent: bool | None,
    ) -> dict[str, Any]:
        run_id = run["id"]
        slots = asyncio.Semaphore(run["concurrency"])
        stagger = SameIPStaggerGate(self._manager)
        results = run["results"].copy()
        # Publish immutable per-profile snapshots, not a write per step/socket.
        writing = asyncio.Lock()
        next_write = 0.0

        async def publish() -> None:
            nonlocal next_write
            if writing.locked() or time.monotonic() < next_write:
                return
            async with writing:
                next_write = time.monotonic() + 0.25
                try:
                    await asyncio.to_thread(self._store.update_run, run_id, results=results.copy())
                except Exception:
                    logger.warning("Could not persist progress for run %s", run_id, exc_info=True)

        async def one(pid: str) -> None:
            async with slots:
                if cancel.is_set():
                    results[pid] = _profile_result("cancelled", [], {}, "Cancelled")
                    return
                await stagger.wait_turn(pid, cancel)
                if cancel.is_set():
                    results[pid] = _profile_result("cancelled", [], {}, "Cancelled")
                    return
                results[pid] = _profile_result("running", [], {})
                await publish()
                logs: list[dict] = []
                extracted: dict = {}
                try:
                    await self._profile(
                        pid, actions, variables, auto_start, auto_stop, cancel, logs, extracted, silent,
                    )
                    status, error = "succeeded", None
                except asyncio.CancelledError:
                    status, error = "cancelled", "Cancelled"
                except Exception as exc:
                    status, error = "failed", str(exc) or type(exc).__name__
                results[pid] = _profile_result(status, logs, extracted, error)
                await _record_profile_health(self._manager, pid, results[pid])
                await publish()

        await asyncio.gather(*(one(pid) for pid in run["profile_ids"]))
        statuses = {r["status"] for r in results.values()}
        if cancel.is_set() or "cancelled" in statuses:
            status = "cancelled"
        elif statuses == {"succeeded"}:
            status = "succeeded"
        else:
            status = "partial" if "succeeded" in statuses else "failed"
        return await asyncio.to_thread(
            self._store.update_run, run_id, status=status, results=results, finished_at=_now_iso()
        )

    async def _profile(
        self, pid: str, actions: list[dict], variables: dict, auto_start: bool,
        auto_stop: bool, cancel: asyncio.Event, logs: list[dict], extracted: dict,
        silent: bool | None,
    ) -> None:
        if cancel.is_set():
            raise asyncio.CancelledError
        prof = self._manager.store.get(pid)
        if prof is None:
            raise ValueError("profile_not_found")
        def metadata(key: str) -> str:
            value = prof.get(key) if isinstance(prof, dict) else getattr(prof, key, "")
            return str(value or "")

        user = metadata("account_user")
        saved_pw = metadata("account_pass")
        profile = {
            "id": pid, "name": metadata("name") or pid, "account_user": user,
            "email_local": user.split("@", 1)[0], "site_url": metadata("site_url"),
            "account_pass": saved_pw,
        }
        rb = self._manager.get_running(pid)
        started_by_runner = False
        try:
            if rb is None:
                if not auto_start:
                    raise ValueError("Profile is not running (enable auto_start to launch automatically)")
                from .manager import start_options

                options = start_options(self._manager.start, actor="studio", silent=silent)
                info = await self._manager.start(pid, **options)
                # A concurrent launch can win the manager's per-profile lock.
                started_by_runner = not info.get("already_running", False)
                port = info["cdp_port"]
            else:
                port = rb["cdp_port"] if isinstance(rb, dict) else rb.cdp_port
            if cancel.is_set():
                raise asyncio.CancelledError
            ws_url, _ = await _page_target(
                f"http://127.0.0.1:{int(port)}",
                auto_create_url=profile["site_url"] or "about:blank",
            )
            page = _Page(ws_url)
            await page.connect()
            try:
                for index, step in enumerate(actions):
                    if cancel.is_set():
                        raise asyncio.CancelledError
                    base_vars = {"password": saved_pw} if saved_pw else {}
                    values = {**base_vars, **variables, **extracted}
                    context = {**values, "profile": profile, "var": values, "_profile_obj": prof}
                    execute = partial(_execute_step, page, context=context, extracted=extracted, cancel=cancel)
                    await _run_logged_step(self._manager, pid, index, step, logs, execute)
            finally:
                await page.close()
        finally:
            if auto_stop and started_by_runner:
                # Don't stop another window if the operator restarted this profile.
                owner = info.get("pid")
                current = self._manager.get_running(pid) if owner is not None else None
                if owner is None or getattr(getattr(current, "process", None), "pid", None) == owner:
                    await self._manager.stop(pid)
