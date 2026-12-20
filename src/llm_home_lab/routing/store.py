from collections.abc import Collection
from datetime import UTC, datetime

from llm_home_lab.state.sqlite_base import SqliteStore

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sticky_sessions (
    session_id TEXT PRIMARY KEY,
    backend_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


def _parse_timestamp(raw: str) -> datetime | None:
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else parsed.replace(tzinfo=UTC)


class StickySessionStore(SqliteStore):
    def __init__(self, db_path: str) -> None:
        super().__init__(db_path, _SCHEMA)

    def load_assignments(self) -> list[tuple[str, str, datetime | None]]:
        """Every row as (session_id, backend_id, updated_at); updated_at is None when unreadable."""
        with self._connection() as conn:
            rows = conn.execute(
                "SELECT session_id, backend_id, updated_at FROM sticky_sessions"
            ).fetchall()
        return [
            (session_id, backend_id, _parse_timestamp(updated_at))
            for session_id, backend_id, updated_at in rows
        ]

    def save(
        self,
        session_id: str,
        backend_id: str,
        updated_at: datetime | None = None,
        *,
        dropping: Collection[str] = (),
    ) -> None:
        """Write one binding and delete the ``dropping`` sessions, in one transaction."""
        timestamp = (updated_at or datetime.now(UTC)).isoformat()
        self._write(self._save_rows, session_id, backend_id, timestamp, tuple(dropping))

    def delete(self, session_id: str) -> None:
        self._write(self._delete_rows, (session_id,))

    def delete_many(self, session_ids: Collection[str]) -> None:
        if not session_ids:
            return
        self._write(self._delete_rows, tuple(session_ids))

    def _save_rows(
        self, session_id: str, backend_id: str, timestamp: str, dropping: tuple[str, ...]
    ) -> None:
        with self._connection() as conn:
            conn.execute(
                "INSERT INTO sticky_sessions (session_id, backend_id, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "backend_id = excluded.backend_id, "
                "updated_at = excluded.updated_at",
                (session_id, backend_id, timestamp),
            )
            conn.executemany(
                "DELETE FROM sticky_sessions WHERE session_id = ?",
                [(dropped,) for dropped in dropping],
            )

    def _delete_rows(self, session_ids: tuple[str, ...]) -> None:
        with self._connection() as conn:
            conn.executemany(
                "DELETE FROM sticky_sessions WHERE session_id = ?",
                [(session_id,) for session_id in session_ids],
            )
