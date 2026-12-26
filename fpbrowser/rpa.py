"""Lightweight declarative JSON RPA Workflow Store, Executor & Scheduler.

Persists workflows (`rpa_workflows`) and run logs (`rpa_runs`) in the shared
SQLite WAL database (`fpbrowser.db`), executes workflows across 1..N profiles
with bounded concurrency using `BrowserManager`'s humanized actions, supports
live cancellation, RFC 6238 TOTP typing, conditional branching, loops, built-in
starter templates, and recurring interval/daily schedules.
"""

from __future__ import annotations

import asyncio
import base64
import datetime
import hashlib
import hmac
import json
import logging
import random
import re
import secrets
import struct
import time
from collections.abc import Awaitable, Callable
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any, Sequence

from .profiles import SAFE_ID_RE
from .storage_sqlite import SQLiteStorage

logger = logging.getLogger("fpbrowser.rpa")

VALID_STEP_TYPES: tuple[str, ...] = (
    "goto",
    "wait",
    "click",
    "type",
    "press_key",
    "scroll",
    "eval_js",
    "extract",
    "assert",
    "screenshot",
    "totp_type",
    "fetch_email_code",
    "if_selector",
    "loop",
    "clear_cookies",
)

MAX_NESTING_DEPTH = 10
MAX_LOOP_COUNT = 1000
_TEMPLATE_VAR_RE = re.compile(r"\{\{\s*([A-Za-z0-9_.-]+)\s*\}\}")

