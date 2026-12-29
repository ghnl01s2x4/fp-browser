"""LRU Window Hibernation & Time-Sliced Wave Lease Engine.

Allows 100+ persistent fingerprint profiles to share a bounded active memory budget:
- Snapshots open HTTP(S) tabs via passive raw CDP HTTP `/json/list` (zero `Runtime.enable`).
- Gracefully stops the Chromium OS process tree (`Browser.close`), dropping RAM, Commit,
  and DWM surface handles for hibernated profiles to 0 MB while preserving full disk state
  (Cookies, IndexedDB, LocalStorage) and open tab URLs in SQLite (`profile_hibernations`).
- Restores exact tab URLs stealthily via `Target.createTarget` on `wake_profile`.
- Protects pinned resident profiles, active time-sliced `WindowLease` holders, foreground
  windows, active WindowSyncer participants, and recent AI actions from eviction.
"""

from __future__ import annotations

import asyncio
import json
import logging
import threading
import time
import uuid
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import aiohttp

from .process_guard import get_foreground_pid
from .profiles import SAFE_ID_RE
from .storage_sqlite import SQLiteStorage
from .window_identity import is_workbench

logger = logging.getLogger("fpbrowser.hibernation")

AI_ACTIVITY_SHIELD_SEC = 120.0
DEFAULT_MAX_RESIDENT_WINDOWS = 12
DEFAULT_IDLE_HIBERNATE_MINUTES = 30

_HIBERNATION_SCHEMA = """
CREATE TABLE IF NOT EXISTS profile_hibernations (
    profile_id TEXT PRIMARY KEY,
    tabs_json TEXT NOT NULL DEFAULT '[]',
    active_url TEXT NOT NULL DEFAULT '',
    saved_rss_mb REAL NOT NULL DEFAULT 0.0,
    saved_commit_mb REAL NOT NULL DEFAULT 0.0,
    reason TEXT NOT NULL DEFAULT 'manual',
    hibernated_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_profile_hibernated_at ON profile_hibernations(hibernated_at DESC);

CREATE TABLE IF NOT EXISTS profile_runtime_flags (
    profile_id TEXT PRIMARY KEY,
    pinned_resident INTEGER NOT NULL DEFAULT 0,
    bound_exit_ip TEXT NOT NULL DEFAULT '',
    store_guard_enabled INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL
)
"""


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _is_restorable_http_url(raw: str) -> bool:
    url = (raw or "").strip()
    if not url or is_workbench(url):
        return False
    low = url.lower()
    return low.startswith("http://") or low.startswith("https://")


async def snapshot_open_tabs(cdp_url: str, *, max_tabs: int = 30) -> list[str]:
    """Read open HTTP(S) page URLs via raw CDP `/json/list` without Playwright or Runtime.enable."""
    base = (cdp_url or "").rstrip("/")
    if not base:
        return []
    tabs: list[str] = []
    seen: set[str] = set()
    try:
        timeout = aiohttp.ClientTimeout(total=2.5)
        async with aiohttp.ClientSession(trust_env=False, timeout=timeout) as session:
            async with session.get(f"{base}/json/list") as resp:
                if resp.status != 200:
                    return []
                targets = await resp.json()
    except Exception as exc:
        logger.debug("Passive tab snapshot skipped for %s: %s", base, exc)
        return []

    if not isinstance(targets, list):
        return []
    for item in targets:
        if not isinstance(item, dict) or item.get("type") != "page":
            continue
        url = str(item.get("url") or "").strip()
        if not _is_restorable_http_url(url) or url in seen:
            continue
        seen.add(url)
        tabs.append(url)
        if len(tabs) >= max_tabs:
            break
    return tabs


