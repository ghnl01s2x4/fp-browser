"""Atomic, optimistic tag edits for a selection of browser profiles."""

from __future__ import annotations

import json
from collections.abc import Sequence
from typing import Any

from .profiles import SAFE_ID_RE, _now_iso, _parse_json_list
from .storage_sqlite import SQLiteStorage


class TagConflictError(RuntimeError):
    """A profile's ordered tags no longer match the editor's snapshot."""


def validate_profile_ids(profile_ids: Sequence[str]) -> list[str]:
    if (not isinstance(profile_ids, (list, tuple)) or not 1 <= len(profile_ids) <= 200
            or any(not isinstance(pid, str) or not SAFE_ID_RE.fullmatch(pid) for pid in profile_ids)
            or len(set(profile_ids)) != len(profile_ids)):
        raise ValueError("profile_ids must contain 1..200 distinct valid profile IDs")
    return list(profile_ids)


def _clean_tags(values: Sequence[str], field: str) -> list[str]:
    if not isinstance(values, (list, tuple)) or len(values) > 20:
        raise ValueError(f"{field} must be a list of at most 20 tags")
    tags = []
    for raw in values:
        if not isinstance(raw, str) or "," in raw or any(ord(c) < 32 for c in raw):
            raise ValueError(f"Invalid tag in {field}")
        tag = raw.strip()
        if not 1 <= len(tag) <= 40:
            raise ValueError("Tags must contain 1..40 characters")
        if tag not in tags:
            tags.append(tag)
    return tags


def batch_update_profile_tags(
    storage: SQLiteStorage,
    *,
    profile_ids: Sequence[str],
    add: Sequence[str] = (),
    remove: Sequence[str] = (),
    expected: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    ids = validate_profile_ids(profile_ids)
    additions = _clean_tags(add, "add")
    removals = set(_clean_tags(remove, "remove"))
    if not additions and not removals:
        raise ValueError("At least one tag to add or remove is required")
    if removals.intersection(additions):
        raise ValueError("A tag cannot be both added and removed")
    if expected is not None:
        if not isinstance(expected, dict) or not expected.keys() <= set(ids):
            raise ValueError("expected must be an object keyed by selected profile IDs")
        if any(not isinstance(tags, list) or not all(isinstance(t, str) for t in tags)
               for tags in expected.values()):
            raise ValueError("Expected tags must be lists of strings")

    items = []
    changed = 0
    placeholders = ",".join("?" for _ in ids)
    with storage.write_transaction() as conn:
        rows = conn.execute(
            f"SELECT id, tags_json, deleted_at FROM profiles WHERE id IN ({placeholders})", ids
        )
        current = {
            row["id"]: _parse_json_list(row["tags_json"])
            for row in rows if row["deleted_at"] is None
        }
        for pid in ids:
            if pid not in current:
                raise KeyError(f"Profile {pid} not found")
        if expected and any(current[pid] != tags for pid, tags in expected.items()):
            raise TagConflictError("标签已变化，请刷新后重试")

        now = _now_iso()
        for pid in ids:
            tags = [tag for tag in current[pid] if tag not in removals]
            tags.extend(tag for tag in additions if tag not in tags)
            if tags != current[pid]:
                conn.execute(
                    "UPDATE profiles SET tags_json = ?, updated_at = ? WHERE id = ?",
                    (json.dumps(tags, ensure_ascii=False), now, pid),
                )
                changed += 1
            items.append({"id": pid, "tags": tags})
    return {"ok": True, "changed": changed, "unchanged": len(ids) - changed, "items": items}
