"""Multi-instance fingerprint browser process & AI-action manager.

Spawns real Chromium 159 (Apostate/AliasMode) processes directly (never adding
--enable-automation), manages unlimited concurrent isolated profiles, exposes
CDP endpoints, and lazily attaches async Playwright + humanized input for AI tools.
"""

from __future__ import annotations

import asyncio
import base64
import inspect
import io
import json
import logging
import math
import os
import signal
import socket
import subprocess
import sys
import threading
import time
from collections import deque
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import aiohttp
import websockets

from .audit import AuditStore
from .bookmarks import BookmarkStore
from .child_process import GROUP_FLAGS, browser_startupinfo, start_playwright
from .clash import ClashManager
from .config import BASE_CDP_PORT, DEFAULT_API_PORT, get_screenshots_dir
from .engine import build_launch_args, chromium_env, normalize_proxy_url
from .extensions import ExtensionStore
from .human import patch_context_async, patch_page_async, resolve_config
from .kernels import KernelManager
from .logging_setup import sanitize_no_proxy_env
from .network_diagnostic import open_diagnostic
from .process_guard import (
    ProfileProcessGuard,
    cleanup_stale_locks,
    count_unminimized_browser_windows,
    get_dwm_commit_mb,
    get_foreground_pid,
    get_multi_process_tree_stats,
    get_system_memory_status,
    minimize_browser_window_noactive,
    set_process_tree_eco_qos,
    trim_process_tree_memory,
    watch_foreground,
)
from .profiles import BrowserProfile, GroupStore, ProfileStore, ProxyStore, parse_cookies_text
from .proxy_relay import ProxyRelay, Upstream
from .proxy_service import async_extract_dynamic_proxy
from .settings import SettingsStore
from .window_identity import WindowIdentity, is_workbench
from .window_layout import set_windows_silent_by_pids

logger = logging.getLogger("fpbrowser.manager")


class BrowserLaunchError(RuntimeError):
    """The spawned browser did not become ready for CDP."""


def _is_context_destroyed_error(exc: BaseException) -> bool:
    message = str(exc)
    return ("Execution context was destroyed" in message or "Cannot find context with specified id" in message
            or "navigating" in message.lower())


def _is_target_closed_error(exc: BaseException) -> bool:
    return type(exc).__name__ == "TargetClosedError" or "Target page, context or browser has been closed" in str(exc)


class LiveScreenshotUnavailableError(RuntimeError):
    """Raised when a passive live viewport capture cannot obtain a frame without spawning Playwright."""

# JavaScript executed in page to collect AI-friendly structured snapshot
# and tag interactive elements with stable [data-fp-id="eN"] attributes.
_SNAPSHOT_JS = r"""(maxElements, maxTextChars) => {
  const isVisible = (el) => {
    if (!el || el.nodeType !== 1) return false;
    const style = window.getComputedStyle(el);
    if (!style || style.display === 'none' || style.visibility === 'hidden' || parseFloat(style.opacity) === 0) {
      return false;
    }
    const rect = el.getBoundingClientRect();
    return rect.width > 1 && rect.height > 1;
  };

  // Clear stale refs first
  for (const old of document.querySelectorAll('[data-fp-id]')) {
    old.removeAttribute('data-fp-id');
  }

  const selector = [
    'a[href]', 'button', 'input:not([type="hidden"])', 'textarea', 'select',
    '[role="button"]', '[role="link"]', '[role="textbox"]', '[role="checkbox"]',
    '[role="radio"]', '[role="combobox"]', '[role="tab"]', '[role="menuitem"]',
    '[contenteditable="true"]', '[tabindex]:not([tabindex="-1"])'
  ].join(',');

  const elements = [];
  const seen = new Set();
  let idx = 0;

  for (const el of document.querySelectorAll(selector)) {
    if (seen.has(el) || !isVisible(el)) continue;
    seen.add(el);
    idx += 1;
    if (idx > maxElements) break;

    const ref = 'e' + idx;
    el.setAttribute('data-fp-id', ref);
    const rect = el.getBoundingClientRect();
    const tag = el.tagName.toLowerCase();
    const type = el.getAttribute('type') || '';
    const role = el.getAttribute('role') || '';
    const label = (
      el.getAttribute('aria-label') ||
      el.getAttribute('placeholder') ||
      el.getAttribute('title') ||
      el.getAttribute('name') ||
      (el.innerText || el.textContent || '')
    ).replace(/\s+/g, ' ').trim().slice(0, 100);

    const item = {
      ref,
      tag,
      label,
      rect: {
        x: Math.round(rect.x),
        y: Math.round(rect.y),
        w: Math.round(rect.width),
        h: Math.round(rect.height),
      },
    };
    if (type) item.type = type;
    if (role) item.role = role;
    if (tag === 'a' && el.href) item.href = el.href.slice(0, 200);
    if ('value' in el && typeof el.value === 'string' && el.value && type !== 'password') {
      item.value = el.value.slice(0, 120);
    }
    if (el.disabled) item.disabled = true;
    elements.push(item);
  }

  const bodyText = ((document.body && document.body.innerText) || '')
    .replace(/\n{3,}/g, '\n\n')
    .trim()
    .slice(0, maxTextChars);

  return {
    url: location.href,
    title: document.title,
    viewport: { width: window.innerWidth, height: window.innerHeight },
    element_count: elements.length,
    elements,
    text: bodyText,
  };
}"""


def start_options(start: Any, *, actor: str | None, silent: bool | None) -> dict[str, Any]:
    """Forward explicit launch options only to managers that accept them."""
    options = {k: v for k, v in (("actor", actor), ("silent", silent)) if v is not None}
    if not options:
        return {}
    params = inspect.signature(start).parameters
    if any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return options
    return {k: v for k, v in options.items() if k in params and params[k].kind != inspect.Parameter.POSITIONAL_ONLY}


@dataclass
class RunningBrowser:
    profile_id: str
    profile: BrowserProfile
    process: subprocess.Popen
    cdp_port: int
    user_data_dir: Path
    started_at: float = field(default_factory=time.time)
    headless: bool = False
    timezone: str | None = None
    locale: str | None = None
    webrtc_ip: str | None = None
    proxy: str | None = None
    proxy_warning: str | None = None
    relay: ProxyRelay | None = field(default=None, repr=False)
    clash_node: str | None = None
    clash_port: int | None = None
    fingerprint_rotated: bool = False
    # Lazily attached Playwright handles
    pw_manager: Any = None  # Only for callers supplying a private, profile-owned driver.
    pw_browser: Any = None
    pw_context: Any = None
    pw_idle_task: asyncio.Task | None = field(default=None, repr=False)
    active_page_idx: int = 0
    human_patched_pages: set[int] = field(default_factory=set)
    rss_mb: float = 0.0
    commit_mb: float = 0.0
    proc_count: int = 1
    eco_mode: bool = False
    last_trimmed_at: float | None = None
    last_v8_purged_at: float | None = None
    auto_minimized_at: float | None = None
    last_foreground_at: float = field(default_factory=time.monotonic)
    tree_pids: list[int] = field(default_factory=list, repr=False)
    foreground: bool = False
    reap_task: asyncio.Task | None = field(default=None, repr=False)
    identity: WindowIdentity | None = field(default=None, repr=False)
    identity_task: asyncio.Task | None = field(default=None, repr=False)
    silent: bool = False
    _hidden_after_show: bool = field(default=False, repr=False)
    last_live_png: bytes | None = field(default=None, repr=False)
    last_live_png_at: float = 0.0
    active_actions: int = 0
    active_cdp_clients: int = 0
    _stderr_chunks: deque[bytes] = field(default_factory=lambda: deque(maxlen=4), repr=False)
    _stderr_thread: threading.Thread | None = field(default=None, repr=False)

    def _drain_stderr(self) -> None:
        stream = self.process.stderr
        if not isinstance(stream, io.IOBase):
            return
        chunks = self._stderr_chunks

        def drain() -> None:
            # Read short writes immediately, even if Chrome keeps the pipe open.
            read = getattr(stream, "read1", stream.read)
            with suppress(OSError, ValueError):
                while True:
                    chunk = read(1024)
                    if not isinstance(chunk, (bytes, bytearray)) or not chunk:
                        break
                    # Pack partial reads so a burst of short lines doesn't evict the tail.
                    if chunks and len(chunks[-1]) < 1024:
                        space = 1024 - len(chunks[-1])
                        chunks[-1] += chunk[:space]
                        chunk = chunk[space:]
                    if chunk:
                        chunks.append(bytes(chunk))

        self._stderr_thread = threading.Thread(target=drain, name=f"fpb-stderr-{self.profile_id}", daemon=True)
        self._stderr_thread.start()

    def stderr_tail(self, max_chars: int = 500) -> str:
        if max_chars <= 0:
            return ""
        return b"".join(tuple(self._stderr_chunks)).decode("utf-8", errors="replace")[-max_chars:]

    @property
    def cdp_url(self) -> str:
        return f"http://127.0.0.1:{self.cdp_port}"

    def is_alive(self) -> bool:
        return self.process.poll() is None

    def summary(self) -> dict[str, Any]:
        return {
            "profile_id": self.profile_id,
            "name": self.profile.name,
            "seed": self.profile.seed,
            "platform": self.profile.platform,
            "pid": self.process.pid,
            "rss_mb": self.rss_mb,
            "commit_mb": self.commit_mb,
            "proc_count": self.proc_count,
            "eco_mode": self.eco_mode,
            "cdp_port": self.cdp_port,
            "cdp_url": self.cdp_url,
            "headless": self.headless,
            "silent": self.silent,
            "timezone": self.timezone,
            "locale": self.locale,
            "webrtc_ip": self.webrtc_ip,
            "proxy": self.proxy,
            "proxy_warning": self.proxy_warning,
            "clash_node": self.clash_node,
            "clash_port": self.clash_port,
            "fingerprint_rotated": self.fingerprint_rotated,
            "humanize": self.profile.humanize,
            "uptime_s": round(time.time() - self.started_at, 1),
            "alive": self.is_alive(),
        }