class HibernationStore:
    """SQLite-backed persistence for hibernated window tab snapshots and per-profile runtime guards."""

    def __init__(self, db_path: Path | str | None = None, *, storage: SQLiteStorage | None = None):
        self.storage = storage or SQLiteStorage(db_path)
        with self.storage.write_transaction() as db:
            for stmt in _HIBERNATION_SCHEMA.split(";"):
                if stmt.strip():
                    db.execute(stmt)

    @staticmethod
    def _decode_hibernation(row: Any) -> dict[str, Any]:
        data = dict(row)
        raw_tabs = data.pop("tabs_json", "[]")
        try:
            parsed = json.loads(raw_tabs)
            tabs = [str(u) for u in parsed if isinstance(u, str) and u.strip()] if isinstance(parsed, list) else []
        except Exception:
            tabs = []
        data["tabs"] = tabs
        data["tab_count"] = len(tabs)
        return data

    @staticmethod
    def _decode_flags(profile_id: str, row: Any | None) -> dict[str, Any]:
        if row is None:
            return {
                "profile_id": profile_id,
                "pinned_resident": False,
                "bound_exit_ip": "",
                "store_guard_enabled": False,
                "updated_at": "",
            }
        return {
            "profile_id": str(row["profile_id"]),
            "pinned_resident": bool(row["pinned_resident"]),
            "bound_exit_ip": str(row["bound_exit_ip"] or ""),
            "store_guard_enabled": bool(row["store_guard_enabled"]),
            "updated_at": str(row["updated_at"] or ""),
        }

    def get_hibernation(self, profile_id: str) -> dict[str, Any] | None:
        with self.storage.read_connection() as db:
            row = db.execute("SELECT * FROM profile_hibernations WHERE profile_id=?", (profile_id,)).fetchone()
            return self._decode_hibernation(row) if row is not None else None

    def list_hibernations(self) -> list[dict[str, Any]]:
        with self.storage.read_connection() as db:
            rows = db.execute("SELECT * FROM profile_hibernations ORDER BY hibernated_at DESC").fetchall()
            return [self._decode_hibernation(r) for r in rows]

    def save_hibernation(
        self,
        profile_id: str,
        tabs: list[str],
        *,
        active_url: str = "",
        saved_rss_mb: float = 0.0,
        saved_commit_mb: float = 0.0,
        reason: str = "manual",
    ) -> dict[str, Any]:
        if not isinstance(profile_id, str) or not SAFE_ID_RE.fullmatch(profile_id):
            raise ValueError("Invalid profile_id")
        clean_tabs = [str(u).strip() for u in (tabs or []) if _is_restorable_http_url(str(u))]
        primary = (active_url or (clean_tabs[0] if clean_tabs else "")).strip()[:2048]
        stamp = _now_iso()
        with self.storage.write_transaction() as db:
            db.execute(
                """INSERT INTO profile_hibernations
                   (profile_id, tabs_json, active_url, saved_rss_mb, saved_commit_mb, reason, hibernated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?)
                   ON CONFLICT(profile_id) DO UPDATE SET
                   tabs_json=excluded.tabs_json,
                   active_url=excluded.active_url,
                   saved_rss_mb=excluded.saved_rss_mb,
                   saved_commit_mb=excluded.saved_commit_mb,
                   reason=excluded.reason,
                   hibernated_at=excluded.hibernated_at""",
                (
                    profile_id,
                    json.dumps(clean_tabs[:30], ensure_ascii=False),
                    primary,
                    round(max(0.0, float(saved_rss_mb or 0.0)), 1),
                    round(max(0.0, float(saved_commit_mb or 0.0)), 1),
                    str(reason or "manual")[:64],
                    stamp,
                ),
            )
        rec = self.get_hibernation(profile_id)
        assert rec is not None
        return rec

    def clear_hibernation(self, profile_id: str) -> bool:
        with self.storage.write_transaction() as db:
            return db.execute("DELETE FROM profile_hibernations WHERE profile_id=?", (profile_id,)).rowcount > 0

    def get_flags(self, profile_id: str) -> dict[str, Any]:
        with self.storage.read_connection() as db:
            row = db.execute("SELECT * FROM profile_runtime_flags WHERE profile_id=?", (profile_id,)).fetchone()
            return self._decode_flags(profile_id, row)

    def list_flags(self) -> dict[str, dict[str, Any]]:
        with self.storage.read_connection() as db:
            rows = db.execute("SELECT * FROM profile_runtime_flags").fetchall()
            return {str(r["profile_id"]): self._decode_flags(str(r["profile_id"]), r) for r in rows}

    def set_flags(
        self,
        profile_id: str,
        *,
        pinned_resident: bool | None = None,
        bound_exit_ip: str | None = None,
        store_guard_enabled: bool | None = None,
    ) -> dict[str, Any]:
        if not isinstance(profile_id, str) or not SAFE_ID_RE.fullmatch(profile_id):
            raise ValueError("Invalid profile_id")
        current = self.get_flags(profile_id)
        new_pin = current["pinned_resident"] if pinned_resident is None else bool(pinned_resident)
        new_ip = current["bound_exit_ip"] if bound_exit_ip is None else str(bound_exit_ip).strip()[:128]
        new_guard = current["store_guard_enabled"] if store_guard_enabled is None else bool(store_guard_enabled)
        stamp = _now_iso()
        with self.storage.write_transaction() as db:
            db.execute(
                """INSERT INTO profile_runtime_flags
                   (profile_id, pinned_resident, bound_exit_ip, store_guard_enabled, updated_at)
                   VALUES (?, ?, ?, ?, ?)
                   ON CONFLICT(profile_id) DO UPDATE SET
                   pinned_resident=excluded.pinned_resident,
                   bound_exit_ip=excluded.bound_exit_ip,
                   store_guard_enabled=excluded.store_guard_enabled,
                   updated_at=excluded.updated_at""",
                (profile_id, int(new_pin), new_ip, int(new_guard), stamp),
            )
        return self.get_flags(profile_id)


