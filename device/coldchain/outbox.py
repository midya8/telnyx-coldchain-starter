"""Durable store-and-forward outbox (SQLite).

Every reading gets its seq at capture time, in the same transaction that stores it, so:
  - a retry after a lost ACK resends the same seq (the server dedupes it);
  - a reboot continues the sequence instead of restarting at 0;
  - a dead zone just grows the queue, and the backlog drains in batches on reconnect.

If the database is wiped (reflash), a new random seq_epoch is created; the server sees
the new epoch and restarts duplicate detection instead of discarding everything as replays.
"""

from __future__ import annotations

import json
import os
import secrets
import sqlite3
import threading
import time
from collections.abc import Iterable
from typing import Any

_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS readings (
  seq INTEGER PRIMARY KEY,
  payload TEXT NOT NULL,
  created_at INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS dead_letter (
  seq INTEGER PRIMARY KEY,
  payload TEXT NOT NULL,
  error TEXT NOT NULL,
  at INTEGER NOT NULL
);
"""


class Outbox:
    def __init__(self, path: str, max_rows: int = 20_000) -> None:
        if path != ":memory:":
            os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
        self._db = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
        self._lock = threading.Lock()
        self.max_rows = max_rows
        with self._lock:
            self._db.execute("PRAGMA journal_mode=WAL")
            # FULL: a reading the agent logged as captured survives a power cut.
            self._db.execute("PRAGMA synchronous=FULL")
            self._db.executescript(_SCHEMA)
            if self._get("seq_epoch") is None:
                self._set("seq_epoch", str(secrets.randbelow(2**32 - 1) + 1))
                self._set("next_seq", "0")
                self._set("dropped", "0")

    # -- meta -------------------------------------------------------------------------

    def _get(self, key: str) -> str | None:
        row = self._db.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
        return row[0] if row else None

    def _set(self, key: str, value: str) -> None:
        self._db.execute(
            "INSERT INTO meta(key, value) VALUES(?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, value),
        )

    def get_meta(self, key: str, default: str | None = None) -> str | None:
        with self._lock:
            v = self._get(key)
        return default if v is None else v

    def set_meta(self, key: str, value: str) -> None:
        with self._lock:
            self._set(key, value)

    @property
    def seq_epoch(self) -> int:
        return int(self.get_meta("seq_epoch") or "1")

    @property
    def dropped(self) -> int:
        return int(self.get_meta("dropped") or "0")

    # -- readings ---------------------------------------------------------------------

    def capture(self, reading: dict[str, Any]) -> dict[str, Any]:
        """Assign the next seq and persist the reading atomically. Returns it with its seq."""
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                seq = int(self._get("next_seq") or "0")
                full = {"seq": seq, **reading}
                self._db.execute(
                    "INSERT INTO readings(seq, payload, created_at) VALUES(?, ?, ?)",
                    (seq, json.dumps(full, separators=(",", ":")), int(time.time() * 1000)),
                )
                self._set("next_seq", str(seq + 1))
                over = self._db.execute("SELECT COUNT(*) FROM readings").fetchone()[0] - self.max_rows
                if over > 0:
                    # Bounded queue: drop the oldest. The server will count them as gaps.
                    self._db.execute(
                        "DELETE FROM readings WHERE seq IN (SELECT seq FROM readings ORDER BY seq LIMIT ?)", (over,)
                    )
                    self._set("dropped", str(int(self._get("dropped") or "0") + over))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise
        return full

    def peek(self, limit: int) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute("SELECT payload FROM readings ORDER BY seq LIMIT ?", (limit,)).fetchall()
        return [json.loads(r[0]) for r in rows]

    def ack(self, seqs: Iterable[int]) -> int:
        seqs = list(seqs)
        if not seqs:
            return 0
        with self._lock:
            cur = self._db.executemany("DELETE FROM readings WHERE seq = ?", [(s,) for s in seqs])
            return cur.rowcount

    def dead_letter(self, readings: list[dict[str, Any]], error: str) -> None:
        """Park readings the server will never accept (device bug), so they stop blocking the queue."""
        now = int(time.time() * 1000)
        with self._lock:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                for r in readings:
                    self._db.execute(
                        "INSERT OR REPLACE INTO dead_letter(seq, payload, error, at) VALUES(?, ?, ?, ?)",
                        (r["seq"], json.dumps(r), error[:500], now),
                    )
                    self._db.execute("DELETE FROM readings WHERE seq = ?", (r["seq"],))
                self._db.execute("COMMIT")
            except BaseException:
                self._db.execute("ROLLBACK")
                raise

    def depth(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM readings").fetchone()[0])

    def dead_letter_count(self) -> int:
        with self._lock:
            return int(self._db.execute("SELECT COUNT(*) FROM dead_letter").fetchone()[0])

    def close(self) -> None:
        with self._lock:
            self._db.close()
