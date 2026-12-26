"""Reusable bookmark templates and safe offline Chromium ``Default/Bookmarks`` encoder.

Implements Chromium's exact ``BookmarkCodec`` structure and MD5 checksum
calculation (``components/bookmarks/browser/bookmark_codec.cc``):
- WebKit epoch timestamps: microseconds since 1601-01-01T00:00:00Z.
- MD5 updated recursively in ``bookmark_bar`` -> ``other`` -> ``synced`` order:
  - Folder node: ``id`` (UTF-8) + ``name`` (UTF-16LE) + ``"folder"`` (ASCII), then children.
  - URL node: ``id`` (UTF-8) + ``name`` (UTF-16LE) + ``"url"`` (ASCII) + ``url`` (UTF-8).
- Strictly refuses writes if the target browser profile is currently running.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import time
import uuid
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from .storage_sqlite import SQLiteStorage, resolve_db_path

WEBKIT_EPOCH_OFFSET_S = 11644473600
SAFE_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")

# Chromium canonical fixed GUIDs for the three permanent bookmark roots
ROOT_BOOKMARK_BAR_GUID = "0bc5d13f-2cba-5d74-951f-3f233fe6c908"
ROOT_OTHER_GUID = "82b081ec-3dd3-529c-8475-ab6c344590dd"
ROOT_SYNCED_GUID = "4cf2e351-0e85-532b-bb37-df045d8f8d0f"

_BOOKMARKS_SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS bookmark_templates (
    id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    items_json TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _generate_id(prefix: str = "bm") -> str:
    return f"{prefix}-{secrets.token_hex(4)}"


def chrome_timestamp(unix_ts: float | None = None) -> str:
    """Convert Unix timestamp (seconds) to Chromium 1601-01-01 microsecond string."""
    ts = time.time() if unix_ts is None else float(unix_ts)
    return str(int((ts + WEBKIT_EPOCH_OFFSET_S) * 1_000_000))


# ---------------------------------------------------------------------------
# Chromium BookmarkCodec Checksum & Safe JSON Builder/Merger
# ---------------------------------------------------------------------------

def _update_md5_node(md5_ctx: "hashlib._Hash", node: dict[str, Any]) -> None:
    node_id = str(node.get("id", ""))
    name = str(node.get("name", ""))
    node_type = str(node.get("type", "")).lower()

    md5_ctx.update(node_id.encode("utf-8"))
    md5_ctx.update(name.encode("utf-16-le"))

    if node_type == "url":
        md5_ctx.update(b"url")
        md5_ctx.update(str(node.get("url", "")).encode("utf-8"))
    else:
        md5_ctx.update(b"folder")
        for child in node.get("children") or []:
            if isinstance(child, dict):
                _update_md5_node(md5_ctx, child)


def compute_bookmarks_checksum(doc: dict[str, Any]) -> str:
    """Compute Chromium ``BookmarkCodec`` MD5 checksum over ``bookmark_bar``, ``other``, ``synced``."""
    roots = doc.get("roots")
    if not isinstance(roots, dict):
        raise ValueError("Invalid Bookmarks document: missing 'roots' object")
    md5_ctx = hashlib.md5()
    for root_key in ("bookmark_bar", "other", "synced"):
        root_node = roots.get(root_key)
        if isinstance(root_node, dict):
            _update_md5_node(md5_ctx, root_node)
    return md5_ctx.hexdigest()


def _max_node_id(node: dict[str, Any]) -> int:
    best = 0
    try:
        best = max(best, int(str(node.get("id", "0"))))
    except ValueError:
        pass
    for child in node.get("children") or []:
        if isinstance(child, dict):
            best = max(best, _max_node_id(child))
    return best


def _empty_bookmarks_doc(now_us: str | None = None) -> dict[str, Any]:
    ts = now_us or chrome_timestamp()
    doc: dict[str, Any] = {
        "checksum": "",
        "roots": {
            "bookmark_bar": {
                "children": [],
                "date_added": ts,
                "date_last_used": "0",
                "date_modified": ts,
                "guid": ROOT_BOOKMARK_BAR_GUID,
                "id": "1",
                "name": "Bookmarks bar",
                "type": "folder",
            },
            "other": {
                "children": [],
                "date_added": ts,
                "date_last_used": "0",
                "date_modified": "0",
                "guid": ROOT_OTHER_GUID,
                "id": "2",
                "name": "Other bookmarks",
                "type": "folder",
            },
            "synced": {
                "children": [],
                "date_added": ts,
                "date_last_used": "0",
                "date_modified": "0",
                "guid": ROOT_SYNCED_GUID,
                "id": "3",
                "name": "Mobile bookmarks",
                "type": "folder",
            },
        },
        "version": 1,
    }
    doc["checksum"] = compute_bookmarks_checksum(doc)
    return doc


def normalize_bookmark_items(items: list[dict[str, Any]]) -> list[dict[str, str]]:
    """Validate and normalize bookmark item definitions ``{"title", "url", "folder"}``."""
    out: list[dict[str, str]] = []
    if not isinstance(items, list):
        raise ValueError("Bookmark items must be a list")
    for idx, raw in enumerate(items):
        if not isinstance(raw, dict):
            raise ValueError(f"Bookmark item at index {idx} must be an object")
        url = str(raw.get("url") or "").strip()
        if not url:
            raise ValueError(f"Bookmark item at index {idx} is missing 'url'")
        title = str(raw.get("title") or raw.get("name") or url).strip()
        folder = str(raw.get("folder") or "").strip().strip("/")
        out.append({"title": title, "url": url, "folder": folder})
    return out


def build_bookmarks_document(
    items: list[dict[str, Any]],
    *,
    existing_doc: dict[str, Any] | None = None,
    merge: bool = True,
    timestamp_s: float | None = None,
) -> dict[str, Any]:
    """Build or merge a valid Chromium ``Bookmarks`` JSON document with exact MD5 checksum."""
    normalized = normalize_bookmark_items(items)
    ts_us = chrome_timestamp(timestamp_s)

    if merge and isinstance(existing_doc, dict) and isinstance(existing_doc.get("roots"), dict):
        doc = json.loads(json.dumps(existing_doc))
        roots = doc["roots"]
        # Ensure all 3 mandatory roots exist
        default_doc = _empty_bookmarks_doc(ts_us)
        for rk in ("bookmark_bar", "other", "synced"):
            if not isinstance(roots.get(rk), dict):
                roots[rk] = default_doc["roots"][rk]
            roots[rk].setdefault("children", [])
        doc["version"] = int(doc.get("version") or 1)
    else:
        doc = _empty_bookmarks_doc(ts_us)

    next_id = max(
        3,
        *[_max_node_id(doc["roots"][rk]) for rk in ("bookmark_bar", "other", "synced")],
    )

    def _alloc_id() -> str:
        nonlocal next_id
        next_id += 1
        return str(next_id)

    def _find_or_create_folder(parent: dict[str, Any], folder_path: str) -> dict[str, Any]:
        current = parent
        for segment in (seg.strip() for seg in folder_path.split("/") if seg.strip()):
            children = current.setdefault("children", [])
            found = None
            for ch in children:
                if (
                    isinstance(ch, dict)
                    and ch.get("type") == "folder"
                    and ch.get("name") == segment
                ):
                    found = ch
                    break
            if found is None:
                found = {
                    "children": [],
                    "date_added": ts_us,
                    "date_last_used": "0",
                    "date_modified": ts_us,
                    "guid": str(uuid.uuid4()),
                    "id": _alloc_id(),
                    "name": segment,
                    "type": "folder",
                }
                children.append(found)
                current["date_modified"] = ts_us
            current = found
        return current

    bar = doc["roots"]["bookmark_bar"]
    for item in normalized:
        target_folder = (
            _find_or_create_folder(bar, item["folder"]) if item["folder"] else bar
        )
        children = target_folder.setdefault("children", [])
        # Deduplicate by URL inside the target folder when merging
        existing_node = None
        for ch in children:
            if isinstance(ch, dict) and ch.get("type") == "url" and ch.get("url") == item["url"]:
                existing_node = ch
                break
        if existing_node is not None:
            existing_node["name"] = item["title"]
            target_folder["date_modified"] = ts_us
        else:
            children.append({
                "date_added": ts_us,
                "date_last_used": "0",
                "guid": str(uuid.uuid4()),
                "id": _alloc_id(),
                "name": item["title"],
                "type": "url",
                "url": item["url"],
            })
            target_folder["date_modified"] = ts_us

    doc["checksum"] = compute_bookmarks_checksum(doc)
    return doc


def inject_bookmarks_to_profile_dir(
    user_data_dir: Path | str,
    items: list[dict[str, Any]],
    *,
    is_running: bool = False,
    merge: bool = True,
    timestamp_s: float | None = None,
) -> dict[str, Any]:
    """Safely write/merge ``<user_data_dir>/Default/Bookmarks`` for a stopped profile.

    Refuses write and raises ``RuntimeError("Stop profile before injecting bookmarks")``
    when ``is_running`` is True.
    """
    if is_running:
        raise RuntimeError("Stop profile before injecting bookmarks")

    ud = Path(user_data_dir)
    default_dir = ud / "Default"
    default_dir.mkdir(parents=True, exist_ok=True)
    bookmarks_path = default_dir / "Bookmarks"

    existing_doc: dict[str, Any] | None = None
    if merge and bookmarks_path.is_file():
        # Merge must never replace an unreadable file with only the new items.
        raw = bookmarks_path.read_text(encoding="utf-8-sig")
        if raw.strip():
            parsed = json.loads(raw)
            if not isinstance(parsed, dict) or not isinstance(parsed.get("roots"), dict):
                raise ValueError("Cannot merge invalid Chromium bookmarks")
            existing_doc = parsed

    doc = build_bookmarks_document(
        items,
        existing_doc=existing_doc,
        merge=merge,
        timestamp_s=timestamp_s,
    )

    tmp_path = default_dir / f".Bookmarks.tmp.{secrets.token_hex(4)}"
    payload = json.dumps(doc, indent=3, ensure_ascii=False)
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, bookmarks_path)
    finally:
        if tmp_path.exists():
            tmp_path.unlink(missing_ok=True)

    return {
        "path": str(bookmarks_path),
        "checksum": doc["checksum"],
        "injected_items": len(items),
        "merged": bool(merge and existing_doc is not None),
    }


# ---------------------------------------------------------------------------
# Bookmark Templates Store (SQLite WAL)
# ---------------------------------------------------------------------------

@dataclass
class BookmarkTemplate:
    id: str
    name: str
    items: list[dict[str, str]] = field(default_factory=list)
    created_at: str = field(default_factory=_now_iso)
    updated_at: str = field(default_factory=_now_iso)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _row_to_template(row: Any) -> BookmarkTemplate:
    raw = row["items_json"] or "[]"
    try:
        items = json.loads(raw)
        if not isinstance(items, list):
            items = []
    except json.JSONDecodeError:
        items = []
    return BookmarkTemplate(
        id=row["id"],
        name=row["name"],
        items=items,
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class BookmarkStore:
    """Thread-safe SQLite store for reusable Chromium bookmark templates."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        storage: SQLiteStorage | None = None,
    ):
        self._storage = storage or SQLiteStorage(resolve_db_path(db_path))
        self._init_schema()

    @property
    def db_path(self) -> Path:
        return self._storage.db_path

    @property
    def storage(self) -> SQLiteStorage:
        return self._storage

    def _init_schema(self) -> None:
        with self._storage.write_transaction() as conn:
            for stmt in _BOOKMARKS_SCHEMA_SQL.strip().split(";"):
                s = stmt.strip()
                if s:
                    conn.execute(s)

    def list(self) -> list[BookmarkTemplate]:
        with self._storage.read_connection() as conn:
            rows = conn.execute(
                "SELECT * FROM bookmark_templates ORDER BY created_at ASC, id ASC"
            ).fetchall()
        return [_row_to_template(r) for r in rows]

    def get(self, template_id: str) -> BookmarkTemplate | None:
        with self._storage.read_connection() as conn:
            row = conn.execute(
                "SELECT * FROM bookmark_templates WHERE id = ?",
                (template_id,),
            ).fetchone()
        return _row_to_template(row) if row else None

    def create(
        self,
        name: str,
        items: list[dict[str, Any]] | None = None,
        *,
        template_id: str | None = None,
    ) -> BookmarkTemplate:
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("Bookmark template name is required")
        tid = (template_id or _generate_id("bm")).strip()
        if not SAFE_ID_RE.match(tid):
            raise ValueError(f"Invalid bookmark template id {tid!r}")
        norm_items = normalize_bookmark_items(items or [])
        now = _now_iso()
        tpl = BookmarkTemplate(
            id=tid,
            name=clean_name,
            items=norm_items,
            created_at=now,
            updated_at=now,
        )
        with self._storage.write_transaction() as conn:
            exists = conn.execute(
                "SELECT 1 FROM bookmark_templates WHERE id = ?",
                (tid,),
            ).fetchone()
            if exists:
                raise ValueError(f"Bookmark template {tid!r} already exists")
            conn.execute(
                """
                INSERT INTO bookmark_templates (id, name, items_json, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (
                    tpl.id,
                    tpl.name,
                    json.dumps(tpl.items, ensure_ascii=False),
                    tpl.created_at,
                    tpl.updated_at,
                ),
            )
        return tpl

    def update(
        self,
        template_id: str,
        *,
        name: str | None = None,
        items: list[dict[str, Any]] | None = None,
    ) -> BookmarkTemplate:
        with self._storage.write_transaction() as conn:
            row = conn.execute(
                "SELECT * FROM bookmark_templates WHERE id = ?",
                (template_id,),
            ).fetchone()
            if row is None:
                raise KeyError(f"Bookmark template {template_id!r} not found")
            cur = _row_to_template(row)
            new_name = cur.name if name is None else str(name).strip()
            if not new_name:
                raise ValueError("Bookmark template name cannot be empty")
            new_items = cur.items if items is None else normalize_bookmark_items(items)
            now = _now_iso()
            conn.execute(
                """
                UPDATE bookmark_templates
                SET name = ?, items_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (new_name, json.dumps(new_items, ensure_ascii=False), now, template_id),
            )
            return BookmarkTemplate(
                id=cur.id,
                name=new_name,
                items=new_items,
                created_at=cur.created_at,
                updated_at=now,
            )

    def delete(self, template_id: str) -> bool:
        with self._storage.write_transaction() as conn:
            cur = conn.execute(
                "DELETE FROM bookmark_templates WHERE id = ?",
                (template_id,),
            )
            return (cur.rowcount or 0) > 0

    def apply_to_profile(
        self,
        template_id: str,
        user_data_dir: Path | str,
        *,
        is_running: bool = False,
        merge: bool = True,
        timestamp_s: float | None = None,
    ) -> dict[str, Any]:
        tpl = self.get(template_id)
        if tpl is None:
            raise KeyError(f"Bookmark template {template_id!r} not found")
        res = inject_bookmarks_to_profile_dir(
            user_data_dir,
            tpl.items,
            is_running=is_running,
            merge=merge,
            timestamp_s=timestamp_s,
        )
        res["template_id"] = tpl.id
        res["template_name"] = tpl.name
        return res