@dataclass
class LeaseRecord:
    lease_id: str
    profile_id: str
    owner: str
    ttl_sec: float
    acquired_mono: float
    expires_mono: float
    acquired_at: str

    def to_dict(self, now_mono: float | None = None) -> dict[str, Any]:
        ref = time.monotonic() if now_mono is None else now_mono
        return {
            "lease_id": self.lease_id,
            "profile_id": self.profile_id,
            "owner": self.owner,
            "ttl_sec": round(self.ttl_sec, 1),
            "remaining_sec": round(max(0.0, self.expires_mono - ref), 1),
            "acquired_at": self.acquired_at,
        }


class HibernationCoordinator:
    """Coordinates LRU hibernation, wake restoration, and time-sliced window leases."""

    def __init__(self, manager: Any, store: HibernationStore | None = None):
        self.manager = manager
        storage = getattr(getattr(manager, "store", None), "storage", None)
        self.store = store or HibernationStore(storage=storage)
        self._lock = threading.Lock()
        self._leases: dict[str, LeaseRecord] = {}
        self._ai_touched: dict[str, float] = {}

    def _prune_expired_locked(self, now_mono: float) -> None:
        expired = [lid for lid, rec in self._leases.items() if rec.expires_mono <= now_mono]
        for lid in expired:
            self._leases.pop(lid, None)
        stale_ai = [pid for pid, ts in self._ai_touched.items() if now_mono - ts > AI_ACTIVITY_SHIELD_SEC]
        for pid in stale_ai:
            self._ai_touched.pop(pid, None)

    def acquire_lease(self, profile_id: str, *, owner: str = "agent", ttl_sec: float = 180.0) -> dict[str, Any]:
        if not isinstance(profile_id, str) or not SAFE_ID_RE.fullmatch(profile_id):
            raise ValueError("Invalid profile_id")
        ttl = max(5.0, min(3600.0, float(ttl_sec)))
        now_mono = time.monotonic()
        rec = LeaseRecord(
            lease_id=f"lease-{uuid.uuid4().hex[:12]}",
            profile_id=profile_id,
            owner=(str(owner or "agent").strip() or "agent")[:80],
            ttl_sec=ttl,
            acquired_mono=now_mono,
            expires_mono=now_mono + ttl,
            acquired_at=_now_iso(),
        )
        with self._lock:
            self._prune_expired_locked(now_mono)
            self._leases[rec.lease_id] = rec
            self._ai_touched[profile_id] = now_mono
        return rec.to_dict(now_mono)

    def release_lease(self, lease_id: str) -> bool:
        with self._lock:
            return self._leases.pop(str(lease_id or "").strip(), None) is not None

    def touch_activity(self, profile_id: str) -> None:
        now_mono = time.monotonic()
        with self._lock:
            self._prune_expired_locked(now_mono)
            self._ai_touched[profile_id] = now_mono

    def list_leases(self) -> list[dict[str, Any]]:
        now_mono = time.monotonic()
        with self._lock:
            self._prune_expired_locked(now_mono)
            return [r.to_dict(now_mono) for r in self._leases.values()]

    def has_active_lease(self, profile_id: str) -> bool:
        now_mono = time.monotonic()
        with self._lock:
            self._prune_expired_locked(now_mono)
            return any(r.profile_id == profile_id for r in self._leases.values())

    def has_recent_ai_touch(self, profile_id: str) -> bool:
        now_mono = time.monotonic()
        with self._lock:
            self._prune_expired_locked(now_mono)
            ts = self._ai_touched.get(profile_id)
            return ts is not None and (now_mono - ts) <= AI_ACTIVITY_SHIELD_SEC

    def protection_reason(self, profile_id: str, *, ignore_recent_touch: bool = False) -> str | None:
        """Return non-empty protection reason if this running profile must not be evicted."""
        flags = self.store.get_flags(profile_id)
        if flags.get("pinned_resident"):
            return "pinned_resident"
        if self.has_active_lease(profile_id):
            return "active_lease"
        if not ignore_recent_touch and self.has_recent_ai_touch(profile_id):
            return "recent_ai_activity"

        rb = self.manager.get_running(profile_id) if self.manager is not None else None
        if rb is not None:
            if getattr(rb, "active_actions", 0) > 0 or getattr(rb, "active_cdp_clients", 0) > 0:
                return "active_automation"
            if getattr(rb, "pw_browser", None) is not None:
                return "playwright_attached"
            if getattr(rb, "foreground", False):
                return "foreground_window"
            fg_pid = get_foreground_pid()
            if fg_pid and (fg_pid == rb.process.pid or fg_pid in (getattr(rb, "tree_pids", None) or [])):
                return "foreground_window"

        syncer = getattr(self.manager, "syncer", None)
        if syncer is not None:
            try:
                st = syncer.status()
                if st.get("running") and (
                    st.get("master_id") == profile_id or profile_id in (st.get("slave_ids") or [])
                ):
                    return "window_sync_active"
            except Exception:
                pass
        return None

    async def hibernate_profile(
        self,
        profile_id: str,
        *,
        reason: str = "manual",
        force: bool = False,
    ) -> dict[str, Any]:
        """Snapshot open HTTP(S) tabs and terminate the Chromium OS process tree cleanly."""
        if not isinstance(profile_id, str) or not SAFE_ID_RE.fullmatch(profile_id):
            raise ValueError("Invalid profile_id")
        prof = await asyncio.to_thread(self.manager.store.get, profile_id)
        if prof is None:
            raise KeyError(f"Profile {profile_id!r} not found")

        rb = self.manager.get_running(profile_id)
        if rb is None:
            existing = await asyncio.to_thread(self.store.get_hibernation, profile_id)
            if existing is not None:
                return {"hibernated": True, "already_hibernated": True, "record": existing}
            return {"hibernated": False, "reason": "not_running", "profile_id": profile_id}

        if not force:
            prot = await asyncio.to_thread(
                self.protection_reason,
                profile_id,
                ignore_recent_touch=(reason == "manual"),
            )
            if prot is not None:
                return {
                    "hibernated": False,
                    "protected_reason": prot,
                    "profile_id": profile_id,
                }

        tabs = await snapshot_open_tabs(getattr(rb, "cdp_url", ""))
        if not tabs and getattr(prof, "site_url", "") and _is_restorable_http_url(prof.site_url):
            tabs = [prof.site_url.strip()]

        saved_rss = float(getattr(rb, "rss_mb", 0.0) or 0.0)
        saved_commit = float(getattr(rb, "commit_mb", 0.0) or 0.0)

        stopped = await self.manager.stop(profile_id)
        record = await asyncio.to_thread(
            self.store.save_hibernation,
            profile_id,
            tabs,
            active_url=tabs[0] if tabs else "",
            saved_rss_mb=saved_rss,
            saved_commit_mb=saved_commit,
            reason=reason,
        )
        audit = getattr(self.manager, "audit", None)
        if audit is not None:
            try:
                await asyncio.to_thread(
                    audit.record,
                    "profile.hibernate",
                    actor="system" if reason != "manual" else "user",
                    target_type="profile",
                    target_id=profile_id,
                    detail={"tabs": len(tabs), "saved_rss_mb": round(saved_rss, 1), "reason": reason},
                )
            except Exception:
                pass
        return {
            "hibernated": bool(stopped),
            "profile_id": profile_id,
            "record": record,
            "freed_rss_mb": round(saved_rss, 1),
            "freed_commit_mb": round(saved_commit, 1),
        }

    async def wake_profile(
        self,
        profile_id: str,
        *,
        silent: bool | None = None,
        actor: str = "user",
    ) -> dict[str, Any]:
        """Launch a hibernated profile and stealthily restore its snapshotted tabs."""
        if not isinstance(profile_id, str) or not SAFE_ID_RE.fullmatch(profile_id):
            raise ValueError("Invalid profile_id")
        prof = await asyncio.to_thread(self.manager.store.get, profile_id)
        if prof is None:
            raise KeyError(f"Profile {profile_id!r} not found")

        hib = await asyncio.to_thread(self.store.get_hibernation, profile_id)
        saved_tabs = list(hib.get("tabs") or []) if hib else []

        info = await self.manager.start(
            profile_id,
            silent=silent,
            actor=actor,
            rotate_fingerprint=False,
        )
        rb = self.manager.get_running(profile_id)
        restored: list[str] = []
        if rb is not None and saved_tabs:
            existing_tabs = set(await snapshot_open_tabs(getattr(rb, "cdp_url", "")))
            open_stealth = getattr(self.manager, "open_tab_stealth", None)
            for tab_url in saved_tabs:
                if tab_url in existing_tabs:
                    restored.append(tab_url)
                    continue
                if callable(open_stealth):
                    try:
                        await open_stealth(profile_id, tab_url, silent=silent)
                        restored.append(tab_url)
                    except Exception as exc:
                        logger.debug("Restore tab skipped (%s -> %s): %s", profile_id, tab_url, exc)

        await asyncio.to_thread(self.store.clear_hibernation, profile_id)
        return {
            **info,
            "woken": hib is not None,
            "restored_tabs": restored or saved_tabs,
        }

    async def reclaim_idle_windows(
        self,
        *,
        max_resident: int | None = None,
        idle_minutes: float | None = None,
        force_over_cap: bool = True,
    ) -> dict[str, Any]:
        """Hibernate idle or over-budget running windows in LRU order."""
        settings = getattr(self.manager, "settings", None)
        cfg_max = (
            int(settings.get("max_resident_windows", DEFAULT_MAX_RESIDENT_WINDOWS) or DEFAULT_MAX_RESIDENT_WINDOWS)
            if settings is not None
            else DEFAULT_MAX_RESIDENT_WINDOWS
        )
        cfg_idle = (
            float(settings.get("idle_hibernate_minutes", DEFAULT_IDLE_HIBERNATE_MINUTES) or DEFAULT_IDLE_HIBERNATE_MINUTES)
            if settings is not None
            else float(DEFAULT_IDLE_HIBERNATE_MINUTES)
        )
        eff_max = max(1, int(cfg_max if max_resident is None else max_resident))
        eff_idle_sec = max(10.0, float(cfg_idle if idle_minutes is None else idle_minutes) * 60.0)

        running_summaries = self.manager.list_running()
        now_mono = time.monotonic()
        candidates: list[tuple[float, str]] = []
        protected: list[dict[str, str]] = []

        for item in running_summaries:
            pid = str(item.get("profile_id") or "")
            if not pid:
                continue
            prot = await asyncio.to_thread(self.protection_reason, pid)
            if prot is not None:
                protected.append({"profile_id": pid, "reason": prot})
                continue
            rb = self.manager.get_running(pid)
            last_fg = float(getattr(rb, "last_foreground_at", now_mono) or now_mono)
            candidates.append((last_fg, pid))

        # Oldest foreground timestamp (least recently used) first
        candidates.sort(key=lambda pair: pair[0])

        hibernated_ids: list[str] = []
        freed_rss = 0.0
        freed_commit = 0.0
        resident_now = len(running_summaries)

        for last_fg, pid in candidates:
            idle_sec = max(0.0, now_mono - last_fg)
            over_cap = force_over_cap and (resident_now > eff_max)
            is_idle = idle_sec >= eff_idle_sec
            if not (over_cap or is_idle):
                continue
            reason = "lru_over_cap" if over_cap else "idle_timeout"
            res = await self.hibernate_profile(pid, reason=reason, force=False)
            if res.get("hibernated"):
                hibernated_ids.append(pid)
                freed_rss += float(res.get("freed_rss_mb", 0.0) or 0.0)
                freed_commit += float(res.get("freed_commit_mb", 0.0) or 0.0)
                resident_now = max(0, resident_now - 1)

        all_hib = await asyncio.to_thread(self.store.list_hibernations)
        return {
            "hibernated_ids": hibernated_ids,
            "hibernated_count": len(hibernated_ids),
            "protected": protected,
            "freed_rss_mb": round(freed_rss, 1),
            "freed_commit_mb": round(freed_commit, 1),
            "resident_after": len(self.manager.list_running()),
            "max_resident_windows": eff_max,
            "hibernated_total": len(all_hib),
        }

    @asynccontextmanager
    async def lease_window(
        self,
        profile_id: str,
        *,
        owner: str = "wave_task",
        ttl_sec: float = 240.0,
        silent: bool = True,
        hibernate_on_exit: bool = True,
    ):
        """Time-sliced execution context: wakes profile under eviction shield and optionally hibernates after."""
        was_running = self.manager.get_running(profile_id) is not None
        lease = self.acquire_lease(profile_id, owner=owner, ttl_sec=ttl_sec)
        try:
            if not was_running:
                await self.wake_profile(profile_id, silent=silent, actor="ai")
            yield lease
        finally:
            self.release_lease(lease["lease_id"])
            if hibernate_on_exit and not was_running:
                flags = await asyncio.to_thread(self.store.get_flags, profile_id)
                if not flags.get("pinned_resident") and self.manager.get_running(profile_id) is not None:
                    await self.hibernate_profile(profile_id, reason=f"lease_done:{owner}", force=True)

    async def status_summary(self) -> dict[str, Any]:
        settings = getattr(self.manager, "settings", None)
        hibernated = await asyncio.to_thread(self.store.list_hibernations)
        flags = await asyncio.to_thread(self.store.list_flags)
        running = self.manager.list_running() if self.manager is not None else []
        saved_rss_total = round(sum(float(h.get("saved_rss_mb") or 0.0) for h in hibernated), 1)
        return {
            "running_count": len(running),
            "hibernated_count": len(hibernated),
            "saved_rss_mb_total": saved_rss_total,
            "max_resident_windows": int(
                settings.get("max_resident_windows", DEFAULT_MAX_RESIDENT_WINDOWS)
                if settings is not None
                else DEFAULT_MAX_RESIDENT_WINDOWS
            ),
            "idle_hibernate_minutes": int(
                settings.get("idle_hibernate_minutes", DEFAULT_IDLE_HIBERNATE_MINUTES)
                if settings is not None
                else DEFAULT_IDLE_HIBERNATE_MINUTES
            ),
            "auto_hibernate_enabled": bool(
                settings.get("auto_hibernate_enabled", False) if settings is not None else False
            ),
            "hibernated_profiles": hibernated,
            "active_leases": self.list_leases(),
            "runtime_flags": flags,
        }


_COORDINATORS: dict[int, HibernationCoordinator] = {}
_COORD_LOCK = threading.Lock()


def get_hibernation_coordinator(manager: Any) -> HibernationCoordinator:
    """Return a singleton HibernationCoordinator bound to the given BrowserManager instance."""
    existing = getattr(manager, "_hibernation_coordinator", None)
    if isinstance(existing, HibernationCoordinator):
        return existing
    key = id(manager)
    with _COORD_LOCK:
        coord = _COORDINATORS.get(key)
        if coord is None or coord.manager is not manager:
            coord = HibernationCoordinator(manager)
            _COORDINATORS[key] = coord
            try:
                setattr(manager, "_hibernation_coordinator", coord)
            except Exception:
                pass
        return coord
