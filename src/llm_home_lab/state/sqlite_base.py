import asyncio
import logging
import sqlite3
import threading
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path

from llm_home_lab.state.models import SessionNotFoundError

logger = logging.getLogger(__name__)


def _on_event_loop_thread() -> bool:
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


class SqliteStore:
    """One SQLite database file, used through one connection that lives as long as the store.

    The connection runs in WAL mode with ``synchronous=NORMAL``: a commit appends to the log
    without an fsync, and only a checkpoint syncs. A power loss can undo the newest commits but
    leaves the file consistent, which is enough for what these stores keep.
    """

    def __init__(self, db_path: str, schema: str) -> None:
        self._db_path = db_path
        Path(db_path).parent.mkdir(parents=True, exist_ok=True)
        # asyncio.to_thread workers and this store's writer thread share the connection;
        # _lock lets one of them use it at a time.
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._lock = threading.Lock()
        # One thread, so queued writes reach the file in the order they were made. At
        # interpreter exit the executor still runs the writes already queued.
        self._writer = ThreadPoolExecutor(max_workers=1, thread_name_prefix="sqlite-writer")
        with self._connection() as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.executescript(schema)

    @contextmanager
    def _connection(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
            except BaseException:
                # The connection outlives this call, so a failed transaction must not stay
                # open for the next caller to commit.
                self._conn.rollback()
                raise
            self._conn.commit()

    def _write(self, operation: Callable[..., None], *args: object) -> None:
        """Run ``operation`` on this store's writer thread, after every write queued before it.

        Called on a thread that runs an event loop, it returns at once, so the loop never waits
        for the disk, and a failure is logged. Any other caller waits for the write and gets
        its error.
        """
        done = self._writer.submit(operation, *args)
        if not _on_event_loop_thread():
            done.result()
            return
        done.add_done_callback(self._log_failed_write)

    async def flush(self) -> None:
        """Wait until every write queued so far has finished."""
        await asyncio.wrap_future(self._writer.submit(lambda: None))

    def _log_failed_write(self, done: Future[None]) -> None:
        error = done.exception()
        if error is not None:
            logger.error("SQLite write to %s failed", self._db_path, exc_info=error)

    def _require_session(self, conn: sqlite3.Connection, session_id: str) -> None:
        row = conn.execute("SELECT 1 FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if row is None:
            raise SessionNotFoundError(session_id)
