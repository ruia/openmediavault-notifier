import os
import sqlite3
from contextlib import closing, contextmanager
from dataclasses import dataclass
from pathlib import Path

from .render import Rendered

DEFAULT_QUEUE_PATH = "/var/lib/openmediavault-notifier/queue.sqlite"
QUEUE_PATH_ENV = "OMV_NOTIFIER_QUEUE"
DELAYS = (5 * 60, 15 * 60, 60 * 60, 4 * 60 * 60, 12 * 60 * 60)
CLAIM_SECONDS = 15 * 60
BUSY_TIMEOUT = 30
_SCHEMA = """CREATE TABLE IF NOT EXISTS deliveries (
    id INTEGER PRIMARY KEY,
    channel TEXT NOT NULL,
    event TEXT NOT NULL,
    title TEXT NOT NULL,
    text TEXT NOT NULL,
    html TEXT NOT NULL,
    severity TEXT NOT NULL,
    created REAL NOT NULL,
    attempts INTEGER NOT NULL,
    next_attempt REAL NOT NULL,
    claimed_until REAL
)"""


class QueueError(RuntimeError):
    pass


def queue_path() -> Path:
    return Path(os.environ.get(QUEUE_PATH_ENV, DEFAULT_QUEUE_PATH))


@dataclass(frozen=True)
class Pending:
    queue: "Queue"
    id: int
    channel: str
    event: str
    rendered: Rendered
    created: float
    attempts: int

    def done(self) -> None:
        self.queue.remove(self.id)

    def postpone(self, now: float):
        attempts = self.attempts + 1
        if attempts > len(DELAYS):
            self.queue.remove(self.id)
            return None
        delay = DELAYS[attempts - 1]
        self.queue.reschedule(self.id, attempts, now + delay)
        return delay


class Queue:
    def __init__(self, path: Path):
        self.path = path

    def add(self, channels, event: str, rendered: Rendered, now: float) -> dict:
        pending = {}
        with self._transaction() as db:
            for channel in channels:
                cursor = db.execute(
                    "INSERT INTO deliveries (channel, event, title, text, html, severity, created, attempts,"
                    " next_attempt, claimed_until) VALUES (?, ?, ?, ?, ?, ?, ?, 0, ?, ?)",
                    (channel, event, rendered.title, rendered.text, rendered.html, rendered.severity,
                     now, now, now + CLAIM_SECONDS),
                )
                pending[channel] = Pending(self, cursor.lastrowid, channel, event, rendered, now, 0)
        return pending

    def claim_due(self, now: float) -> list:
        with self._transaction() as db:
            rows = db.execute(
                "SELECT id, channel, event, title, text, html, severity, created, attempts FROM deliveries"
                " WHERE next_attempt <= ? AND (claimed_until IS NULL OR claimed_until <= ?) ORDER BY id",
                (now, now),
            ).fetchall()
            db.executemany("UPDATE deliveries SET claimed_until = ? WHERE id = ?",
                           [(now + CLAIM_SECONDS, row[0]) for row in rows])
        return [Pending(self, row[0], row[1], row[2], Rendered(*row[3:7]), row[7], row[8]) for row in rows]

    def reschedule(self, entry_id: int, attempts: int, next_attempt: float) -> None:
        with self._transaction() as db:
            db.execute(
                "UPDATE deliveries SET attempts = ?, next_attempt = ?, claimed_until = NULL WHERE id = ?",
                (attempts, next_attempt, entry_id),
            )

    def remove(self, entry_id: int) -> None:
        with self._transaction() as db:
            db.execute("DELETE FROM deliveries WHERE id = ?", (entry_id,))

    def clear(self) -> int:
        with self._transaction() as db:
            return db.execute("DELETE FROM deliveries").rowcount

    @contextmanager
    def _transaction(self):
        try:
            with closing(sqlite3.connect(self.path, timeout=BUSY_TIMEOUT, isolation_level=None)) as db:
                db.execute("BEGIN IMMEDIATE")
                db.execute(_SCHEMA)
                yield db
                db.execute("COMMIT")
        except sqlite3.Error as exc:
            raise QueueError(f"retry queue {self.path}: {exc}") from exc