class BrowserManager:
    """Manages persistent profiles and unlimited concurrent Chromium 159 instances."""

    def __init__(
        self,
        store: ProfileStore | None = None,
        *,
        groups: GroupStore | None = None,
        proxies: ProxyStore | None = None,
        clash: ClashManager | None = None,
        settings: SettingsStore | None = None,
        audit: AuditStore | None = None,
        kernels: KernelManager | None = None,
        extensions: ExtensionStore | None = None,
        bookmarks: BookmarkStore | None = None,
        process_guard: ProfileProcessGuard | None = None,
        syncer: Any | None = None,
        api_port: int = DEFAULT_API_PORT,
        base_cdp_port: int = BASE_CDP_PORT,
        binary_override: str | None = None,
    ):
        sanitize_no_proxy_env()
        self.store = store or ProfileStore()
        self.groups = groups or GroupStore()
        self.proxies = proxies or ProxyStore()
        self.clash = clash or ClashManager()

        storage = getattr(self.store, "storage", None)
        db_path = getattr(self.store, "db_path", None)
        data_dir = db_path.parent if isinstance(db_path, Path) else None

        self.settings = settings or (
            SettingsStore(storage=storage) if storage is not None else SettingsStore(db_path=db_path)
        )
        self.audit = audit or (
            AuditStore(storage=storage) if storage is not None else AuditStore(db_path=db_path)
        )
        self.kernels = kernels or KernelManager(settings=self.settings)
        self.extensions = extensions or ExtensionStore(
            extensions_dir=(data_dir / "extensions") if data_dir is not None else None,
            storage=storage,
            db_path=None if storage is not None else db_path,
        )
        self.bookmarks = bookmarks or (
            BookmarkStore(storage=storage) if storage is not None else BookmarkStore(db_path=db_path)
        )
        max_conc = int(self.settings.get("max_concurrent_launches", 6) or 6)
        self.process_guard = process_guard or ProfileProcessGuard(max_concurrent_launches=max_conc)
        self.syncer = syncer
        self._port_mirror: Any | None = None
        self._compat_port: int | None = None

        self._api_port = api_port
        self._next_port = base_cdp_port
        self._binary_override = binary_override
        self._running: dict[str, RunningBrowser] = {}
        self._pending_spawns: dict[str, RunningBrowser] = {}
        self._retired: dict[str, RunningBrowser] = {}
        self._locks: dict[str, asyncio.Lock] = {}
        self._shutdown_lock = asyncio.Lock()
        self._pw_lock = asyncio.Lock()
        self._pw: Any = None
        self._stats_valid_until = 0.0
        self._memory_lock = asyncio.Lock()
        self._last_arranged_at: float = 0.0
        self._governor_task: asyncio.Task | None = None
        self._spawn_lock = asyncio.Lock()
        self._next_spawn_at = 0.0
        self._live_shot_tasks: dict[str, asyncio.Task[bytes]] = {}

        # Remove stale lock files left behind by previously crashed processes
        profiles_dir = getattr(self.store, "_dir", None)
        if profiles_dir is not None:
            try:
                cleanup_stale_locks(profiles_dir, kill_orphans=False)
            except Exception as exc:
                logger.debug("Stale lock cleanup skipped: %s", exc)

    def _record_audit(
        self,
        action: str,
        *,
        target_type: str = "profile",
        target_id: str = "",
        actor: str = "local",
        detail: dict[str, Any] | str | None = None,
    ) -> None:
        try:
            self.audit.record(
                action,
                target_type=target_type,
                target_id=target_id,
                actor=actor,
                detail=detail,
            )
        except Exception as exc:
            logger.debug("Audit record failed for %s (%s): %s", action, target_id, exc)

    def _active_compat_port(self) -> int | None:
        mirror = self._port_mirror
        if mirror is not None and getattr(mirror, "running", False):
            port = getattr(mirror, "port", None)
            if isinstance(port, int) and port > 0:
                return port
        if self._compat_port is not None and self._compat_port > 0:
            return self._compat_port
        if self.settings.get("bitbrowser_compat_port_enabled", False):
            cfg_port = int(self.settings.get("bitbrowser_compat_port", 54345) or 54345)
            return cfg_port if cfg_port > 0 else None
        return None

    def _sync_prelaunch_bookmarks(self, profile: BrowserProfile, user_data_dir: Path) -> None:
        """Apply associated bookmark templates offline before launching Chromium."""
        template_ids: list[str] = []
        raw_profile_bm = getattr(profile, "bookmark_template_id", None)
        if isinstance(raw_profile_bm, str) and raw_profile_bm.strip():
            template_ids.append(raw_profile_bm.strip())
        raw_profile_bms = getattr(profile, "bookmark_template_ids", None)
        if isinstance(raw_profile_bms, list):
            template_ids.extend(str(x).strip() for x in raw_profile_bms if str(x).strip())

        per_profile_cfg = self.settings.get(f"profile_bookmarks:{profile.id}", [])
        if isinstance(per_profile_cfg, list):
            template_ids.extend(str(x).strip() for x in per_profile_cfg if str(x).strip())
        elif isinstance(per_profile_cfg, str) and per_profile_cfg.strip():
            template_ids.append(per_profile_cfg.strip())

        default_bms = self.settings.get("default_bookmark_template_ids", [])
        if isinstance(default_bms, list):
            template_ids.extend(str(x).strip() for x in default_bms if str(x).strip())

        for tid in dict.fromkeys(template_ids):
            try:
                if self.bookmarks.get(tid) is not None:
                    self.bookmarks.apply_to_profile(
                        tid,
                        user_data_dir,
                        is_running=False,
                        merge=True,
                    )
            except Exception as exc:
                logger.warning("Pre-launch bookmark sync skipped for %s (template=%s): %s", profile.id, tid, exc)

    def _lock_for(self, profile_id: str) -> asyncio.Lock:
        lock = self._locks.get(profile_id)
        if lock is None:
            lock = asyncio.Lock()
            self._locks[profile_id] = lock
        return lock

    def _allocate_port(self) -> int:
        used = {r.cdp_port for r in self._running.values() if r.is_alive()}
        for _ in range(500):
            port = self._next_port
            self._next_port += 1
            if self._next_port > 29999:
                self._next_port = BASE_CDP_PORT
            if port in used:
                continue
            try:
                with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                    s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
        raise RuntimeError("No free loopback port available for Chromium CDP")

    async def _wait_for_cdp(
        self, port: int, timeout: float = 15.0, *, proc: subprocess.Popen | None = None,
    ) -> dict[str, Any] | None:
        deadline = time.monotonic() + timeout
        delay = 0.1
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=1.5)) as session:
            while time.monotonic() < deadline:
                if proc is not None and proc.poll() is not None:
                    return None
                try:
                    async with session.get(f"http://127.0.0.1:{port}/json/version") as resp:
                        if resp.status == 200:
                            return await resp.json()
                except Exception:
                    pass
                await asyncio.sleep(delay)
                delay = min(delay * 1.5, 0.5)
        return None

    def _remove_running(self, profile_id: str) -> RunningBrowser | None:
        rb = self._running.pop(profile_id, None)
        if rb is not None:
            rb.last_live_png = None
            rb.last_live_png_at = 0.0
            self._live_shot_tasks.pop(profile_id, None)
            self._stats_valid_until = 0.0
            if rb.identity_task is not None:
                rb.identity_task.cancel()
        task = self._governor_task
        if not self._running and task is not None:
            self._governor_task = None
            if task is not asyncio.current_task(loop=task.get_loop()):
                task.cancel()
        return rb

    def get_running(self, profile_id: str) -> RunningBrowser | None:
        rb = self._running.get(profile_id)
        if rb and not rb.is_alive():
            self._remove_running(profile_id)
            self.process_guard.release_profile(profile_id)
            self._retired[profile_id] = rb
            if rb.process.stderr:
                try:
                    rb.process.stderr.close()
                except OSError as exc:
                    logger.debug("Could not close browser stderr for %s: %s", profile_id, exc)
            self._schedule_reap(profile_id)
            return None
        return rb

    def _schedule_reap(self, profile_id: str) -> asyncio.Task | None:
        rb = self._retired.get(profile_id)
        if rb is None:
            return None
        if rb.reap_task is None or rb.reap_task.done():
            try:
                loop = asyncio.get_running_loop()
            except RuntimeError:
                # A synchronous status read can precede the next async start/stop.
                return None
            rb.reap_task = loop.create_task(self._reap_exited(rb))
        return rb.reap_task

    async def _reap_exited(self, rb: RunningBrowser) -> None:
        # Never send Browser.close or kill a numeric PID after its process exited.
        pid = rb.profile_id
        await asyncio.gather(
            self._detach_syncer(pid), self._detach_playwright(rb), self._release_routes(pid, rb.relay),
            self._close_identity(rb),
        )
        self._retired.pop(pid, None)

    async def _release_routes(self, profile_id: str, relay: ProxyRelay | None) -> None:
        if relay:
            try:
                await relay.close()
            except Exception:
                logger.exception("Could not close relay for %s", profile_id)
        try:
            await self.clash.release_for_profile(profile_id)
        except Exception:
            logger.exception("Could not release Clash listener for %s", profile_id)

    @staticmethod
    def _update_telemetry(rb: RunningBrowser, stats: dict[str, Any]) -> None:
        rb.rss_mb = stats["rss_mb"]
        rb.commit_mb = stats["commit_mb"]
        rb.proc_count = stats["proc_count"]
        rb.tree_pids = stats["pids"]

    def _on_foreground(self, pid: int) -> None:
        """React to a focus transition without waiting for the next governor tick."""
        now = time.monotonic()
        for rb in self._running.values():
            focused = pid == rb.process.pid or pid in rb.tree_pids
            if focused or rb.foreground:
                rb.last_foreground_at = now  # start the grace period on focus loss
            if focused and (not rb.foreground or rb.eco_mode) and rb.is_alive():
                # Never act on cached child PIDs; re-enumerate this tree on promotion.
                if set_process_tree_eco_qos(rb.process.pid, False):
                    rb.eco_mode = False
            rb.foreground = focused

    def conflict_runtime_key(self) -> tuple:
        """Only runtime fields consumed by detect_proxy_conflicts, without telemetry."""
        return tuple((rb.profile_id, rb.clash_node, rb.webrtc_ip)
                     for rb in self._running.values() if rb.is_alive())

    def list_running(self) -> list[dict[str, Any]]:
        for profile_id in list(self._running):
            self.get_running(profile_id)
        if self._running and time.monotonic() >= self._stats_valid_until:
            stats = get_multi_process_tree_stats([rb.process.pid for rb in self._running.values()])
            for rb in self._running.values():
                if tree := stats.get(rb.process.pid):
                    self._update_telemetry(rb, tree)
            self._stats_valid_until = time.monotonic() + 1.5
        return [rb.summary() for rb in self._running.values()]

    def note_windows_arranged(self) -> None:
        self._last_arranged_at = time.monotonic()

    def _in_flight_commit_mb(self) -> float:
        now_wall = time.time()
        # Popen releases the launch lock before CDP readiness. Include those
        # processes without publishing them as usable browsers in _running.
        reserved = 0.0
        for rb in (*self._running.values(), *self._pending_spawns.values()):
            if 0.0 <= now_wall - rb.started_at < 8.0 and rb.commit_mb < 420.0 and rb.is_alive():
                reserved += max(0.0, 420.0 - rb.commit_mb)
        return reserved

    def _effective_dwm_guard_mb(self) -> float:
        with suppress(ValueError):
            override = float(os.environ.get("FPB_DWM_GUARD_MB", "0"))
            if math.isfinite(override) and override >= 500:
                return override
        return float(self.settings.get("dwm_guard_mb", 900) or 900)

    async def _check_launch_memory(self, *, headless: bool = False) -> None:
        min_free = int(self.settings.get("min_free_commit_mb", 3800) or 0)
        if min_free <= 0:
            return

        def sample() -> tuple[float, float, float]:
            mem = get_system_memory_status()
            raw_avail = float(mem.get("commit_avail_mb") or 0)
            in_flight = self._in_flight_commit_mb()
            # Zero means unavailable telemetry, not an exhausted reservation.
            eff_avail = max(1.0, raw_avail - in_flight) if raw_avail > 0 else 0.0
            return eff_avail, in_flight, get_dwm_commit_mb()

        dwm_limit = self._effective_dwm_guard_mb()
        dwm_soft = max(700.0, dwm_limit - 200.0)
        eff_avail, in_flight, dwm_mb = sample()
        if (0 < eff_avail < min_free + 900 or (not headless and dwm_mb >= dwm_soft)) and self._running:
            await self._manage_memory(automatic=True)
            eff_avail, in_flight, dwm_mb = sample()
        if 0 < eff_avail < min_free:
            extra = f"已为启动中的窗口预留 {in_flight:.0f} MB。" if in_flight >= 1.0 else ""
            raise RuntimeError(
                f"防黑屏虚拟内存保护已触发：系统剩余可用提交内存仅 {eff_avail:.0f} MB"
                f"（安全阈值 {min_free} MB）。{extra}请先点击『释放内存』或关闭部分高占内存程序后再启动新窗口。"
            )
        has_headed_windows = any(
            not rb.headless and rb.is_alive()
            for rb in (*self._running.values(), *self._pending_spawns.values())
        )
        if not headless and has_headed_windows and dwm_mb >= dwm_limit:
            raise RuntimeError(
                f"防黑屏虚拟内存保护已触发：桌面窗口管理器 (dwm.exe) 提交内存已达 {dwm_mb:.0f} MB"
                f"（安全阈值 {dwm_limit:.0f} MB）。请先最小化或关闭部分浏览器窗口，待桌面内存占用下降后再启动新窗口。"
            )

    async def trim_memory(
        self, profile_id: str | None = None, include_foreground: bool = False,
    ) -> dict[str, Any]:
        """Manually trim managed browsers, bypassing the automatic trim cooldown."""
        return await self._manage_memory(profile_id, include_foreground, automatic=False)

    async def _purge_browser_v8_commit(self, rb: RunningBrowser) -> bool:
        """Ask Chromium to release V8 memory without attaching a Playwright session."""
        purged = False

        async def purge(ws_url: str) -> dict[str, Any]:
            nonlocal purged
            async with session.ws_connect(ws_url) as ws:
                if rb.foreground or rb.pw_browser is not None or not rb.is_alive():
                    return {}
                await ws.send_json({"id": 1, "method": "Memory.forciblyPurgeJavaScriptMemory"})
                reply = await ws.receive_json()
                if reply.get("id") != 1:
                    return {}
                if "result" in reply and "error" not in reply:
                    purged = True
                return reply

        try:
            # ClientTimeout alone does not bound reads after the WebSocket upgrade.
            async with asyncio.timeout(1.2), aiohttp.ClientSession(
                trust_env=False, timeout=aiohttp.ClientTimeout(total=1.2),
            ) as session:
                async with session.get(f"{rb.cdp_url}/json/version") as resp:
                    ws_url = (await resp.json())["webSocketDebuggerUrl"]
                reply = await purge(ws_url)
                # Chromium 159 exposes this command on renderer targets only.
                if reply.get("error", {}).get("code") == -32601:
                    async with session.get(f"{rb.cdp_url}/json/list") as resp:
                        targets = await resp.json()
                    for target in targets:
                        if target.get("type") == "page" and target.get("webSocketDebuggerUrl"):
                            await purge(target["webSocketDebuggerUrl"])
        except Exception:
            # A tab can close after another renderer has already acknowledged.
            pass
        if purged:
            rb.last_v8_purged_at = time.monotonic()
        return purged

    async def _relieve_background_memory(
        self, browsers: list[RunningBrowser], synced: set[str], *, automatic: bool, pressure: str,
        dwm_mb: float, dwm_emergency: float, oversized: set[str],
    ) -> None:
        """Limit visible DWM surfaces and release private commit, independently of WS trimming."""
        urgent = dwm_mb >= 700.0 or pressure == "critical" or bool(oversized)
        max_visible_bg: int | None = None
        if urgent:
            max_visible_bg = 2
        elif (
            dwm_mb >= 560.0 or pressure == "elevated"
            or sum(1 for b in browsers if not b.headless and not b.silent and b.is_alive()) > 10
        ):
            max_visible_bg = 6

        def preserve_layout() -> bool:
            return (
                automatic and self._last_arranged_at > 0.0 and dwm_mb < dwm_emergency
                and pressure != "critical" and not oversized
                and time.monotonic() - self._last_arranged_at < 120.0
            )

        def eligible(rb: RunningBrowser) -> bool:
            return (
                self._running.get(rb.profile_id) is rb and rb.is_alive() and not rb.foreground
                and rb.pw_browser is None and rb.profile_id not in synced
                and time.time() - rb.started_at >= 20.0
            )

        if max_visible_bg is not None and sys.platform == "win32" and not preserve_layout():
            visible = []
            for rb in browsers:
                if rb.headless or rb.silent or not eligible(rb):
                    continue
                if await asyncio.to_thread(count_unminimized_browser_windows, rb.process.pid) > 0:
                    visible.append(rb)
            excess = len(visible) - max_visible_bg
            min_idle = 15.0 if not automatic or urgent else 75.0
            for rb in sorted(visible, key=lambda b: b.last_foreground_at):
                # Enumeration yields to the UI; focus or a new layout may have changed.
                if excess <= 0 or preserve_layout():
                    break
                lock = self._lock_for(rb.profile_id)
                if rb.silent or lock.locked() or not eligible(rb) or time.monotonic() - rb.last_foreground_at < min_idle:
                    continue
                # Don't race SW_HIDE: minimizing a hidden window creates a taskbar button.
                async with lock:
                    if await asyncio.to_thread(minimize_browser_window_noactive, rb.process.pid) > 0:
                        rb.auto_minimized_at = time.monotonic()
                        excess -= 1

        if pressure in ("elevated", "critical") or dwm_mb >= dwm_emergency or oversized:
            now = time.monotonic()
            candidates = [
                rb for rb in browsers if (rb.commit_mb >= 180.0 or rb.profile_id in oversized) and eligible(rb)
                and (rb.last_v8_purged_at is None or now - rb.last_v8_purged_at >= 90.0)
            ]
            for rb in sorted(candidates, key=lambda b: (b.profile_id in oversized, b.commit_mb), reverse=True)[:4]:
                if eligible(rb):
                    await self._purge_browser_v8_commit(rb)

    async def _manage_memory(
        self, profile_id: str | None = None, include_foreground: bool = False, *, automatic: bool,
        emergency_guard: bool = False,
    ) -> dict[str, Any]:
        async with self._memory_lock:
            ids = list(self._running) if profile_id is None else [profile_id]
            browsers = [rb for pid in ids if (rb := self.get_running(pid)) is not None]
            roots = [rb.process.pid for rb in browsers]
            stats = await asyncio.to_thread(get_multi_process_tree_stats, roots) if roots else {}
            synced = set()
            if self.syncer is not None:
                status = self.syncer.status()
                if status.get("running"):
                    synced.update(status.get("slave_ids") or ())
                    synced.add(status.get("master_id"))

            pressure = get_system_memory_status().get("pressure", "normal") if automatic else "normal"
            enabled = not automatic or self.settings.get("auto_memory_trim", True)
            dwm_mb = get_dwm_commit_mb() if profile_id is None and (enabled or emergency_guard) else 0.0
            # Only the periodic governor may override the preference, not
            # launch preflight or a targeted trim. Sample before WS trimming
            # reduces RSS, and use current child PIDs to exclude the foreground.
            oversized: set[str] = set()
            if emergency_guard:
                foreground = get_foreground_pid()
                for rb in browsers:
                    tree = stats.get(rb.process.pid)
                    if tree and tree["alive"]:
                        if tree["rss_mb"] >= 1800.0 and foreground not in tree["pids"]:
                            oversized.add(rb.profile_id)
                    elif rb.rss_mb >= 1800.0 and not rb.foreground and rb.is_alive():
                        oversized.add(rb.profile_id)
            dwm_emergency = max(750.0, round(self._effective_dwm_guard_mb() * (750.0 / 900.0), 2))
            emergency = emergency_guard and (dwm_mb >= dwm_emergency or pressure == "critical" or bool(oversized))
            should_trim = emergency or (enabled and (not automatic or len(browsers) >= 4 or pressure != "normal"))
            trimmed = skipped = 0
            before = after = freed = 0.0
            for rb in browsers:
                root = rb.process.pid
                if automatic and rb.silent and not rb.headless and sys.platform == "win32":
                    # Re-hide new popups, but never race a takeover or wait on a launch lock.
                    lock = self._lock_for(rb.profile_id)
                    if not lock.locked() and self.get_running(rb.profile_id) is rb:
                        async with lock:
                            try:
                                await asyncio.to_thread(set_windows_silent_by_pids, [root], True, activate=False)
                            except Exception:
                                logger.debug("Could not hide new browser windows", exc_info=True)
                tree = stats.get(root)
                if not tree or not tree["alive"] or self.get_running(rb.profile_id) is not rb:
                    continue
                self._update_telemetry(rb, tree)
                pids = tree["pids"]
                now = time.monotonic()
                focused = get_foreground_pid() in pids
                was_focused = rb.foreground
                if focused or was_focused:
                    rb.last_foreground_at = now
                rb.foreground = focused
                active = (
                    time.time() - rb.started_at < 12.0 or rb.pw_browser is not None
                    or rb.profile_id in synced or focused
                )
                eco = enabled and not active
                if rb.eco_mode != eco or (focused and not was_focused):
                    changed = await asyncio.to_thread(set_process_tree_eco_qos, root, eco, tree_pids=pids)
                    if changed:
                        rb.eco_mode = eco
                    # Focus can change while the worker thread is applying EcoQoS.
                    if eco and (fg_pid := get_foreground_pid()) in pids:
                        self._on_foreground(fg_pid)
                        active = True
                if active and not include_foreground:
                    skipped += 1
                    continue
                if not should_trim or (automatic and (
                    now - rb.last_foreground_at < (15.0 if emergency else 60.0)
                    or (rb.last_trimmed_at is not None and now - rb.last_trimmed_at < 180.0)
                )):
                    continue
                if self.get_running(rb.profile_id) is not rb:
                    continue
                result = await asyncio.to_thread(
                    trim_process_tree_memory, root, tree_pids=pids, include_foreground=include_foreground,
                )
                rb.last_trimmed_at = time.monotonic()
                if result["trimmed_pids"]:
                    # Protected PIDs are excluded from both working-set readings.
                    rb.rss_mb = round(max(0.0, rb.rss_mb - result["freed_ws_mb"]), 2)
                    trimmed += 1
                    before += result["before_ws_mb"]
                    after += result["after_ws_mb"]
                    freed += result["freed_ws_mb"]
            sys_mem = get_system_memory_status()
            if (enabled or emergency) and profile_id is None:
                await self._relieve_background_memory(
                    browsers, synced, automatic=automatic, dwm_mb=dwm_mb, dwm_emergency=dwm_emergency, oversized=oversized,
                    pressure=pressure if emergency else sys_mem.get("pressure", "normal"),
                )
            return {
                "trimmed_profiles": trimmed, "skipped_active": skipped,
                "before_ws_mb": round(before, 2), "after_ws_mb": round(after, 2),
                "freed_ws_mb": round(freed, 2), "system_memory": sys_mem,
            }

    async def _memory_governor(self) -> None:
        try:
            with watch_foreground(self._on_foreground):
                next_trim = time.monotonic() + 4.0
                while self._running and self._governor_task is asyncio.current_task():
                    await asyncio.sleep(0.5)
                    for pid in list(self._running):
                        self.get_running(pid)
                    if not self._running or time.monotonic() < next_trim:
                        continue
                    next_trim = time.monotonic() + 4.0
                    try:
                        await self._manage_memory(automatic=True, emergency_guard=True)
                        if self.settings.get("auto_hibernate_enabled", False):
                            from .hibernation import get_hibernation_coordinator

                            await get_hibernation_coordinator(self).reclaim_idle_windows()
                    except Exception:
                        logger.exception("Background memory management failed")
        finally:
            if self._governor_task is asyncio.current_task():
                self._governor_task = None

    async def _watch_identity(self, rb: RunningBrowser) -> None:
        start = time.monotonic()
        for delay in (0.15, 0.4, 0.9, 2.0, 4.0):
            await asyncio.sleep(max(0, start + delay - time.monotonic()))
            if self.get_running(rb.profile_id) is not rb or rb.identity is None or rb.silent:
                return
            try:
                await asyncio.to_thread(rb.identity.refresh)
            except Exception:
                logger.debug("Could not update profile taskbar icon", exc_info=True)

    @staticmethod
    async def _close_identity(rb: RunningBrowser) -> None:
        if rb.identity_task is not None:
            await asyncio.gather(rb.identity_task, return_exceptions=True)
            rb.identity_task = None
        if rb.identity is not None:
            try:
                await asyncio.to_thread(rb.identity.close)
            except Exception:
                logger.debug("Could not detach profile taskbar icon", exc_info=True)
            rb.identity = None

    async def _apply_visibility_unlocked(
        self, rb: RunningBrowser, *, visible: bool, focus: bool,
    ) -> dict[str, Any]:
        """Apply a visibility change while holding this profile's lifecycle lock."""
        if sys.platform != "win32":
            return {"ok": False, "profile_id": rb.profile_id, "supported": False,
                    "visible": True, "silent": False, "affected": 0}
        res = await asyncio.to_thread(
            set_windows_silent_by_pids, [rb.process.pid], not visible, activate=bool(visible and focus),
        )
        if visible or res.get("affected"):
            rb._hidden_after_show = not visible
        rb.silent = not visible
        if visible and rb.identity is not None:
            try:
                await asyncio.to_thread(rb.identity.refresh, focus=bool(focus))
            except Exception:
                logger.debug("Could not refresh taskbar identity after showing window", exc_info=True)
        self._record_audit(
            "browser.visibility", target_id=rb.profile_id, detail={"visible": visible, "silent": rb.silent},
        )
        return {"ok": True, "profile_id": rb.profile_id, "visible": visible, "silent": rb.silent,
                "affected": res.get("affected", 0)}

    async def set_window_visibility(
        self, profile_id: str, *, visible: bool, focus: bool = True,
    ) -> dict[str, Any]:
        """Show or hide a running headed browser without replacing its process or tabs."""
        async with self._lock_for(profile_id):
            rb = self.get_running(profile_id)
            if rb is None:
                raise ValueError("该环境尚未运行")
            if rb.headless:
                if visible:
                    raise ValueError("当前为无头模式 (--headless)，无法直接显示窗口，请使用有界面的静默模式启动。")
                return {"ok": True, "profile_id": profile_id, "visible": False, "silent": False,
                        "headless": True, "affected": 0}
            return await self._apply_visibility_unlocked(rb, visible=visible, focus=focus)

    async def batch_set_window_visibility(
        self, profile_ids: list[str] | None = None, *, visible: bool, focus: bool = False,
    ) -> dict[str, Any]:
        if profile_ids is None:
            profile_ids = [r["profile_id"] for r in self.list_running() if not r.get("headless")]
        updated: list[str] = []
        skipped: list[str] = []
        affected = 0
        for pid in dict.fromkeys(profile_ids):
            rb = self.get_running(pid)
            if rb is None or rb.headless:
                skipped.append(pid)
                continue
            try:
                result = await self.set_window_visibility(pid, visible=visible, focus=focus and not updated)
            except ValueError:  # The profile may have stopped while waiting for its lock.
                skipped.append(pid)
                continue
            if not result["ok"] or result.get("headless"):
                skipped.append(pid)
                continue
            updated.append(pid)
            affected += result["affected"]
        return {"ok": True, "visible": visible, "silent": not visible, "updated": updated,
                "skipped": skipped, "affected_windows": affected}

    async def focus(self, profile_id: str) -> dict[str, Any]:
        async with self._lock_for(profile_id):
            rb = self.get_running(profile_id)
            if rb is None:
                raise ValueError("该环境尚未运行")
            count = 0
            if rb.silent and not rb.headless:
                result = await self._apply_visibility_unlocked(rb, visible=True, focus=True)
                count = result["affected"]
            elif not rb.headless and sys.platform == "win32" and rb.identity is not None:
                count = await asyncio.to_thread(rb.identity.refresh, focus=True)
            return {"ok": True, "profile_id": profile_id, "focused": count}

    async def start(
        self,
        profile_id: str,
        *,
        headless: bool | None = None,
        rotate_fingerprint: bool | None = None,
        silent: bool | None = None,
        actor: str = "manual",
    ) -> dict[str, Any]:
        """Launch a persistent profile (or return existing running instance)."""
        async with self._lock_for(profile_id):
            if self._shutdown_lock.locked():
                raise RuntimeError("Cannot launch profiles during shutdown")
            existing = self.get_running(profile_id)
            if existing:
                if not existing.headless and sys.platform == "win32":
                    if silent is False and existing.silent:
                        await self._apply_visibility_unlocked(existing, visible=True, focus=True)
                    elif silent is True and not existing.silent:
                        await self._apply_visibility_unlocked(existing, visible=False, focus=False)
                info = existing.summary()
                info["already_running"] = True
                info["fingerprint_rotated"] = False
                return info

            # Clash and sync use profile IDs, not process IDs. Finish the old
            # generation before acquiring resources for its replacement.
            if cleanup := self._schedule_reap(profile_id):
                await asyncio.shield(cleanup)

            profile = self.store.get(profile_id)
            if profile is None:
                raise KeyError(f"Profile {profile_id!r} not found")

            async with self.process_guard.launch_slot():
                port = self._allocate_port()
                user_data_dir = self.store.user_data_dir(profile_id)
                self.process_guard.acquire_start(profile_id, user_data_dir)

                clash_binding = None
                relay = None
                proc: subprocess.Popen | None = None
                try:
                    should_rotate = (
                        bool(rotate_fingerprint)
                        if rotate_fingerprint is not None
                        else (
                            bool(getattr(profile, "auto_rotate_fingerprint", False))
                            or bool(self.settings.get("default_auto_rotate_fingerprint", False))
                        )
                    )
                    previous_seed = profile.seed
                    if should_rotate:
                        profile = await asyncio.to_thread(self.store.rotate_seed, profile_id)
                    # Resolve proxy: Clash > Dynamic Extracting-IP > Proxy Pool > inline profile.proxy
                    proxy_override: str | None = None
                    if profile.clash_node or profile.clash_filter:
                        clash_binding = await self.clash.allocate_for_profile(
                            profile_id,
                            clash_node=profile.clash_node,
                            clash_filter=profile.clash_filter,
                            clash_sub=profile.clash_sub,
                        )
                        proxy_override = clash_binding.proxy_url
                    elif profile.dynamic_proxy_url:
                        extracted = await async_extract_dynamic_proxy(
                            profile.dynamic_proxy_url,
                            template_vars={
                                "profile_id": profile.id,
                                "profile_name": profile.name,
                                "seq_no": profile.seq_no,
                            },
                        )
                        proxy_override = extracted["proxy_url"]
                    elif profile.proxy_id:
                        pitem = self.proxies.get(profile.proxy_id)
                        if not pitem:
                            raise KeyError(f"Saved proxy {profile.proxy_id!r} not found in proxy pool")
                        proxy_override = pitem.to_url()

                    upstream = None
                    warning = None
                    effective = proxy_override if proxy_override is not None else profile.proxy
                    if effective:
                        try:
                            upstream = Upstream.parse(normalize_proxy_url(effective))
                        except ValueError:
                            raise ValueError("代理配置无效，请检查协议、地址、端口及账号密码编码") from None
                        # A Mihomo binding is already the final local listener.
                        dialer_cfg = "direct" if clash_binding else str(
                            self.settings.get("proxy_chain_dialer", "auto") or "auto"
                        )
                        warning = await upstream.probe(dialer=dialer_cfg)
                        proxy_override = upstream.address
                        if not clash_binding and (upstream.user is not None or not upstream.is_loopback):
                            relay = ProxyRelay(upstream, dialer=dialer_cfg)
                            proxy_override = await relay.start()

                    # Offline pre-launch bookmark sync (safe because profile is not running yet)
                    await asyncio.to_thread(self._sync_prelaunch_bookmarks, profile, user_data_dir)

                    # Hide local API, MCP, CDP range, Mihomo ports, and active compat port from port scans
                    hidden_ports: list[int | str] = [
                        self._api_port,
                        "9322-9325",
                        "19200-19999",
                        "24000-24999",
                    ]
                    compat_port = self._active_compat_port()
                    if compat_port is not None:
                        hidden_ports.append(compat_port)

                    use_headless = profile.headless if headless is None else headless
                    use_headless = use_headless or any(a.partition("=")[0] == "--headless" for a in profile.extra_args)
                    can_hide = not use_headless and sys.platform == "win32"
                    use_silent = False
                    if can_hide:
                        if silent is not None:
                            use_silent = bool(silent)
                        elif actor in ("api", "ai", "mcp", "rpa", "studio"):
                            use_silent = bool(self.settings.get("ai_default_silent", True))
                    group = None
                    if not use_headless and self.settings.get("open_workbench_tab", True):
                        group = await asyncio.to_thread(self.groups.get, profile.group_id)

                    # Keep the profile lock, proxy and fingerprint across a single fast-exit retry.
                    first_error = ""
                    for attempt in range(2):
                        for name in ("SingletonLock", "SingletonCookie", "SingletonSocket"):
                            with suppress(OSError):
                                (user_data_dir / name).unlink(missing_ok=True)
                        plan = await asyncio.to_thread(
                            build_launch_args,
                            profile,
                            user_data_dir=user_data_dir,
                            cdp_port=port,
                            headless=use_headless,
                            window_visibility_control=can_hide,
                            proxy_override=proxy_override,
                            skip_network_lookup=bool(warning),
                            closed_loopback_ports=[*hidden_ports, port],
                            binary_override=self._binary_override,
                            kernel_manager=self.kernels,
                            settings=self.settings,
                            extension_store=self.extensions,
                            compat_port=compat_port,
                            group_name=group.name if group else None,
                            display_proxy=upstream.address if upstream else None,
                            clash_node=clash_binding.node_name if clash_binding else None,
                        )

                        cmd = [str(plan.binary), *plan.args]
                        logger.info("Starting profile=%s seed=%s port=%d", profile_id, profile.seed, port)

                        # Pace actual spawns, not network preparation or CDP readiness.
                        async with self._spawn_lock:
                            while (delay := self._next_spawn_at - time.monotonic()) > 0:
                                await asyncio.sleep(delay)
                            await self._check_launch_memory(headless=use_headless)
                            spawned_at = time.monotonic()
                            proc = subprocess.Popen(
                                cmd,
                                stdout=subprocess.DEVNULL,
                                stderr=subprocess.PIPE,
                                bufsize=0,
                                creationflags=GROUP_FLAGS,
                                startupinfo=browser_startupinfo(use_silent),
                                env=chromium_env(prefer_igpu=bool(self.settings.get("high_density_mode", True))),
                            )
                            self._next_spawn_at = time.monotonic() + 0.18

                        rb = RunningBrowser(
                            profile_id=profile_id,
                            profile=profile,
                            process=proc,
                            cdp_port=port,
                            user_data_dir=user_data_dir,
                            started_at=time.time(),
                            headless=use_headless,
                            silent=use_silent,
                            timezone=plan.timezone,
                            locale=plan.locale,
                            webrtc_ip=plan.webrtc_ip,
                            proxy=upstream.address if upstream else None,
                            proxy_warning=warning,
                            relay=relay,
                            clash_node=clash_binding.node_name if clash_binding else None,
                            clash_port=clash_binding.port if clash_binding else None,
                            fingerprint_rotated=should_rotate,
                        )
                        rb._drain_stderr()
                        self._pending_spawns[profile_id] = rb
                        # Existing embedders may still implement the two-argument readiness hook.
                        params = inspect.signature(self._wait_for_cdp).parameters
                        accepts_proc = "proc" in params or any(
                            p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values()
                        )
                        wait_options = {"proc": proc} if accepts_proc else {}
                        version_info = await self._wait_for_cdp(port, timeout=20.0, **wait_options)
                        if version_info:
                            break

                        exited = proc.poll() is not None
                        elapsed = time.monotonic() - spawned_at
                        if exited and rb._stderr_thread is not None:
                            # Bound the wait in case a descendant inherited the pipe.
                            await asyncio.to_thread(rb._stderr_thread.join, 0.25)
                        err_tail = rb.stderr_tail(500)
                        if exited and rb._stderr_thread is None and proc.stderr is not None:
                            with suppress(OSError, ValueError):
                                raw = proc.stderr.read()
                                if isinstance(raw, (bytes, bytearray)):
                                    err_tail = raw.decode("utf-8", errors="replace")[-500:]
                        if attempt == 0 and version_info is None and exited and elapsed < 3.5:
                            first_error = err_tail
                            if proc.stderr is not None:
                                with suppress(OSError, ValueError):
                                    proc.stderr.close()
                            proc = None
                            self._pending_spawns.pop(profile_id, None)
                            port = self._allocate_port()
                            continue
                        raise BrowserLaunchError(
                            f"Chromium failed to expose CDP on port {port} for profile {profile_id!r}. "
                            f"{err_tail or first_error}"
                        )

                    self.process_guard.mark_running(profile_id, proc.pid)
                    if rb.silent:
                        await asyncio.to_thread(set_windows_silent_by_pids, [proc.pid], True, activate=False)
                    if relay:
                        relay.watch(proc)
                    if warning and version_info.get("webSocketDebuggerUrl"):
                        try:
                            async with asyncio.timeout(2):
                                await open_diagnostic(version_info["webSocketDebuggerUrl"], profile.name, warning)
                        except Exception:
                            logger.warning("Could not display offline network diagnostic for %s", profile_id)
                    self._running[profile_id] = rb
                    self._stats_valid_until = 0.0
                    if self._governor_task is None or self._governor_task.done():
                        self._governor_task = asyncio.create_task(self._memory_governor())
                    self.store.mark_opened(profile_id)
                    # Automatically restore snapshotted tabs if profile was previously hibernated
                    try:
                        from .hibernation import get_hibernation_coordinator, snapshot_open_tabs

                        hib_coord = get_hibernation_coordinator(self)
                        hib_rec = await asyncio.to_thread(hib_coord.store.get_hibernation, profile_id)
                        if hib_rec is not None:
                            saved_tabs = list(hib_rec.get("tabs") or [])
                            if saved_tabs:
                                open_now = set(await snapshot_open_tabs(rb.cdp_url))
                                for t_url in saved_tabs:
                                    if t_url not in open_now:
                                        with suppress(Exception):
                                            await self.open_tab_stealth(profile_id, t_url, silent=rb.silent)
                            await asyncio.to_thread(hib_coord.store.clear_hibernation, profile_id)
                    except Exception:
                        logger.debug("Hibernation wake check skipped for %s", profile_id, exc_info=True)
                    self._record_audit(
                        "profile.start",
                        target_type="profile",
                        target_id=profile_id,
                        detail={
                            "name": profile.name,
                            "pid": proc.pid,
                            "cdp_port": port,
                            "headless": rb.headless,
                            "silent": rb.silent,
                            "kernel_id": plan.kernel_id,
                            "proxy": bool(plan.proxy),
                            "clash_node": rb.clash_node,
                            "seed": profile.seed,
                            "fingerprint_rotated": should_rotate,
                        },
                    )
                    info = rb.summary()
                    info["ws_url"] = version_info.get("webSocketDebuggerUrl")
                    info["browser_version"] = version_info.get("Browser")
                    info["already_running"] = False
                    if should_rotate:
                        info["previous_seed"] = previous_seed
                    if sys.platform == "win32" and not rb.headless:
                        separate = self.settings.get("separate_taskbar_icons", True)
                        rb.identity = WindowIdentity(proc.pid, profile, user_data_dir, separate=separate)
                        if separate and not rb.silent:
                            rb.identity_task = asyncio.create_task(self._watch_identity(rb))
                    return info
                except (Exception, asyncio.CancelledError):
                    self._remove_running(profile_id)
                    if proc is not None and proc.poll() is None:
                        try:
                            await asyncio.to_thread(
                                self.process_guard.kill_process_tree, proc.pid, grace_timeout=0.5
                            )
                        except Exception:
                            try:
                                proc.kill()
                            except Exception:
                                pass
                    if proc is not None and proc.stderr:
                        try:
                            proc.stderr.close()
                        except Exception:
                            pass
                    try:
                        if relay or clash_binding:
                            await self._release_routes(profile_id, relay)
                    finally:
                        self.process_guard.release_profile(profile_id)
                    raise
                finally:
                    self._pending_spawns.pop(profile_id, None)

    async def batch_start(
        self,
        profile_ids: list[str],
        *,
        headless: bool | None = None,
        rotate_fingerprint: bool | None = None,
        delay_s: float = 0.25,
        silent: bool | None = None,
        actor: str = "manual",
    ) -> list[dict[str, Any]]:
        async def launch(pid: str) -> dict[str, Any]:
            try:
                info = await self.start(
                    pid,
                    headless=headless,
                    rotate_fingerprint=rotate_fingerprint,
                    silent=silent,
                    actor=actor,
                )
                return {"profile_id": pid, "ok": True, "data": info}
            except Exception as exc:
                return {"profile_id": pid, "ok": False, "error": str(exc)}

        # The existing launch semaphore limits concurrent preparations; preserve input order.
        tasks = []
        async with asyncio.TaskGroup() as group:
            for pid in profile_ids:
                if tasks and delay_s > 0:
                    await asyncio.sleep(delay_s)
                tasks.append(group.create_task(launch(pid)))
        return [task.result() for task in tasks]

    async def batch_stop(self, profile_ids: list[str]) -> list[dict[str, Any]]:
        results: list[dict[str, Any]] = []
        for pid in profile_ids:
            stopped = await self.stop(pid)
            results.append({"profile_id": pid, "stopped": stopped})
        return results

    async def _detach_playwright(self, rb: RunningBrowser) -> None:
        idle_task, rb.pw_idle_task = rb.pw_idle_task, None
        if idle_task is not None and idle_task is not asyncio.current_task():
            idle_task.cancel()
        # Release references before yielding: an action arriving during close
        # must not reuse the closing client or have its new client cleared.
        browser, rb.pw_browser = rb.pw_browser, None
        driver, rb.pw_manager = rb.pw_manager, None
        rb.pw_context = None
        rb.human_patched_pages.clear()
        if browser is not None:
            try:
                await browser.close()
            except Exception:
                pass
        if driver is not None:
            try:
                await driver.stop()
            except Exception:
                pass

    def _schedule_idle_playwright_detach(self, rb: RunningBrowser, delay_s: float = 8.0) -> None:
        """Detach Playwright CDP client after AI action idle window so manual browsing has zero Runtime.enable."""
        if rb.pw_idle_task is not None:
            rb.pw_idle_task.cancel()

        async def _auto_detach() -> None:
            try:
                await asyncio.sleep(delay_s)
                while getattr(rb, "active_actions", 0):
                    await asyncio.sleep(delay_s)
                if rb.is_alive() and rb.pw_browser is not None:
                    await self._detach_playwright(rb)
            except asyncio.CancelledError:
                pass

        rb.pw_idle_task = asyncio.create_task(_auto_detach())

    async def open_tab_stealth(
        self, profile_id: str, url: str, *, silent: bool | None = None,
    ) -> dict[str, Any]:
        """Open a new tab via transient raw CDP Target.createTarget without Playwright Runtime.enable."""
        rb = self.get_running(profile_id)
        if rb is None:
            await self.start(profile_id, silent=silent, actor="ai")
            rb = self.get_running(profile_id)
            if rb is None:
                raise RuntimeError(f"Profile {profile_id!r} failed to start")
        async with aiohttp.ClientSession(trust_env=False, timeout=aiohttp.ClientTimeout(total=4.0)) as session:
            async with session.get(f"{rb.cdp_url}/json/version") as resp:
                data = await resp.json()
                ws_url = data.get("webSocketDebuggerUrl")
            if not ws_url:
                raise RuntimeError("Missing webSocketDebuggerUrl on running profile")
            async with session.ws_connect(ws_url) as ws:
                await ws.send_json({"id": 1, "method": "Target.createTarget", "params": {"url": url}})
                reply = await ws.receive_json()
                target_id = reply.get("result", {}).get("targetId")
                if target_id:
                    await ws.send_json({"id": 2, "method": "Target.activateTarget", "params": {"targetId": target_id}})
                    await ws.receive_json()
        return {"url": url, "stealth": True}

    async def _send_cdp_browser_close(self, rb: RunningBrowser) -> None:
        """Ask Chromium to flush cookies/SQLite and exit cleanly via CDP Browser.close."""
        if not rb.is_alive():
            return
        if rb.pw_browser is not None:
            try:
                cdp = await rb.pw_browser.new_browser_cdp_session()
                await asyncio.wait_for(cdp.send("Browser.close"), timeout=2.0)
                return
            except Exception:
                pass
        # Fallback: send raw CDP Browser.close directly to the browser WS target
        try:
            async with aiohttp.ClientSession(
                trust_env=False, timeout=aiohttp.ClientTimeout(total=1.5)
            ) as session:
                async with session.get(f"{rb.cdp_url}/json/version") as resp:
                    if resp.status == 200:
                        data = await resp.json()
                        ws_url = data.get("webSocketDebuggerUrl")
                        if ws_url:
                            async with websockets.connect(
                                ws_url, open_timeout=1.5, close_timeout=1.0
                            ) as ws:
                                await ws.send(json.dumps({"id": 1, "method": "Browser.close"}))
                                try:
                                    await asyncio.wait_for(ws.recv(), timeout=1.0)
                                except Exception:
                                    pass
                                return
        except Exception:
            pass
        # Final gentle signal before process_guard grace window & tree-kill fallback
        if rb.is_alive():
            try:
                if sys.platform == "win32":
                    rb.process.terminate()
                else:
                    rb.process.send_signal(signal.SIGINT)
            except Exception:
                pass

    async def _detach_syncer(self, profile_id: str) -> None:
        if self.syncer is None:
            return
        try:
            detach_fn = getattr(self.syncer, "detach_profile", None)
            if callable(detach_fn):
                await detach_fn(profile_id)
            else:
                st = self.syncer.status()
                if st.get("running") and (
                    st.get("master_id") == profile_id or profile_id in (st.get("slave_ids") or [])
                ):
                    await self.syncer.stop()
        except Exception as exc:
            logger.debug("Syncer detach skipped for %s: %s", profile_id, exc)

    async def stop(self, profile_id: str) -> bool:
        """Gracefully close a running profile so cookies/localStorage flush cleanly."""
        async with self._lock_for(profile_id):
            rb = self.get_running(profile_id)
            if not rb:
                if cleanup := self._schedule_reap(profile_id):
                    await asyncio.shield(cleanup)
                else:
                    self.process_guard.release_profile(profile_id)
                return False

            self._remove_running(profile_id)
            await self._close_identity(rb)
            await self._detach_syncer(profile_id)

            # CDP Browser.close + process-tree grace wait + Windows taskkill /T /F fallback
            async def _graceful_close() -> None:
                await self._send_cdp_browser_close(rb)
                await self._detach_playwright(rb)

            try:
                kill_report = await self.process_guard.stop_profile_tree(
                    profile_id,
                    rb.process.pid,
                    graceful_close=_graceful_close,
                    grace_timeout=5.0,
                )
            finally:
                await self._release_routes(profile_id, rb.relay)

            # Reap child Popen handle cleanly
            if rb.is_alive():
                try:
                    await asyncio.to_thread(rb.process.wait, timeout=2)
                except Exception:
                    try:
                        rb.process.kill()
                        await asyncio.to_thread(rb.process.wait, timeout=2)
                    except Exception:
                        pass
            if rb.process.stderr:
                try:
                    rb.process.stderr.close()
                except Exception:
                    pass

            # Post-stop auto_clear_cache policy (profile flag or global setting)
            latest_prof = self.store.get(profile_id, include_deleted=True)
            auto_clear = bool(
                (latest_prof.auto_clear_cache if latest_prof else rb.profile.auto_clear_cache)
                or self.settings.get("auto_clear_cache_on_stop", False)
            )
            if auto_clear:
                try:
                    await asyncio.to_thread(self.store.clear_cache, profile_id, ["cache"])
                except Exception as exc:
                    logger.warning("Auto clear cache failed for %s: %s", profile_id, exc)

            # Record audit entry
            self._record_audit(
                "profile.stop",
                target_type="profile",
                target_id=profile_id,
                detail={
                    "name": rb.profile.name,
                    "pid": rb.process.pid,
                    "auto_cleared_cache": auto_clear,
                    "forced_kill": bool(kill_report.get("forced", False)),
                },
            )
            logger.info("Stopped profile=%s", profile_id)
            return True

    async def stop_all(self) -> None:
        async with self._shutdown_lock:
            task, self._governor_task = self._governor_task, None
            if task is not None:
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)
            # A launch owns its profile lock before CDP is ready and before
            # it becomes visible in _running. Wait for those launches too.
            pending = [pid for pid, lock in self._locks.items() if lock.locked()]
            for pid in dict.fromkeys([*self._running, *self._retired, *pending]):
                await self.stop(pid)
            try:
                await self.clash.stop()
            finally:
                # stop_all is the manager shutdown boundary for the API, MCP and CLI.
                async with self._pw_lock:
                    pw, self._pw = self._pw, None
                    if pw is not None:
                        await pw.stop()

    # -----------------------------------------------------------------------
    # Playwright CDP controller + Humanized AI Actions
    # -----------------------------------------------------------------------

    async def _connect_playwright(self, url: str):
        """One Node driver per manager; each profile owns just its CDP connection."""
        async with self._pw_lock:
            pw = self._pw
            # Recover after a driver exit, not after a single unreachable CDP endpoint.
            connection = getattr(getattr(pw, "_impl_obj", None), "_connection", None)
            if pw is None or isinstance(getattr(connection, "_closed_error", None), Exception):
                self._pw = None
                sanitize_no_proxy_env()  # Node snapshots its environment on startup.
                pw = await start_playwright()
                try:
                    browser = await pw.chromium.connect_over_cdp(url)
                except (Exception, asyncio.CancelledError):
                    await pw.stop()
                    raise
                self._pw = pw
                return browser
        # Warm connections to unrelated profiles can proceed in parallel.
        return await pw.chromium.connect_over_cdp(url)

    async def _ensure_page(self, profile_id: str):
        rb = self.get_running(profile_id)
        if rb is None:
            await self.start(profile_id, actor="ai")
            rb = self.get_running(profile_id)
            if rb is None:
                raise RuntimeError(f"Profile {profile_id!r} failed to start")

        async with self._lock_for(profile_id):
            if self.get_running(profile_id) is not rb:
                raise RuntimeError(f"Profile {profile_id!r} stopped during attach")
            return await self._select_page(rb)

    async def _select_page(self, rb: RunningBrowser):
        if rb.pw_browser is None or not rb.pw_browser.is_connected():
            await self._detach_playwright(rb)
            browser = await self._connect_playwright(rb.cdp_url)
            rb.pw_browser = browser
            ctx = browser.contexts[0] if browser.contexts else await browser.new_context(no_viewport=True)
            rb.pw_context = ctx
            # CDP discovery order may differ from tab-strip order on first attach.
            if rb.active_page_idx == 0 and ctx.pages and is_workbench(ctx.pages[0].url):
                rb.active_page_idx = next((i for i, p in enumerate(ctx.pages) if not is_workbench(p.url)), 0)
            if rb.profile.humanize:
                cfg = resolve_config(rb.profile.human_preset)  # type: ignore[arg-type]
                patch_context_async(ctx, cfg)

        ctx = rb.pw_context
        pages = [p for p in ctx.pages if not p.is_closed()]
        if not pages:
            page = await ctx.new_page()
            pages = [page]
            rb.active_page_idx = 0

        if rb.active_page_idx >= len(pages):
            rb.active_page_idx = len(pages) - 1
        page = pages[rb.active_page_idx]

        if rb.profile.humanize and id(page) not in rb.human_patched_pages:
            cfg = resolve_config(rb.profile.human_preset)  # type: ignore[arg-type]
            patch_page_async(page, cfg)
            rb.human_patched_pages.add(id(page))

        self._schedule_idle_playwright_detach(rb)
        return rb, ctx, page

    @staticmethod
    def _resolve_selector(ref: str | None = None, selector: str | None = None) -> str:
        if ref:
            clean = ref.strip()
            return f'[data-fp-id="{clean}"]'
        if selector:
            return selector
        raise ValueError("Either `ref` (e.g. 'e3') or `selector` must be provided")

    @asynccontextmanager
    async def _active_action_scope(self, profile_id: str):
        rb = self.get_running(profile_id)
        if rb is not None:
            rb.active_actions += 1
        try:
            attached, _, page = await self._ensure_page(profile_id)
            if rb is None and attached is not None:  # _ensure_page started the profile
                rb = attached
                rb.active_actions += 1
            yield page
        except Exception as exc:
            if _is_target_closed_error(exc):
                current = self.get_running(profile_id)
                if current is not None and (rb is None or current is rb):
                    await self._detach_playwright(current)
            raise
        finally:
            if rb is not None:
                rb.active_actions -= 1

    async def _action_title(self, profile_id: str, page: Any) -> str:
        # A successful navigation/click must never be replayed to recover metadata.
        rb = self.get_running(profile_id)
        try:
            return await page.title()
        except Exception as exc:
            if _is_target_closed_error(exc):
                if rb is not None and self.get_running(profile_id) is rb:
                    await self._detach_playwright(rb)
            elif not _is_context_destroyed_error(exc):
                raise
            return ""

    async def goto(
        self,
        profile_id: str,
        url: str,
        *,
        wait_until: str = "domcontentloaded",
        timeout_ms: int = 30000,
    ) -> dict[str, Any]:
        async with self._active_action_scope(profile_id) as page:
            resp = await page.goto(url, wait_until=wait_until, timeout=timeout_ms)
            return {
                "url": page.url,
                "title": await self._action_title(profile_id, page),
                "status": resp.status if resp else None,
            }

    async def snapshot(
        self,
        profile_id: str,
        *,
        max_elements: int = 120,
        max_text_chars: int = 6000,
    ) -> dict[str, Any]:
        async with self._active_action_scope(profile_id) as page:
            expression = f"({_SNAPSHOT_JS})({int(max_elements)}, {int(max_text_chars)})"
            try:
                return await page.evaluate(expression)
            except Exception as exc:
                if not _is_context_destroyed_error(exc):
                    raise
            await asyncio.sleep(0.18)
            _, _, page = await self._ensure_page(profile_id)
            return await page.evaluate(expression)

    async def click(
        self,
        profile_id: str,
        *,
        ref: str | None = None,
        selector: str | None = None,
        x: float | None = None,
        y: float | None = None,
        timeout_ms: int = 15000,
    ) -> dict[str, Any]:
        async with self._active_action_scope(profile_id) as page:
            if x is not None and y is not None:
                await page.mouse.click(float(x), float(y))
                return {"clicked": {"x": x, "y": y}, "url": page.url}
            sel = self._resolve_selector(ref, selector)
            await page.click(sel, timeout=timeout_ms)
            return {"clicked": sel, "url": page.url, "title": await self._action_title(profile_id, page)}

    async def type_text(
        self,
        profile_id: str,
        text: str,
        *,
        ref: str | None = None,
        selector: str | None = None,
        clear_first: bool = True,
        press_enter: bool = False,
        timeout_ms: int = 15000,
    ) -> dict[str, Any]:
        async with self._active_action_scope(profile_id) as page:
            sel = self._resolve_selector(ref, selector)
            if clear_first:
                await page.fill(sel, text, timeout=timeout_ms)
            else:
                await page.click(sel, timeout=timeout_ms)
                await page.keyboard.type(text)
            if press_enter:
                await page.keyboard.press("Enter")
            return {"typed_into": sel, "chars": len(text), "url": page.url}

    async def scroll(
        self,
        profile_id: str,
        *,
        delta_y: int = 500,
        delta_x: int = 0,
    ) -> dict[str, Any]:
        async with self._active_action_scope(profile_id) as page:
            await page.mouse.wheel(delta_x, delta_y)
            pos = await page.evaluate("() => ({x: window.scrollX, y: window.scrollY})")
            return {"scrolled": {"dx": delta_x, "dy": delta_y}, "position": pos}

    async def press_key(self, profile_id: str, key: str) -> dict[str, Any]:
        async with self._active_action_scope(profile_id) as page:
            await page.keyboard.press(key)
            return {"pressed": key, "url": page.url}

    async def eval_js(self, profile_id: str, expression: str) -> Any:
        async with self._active_action_scope(profile_id) as page:
            return await page.evaluate(expression)

    evaluate = eval_js

    async def wait_for(
        self, profile_id: str, selector: str | None = None, *, ref: str | None = None,
        state: str = "visible", timeout_ms: int = 15000,
    ) -> dict[str, Any]:
        if state not in ("attached", "detached", "visible", "hidden"):
            raise ValueError("Invalid wait state")
        sel = self._resolve_selector(ref, selector)
        async with self._active_action_scope(profile_id) as page:
            await page.wait_for_selector(sel, state=state, timeout=timeout_ms)
            return {"selector": sel, "state": state}

    async def screenshot(
        self,
        profile_id: str,
        *,
        full_page: bool = False,
        filename: str | None = None,
    ) -> dict[str, Any]:
        _, _, page = await self._ensure_page(profile_id)
        out_dir = get_screenshots_dir()
        fname = filename or f"{profile_id}_{int(time.time())}.png"
        if not fname.endswith(".png"):
            fname += ".png"
        # Prevent path traversal
        safe_name = Path(fname).name
        out_path = (out_dir / safe_name).resolve()
        await page.screenshot(path=str(out_path), full_page=full_page)
        return {
            "path": str(out_path),
            "size_bytes": out_path.stat().st_size,
            "url": page.url,
            "title": await page.title(),
        }

    async def get_cookies(self, profile_id: str, urls: list[str] | None = None) -> list[dict[str, Any]]:
        _, ctx, _ = await self._ensure_page(profile_id)
        return await ctx.cookies(urls) if urls else await ctx.cookies()

    async def set_cookies(self, profile_id: str, cookies: list[dict[str, Any]]) -> dict[str, Any]:
        _, ctx, _ = await self._ensure_page(profile_id)
        await ctx.add_cookies(cookies)
        return {"added": len(cookies)}

    async def import_cookies_text(
        self, profile_id: str, raw_text: str, *, default_domain: str = ""
    ) -> dict[str, Any]:
        cookies = parse_cookies_text(raw_text, default_domain=default_domain)
        if not cookies:
            raise ValueError("No valid cookies parsed from input")
        return await self.set_cookies(profile_id, cookies)

    @staticmethod
    async def _capture_viewport(
        ws: aiohttp.ClientWebSocketResponse, *, wake: bool, allow_wake: bool = True, rb: RunningBrowser | None = None,
    ) -> bytes | None:
        await ws.send_json({"id": 1, "method": "Page.captureScreenshot", "params": {"format": "png"}})
        woken = False
        pending = True

        async def _wake() -> None:
            nonlocal woken
            # An action or external client may have arrived during the 180 ms delay.
            if rb is not None and (rb.active_actions or rb.active_cdp_clients):
                return
            woken = True
            await ws.send_json({"id": 2, "method": "Page.startScreencast", "params": {"maxWidth": 1, "maxHeight": 1}})

        async def _delayed_wake() -> None:
            # A born-hidden or minimized tab may also stop compositing. Keep
            # the single CDP reader alive while the timer runs independently.
            await asyncio.sleep(0.18)
            if pending and not ws.closed:
                await _wake()

        timer = None
        try:
            if allow_wake and wake:
                await _wake()
            elif allow_wake:
                timer = asyncio.create_task(_delayed_wake())
            while True:
                reply = await ws.receive_json()
                if reply.get("id") == 1:
                    data = reply.get("result", {}).get("data")
                    return base64.b64decode(data, validate=True) if data else None
        finally:
            pending = False
            if timer is not None:
                timer.cancel()
                with suppress(asyncio.CancelledError, aiohttp.ClientError, OSError):
                    await timer
            if woken and not ws.closed:
                with suppress(aiohttp.ClientError, OSError):
                    await ws.send_json({"id": 3, "method": "Page.stopScreencast"})

    async def _capture_raw_cdp_viewport(self, rb: RunningBrowser, *, timeout_s: float = 2.0) -> bytes | None:
        if not rb.is_alive():
            return None
        # Reuse Studio's loopback-only target filtering and workbench-last ordering.
        from .workflow_recorder import _list_valid_page_targets

        # Bound reads after the WebSocket upgrade as well as HTTP discovery.
        loop = asyncio.get_running_loop()
        deadline = loop.time() + timeout_s
        async with asyncio.timeout_at(deadline), aiohttp.ClientSession(
            trust_env=False, timeout=aiohttp.ClientTimeout(total=timeout_s),
        ) as session:
            async with session.get(f"{rb.cdp_url}/json/list", allow_redirects=False) as resp:
                resp.raise_for_status()
                targets = _list_valid_page_targets(await resp.json())
            for index, (_, ws_url, _) in enumerate(targets[:2]):
                # Reserve time for a second tab even if discovery was slow.
                budget = deadline - loop.time()
                if index == 0 and len(targets) > 1:
                    budget = min(1.35, budget * 0.7)
                try:
                    async with asyncio.timeout(budget):
                        ws = await session.ws_connect(ws_url, max_msg_size=64 * 1024 * 1024)
                        try:
                            allow_wake = (
                                bool(self.settings.get("screencast_wake_enabled", True))
                                and os.environ.get("FPB_DISABLE_SCREENCAST_WAKE") != "1"
                                and rb.active_actions == 0 and rb.active_cdp_clients == 0
                            )
                            png = await self._capture_viewport(
                                ws, wake=rb._hidden_after_show, allow_wake=allow_wake, rb=rb,
                            )
                        finally:
                            # A frozen peer may not acknowledge the close handshake.
                            with suppress(aiohttp.ClientError, OSError):
                                async with asyncio.timeout(0.05):
                                    await ws.close()
                except (aiohttp.ClientError, OSError, ValueError, TypeError, AttributeError):
                    logger.debug("CDP viewport target %d failed for %s", index, rb.profile_id, exc_info=True)
                    continue
                if png:
                    # Never replay truncated data or repopulate a retired browser.
                    if (png.startswith(b"\x89PNG\r\n\x1a\n") and png.endswith(b"IEND\xaeB\x60\x82")
                            and self.get_running(rb.profile_id) is rb):
                        rb.last_live_png = png
                        rb.last_live_png_at = time.monotonic()
                    return png
        return None

    async def _capture_live_only(self, profile_id: str) -> bytes:
        rb = self.get_running(profile_id)
        if rb is None:
            raise ValueError(f"Profile {profile_id!r} is not running")
        png = None
        try:
            png = await self._capture_raw_cdp_viewport(rb, timeout_s=1.5)
        except (aiohttp.ClientError, OSError, ValueError, TypeError, AttributeError):
            logger.debug("Passive live CDP capture failed for %s", profile_id, exc_info=True)
        if self.get_running(profile_id) is not rb:
            raise ValueError(f"Profile {profile_id!r} is not running")
        if png:
            return png
        if rb.last_live_png is not None and time.monotonic() - rb.last_live_png_at <= 15.0:
            return rb.last_live_png
        raise LiveScreenshotUnavailableError(f"Live viewport frame unavailable for {profile_id!r}")

    async def screenshot_bytes(
        self,
        profile_id: str,
        *,
        full_page: bool = False,
        live_only: bool = False,
    ) -> bytes:
        if live_only:
            if self.get_running(profile_id) is None:
                raise ValueError(f"Profile {profile_id!r} is not running")
            task = self._live_shot_tasks.get(profile_id)
            if task is None or task.done():
                task = asyncio.create_task(self._capture_live_only(profile_id))
                self._live_shot_tasks[profile_id] = task

                def _cleanup_live_task(t: asyncio.Task[bytes], pid: str = profile_id) -> None:
                    if self._live_shot_tasks.get(pid) is t:
                        self._live_shot_tasks.pop(pid, None)
                    if not t.cancelled():
                        t.exception()

                task.add_done_callback(_cleanup_live_task)
            return await asyncio.shield(task)

        if not full_page and (rb := self.get_running(profile_id)) is not None:
            try:
                png = await self._capture_raw_cdp_viewport(rb, timeout_s=2.0)
                if png:
                    return png
            except (aiohttp.ClientError, OSError, ValueError, TypeError, AttributeError):
                logger.debug("Raw CDP capture failed for %s, using Playwright", profile_id, exc_info=True)
        _, _, page = await self._ensure_page(profile_id)
        return await page.screenshot(full_page=full_page, type="png")

    async def manage_tabs(
        self,
        profile_id: str,
        action: str = "list",
        *,
        index: int | None = None,
        url: str | None = None,
    ) -> dict[str, Any]:
        rb, ctx, _ = await self._ensure_page(profile_id)
        pages = [p for p in ctx.pages if not p.is_closed()]

        if action == "new":
            p = await ctx.new_page()
            if rb.profile.humanize:
                cfg = resolve_config(rb.profile.human_preset)  # type: ignore[arg-type]
                patch_page_async(p, cfg)
                rb.human_patched_pages.add(id(p))
            if url:
                await p.goto(url, wait_until="domcontentloaded")
            pages = [pg for pg in ctx.pages if not pg.is_closed()]
            rb.active_page_idx = len(pages) - 1
        elif action == "switch":
            if index is None or not (0 <= index < len(pages)):
                raise ValueError(f"Tab index {index} out of range (0..{len(pages) - 1})")
            rb.active_page_idx = index
            await pages[index].bring_to_front()
        elif action == "close":
            target = rb.active_page_idx if index is None else index
            if not (0 <= target < len(pages)):
                raise ValueError(f"Tab index {target} out of range")
            await pages[target].close()
            pages = [pg for pg in ctx.pages if not pg.is_closed()]
            rb.active_page_idx = max(0, min(rb.active_page_idx, len(pages) - 1))

        tabs = []
        for i, p in enumerate(pages):
            try:
                title = await p.title()
            except Exception:
                title = ""
            tabs.append({"index": i, "url": p.url, "title": title, "active": i == rb.active_page_idx})
        return {"tabs": tabs, "active_index": rb.active_page_idx}