_RPA_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS rpa_workflows (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    steps_json TEXT NOT NULL DEFAULT '[]',
    variables_json TEXT NOT NULL DEFAULT '{}',
    schedule_json TEXT NOT NULL DEFAULT '{}',
    is_template INTEGER NOT NULL DEFAULT 0,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_run_at TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS rpa_runs (
    id TEXT PRIMARY KEY,
    workflow_id TEXT NOT NULL,
    workflow_name TEXT NOT NULL DEFAULT '',
    status TEXT NOT NULL DEFAULT 'queued',
    profile_ids_json TEXT NOT NULL DEFAULT '[]',
    concurrency INTEGER NOT NULL DEFAULT 1,
    trigger TEXT NOT NULL DEFAULT 'manual',
    results_json TEXT NOT NULL DEFAULT '{}',
    started_at TEXT NOT NULL,
    finished_at TEXT
);

CREATE INDEX IF NOT EXISTS idx_rpa_runs_workflow_id ON rpa_runs(workflow_id);
CREATE INDEX IF NOT EXISTS idx_rpa_runs_started_at ON rpa_runs(started_at DESC);
"""

BUILTIN_TEMPLATES: tuple[dict[str, Any], ...] = (
    {
        "id": "tpl-ip-fp-check",
        "name": "IP 与指纹环境自检截图",
        "description": "打开检测页并采集 UA / WebDriver / 时区 / 视口信息后自动截图存档。",
        "variables": {
            "check_url": "https://browserleaks.com/ip",
        },
        "steps": [
            {"type": "goto", "url": "{{check_url}}", "wait_until": "domcontentloaded"},
            {"type": "wait", "ms": 1500},
            {
                "type": "eval_js",
                "expression": (
                    "() => ({"
                    "url: location.href, "
                    "title: document.title, "
                    "ua: navigator.userAgent, "
                    "webdriver: Boolean(navigator.webdriver), "
                    "tz: Intl.DateTimeFormat().resolvedOptions().timeZone, "
                    "viewport: [window.innerWidth, window.innerHeight]"
                    "})"
                ),
                "save_as": "fingerprint",
            },
            {"type": "screenshot", "filename": "fp_check_{{profile.id}}.png", "full_page": False},
        ],
        "schedule": {
            "enabled": False,
            "type": "interval",
            "interval_minutes": 60,
            "profile_ids": [],
            "concurrency": 2,
        },
        "is_template": True,
        "enabled": True,
    },
    {
        "id": "tpl-site-warmup",
        "name": "通用站点拟人浏览养号巡检",
        "description": "访问目标站点、自动处理弹窗、多轮拟人滚动阅读并提取标题与截图。",
        "variables": {
            "target_url": "https://example.com",
        },
        "steps": [
            {"type": "goto", "url": "{{target_url}}", "wait_until": "domcontentloaded"},
            {"type": "wait", "min_ms": 800, "max_ms": 1600},
            {
                "type": "if_selector",
                "selector": "button[id*='accept'], .cookie-accept",
                "exists": True,
                "then": [
                    {"type": "click", "selector": "button[id*='accept'], .cookie-accept", "on_error": "continue"},
                    {"type": "wait", "ms": 400},
                ],
                "else": [],
            },
            {
                "type": "loop",
                "count": 3,
                "steps": [
                    {"type": "scroll", "delta_y": 420, "delta_x": 0},
                    {"type": "wait", "min_ms": 600, "max_ms": 1400},
                ],
            },
            {"type": "extract", "selector": "h1", "attribute": "innerText", "save_as": "headline", "on_error": "continue"},
            {"type": "screenshot", "filename": "warmup_{{profile.id}}.png", "full_page": False},
        ],
        "schedule": {
            "enabled": False,
            "type": "daily",
            "daily_time": "09:30",
            "profile_ids": [],
            "concurrency": 2,
        },
        "is_template": True,
        "enabled": True,
    },
)


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _parse_iso_ts(ts_str: str | None) -> float | None:
    if not ts_str:
        return None
    try:
        dt = datetime.datetime.strptime(ts_str, "%Y-%m-%dT%H:%M:%SZ").replace(
            tzinfo=datetime.timezone.utc
        )
        return dt.timestamp()
    except ValueError:
        try:
            dt = datetime.datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
            return dt.timestamp()
        except ValueError:
            return None


def _gen_id(prefix: str) -> str:
    return f"{prefix}-{secrets.token_hex(4)}"


# ---------------------------------------------------------------------------
# Pure Helpers: TOTP, Template Interpolation, Validation, Schedule Due Math
# ---------------------------------------------------------------------------

def generate_totp(
    secret: str,
    *,
    timestamp: float | None = None,
    period: int = 30,
    digits: int = 6,
) -> str:
    """Generate an RFC 6238 TOTP code (HMAC-SHA1) from a Base32 secret."""
    cleaned = re.sub(r"[\s-]+", "", str(secret or "")).upper()
    if not cleaned:
        raise ValueError("TOTP secret is empty")
    pad = (-len(cleaned)) % 8
    try:
        key = base64.b32decode(cleaned + ("=" * pad), casefold=True)
    except Exception as exc:
        raise ValueError(f"Invalid Base32 TOTP secret: {exc}") from exc

    now = time.time() if timestamp is None else float(timestamp)
    counter = int(now // max(1, int(period)))
    msg = struct.pack(">Q", counter)
    digest = hmac.new(key, msg, hashlib.sha1).digest()
    offset = digest[-1] & 0x0F
    code_int = struct.unpack(">I", digest[offset : offset + 4])[0] & 0x7FFFFFFF
    return str(code_int % (10 ** int(digits))).zfill(int(digits))


def render_template(value: Any, variables: dict[str, Any]) -> Any:
    """Resolve `{{var}}` placeholders in strings using `variables`."""
    if not isinstance(value, str):
        return value

    def _lookup(path: str) -> Any:
        if path in variables:
            return variables[path]
        if path.startswith("var.") and "var" not in variables:
            path = path[4:]
            if path in variables:
                return variables[path]
        cur: Any = variables
        for part in path.split("."):
            if isinstance(cur, dict) and part in cur:
                cur = cur[part]
            else:
                return None
        return cur

    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        resolved = _lookup(key)
        if resolved is None:
            return match.group(0)
        return str(resolved)

    return _TEMPLATE_VAR_RE.sub(_replace, value)


def _assertion_target(step: dict[str, Any]) -> str:
    kind = step.get("kind")
    if kind in ("selector_exists", "selector_not_exists"):
        fields = ("selector", "expected", "value")
    elif kind == "extracted_nonempty":
        fields = ("key", "expected", "value")
    elif kind in ("text_contains", "url_contains"):
        fields = ("expected", "value")
    else:
        raise ValueError("Unsupported assertion kind")
    target = next((step[name] for name in fields if name in step), None)
    if not isinstance(target, str) or not target.strip():
        raise ValueError(f"Assertion {kind} requires a non-empty string: {' or '.join(fields)}")
    return target


async def _check_assertion(
    step: dict[str, Any], context: dict[str, Any], extracted: dict[str, Any],
    evaluate: Callable[[str], Awaitable[Any]],
) -> None:
    target = render_template(_assertion_target(step), context)
    kind = step["kind"]
    if not target.strip() or _TEMPLATE_VAR_RE.search(target):
        raise AssertionError(f"Business assertion failed ({kind}): empty or unresolved target")
    if kind == "extracted_nonempty":
        value = extracted.get(target)
        # Zero and false can be legitimate extracted results.
        if isinstance(value, str):
            value = value.strip()
        passed = bool(value) if isinstance(value, (str, list, dict)) else value is not None
    elif kind in ("url_contains", "text_contains"):
        expr = "location.href" if kind == "url_contains" else "document.body ? document.body.innerText : ''"
        actual = await evaluate(expr)
        passed = isinstance(actual, str) and target in actual
    else:
        found = await evaluate(f"Boolean(document.querySelector({json.dumps(target)}))")
        passed = found is (kind == "selector_exists")
    if not passed:
        # Don't persist page text, signed URLs or interpolated expected values.
        raise AssertionError(f"Business assertion failed ({kind}): condition not met")


class SameIPStaggerGate:
    """Stagger concurrent profile automation starts sharing the same proxy/Clash exit key."""

    def __init__(self, manager: Any):
        self._manager = manager
        self._locks: dict[str, asyncio.Lock] = {}
        self._next_at: dict[str, float] = {}

    def _stagger_s(self) -> float:
        settings = getattr(self._manager, "settings", None)
        get_fn = getattr(settings, "get", None)
        if not callable(get_fn):
            return 0.0
        try:
            ms = int(get_fn("same_ip_stagger_ms", 0) or 0)
        except (TypeError, ValueError):
            return 0.0
        return max(0.0, min(60.0, ms / 1000.0))

    def _exit_key(self, profile_id: str) -> str | None:
        store = getattr(self._manager, "store", None)
        get_prof = getattr(store, "get", None)
        prof = get_prof(profile_id) if callable(get_prof) else None
        if prof is None:
            return None
        proxy_id = getattr(prof, "proxy_id", None)
        proxies = getattr(self._manager, "proxies", None)
        if proxy_id and callable(getattr(proxies, "get", None)):
            px = proxies.get(proxy_id)
            if px is not None:
                exit_ip = getattr(px, "last_exit_ip", None)
                if exit_ip:
                    return f"ip:{exit_ip}"
                host = getattr(px, "host", None)
                port = getattr(px, "port", None)
                if host:
                    return f"px:{host}:{port}"
        raw_proxy = getattr(prof, "proxy", None)
        if isinstance(raw_proxy, str) and raw_proxy.strip():
            return f"raw:{raw_proxy.strip()}"
        clash_node = getattr(prof, "clash_node", None)
        if isinstance(clash_node, str) and clash_node.strip():
            return f"clash:{clash_node.strip()}"
        return None

    async def wait_turn(self, profile_id: str, cancel_event: asyncio.Event | None = None) -> None:
        delay = self._stagger_s()
        if delay <= 0.0:
            return
        key = self._exit_key(profile_id)
        if not key:
            return
        lock = self._locks.setdefault(key, asyncio.Lock())
        async with lock:
            if cancel_event is not None and cancel_event.is_set():
                return
            now = time.monotonic()
            target = self._next_at.get(key, 0.0)
            if target > now:
                wait_s = target - now
                if cancel_event is not None:
                    with suppress(asyncio.TimeoutError):
                        await asyncio.wait_for(cancel_event.wait(), timeout=wait_s)
                else:
                    await asyncio.sleep(wait_s)
            self._next_at[key] = time.monotonic() + delay


def validate_steps(steps: Any, *, _depth: int = 0) -> list[dict[str, Any]]:
    """Validate declarative RPA step list recursively."""
    if _depth > MAX_NESTING_DEPTH:
        raise ValueError(f"Workflow step nesting exceeds max depth ({MAX_NESTING_DEPTH})")
    if not isinstance(steps, list):
        raise ValueError("Workflow `steps` must be a list of step objects")

    validated: list[dict[str, Any]] = []
    for idx, raw in enumerate(steps):
        if not isinstance(raw, dict):
            raise ValueError(f"Step #{idx} must be a JSON object")
        stype = str(raw.get("type") or "").strip().lower()
        if stype not in VALID_STEP_TYPES:
            raise ValueError(
                f"Step #{idx} has unsupported type {stype!r}. Expected one of {VALID_STEP_TYPES}"
            )
        step = dict(raw)
        step["type"] = stype
        if stype == "assert":
            _assertion_target(step)
        elif stype == "if_selector":
            if not str(step.get("selector") or "").strip():
                raise ValueError(f"Step #{idx} (if_selector) requires `selector`")
            step["then"] = validate_steps(step.get("then", []), _depth=_depth + 1)
            step["else"] = validate_steps(step.get("else", []), _depth=_depth + 1)
        elif stype == "loop":
            step["steps"] = validate_steps(step.get("steps", []), _depth=_depth + 1)
            if "count" in step and step["count"] is not None:
                c = int(step["count"])
                if c < 0 or c > MAX_LOOP_COUNT:
                    raise ValueError(f"Step #{idx} (loop) count must be in 0..{MAX_LOOP_COUNT}")
        validated.append(step)
    return validated


def normalize_schedule(schedule: dict[str, Any] | None) -> dict[str, Any]:
    if schedule is not None and not isinstance(schedule, dict):
        raise ValueError("Schedule must be a JSON object")
    if not schedule:
        return {
            "enabled": False,
            "type": "interval",
            "interval_minutes": 60,
            "daily_time": "09:00",
            "profile_ids": [],
            "concurrency": 2,
        }
    stype = str(schedule.get("type") or "interval").strip().lower()
    if stype not in ("interval", "daily"):
        raise ValueError("Schedule `type` must be 'interval' or 'daily'")
    interval = max(1, int(schedule.get("interval_minutes") or 60))
    daily_time = str(schedule.get("daily_time") or "09:00").strip()
    if stype == "daily" and not re.match(r"^([01]\d|2[0-3]):[0-5]\d$", daily_time):
        raise ValueError("Schedule `daily_time` must be in HH:MM (00:00..23:59) format")
    raw_pids = schedule.get("profile_ids", [])
    if not isinstance(raw_pids, list) or not all(isinstance(p, str) for p in raw_pids):
        raise ValueError("Schedule profile_ids must be a list of profile IDs")
    pids = [str(p).strip() for p in raw_pids if str(p).strip()]
    conc = max(1, int(schedule.get("concurrency") or 2))
    return {
        "enabled": bool(schedule.get("enabled", False)),
        "type": stype,
        "interval_minutes": interval,
        "daily_time": daily_time,
        "profile_ids": pids,
        "concurrency": conc,
    }


def is_schedule_due(
    workflow: dict[str, Any],
    now_ts: float | None = None,
    *,
    use_utc: bool = True,
) -> bool:
    """Return True if a workflow's recurring interval or daily schedule should trigger now."""
    if not workflow.get("enabled", True):
        return False
    sched = workflow.get("schedule") or {}
    if not isinstance(sched, dict) or not sched.get("enabled"):
        return False
    if not sched.get("profile_ids"):
        return False

    now = time.time() if now_ts is None else float(now_ts)
    last_ts = _parse_iso_ts(workflow.get("last_run_at"))
    stype = str(sched.get("type") or "interval").strip().lower()

    if stype == "interval":
        interval_s = max(1, int(sched.get("interval_minutes") or 60)) * 60.0
        if last_ts is None:
            return True
        return (now - last_ts) >= interval_s

    if stype == "daily":
        daily_time = str(sched.get("daily_time") or "09:00").strip()
        m = re.match(r"^([01]\d|2[0-3]):([0-5]\d)$", daily_time)
        if not m:
            return False
        hh, mm = int(m.group(1)), int(m.group(2))
        tz = datetime.timezone.utc if use_utc else None
        now_dt = datetime.datetime.fromtimestamp(now, tz=tz)
        scheduled_today = now_dt.replace(hour=hh, minute=mm, second=0, microsecond=0)
        if now_dt < scheduled_today:
            return False
        if last_ts is None:
            return True
        last_dt = datetime.datetime.fromtimestamp(last_ts, tz=tz)
        return last_dt < scheduled_today

    return False


# ---------------------------------------------------------------------------
# SQLite Store for RPA Workflows & Execution Runs
# ---------------------------------------------------------------------------

def _row_to_workflow(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "name": row["name"],
        "description": row["description"] or "",
        "steps": json.loads(row["steps_json"] or "[]"),
        "variables": json.loads(row["variables_json"] or "{}"),
        "schedule": json.loads(row["schedule_json"] or "{}"),
        "is_template": bool(row["is_template"]),
        "enabled": bool(row["enabled"]),
        "last_run_at": row["last_run_at"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def _row_to_run(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "workflow_id": row["workflow_id"],
        "workflow_name": row["workflow_name"] or "",
        "status": row["status"],
        "profile_ids": json.loads(row["profile_ids_json"] or "[]"),
        "concurrency": int(row["concurrency"] or 1),
        "trigger": row["trigger"] or "manual",
        "results": json.loads(row["results_json"] or "{}"),
        "started_at": row["started_at"],
        "finished_at": row["finished_at"],
    }


def _profile_result(
    status: str, logs: list[dict[str, Any]], extracted: dict[str, Any], error: str | None = None,
) -> dict[str, Any]:
    """Derive the outcome from actual step executions, including loops and branches."""
    ignored = sum(bool(log.get("ignored")) for log in logs)
    passed = sum(log["type"] == "assert" and log["ok"] for log in logs)
    verification = status
    if status in ("succeeded", "completed"):
        verification = "needs_review" if ignored else "verified"
    return {
        "status": status, "steps": logs, "extracted": extracted, "error": error,
        "ignored_errors": ignored, "assertions_passed": passed, "verification_status": verification,
    }


async def _record_profile_health(manager: Any, pid: str, result: dict[str, Any]) -> None:
    store = getattr(manager, "store", None)
    if not hasattr(store, "update") or isinstance(store, dict):
        return
    changes = {"last_automated_at": _now_iso()}
    outcome = result["verification_status"]
    error = str(result["error"] or "").lower()
    if outcome == "failed" and any(word in error for word in ("401", "unauthorized", "login")):
        changes["health_status"] = "needs_login"
    elif outcome == "needs_review":
        changes["health_status"] = "needs_review"
    elif outcome == "verified" and result["assertions_passed"]:
        changes["health_status"] = "healthy"
    with suppress(Exception):
        await asyncio.to_thread(store.update, pid, **changes)


_SENSITIVE_SELECTOR = re.compile(
    r"\{\{|pass(?:word|wd)|secret|token|one-time|otp|sign[-_ ]?in|login|verification|auth|credit[-_ ]?card",
    re.I,
)


async def _try_ai_heal(manager: Any, pid: str, step: dict[str, Any]) -> str | None:
    """Ask the optional selector provider once, without sending input values."""
    selector = step.get("selector")
    if (not isinstance(selector, str) or not selector.strip() or step.get("sensitive")
            or step.get("ref") or step.get("x") is not None or _SENSITIVE_SELECTOR.search(selector)
            or _SENSITIVE_SELECTOR.search(str(step.get("inputType", "")))
            or "{{" in str(step.get("text", ""))):
        return None
    settings = getattr(manager, "settings", None)
    try:
        if (not settings or not settings.get("ai_self_heal_enabled", False)
                or not settings.get("ai_api_key", "")):
            return None
        from .ai_agent import try_self_heal_selector

        candidate = await try_self_heal_selector(manager, pid, {"type": step["type"], "selector": selector})
        if (isinstance(candidate, str) and candidate.strip() and candidate.strip() != selector.strip()
                and not _SENSITIVE_SELECTOR.search(candidate)):
            return candidate.strip()
    except ImportError:
        pass
    except Exception:
        # A missing or unavailable provider must not hide the original action failure.
        logger.debug("Selector repair unavailable for profile %s", pid)
    return None


async def _run_logged_step(
    manager: Any, pid: str, index: int, step: dict[str, Any], logs: list[dict[str, Any]],
    execute: Callable[..., Awaitable[Any]],
) -> None:
    kind = step["type"]
    start = time.monotonic()
    log = {"step_index": index, "type": kind, "ok": False, "result": None, "error": None}
    try:
        try:
            log["result"] = await execute(step=step)
        except Exception as exc:
            if kind not in ("click", "type"):
                raise
            # Limit retries to lookup failures, not general transport errors.
            if not isinstance(exc, TimeoutError) and not any(
                word in str(exc).lower() for word in ("selector", "locator", "element not found")
            ):
                raise
            selector = await _try_ai_heal(manager, pid, step)
            if not selector:
                raise
            log["healed_selector"] = selector
            retry = {**step, "selector": selector}
            retry.pop("selectors", None)
            log["result"] = await execute(step=retry)
        log["ok"] = True
    except asyncio.CancelledError:
        log["error"] = "Cancelled"
        raise
    except Exception as exc:
        log["error"] = str(exc) or type(exc).__name__
        if str(step.get("on_error", "")).strip().lower() != "continue":
            raise
        log["ignored"] = True
    finally:
        log["duration_ms"] = int((time.monotonic() - start) * 1000)
        logs.append(log)


class RPAStore:
    """Thread-safe SQLite store for RPA workflows and execution run logs."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        storage: SQLiteStorage | None = None,
        seed_templates: bool = True,
    ):
        self._storage = storage or SQLiteStorage(db_path)
        self._init_tables(seed_templates=seed_templates)

    @property
    def db_path(self) -> Path:
        return self._storage.db_path

    @property
    def storage(self) -> SQLiteStorage:
        return self._storage

    def _init_tables(self, *, seed_templates: bool = True) -> None:
        with self._storage.write_transaction() as conn:
            for stmt in _RPA_SCHEMA_SQL.strip().split(";"):
                s = stmt.strip()
                if s:
                    conn.execute(s)

            if seed_templates:
                marker = conn.execute(
                    "SELECT value_json FROM settings WHERE key = 'rpa_templates_seeded'"
                ).fetchone()
                if marker is None:
                    now = _now_iso()
                    for tpl in BUILTIN_TEMPLATES:
                        conn.execute(
                            """
                            INSERT OR IGNORE INTO rpa_workflows (
                                id, name, description, steps_json, variables_json,
                                schedule_json, is_template, enabled, last_run_at,
                                created_at, updated_at
                            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                            """,
                            (
                                tpl["id"],
                                tpl["name"],
                                tpl["description"],
                                json.dumps(tpl["steps"], ensure_ascii=False),
                                json.dumps(tpl["variables"], ensure_ascii=False),
                                json.dumps(tpl["schedule"], ensure_ascii=False),
                                1,
                                1 if tpl.get("enabled", True) else 0,
                                now,
                                now,
                            ),
                        )
                    conn.execute(
                        """
                        INSERT OR REPLACE INTO settings (key, value_json, updated_at)
                        VALUES ('rpa_templates_seeded', 'true', ?)
                        """,
                        (now,),
                    )

    # -- Workflows CRUD --

    def list_workflows(self) -> list[dict[str, Any]]:
        with self._storage.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM rpa_workflows ORDER BY is_template DESC, created_at ASC"
            ).fetchall()
        return [_row_to_workflow(r) for r in rows]

    def get_workflow(self, workflow_id: str) -> dict[str, Any] | None:
        with self._storage.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM rpa_workflows WHERE id = ?", (workflow_id,)
            ).fetchone()
        return _row_to_workflow(row) if row else None

    def create_workflow(
        self,
        name: str,
        steps: list[dict[str, Any]],
        *,
        description: str = "",
        variables: dict[str, Any] | None = None,
        schedule: dict[str, Any] | None = None,
        enabled: bool = True,
        is_template: bool = False,
        workflow_id: str | None = None,
    ) -> dict[str, Any]:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("Workflow `name` is required")
        wid = (workflow_id or _gen_id("wf")).strip()
        if not SAFE_ID_RE.match(wid):
            raise ValueError(f"Invalid workflow_id {wid!r}")

        valid_steps = validate_steps(steps)
        if variables is not None and not isinstance(variables, dict):
            raise ValueError("Workflow variables must be a JSON object")
        vars_dict = dict(variables or {})
        sched_dict = normalize_schedule(schedule)
        now = _now_iso()

        with self._storage.write_transaction() as conn:
            exists = conn.execute("SELECT 1 FROM rpa_workflows WHERE id = ?", (wid,)).fetchone()
            if exists:
                raise ValueError(f"Workflow {wid!r} already exists")
            conn.execute(
                """
                INSERT INTO rpa_workflows (
                    id, name, description, steps_json, variables_json,
                    schedule_json, is_template, enabled, last_run_at,
                    created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, NULL, ?, ?)
                """,
                (
                    wid,
                    clean_name,
                    str(description or "").strip(),
                    json.dumps(valid_steps, ensure_ascii=False),
                    json.dumps(vars_dict, ensure_ascii=False),
                    json.dumps(sched_dict, ensure_ascii=False),
                    1 if is_template else 0,
                    1 if enabled else 0,
                    now,
                    now,
                ),
            )
            row = conn.execute("SELECT * FROM rpa_workflows WHERE id = ?", (wid,)).fetchone()
        return _row_to_workflow(row)

    def update_workflow(self, workflow_id: str, **changes: Any) -> dict[str, Any]:
        with self._storage.write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM rpa_workflows WHERE id = ?", (workflow_id,)
            ).fetchone()
            if row is None:
                raise KeyError(f"Workflow {workflow_id!r} not found")
            cur = _row_to_workflow(row)

            if "name" in changes and changes["name"] is not None:
                new_name = str(changes["name"]).strip()
                if not new_name:
                    raise ValueError("Workflow `name` cannot be empty")
                cur["name"] = new_name
            if "description" in changes and changes["description"] is not None:
                cur["description"] = str(changes["description"]).strip()
            if "steps" in changes and changes["steps"] is not None:
                cur["steps"] = validate_steps(changes["steps"])
            if "variables" in changes and changes["variables"] is not None:
                if not isinstance(changes["variables"], dict):
                    raise ValueError("Workflow `variables` must be a JSON object")
                cur["variables"] = dict(changes["variables"])
            if "schedule" in changes and changes["schedule"] is not None:
                cur["schedule"] = normalize_schedule(changes["schedule"])
            if "enabled" in changes and changes["enabled"] is not None:
                cur["enabled"] = bool(changes["enabled"])
            if "is_template" in changes and changes["is_template"] is not None:
                cur["is_template"] = bool(changes["is_template"])

            cur["updated_at"] = _now_iso()
            conn.execute(
                """
                UPDATE rpa_workflows SET
                    name = ?, description = ?, steps_json = ?, variables_json = ?,
                    schedule_json = ?, is_template = ?, enabled = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    cur["name"],
                    cur["description"],
                    json.dumps(cur["steps"], ensure_ascii=False),
                    json.dumps(cur["variables"], ensure_ascii=False),
                    json.dumps(cur["schedule"], ensure_ascii=False),
                    1 if cur["is_template"] else 0,
                    1 if cur["enabled"] else 0,
                    cur["updated_at"],
                    workflow_id,
                ),
            )
            updated = conn.execute(
                "SELECT * FROM rpa_workflows WHERE id = ?", (workflow_id,)
            ).fetchone()
        return _row_to_workflow(updated)

    def delete_workflow(self, workflow_id: str) -> bool:
        with self._storage.write_transaction() as conn:
            cur = conn.execute("DELETE FROM rpa_workflows WHERE id = ?", (workflow_id,))
            return (cur.rowcount or 0) > 0

    def mark_workflow_run(self, workflow_id: str, ts_iso: str | None = None) -> None:
        ts = ts_iso or _now_iso()
        with self._storage.write_transaction() as conn:
            conn.execute(
                "UPDATE rpa_workflows SET last_run_at = ? WHERE id = ?",
                (ts, workflow_id),
            )

    # -- Runs CRUD --

    def create_run(
        self,
        *,
        workflow_id: str,
        workflow_name: str,
        profile_ids: list[str],
        concurrency: int,
        trigger: str = "manual",
        status: str = "running",
        run_id: str | None = None,
    ) -> dict[str, Any]:
        rid = (run_id or _gen_id("run")).strip()
        started_at = _now_iso()
        init_results = {pid: _profile_result("pending", [], {}) for pid in profile_ids}
        with self._storage.write_transaction() as conn:
            conn.execute(
                """
                INSERT INTO rpa_runs (
                    id, workflow_id, workflow_name, status, profile_ids_json,
                    concurrency, trigger, results_json, started_at, finished_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, NULL)
                """,
                (
                    rid,
                    workflow_id,
                    workflow_name,
                    status,
                    json.dumps(profile_ids, ensure_ascii=False),
                    int(concurrency),
                    trigger,
                    json.dumps(init_results, ensure_ascii=False, default=str),
                    started_at,
                ),
            )
            row = conn.execute("SELECT * FROM rpa_runs WHERE id = ?", (rid,)).fetchone()
        return _row_to_run(row)

    def update_run(
        self,
        run_id: str,
        *,
        status: str | None = None,
        results: dict[str, Any] | None = None,
        finished_at: str | None = None,
    ) -> dict[str, Any]:
        with self._storage.write_transaction() as conn:
            row = conn.execute("SELECT * FROM rpa_runs WHERE id = ?", (run_id,)).fetchone()
            if row is None:
                raise KeyError(f"RPA run {run_id!r} not found")
            cur = _row_to_run(row)
            if status is not None:
                cur["status"] = status
            if results is not None:
                cur["results"] = results
            if finished_at is not None:
                cur["finished_at"] = finished_at
            conn.execute(
                """
                UPDATE rpa_runs SET status = ?, results_json = ?, finished_at = ?
                WHERE id = ?
                """,
                (
                    cur["status"],
                    json.dumps(cur["results"], ensure_ascii=False, default=str),
                    cur["finished_at"],
                    run_id,
                ),
            )
            updated = conn.execute("SELECT * FROM rpa_runs WHERE id = ?", (run_id,)).fetchone()
        return _row_to_run(updated)

    def get_run(self, run_id: str) -> dict[str, Any] | None:
        with self._storage.read_connection() as conn:
            row = conn.execute("SELECT * FROM rpa_runs WHERE id = ?", (run_id,)).fetchone()
        return _row_to_run(row) if row else None

    def list_runs(
        self,
        *,
        workflow_id: str | None = None,
        status: str | None = None,
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if workflow_id:
            clauses.append("workflow_id = ?")
            params.append(workflow_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        lim = max(0, int(limit))
        off = max(0, int(offset))
        if lim == 0:
            return []
        params.extend([lim, off])
        with self._storage.read_connection() as conn:
            rows = conn.execute(
                f"SELECT * FROM rpa_runs {where} ORDER BY started_at DESC, rowid DESC LIMIT ? OFFSET ?",
                params,
            ).fetchall()
        return [_row_to_run(r) for r in rows]

    def count_runs(
        self,
        *,
        workflow_id: str | None = None,
        status: str | None = None,
    ) -> int:
        clauses: list[str] = []
        params: list[Any] = []
        if workflow_id:
            clauses.append("workflow_id = ?")
            params.append(workflow_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self._storage.read_connection() as conn:
            row = conn.execute(f"SELECT COUNT(*) AS cnt FROM rpa_runs {where}", params).fetchone()
        return int(row["cnt"]) if row else 0


# ---------------------------------------------------------------------------
# RPA Workflow Executor Engine
# ---------------------------------------------------------------------------

class RPAEngine:
    """Executes declarative JSON RPA workflows across 1..N profiles concurrently."""

    def __init__(self, manager: Any, store: RPAStore):
        self._manager = manager
        self._store = store
        self._active_runs: dict[str, tuple[asyncio.Task[Any], asyncio.Event]] = {}
        self._active_workflows: dict[str, str] = {}

    @property
    def store(self) -> RPAStore:
        return self._store

    def is_workflow_running(self, workflow_id: str) -> bool:
        return workflow_id in self._active_workflows.values()

    def list_active_run_ids(self) -> list[str]:
        return list(self._active_runs.keys())

    async def start_run(
        self,
        workflow_id: str,
        profile_ids: Sequence[str],
        *,
        concurrency: int = 3,
        variables: dict[str, Any] | None = None,
        trigger: str = "manual",
        wait: bool = False,
        silent: bool | None = None,
        auto_stop: bool = False,
    ) -> dict[str, Any]:
        """Start executing `workflow_id` across `profile_ids` with bounded concurrency."""
        if silent is not None and not isinstance(silent, bool):
            raise ValueError("silent must be a boolean")
        if not isinstance(auto_stop, bool):
            raise ValueError("auto_stop must be a boolean")
        wf = self._store.get_workflow(workflow_id)
        if wf is None:
            raise KeyError(f"Workflow {workflow_id!r} not found")

        clean_pids: list[str] = []
        seen: set[str] = set()
        for p in profile_ids:
            s = str(p or "").strip()
            if s and s not in seen:
                seen.add(s)
                clean_pids.append(s)
        if not clean_pids:
            raise ValueError("At least one profile_id is required to run an RPA workflow")

        eff_conc = max(1, min(len(clean_pids), int(concurrency or 1)))
        run = self._store.create_run(
            workflow_id=wf["id"],
            workflow_name=wf["name"],
            profile_ids=clean_pids,
            concurrency=eff_conc,
            trigger=trigger,
            status="running",
        )
        run_id = run["id"]
        self._store.mark_workflow_run(wf["id"])

        cancel_event = asyncio.Event()
        merged_vars = dict(wf.get("variables") or {})
        if isinstance(variables, dict):
            merged_vars.update(variables)

        task = asyncio.create_task(
            self._execute_run(
                run_id=run_id,
                workflow=wf,
                profile_ids=clean_pids,
                concurrency=eff_conc,
                base_vars=merged_vars,
                cancel_event=cancel_event,
                silent=silent,
                auto_stop=auto_stop,
            )
        )
        self._active_runs[run_id] = (task, cancel_event)
        self._active_workflows[run_id] = wf["id"]

        def _cleanup(_t: asyncio.Task[Any]) -> None:
            self._active_runs.pop(run_id, None)
            self._active_workflows.pop(run_id, None)
            if not _t.cancelled() and _t.exception() is not None:
                logger.error("RPA run %s failed", run_id, exc_info=_t.exception())

        task.add_done_callback(_cleanup)

        if wait:
            return await task
        return run

    async def cancel_run(self, run_id: str) -> dict[str, Any]:
        """Cancel an active run (or return existing status if already finished)."""
        existing = self._store.get_run(run_id)
        if existing is None:
            raise KeyError(f"RPA run {run_id!r} not found")

        entry = self._active_runs.get(run_id)
        if entry is None:
            return existing

        task, cancel_event = entry
        cancel_event.set()
        task.cancel()
        try:
            await task
        except BaseException:
            pass
        latest = self._store.get_run(run_id)
        if latest and latest["status"] in ("queued", "running"):
            # A task cancelled before its first turn never enters _execute_run.
            results = latest["results"]
            for result in results.values():
                if result["status"] in ("pending", "running"):
                    result.update(status="cancelled", verification_status="cancelled", error="Cancelled")
            latest = self._store.update_run(
                run_id, status="cancelled", results=results, finished_at=_now_iso()
            )
        return latest or existing

    async def shutdown(self) -> None:
        for run_id in list(self._active_runs.keys()):
            await self.cancel_run(run_id)

    async def _execute_run(
        self,
        *,
        run_id: str,
        workflow: dict[str, Any],
        profile_ids: list[str],
        concurrency: int,
        base_vars: dict[str, Any],
        cancel_event: asyncio.Event,
        silent: bool | None,
        auto_stop: bool = False,
    ) -> dict[str, Any]:
        sem = asyncio.Semaphore(concurrency)
        stagger = SameIPStaggerGate(self._manager)
        results = {pid: _profile_result("pending", [], {}) for pid in profile_ids}

        async def _run_one(pid: str) -> None:
            async with sem:
                if cancel_event.is_set():
                    results[pid] = _profile_result("cancelled", [], {}, "Cancelled")
                    return
                await stagger.wait_turn(pid, cancel_event)
                if cancel_event.is_set():
                    results[pid] = _profile_result("cancelled", [], {}, "Cancelled")
                    return
                was_running = bool(
                    hasattr(self._manager, "get_running") and self._manager.get_running(pid) is not None
                )
                results[pid] = _profile_result("running", [], {})
                try:
                    prof_res = await self._run_for_profile(
                        profile_id=pid,
                        steps=workflow["steps"],
                        base_vars=base_vars,
                        cancel_event=cancel_event,
                        silent=silent,
                    )
                    results[pid] = prof_res
                    await _record_profile_health(self._manager, pid, prof_res)
                finally:
                    if auto_stop and not was_running and hasattr(self._manager, "stop"):
                        with suppress(Exception):
                            await self._manager.stop(pid)
                try:
                    await asyncio.to_thread(self._store.update_run, run_id, results=results.copy())
                except Exception:
                    pass

        try:
            await asyncio.gather(*(_run_one(pid) for pid in profile_ids))
        except asyncio.CancelledError:
            cancel_event.set()
            for pid, pdata in results.items():
                if pdata["status"] in ("pending", "running"):
                    results[pid] = _profile_result("cancelled", pdata["steps"], pdata["extracted"], "Cancelled")
            return await asyncio.to_thread(
                self._store.update_run,
                run_id,
                status="cancelled",
                results=results,
                finished_at=_now_iso(),
            )

        statuses = [r["status"] for r in results.values()]
        if cancel_event.is_set() or any(s == "cancelled" for s in statuses):
            final_status = "cancelled"
        elif all(s == "succeeded" for s in statuses):
            final_status = "succeeded"
        elif any(s == "succeeded" for s in statuses):
            final_status = "partial"
        else:
            final_status = "failed"

        return await asyncio.to_thread(
            self._store.update_run,
            run_id,
            status=final_status,
            results=results,
            finished_at=_now_iso(),
        )

    def _build_profile_vars(
        self,
        profile_id: str,
        base_vars: dict[str, Any],
        *,
        persist_generated_password: bool = False,
    ) -> tuple[dict[str, Any], Any]:
        merged = dict(base_vars)
        prof = None
        store = getattr(self._manager, "store", None)
        if store is not None and hasattr(store, "get"):
            try:
                prof = store.get(profile_id)
            except Exception:
                prof = None
        prof_dict: dict[str, Any] = {
            "id": profile_id,
            "name": profile_id,
            "site_url": "",
            "account_user": "",
            "account_pass": "",
            "email": "",
            "email_prefix": "",
        }
        if prof is not None:
            email = extract_profile_email(prof)
            prefix = sanitize_handle_prefix(email.split("@", 1)[0] if email else (getattr(prof, "name", "") or profile_id))
            prof_dict.update({
                "id": getattr(prof, "id", profile_id),
                "name": getattr(prof, "name", profile_id),
                "site_url": getattr(prof, "site_url", ""),
                "account_user": getattr(prof, "account_user", ""),
                "account_pass": getattr(prof, "account_pass", ""),
                "email": email,
                "email_prefix": prefix,
            })
        else:
            prefix = sanitize_handle_prefix(profile_id)
            prof_dict["email_prefix"] = prefix

        raw_user = str(prof_dict.get("account_user") or "").strip()
        if raw_user and "@" not in raw_user:
            gen_user = raw_user
        else:
            suffix = hashlib.sha256(profile_id.encode("utf-8")).hexdigest()[:4]
            gen_user = f"{prefix[:10]}{suffix}"

        raw_pass = str(prof_dict.get("account_pass") or "")
        if raw_pass:
            gen_pass = raw_pass
        else:
            gen_pass = generate_strong_password()
            if persist_generated_password and prof is not None and store is not None and hasattr(store, "update"):
                try:
                    prof = store.update(profile_id, account_pass=gen_pass)
                    prof_dict["account_pass"] = gen_pass
                except Exception:
                    pass

        merged["profile"] = prof_dict
        merged["gen"] = {
            "username": gen_user,
            "password": gen_pass,
            "full_name": f"{prefix.capitalize()} User",
        }
        return merged, prof

    async def _run_for_profile(
        self,
        *,
        profile_id: str,
        steps: list[dict[str, Any]],
        base_vars: dict[str, Any],
        cancel_event: asyncio.Event,
        silent: bool | None,
    ) -> dict[str, Any]:
        uses_gen_pass = "gen.password" in json.dumps(steps, ensure_ascii=False)
        ctx_vars, prof = self._build_profile_vars(
            profile_id, base_vars, persist_generated_password=uses_gen_pass,
        )
        step_logs: list[dict[str, Any]] = []
        extracted: dict[str, Any] = {}
        try:
            await self._exec_step_list(
                profile_id=profile_id,
                profile=prof,
                steps=steps,
                ctx_vars=ctx_vars,
                extracted=extracted,
                step_logs=step_logs,
                cancel_event=cancel_event,
                depth=0,
                silent=silent,
            )
            if cancel_event.is_set():
                raise asyncio.CancelledError
            return _profile_result("succeeded", step_logs, extracted)
        except asyncio.CancelledError:
            return _profile_result("cancelled", step_logs, extracted, "Cancelled")
        except Exception as exc:
            return _profile_result("failed", step_logs, extracted, str(exc) or type(exc).__name__)

    async def _exec_step_list(
        self,
        *,
        profile_id: str,
        profile: Any,
        steps: list[dict[str, Any]],
        ctx_vars: dict[str, Any],
        extracted: dict[str, Any],
        step_logs: list[dict[str, Any]],
        cancel_event: asyncio.Event,
        depth: int,
        silent: bool | None,
    ) -> None:
        if depth > MAX_NESTING_DEPTH:
            raise RuntimeError(f"Exceeded maximum RPA nesting depth ({MAX_NESTING_DEPTH})")

        execute = partial(
            self._exec_single_step, profile_id=profile_id, profile=profile, ctx_vars=ctx_vars,
            extracted=extracted, step_logs=step_logs, cancel_event=cancel_event, depth=depth, silent=silent,
        )
        for idx, step in enumerate(steps):
            if cancel_event.is_set():
                raise asyncio.CancelledError()
            await _run_logged_step(self._manager, profile_id, idx, step, step_logs, execute)

    async def _exec_single_step(
        self,
        *,
        profile_id: str,
        profile: Any,
        step: dict[str, Any],
        ctx_vars: dict[str, Any],
        extracted: dict[str, Any],
        step_logs: list[dict[str, Any]],
        cancel_event: asyncio.Event,
        depth: int,
        silent: bool | None,
    ) -> Any:
        stype = str(step.get("type") or "").strip().lower()

        # Keep waits, empty loops and offline cache operations launch-free.
        if (stype in VALID_STEP_TYPES and stype not in {"wait", "loop", "clear_cookies"}
                and not (stype == "assert" and step.get("kind") == "extracted_nonempty")
                and not (stype == "fetch_email_code" and not step.get("selector") and not step.get("open_link"))
                and hasattr(self._manager, "start") and hasattr(self._manager, "get_running")
                and self._manager.get_running(profile_id) is None):
            from .manager import start_options

            options = start_options(self._manager.start, actor="rpa", silent=silent)
            await self._manager.start(profile_id, **options)

        if stype == "fetch_email_code":
            from .email_code import fetch_profile_email_code

            api_url = render_template(str(step.get("api_url") or ""), ctx_vars) if step.get("api_url") else None
            mode = str(step.get("mode") or "otp").strip().lower()
            fetched = await fetch_profile_email_code(
                profile,
                api_url=api_url,
                mode=mode,
                pattern=step.get("pattern"),
                subject_contains=step.get("subject_contains"),
                sender_contains=step.get("sender_contains"),
                timeout_ms=int(step.get("timeout_ms") or 25000),
                poll_interval_ms=int(step.get("poll_interval_ms") or 2500),
                allow_loopback=bool(step.get("_allow_loopback", False)),
            )
            save_key = str(step.get("save_as") or "email_code").strip() or "email_code"
            val = fetched["value"]
            extracted[save_key] = val
            ctx_vars[save_key] = val
            if isinstance(ctx_vars.get("var"), dict):
                ctx_vars["var"][save_key] = val
            if step.get("selector") and mode == "otp":
                sel = render_template(str(step["selector"]), ctx_vars)
                await self._manager.type_text(
                    profile_id,
                    val,
                    selector=sel,
                    clear_first=bool(step.get("clear_first", True)),
                    press_enter=bool(step.get("press_enter", False)),
                    timeout_ms=int(step.get("timeout_ms") or 15000),
                )
            elif step.get("open_link") and mode == "link":
                await self._manager.goto(profile_id, val, wait_until="domcontentloaded")
            return {"mode": mode, "save_as": save_key, "matched": True}

        if stype == "assert":
            async def evaluate(expr: str) -> Any:
                return await self._manager.eval_js(profile_id, expr)

            return await _check_assertion(step, ctx_vars, extracted, evaluate)

        if stype == "goto":
            url = render_template(str(step.get("url") or ""), ctx_vars)
            if not url:
                raise ValueError("goto step requires `url`")
            return await self._manager.goto(
                profile_id,
                url,
                wait_until=str(step.get("wait_until") or "domcontentloaded"),
                timeout_ms=int(step.get("timeout_ms") or 30000),
            )

        if stype == "wait":
            if "min_ms" in step and "max_ms" in step:
                lo = max(0, int(step["min_ms"]))
                hi = max(lo, int(step["max_ms"]))
                ms = random.randint(lo, hi)
            elif "seconds" in step and step["seconds"] is not None:
                ms = max(0, int(float(step["seconds"]) * 1000))
            else:
                ms = max(0, int(step.get("ms") or 500))
            if ms > 0:
                await asyncio.sleep(ms / 1000.0)
            return {"waited_ms": ms}

        if stype == "click":
            selector = render_template(step.get("selector"), ctx_vars) if step.get("selector") else None
            ref = render_template(step.get("ref"), ctx_vars) if step.get("ref") else None
            return await self._manager.click(
                profile_id,
                ref=ref,
                selector=selector,
                x=step.get("x"),
                y=step.get("y"),
                timeout_ms=int(step.get("timeout_ms") or 15000),
            )

        if stype == "type":
            raw_text = str(step.get("text") or "")
            rendered = render_template(raw_text, ctx_vars)
            selector = render_template(step.get("selector"), ctx_vars) if step.get("selector") else None
            ref = render_template(step.get("ref"), ctx_vars) if step.get("ref") else None
            res = await self._manager.type_text(
                profile_id,
                rendered,
                ref=ref,
                selector=selector,
                clear_first=bool(step.get("clear_first", True)),
                press_enter=bool(step.get("press_enter", False)),
                timeout_ms=int(step.get("timeout_ms") or 15000),
            )
            if "account_pass" in raw_text or step.get("sensitive"):
                return {"typed_into": selector or ref, "chars": len(rendered), "redacted": True}
            return res

        if stype == "press_key":
            key = render_template(str(step.get("key") or ""), ctx_vars)
            if not key:
                raise ValueError("press_key step requires `key`")
            return await self._manager.press_key(profile_id, key)

        if stype == "scroll":
            return await self._manager.scroll(
                profile_id,
                delta_y=int(step.get("delta_y", 500)),
                delta_x=int(step.get("delta_x", 0)),
            )

        if stype == "eval_js":
            expr = render_template(str(step.get("expression") or ""), ctx_vars)
            if not expr:
                raise ValueError("eval_js step requires `expression`")
            val = await self._manager.eval_js(profile_id, expr)
            save_as = str(step.get("save_as") or "").strip()
            if save_as:
                ctx_vars[save_as] = val
                extracted[save_as] = val
            return {"value": val, "saved_as": save_as or None}

        if stype == "extract":
            selector = render_template(str(step.get("selector") or ""), ctx_vars)
            if not selector:
                raise ValueError("extract step requires `selector`")
            attr = str(step.get("attribute") or "innerText").strip()
            extract_all = bool(step.get("all", False))
            sel_js = json.dumps(selector)
            attr_js = json.dumps(attr)
            if extract_all:
                expr = (
                    f"(() => Array.from(document.querySelectorAll({sel_js})).map(el => {{"
                    f"const a = {attr_js};"
                    f"if (a === 'innerText') return (el.innerText || '').trim();"
                    f"if (a === 'textContent') return (el.textContent || '').trim();"
                    f"if (a === 'innerHTML') return el.innerHTML;"
                    f"if (a === 'value') return el.value ?? '';"
                    f"return el.getAttribute(a);"
                    f"}}))()"
                )
            else:
                expr = (
                    f"(() => {{ const el = document.querySelector({sel_js}); if (!el) return null;"
                    f"const a = {attr_js};"
                    f"if (a === 'innerText') return (el.innerText || '').trim();"
                    f"if (a === 'textContent') return (el.textContent || '').trim();"
                    f"if (a === 'innerHTML') return el.innerHTML;"
                    f"if (a === 'value') return el.value ?? '';"
                    f"return el.getAttribute(a);"
                    f"}})()"
                )
            val = await self._manager.eval_js(profile_id, expr)
            save_as = str(step.get("save_as") or "extracted").strip()
            ctx_vars[save_as] = val
            extracted[save_as] = val
            return {"selector": selector, "attribute": attr, "saved_as": save_as, "value": val}

        if stype == "screenshot":
            fname = render_template(step.get("filename"), ctx_vars) if step.get("filename") else None
            return await self._manager.screenshot(
                profile_id,
                full_page=bool(step.get("full_page", False)),
                filename=fname,
            )

        if stype == "totp_type":
            secret = str(step.get("secret") or "").strip()
            if secret:
                secret = render_template(secret, ctx_vars)
            elif profile is not None:
                secret = str(getattr(profile, "totp_secret", "") or "").strip()
            if not secret:
                raise ValueError("totp_type requires step `secret` or profile `totp_secret`")
            digits = int(step.get("digits") or 6)
            period = int(step.get("period") or 30)
            code = generate_totp(secret, digits=digits, period=period)
            selector = render_template(step.get("selector"), ctx_vars) if step.get("selector") else None
            ref = render_template(step.get("ref"), ctx_vars) if step.get("ref") else None
            await self._manager.type_text(
                profile_id,
                code,
                ref=ref,
                selector=selector,
                clear_first=bool(step.get("clear_first", True)),
                press_enter=bool(step.get("press_enter", False)),
                timeout_ms=int(step.get("timeout_ms") or 15000),
            )
            # Never log secret or raw OTP value
            return {"typed_into": selector or ref, "digits": len(code), "redacted": True}

        if stype == "if_selector":
            selector = render_template(str(step.get("selector") or ""), ctx_vars)
            expected_exists = bool(step.get("exists", True))
            expr = f"(() => Boolean(document.querySelector({json.dumps(selector)})))()"
            found = bool(await self._manager.eval_js(profile_id, expr))
            branch_name = "then" if (found == expected_exists) else "else"
            branch_steps = step.get(branch_name) or []
            if branch_steps:
                await self._exec_step_list(
                    profile_id=profile_id,
                    profile=profile,
                    steps=branch_steps,
                    ctx_vars=ctx_vars,
                    extracted=extracted,
                    step_logs=step_logs,
                    cancel_event=cancel_event,
                    depth=depth + 1,
                    silent=silent,
                )
            return {"selector": selector, "found": found, "branch": branch_name}

        if stype == "loop":
            sub_steps = step.get("steps") or []
            var_name = str(step.get("var") or "item").strip() or "item"
            raw_items = step.get("items")
            if isinstance(raw_items, str) and raw_items in ctx_vars and isinstance(ctx_vars[raw_items], list):
                items_list = list(ctx_vars[raw_items])
            elif isinstance(raw_items, list):
                items_list = list(raw_items)
            else:
                count = min(MAX_LOOP_COUNT, max(0, int(step.get("count") or 0)))
                items_list = list(range(count))

            iterations = 0
            for i, item in enumerate(items_list):
                if cancel_event.is_set():
                    raise asyncio.CancelledError()
                ctx_vars["loop_index"] = i
                ctx_vars[var_name] = item
                await self._exec_step_list(
                    profile_id=profile_id,
                    profile=profile,
                    steps=sub_steps,
                    ctx_vars=ctx_vars,
                    extracted=extracted,
                    step_logs=step_logs,
                    cancel_event=cancel_event,
                    depth=depth + 1,
                    silent=silent,
                )
                iterations += 1
            return {"iterations": iterations}

        if stype == "clear_cookies":
            if hasattr(self._manager, "clear_cookies") and callable(self._manager.clear_cookies):
                res = await self._manager.clear_cookies(profile_id)
                return res if res is not None else {"cleared": True}
            rb = (
                self._manager.get_running(profile_id)
                if hasattr(self._manager, "get_running")
                else None
            )
            if rb is not None and getattr(rb, "pw_context", None) is not None:
                await rb.pw_context.clear_cookies()
                return {"cleared": True, "method": "playwright_context"}
            store = getattr(self._manager, "store", None)
            if store is not None and hasattr(store, "clear_cache"):
                types = step.get("types") or ["cookies"]
                return store.clear_cache(profile_id, list(types))
            return {"cleared": True, "method": "noop"}

        raise ValueError(f"Unsupported RPA step type: {stype!r}")


# ---------------------------------------------------------------------------
# Background Recurring Scheduler
# ---------------------------------------------------------------------------

class RPAScheduler:
    """Asyncio background scheduler triggering due interval/daily RPA workflows."""

    def __init__(
        self,
        store: RPAStore,
        engine: RPAEngine,
        *,
        tick_interval_s: float = 15.0,
        use_utc: bool = True,
    ):
        self._store = store
        self._engine = engine
        self._tick_interval_s = max(0.1, float(tick_interval_s))
        self._use_utc = use_utc
        self._task: asyncio.Task[None] | None = None
        self._stop_event = asyncio.Event()

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    def start(self) -> None:
        if self.running:
            return
        self._stop_event.clear()
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self._stop_event.set()
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except BaseException:
                pass
            self._task = None

    async def tick(self, *, now_ts: float | None = None) -> list[dict[str, Any]]:
        """Evaluate all workflows once and launch any whose schedule is due."""
        triggered: list[dict[str, Any]] = []
        workflows = await asyncio.to_thread(self._store.list_workflows)
        for wf in workflows:
            if self._engine.is_workflow_running(wf["id"]):
                continue
            if not is_schedule_due(wf, now_ts=now_ts, use_utc=self._use_utc):
                continue
            sched = wf.get("schedule") or {}
            pids = list(sched.get("profile_ids") or [])
            conc = max(1, int(sched.get("concurrency") or 2))
            try:
                run = await self._engine.start_run(
                    wf["id"],
                    pids,
                    concurrency=conc,
                    trigger="schedule",
                    wait=False,
                )
                triggered.append(run)
            except Exception as exc:
                logger.warning("Scheduled RPA run failed for %s: %s", wf["id"], exc)
        return triggered

    async def _loop(self) -> None:
        while not self._stop_event.is_set():
            try:
                await self.tick()
            except asyncio.CancelledError:
                break
            except Exception:
                logger.exception("RPA scheduler tick error")
            try:
                await asyncio.wait_for(self._stop_event.wait(), timeout=self._tick_interval_s)
            except asyncio.TimeoutError:
                continue


# ---------------------------------------------------------------------------
# Batch Form / Onboarding Pipeline Helpers & Compiler
# ---------------------------------------------------------------------------

_PROFILE_EMAIL_RE = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}")

BATCH_SIGNUP_PRESETS: tuple[dict[str, Any], ...] = (
    {
        "id": "otp",
        "flow_mode": "otp",
        "name": "邮箱验证码自动回填",
        "description": "自动填写邮箱与密码、点击发送验证码、拉取收信 API 验证码回填并断言成功。",
        "defaults": {
            "email_selector": 'input[type="email"], input[name*="email" i], input[name*="mail" i]',
            "username_selector": "",
            "password_selector": 'input[type="password"]',
            "send_code_selector": 'button[data-send-code], button[class*="code" i]',
            "otp_selector": 'input[autocomplete="one-time-code"], input[name*="code" i], input[name*="otp" i]',
            "submit_selector": 'button[type="submit"], input[type="submit"]',
            "otp_timeout_s": 60,
        },
    },
    {
        "id": "link",
        "flow_mode": "link",
        "name": "邮箱激活链接自动跳转",
        "description": "提交表单后自动轮询收信 API 提取激活确认链接并在同窗口打开完成验证。",
        "defaults": {
            "email_selector": 'input[type="email"], input[name*="email" i], input[name*="mail" i]',
            "username_selector": "",
            "password_selector": 'input[type="password"]',
            "send_code_selector": "",
            "otp_selector": "",
            "submit_selector": 'button[type="submit"], input[type="submit"]',
            "otp_timeout_s": 60,
        },
    },
    {
        "id": "direct",
        "flow_mode": "direct",
        "name": "免验证码表单直提",
        "description": "自动填写账号、邮箱与强密码并提交表单，校验跳转网址或成功文案。",
        "defaults": {
            "email_selector": 'input[type="email"], input[name*="email" i], input[name*="mail" i]',
            "username_selector": 'input[name*="user" i], input[name*="login" i]',
            "password_selector": 'input[type="password"]',
            "send_code_selector": "",
            "otp_selector": "",
            "submit_selector": 'button[type="submit"], input[type="submit"]',
            "otp_timeout_s": 30,
        },
    },
)


def extract_profile_email(prof: Any) -> str:
    """Extract the primary email address configured on a BrowserProfile."""
    for field in ("account_user", "notes", "name"):
        raw = str(getattr(prof, field, "") or "").strip()
        if not raw:
            continue
        match = _PROFILE_EMAIL_RE.search(raw)
        if match:
            return match.group(0)
    return ""


def sanitize_handle_prefix(raw: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9]+", "", str(raw or "")).lower()
    if not cleaned or not cleaned[0].isalpha():
        cleaned = f"usr{cleaned}"
    return cleaned[:12] if len(cleaned) >= 4 else (cleaned + "acct")[:8]


def generate_strong_password(length: int = 14) -> str:
    """Generate a compliant strong password with upper, lower, digit, and symbol."""
    eff_len = max(10, min(32, int(length)))
    upper = "ABCDEFGHJKLMNPQRSTUVWXYZ"
    lower = "abcdefghijkmnopqrstuvwxyz"
    digits = "23456789"
    symbols = "!@#$%"
    pool = upper + lower + digits
    chars = [
        secrets.choice(upper),
        secrets.choice(lower),
        secrets.choice(digits),
        secrets.choice(symbols),
        *(secrets.choice(pool) for _ in range(eff_len - 4)),
    ]
    # Deterministic Fisher-Yates shuffle using CSPRNG
    for i in range(len(chars) - 1, 0, -1):
        j = secrets.randbelow(i + 1)
        chars[i], chars[j] = chars[j], chars[i]
    return "".join(chars)


def compile_signup_steps(
    spec: dict[str, Any],
    *,
    allow_loopback_email: bool = False,
) -> list[dict[str, Any]]:
    """Compile a declarative form specification into validated RPA steps."""
    signup_url = str(spec.get("signup_url") or "").strip()
    if not signup_url.startswith(("http://", "https://")):
        raise ValueError("signup_url must start with http:// or https://")

    flow_mode = str(spec.get("flow_mode") or "otp").strip().lower()
    if flow_mode not in ("otp", "link", "direct"):
        raise ValueError("flow_mode must be one of: otp, link, direct")

    email_sel = str(spec.get("email_selector") or "").strip()
    user_sel = str(spec.get("username_selector") or "").strip()
    pass_sel = str(spec.get("password_selector") or "").strip()
    confirm_sel = str(spec.get("confirm_password_selector") or "").strip()
    agree_sel = str(spec.get("agree_checkbox_selector") or "").strip()
    send_sel = str(spec.get("send_code_selector") or "").strip()
    otp_sel = str(spec.get("otp_selector") or "").strip()
    submit_sel = str(spec.get("submit_selector") or "").strip()
    success_sel = str(spec.get("success_selector") or "").strip()
    success_text = str(spec.get("success_text") or "").strip()
    success_url = str(spec.get("success_url_contains") or "").strip()

    otp_timeout_s = int(spec.get("otp_timeout_s") or 60)
    if not 5 <= otp_timeout_s <= 300:
        raise ValueError("otp_timeout_s must be between 5 and 300 seconds")

    if not email_sel and not user_sel:
        raise ValueError("At least one of email_selector or username_selector is required")
    if not pass_sel:
        raise ValueError("password_selector is required")
    if flow_mode == "otp" and not otp_sel:
        raise ValueError("otp_selector is required when flow_mode is 'otp'")
    if not submit_sel:
        raise ValueError("submit_selector is required")

    steps: list[dict[str, Any]] = [
        {"type": "goto", "url": signup_url, "wait_until": "domcontentloaded"},
        {"type": "wait", "ms": 600},
    ]
    if user_sel:
        steps.append({"type": "type", "selector": user_sel, "text": "{{gen.username}}", "clear_first": True})
    if email_sel:
        steps.append({"type": "type", "selector": email_sel, "text": "{{profile.email}}", "clear_first": True})
    steps.append({"type": "type", "selector": pass_sel, "text": "{{gen.password}}", "clear_first": True})
    if confirm_sel:
        steps.append({"type": "type", "selector": confirm_sel, "text": "{{gen.password}}", "clear_first": True})
    if agree_sel:
        steps.append({"type": "click", "selector": agree_sel})

    if flow_mode == "otp":
        if send_sel:
            steps.append({"type": "click", "selector": send_sel})
        fetch_step: dict[str, Any] = {
            "type": "fetch_email_code",
            "mode": "otp",
            "save_as": "signup_otp",
            "selector": otp_sel,
            "timeout_ms": otp_timeout_s * 1000,
            "poll_interval_ms": 2000,
        }
        if allow_loopback_email:
            fetch_step["_allow_loopback"] = True
        steps.append(fetch_step)
        steps.append({"type": "click", "selector": submit_sel})
    elif flow_mode == "link":
        steps.append({"type": "click", "selector": submit_sel})
        fetch_link: dict[str, Any] = {
            "type": "fetch_email_code",
            "mode": "link",
            "save_as": "signup_link",
            "open_link": True,
            "timeout_ms": otp_timeout_s * 1000,
            "poll_interval_ms": 2000,
        }
        if allow_loopback_email:
            fetch_link["_allow_loopback"] = True
        steps.append(fetch_link)
    else:
        steps.append({"type": "click", "selector": submit_sel})

    steps.append({"type": "wait", "ms": 800})
    if success_sel:
        steps.append({"type": "assert", "kind": "selector_exists", "selector": success_sel})
    if success_text:
        steps.append({"type": "assert", "kind": "text_contains", "expected": success_text})
    if success_url:
        steps.append({"type": "assert", "kind": "url_contains", "expected": success_url})

    validate_steps(steps)
    return steps
