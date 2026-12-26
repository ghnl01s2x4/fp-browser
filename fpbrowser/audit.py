"""Structured operation audit logger backed by SQLite WAL storage."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any

from .storage_sqlite import SQLiteStorage


def _now_iso() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _normalize_detail(detail: dict[str, Any] | str | None) -> dict[str, Any]:
    if detail is None:
        return {}
    if isinstance(detail, dict):
        return dict(detail)
    return {"message": str(detail)}


def _row_to_entry(row: Any) -> dict[str, Any]:
    raw_detail = row["detail_json"] or "{}"
    try:
        parsed = json.loads(raw_detail)
        if not isinstance(parsed, dict):
            parsed = {"value": parsed}
    except json.JSONDecodeError:
        parsed = {"raw": raw_detail}
    return {
        "id": int(row["id"]),
        "action": row["action"],
        "target_type": row["target_type"],
        "target_id": row["target_id"],
        "actor": row["actor"],
        "detail": parsed,
        "created_at": row["created_at"],
    }


class AuditStore:
    """Thread-safe structured audit log store."""

    def __init__(
        self,
        db_path: Path | str | None = None,
        *,
        storage: SQLiteStorage | None = None,
    ):
        self._storage = storage or SQLiteStorage(db_path)

    @property
    def db_path(self) -> Path:
        return self._storage.db_path

    @property
    def storage(self) -> SQLiteStorage:
        return self._storage

    def record(
        self,
        action: str,
        target_type: str = "profile",
        target_id: str = "",
        actor: str = "local",
        detail: dict[str, Any] | str | None = None,
    ) -> dict[str, Any]:
        act = str(action or "").strip()
        if not act:
            raise ValueError("Audit action is required")
        ttype = str(target_type or "profile").strip()
        tid = str(target_id or "").strip()
        act_actor = str(actor or "local").strip()
        detail_dict = _normalize_detail(detail)
        detail_json = json.dumps(detail_dict, ensure_ascii=False, default=str)
        created_at = _now_iso()

        with self._storage.write_transaction() as conn:
            cur = conn.execute(
                """
                INSERT INTO audit_logs (action, target_type, target_id, actor, detail_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?)
                """,
                (act, ttype, tid, act_actor, detail_json, created_at),
            )
            row_id = int(cur.lastrowid or 0)

        return {
            "id": row_id,
            "action": act,
            "target_type": ttype,
            "target_id": tid,
            "actor": act_actor,
            "detail": detail_dict,
            "created_at": created_at,
        }

    def _build_where(
        self,
        *,
        action: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
        actor: str | None = None,
        search: str | None = None,
    ) -> tuple[str, list[Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if action:
            clauses.append("action = ?")
            params.append(action)
        if target_type:
            clauses.append("target_type = ?")
            params.append(target_type)
        if target_id:
            clauses.append("target_id = ?")
            params.append(target_id)
        if actor:
            clauses.append("actor = ?")
            params.append(actor)
        q = (search or "").strip()
        if q:
            like = f"%{q}%"
            clauses.append(
                "(action LIKE ? COLLATE NOCASE "
                "OR target_type LIKE ? COLLATE NOCASE "
                "OR target_id LIKE ? COLLATE NOCASE "
                "OR actor LIKE ? COLLATE NOCASE "
                "OR detail_json LIKE ? COLLATE NOCASE)"
            )
            params.extend([like, like, like, like, like])
        where_sql = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        return where_sql, params

    def list(
        self,
        limit: int = 100,
        offset: int = 0,
        action: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
        actor: str | None = None,
        search: str | None = None,
    ) -> list[dict[str, Any]]:
        lim = max(0, int(limit))
        off = max(0, int(offset))
        if lim == 0:
            return []
        where_sql, params = self._build_where(
            action=action,
            target_type=target_type,
            target_id=target_id,
            actor=actor,
            search=search,
        )
        sql = f"SELECT * FROM audit_logs {where_sql} ORDER BY id DESC LIMIT ? OFFSET ?"
        params.extend([lim, off])
        with self._storage.read_connection() as conn:
            rows = conn.execute(sql, params).fetchall()
        return [_row_to_entry(r) for r in rows]

    def count(
        self,
        *,
        action: str | None = None,
        target_type: str | None = None,
        target_id: str | None = None,
        actor: str | None = None,
        search: str | None = None,
    ) -> int:
        where_sql, params = self._build_where(
            action=action,
            target_type=target_type,
            target_id=target_id,
            actor=actor,
            search=search,
        )
        sql = f"SELECT COUNT(*) AS cnt FROM audit_logs {where_sql}"
        with self._storage.read_connection() as conn:
            row = conn.execute(sql, params).fetchone()
        return int(row["cnt"]) if row else 0

    def clear(self, *, before: str | None = None) -> int:
        with self._storage.write_transaction() as conn:
            if before:
                cur = conn.execute("DELETE FROM audit_logs WHERE created_at < ?", (before,))
            else:
                cur = conn.execute("DELETE FROM audit_logs")
            return int(cur.rowcount or 0)
