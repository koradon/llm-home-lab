from datetime import UTC, datetime

from llm_home_lab.state.sqlite_base import SqliteStore

_SCHEMA = """
CREATE TABLE IF NOT EXISTS sticky_sessions (
    session_id TEXT PRIMARY KEY,
    backend_id TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""


class StickySessionStore(SqliteStore):
    def __init__(self, db_path: str) -> None:
        super().__init__(db_path, _SCHEMA)

    def load_assignments(self) -> dict[str, str]:
        with self._connection() as conn:
            rows = conn.execute("SELECT session_id, backend_id FROM sticky_sessions").fetchall()
        return dict(rows)

    def save(self, session_id: str, backend_id: str, updated_at: datetime | None = None) -> None:
        timestamp = (updated_at or datetime.now(UTC)).isoformat()
        with self._connection() as conn:
            conn.execute(
                "INSERT INTO sticky_sessions (session_id, backend_id, updated_at) "
                "VALUES (?, ?, ?) "
                "ON CONFLICT(session_id) DO UPDATE SET "
                "backend_id = excluded.backend_id, "
                "updated_at = excluded.updated_at",
                (session_id, backend_id, timestamp),
            )

    def delete(self, session_id: str) -> None:
        with self._connection() as conn:
            conn.execute("DELETE FROM sticky_sessions WHERE session_id = ?", (session_id,))
