import sqlite3
from collections.abc import Collection
from datetime import UTC, datetime
from typing import NamedTuple

from llm_home_lab.state.sqlite_base import SqliteStore

# ``sticky_sessions`` belongs to gateways that bound a whole session to one node. They still
# read and write it after a rollback, so its shape must never change; this gateway only reads
# its rows and deletes them.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS sticky_sessions (
    session_id TEXT PRIMARY KEY,
    backend_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS sticky_model_sessions (
    session_id TEXT NOT NULL,
    model TEXT NOT NULL,
    backend_id TEXT NOT NULL,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (session_id, model)
);
"""


class StickyKey(NamedTuple):
    """What a sticky binding is for: one session's chats for one model."""

    session_id: str
    # The model's canonical id; ``None`` for a binding an older gateway stored without a model.
    model: str | None


def _parse_timestamp(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class StickySessionStore(SqliteStore):
    def __init__(self, db_path: str) -> None:
        super().__init__(db_path, _SCHEMA)

    def load_assignments(self) -> list[tuple[StickyKey, str, datetime | None]]:
        """Every row as (key, backend_id, updated_at); updated_at is None when unreadable."""
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT session_id, NULL, backend_id, updated_at FROM sticky_sessions "
                "UNION ALL "
                "SELECT session_id, model, backend_id, updated_at FROM sticky_model_sessions"
            ).fetchall()
        return [
            (StickyKey(session_id, model), backend_id, _parse_timestamp(updated_at))
            for session_id, model, backend_id, updated_at in rows
        ]

    def save(
        self,
        session_id: str,
        model: str,
        backend_id: str,
        updated_at: datetime | None = None,
        *,
        dropping: Collection[StickyKey] = (),
    ) -> None:
        """Write one binding and delete the ``dropping`` ones, in one transaction."""
        timestamp = (updated_at or datetime.now(UTC)).isoformat()
        self._write(self._save_rows, session_id, model, backend_id, timestamp, tuple(dropping))

    def delete_many(self, keys: Collection[StickyKey]) -> None:
        if not keys:
            return
        self._write(self._delete_rows, tuple(keys))

    def _save_rows(
        self,
        session_id: str,
        model: str,
        backend_id: str,
        timestamp: str,
        dropping: tuple[StickyKey, ...],
    ) -> None:
        with self._connection() as conn:
            conn.execute(
                "INSERT INTO sticky_model_sessions (session_id, model, backend_id, updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(session_id, model) DO UPDATE SET "
                "backend_id = excluded.backend_id, "
                "updated_at = excluded.updated_at",
                (session_id, model, backend_id, timestamp),
            )
            self._delete(conn, dropping)

    def _delete_rows(self, keys: tuple[StickyKey, ...]) -> None:
        with self._connection() as conn:
            self._delete(conn, keys)

    @staticmethod
    def _delete(conn: sqlite3.Connection, keys: tuple[StickyKey, ...]) -> None:
        conn.executemany(
            "DELETE FROM sticky_sessions WHERE session_id = ?",
            [(key.session_id,) for key in keys if key.model is None],
        )
        conn.executemany(
            "DELETE FROM sticky_model_sessions WHERE session_id = ? AND model = ?",
            [key for key in keys if key.model is not None],
        )
