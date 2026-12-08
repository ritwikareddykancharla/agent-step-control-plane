"""SQLite event store: one append-only, hash-chained log per session.

``hash = sha256(prev_hash | seq | type | payload_text)``. The session row keeps
the head (seq, hash), so truncation of the tail is detectable as well as edits
or deletions in the middle. The chain detects accidental corruption; it is not
tamper-proof against someone who rewrites every hash and the head.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

GENESIS = "0" * 64

SCHEMA = """
CREATE TABLE IF NOT EXISTS sessions (
    id TEXT PRIMARY KEY,
    task_id TEXT NOT NULL,
    adapter TEXT NOT NULL,
    status TEXT NOT NULL,
    head_seq INTEGER NOT NULL DEFAULT 0,
    head_hash TEXT NOT NULL,
    pause_flag INTEGER NOT NULL DEFAULT 0,
    runner_token TEXT,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS events (
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    type TEXT NOT NULL,
    payload TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL,
    created_at REAL NOT NULL,
    PRIMARY KEY (session_id, seq)
);
CREATE TABLE IF NOT EXISTS events_quarantine (
    session_id TEXT NOT NULL,
    seq INTEGER NOT NULL,
    type TEXT, payload TEXT, prev_hash TEXT, hash TEXT, created_at REAL,
    quarantined_at REAL NOT NULL
);
"""


@dataclass
class Event:
    session_id: str
    seq: int
    type: str
    payload: dict[str, Any]
    prev_hash: str
    hash: str
    created_at: float

    def to_dict(self) -> dict[str, Any]:
        return {"seq": self.seq, "type": self.type, "payload": self.payload, "hash": self.hash,
                "prev_hash": self.prev_hash, "created_at": self.created_at}


@dataclass
class IntegrityIssue:
    seq: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {"seq": self.seq, "reason": self.reason}


class FencedError(RuntimeError):
    """Another runner has taken over this session; the caller must stop writing."""


def chain_hash(prev_hash: str, seq: int, type_: str, payload_text: str) -> str:
    return hashlib.sha256(f"{prev_hash}|{seq}|{type_}|{payload_text}".encode()).hexdigest()


class EventStore:
    def __init__(self, db_path: Path | str) -> None:
        self.db_path = str(db_path)
        Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._local = threading.local()
        self.sync_mode = os.getenv("ASCP_SQLITE_SYNC", "NORMAL")
        self._conn().executescript(SCHEMA)

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = sqlite3.connect(self.db_path, timeout=30, isolation_level=None)
            c.execute("PRAGMA journal_mode=WAL")
            c.execute(f"PRAGMA synchronous={self.sync_mode}")
            self._local.conn = c
        return c

    # -- sessions ---------------------------------------------------------
    def create_session(self, session_id: str, task_id: str, adapter: str) -> None:
        now = time.time()
        self._conn().execute(
            "INSERT INTO sessions (id, task_id, adapter, status, head_seq, head_hash, created_at, updated_at)"
            " VALUES (?, ?, ?, 'created', 0, ?, ?, ?)", (session_id, task_id, adapter, GENESIS, now, now))

    def get_session(self, session_id: str) -> dict[str, Any] | None:
        row = self._conn().execute(
            "SELECT id, task_id, adapter, status, head_seq, head_hash, pause_flag, created_at, updated_at"
            " FROM sessions WHERE id = ?", (session_id,)).fetchone()
        if not row:
            return None
        keys = ("id", "task_id", "adapter", "status", "head_seq", "head_hash", "pause_flag", "created_at",
                "updated_at")
        return dict(zip(keys, row, strict=True))

    def list_sessions(self, status: str | None = None) -> list[dict[str, Any]]:
        q = "SELECT id, task_id, adapter, status, head_seq, created_at, updated_at FROM sessions"
        args: tuple[Any, ...] = ()
        if status:
            q += " WHERE status = ?"
            args = (status,)
        rows = self._conn().execute(q + " ORDER BY created_at DESC, id", args).fetchall()
        keys = ("id", "task_id", "adapter", "status", "head_seq", "created_at", "updated_at")
        return [dict(zip(keys, r, strict=True)) for r in rows]

    def set_status(self, session_id: str, status: str) -> None:
        self._conn().execute("UPDATE sessions SET status = ?, updated_at = ? WHERE id = ?",
                             (status, time.time(), session_id))

    def set_pause_flag(self, session_id: str, value: bool) -> None:
        self._conn().execute("UPDATE sessions SET pause_flag = ? WHERE id = ?", (int(value), session_id))

    def pause_flag(self, session_id: str) -> bool:
        row = self._conn().execute("SELECT pause_flag FROM sessions WHERE id = ?", (session_id,)).fetchone()
        return bool(row and row[0])

    # -- events -----------------------------------------------------------
    def acquire_runner(self, session_id: str, token: str) -> None:
        """Make ``token`` the only runner allowed to append to this session (fences any earlier runner)."""
        self._conn().execute("UPDATE sessions SET runner_token = ? WHERE id = ?", (token, session_id))

    def append(self, session_id: str, type_: str, payload: dict[str, Any], status: str | None = None,
               runner_token: str | None = None) -> Event:
        """Append one event atomically; optionally update the cached session status in the same commit.

        A runner passes its token; if another runner has since acquired the session the append is refused.
        """
        text = json.dumps(payload, sort_keys=True, separators=(",", ":"))
        c = self._conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            row = c.execute("SELECT head_seq, head_hash, runner_token FROM sessions WHERE id = ?",
                            (session_id,)).fetchone()
            if row is None:
                raise KeyError(session_id)
            if runner_token is not None and row[2] != runner_token:
                raise FencedError(session_id)
            seq, prev = row[0] + 1, row[1]
            h = chain_hash(prev, seq, type_, text)
            now = time.time()
            c.execute("INSERT INTO events (session_id, seq, type, payload, prev_hash, hash, created_at)"
                      " VALUES (?, ?, ?, ?, ?, ?, ?)", (session_id, seq, type_, text, prev, h, now))
            if status:
                c.execute("UPDATE sessions SET head_seq = ?, head_hash = ?, status = ?, updated_at = ?"
                          " WHERE id = ?", (seq, h, status, now, session_id))
            else:
                c.execute("UPDATE sessions SET head_seq = ?, head_hash = ?, updated_at = ? WHERE id = ?",
                          (seq, h, now, session_id))
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
        return Event(session_id, seq, type_, payload, prev, h, now)

    def load_verified(self, session_id: str) -> tuple[list[Event], IntegrityIssue | None]:
        """Load the log, verifying the chain. Returns the valid prefix and the first problem found."""
        c = self._conn()
        # One read transaction, so that the head and the rows come from the same snapshot even while a
        # runner is appending.
        c.execute("BEGIN")
        try:
            head = c.execute("SELECT head_seq, head_hash FROM sessions WHERE id = ?", (session_id,)).fetchone()
            rows = c.execute("SELECT seq, type, payload, prev_hash, hash, created_at FROM events"
                             " WHERE session_id = ? ORDER BY seq", (session_id,)).fetchall()
        finally:
            c.execute("COMMIT")
        if head is None:
            raise KeyError(session_id)
        events: list[Event] = []
        prev = GENESIS
        for expected, (seq, type_, text, prev_hash, h, created) in enumerate(rows, start=1):
            if seq != expected:
                return events, IntegrityIssue(expected, f"missing event: expected seq {expected}, found {seq}")
            if prev_hash != prev or chain_hash(prev, seq, type_, text) != h:
                return events, IntegrityIssue(seq, "hash mismatch: event content or chain link was altered")
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                return events, IntegrityIssue(seq, "payload is not valid JSON")
            events.append(Event(session_id, seq, type_, payload, prev_hash, h, created))
            prev = h
        if len(events) != head[0] or prev != head[1]:
            return events, IntegrityIssue(len(events) + 1, f"log ends at seq {len(events)} but head is {head[0]}")
        return events, None

    def load_after(self, session_id: str, after: int = 0, limit: int = 1000) -> list[dict[str, Any]]:
        """Unverified read for streaming."""
        rows = self._conn().execute(
            "SELECT seq, type, payload, hash, prev_hash, created_at FROM events"
            " WHERE session_id = ? AND seq > ? ORDER BY seq LIMIT ?", (session_id, after, limit)).fetchall()
        out = []
        for seq, type_, text, h, prev, created in rows:
            try:
                payload = json.loads(text)
            except (TypeError, ValueError):
                payload = {"_unreadable": True}
            out.append({"seq": seq, "type": type_, "payload": payload, "hash": h, "prev_hash": prev,
                        "created_at": created})
        return out

    def truncate_from(self, session_id: str, from_seq: int) -> int:
        """Move events with seq >= from_seq to quarantine and reset the head. Returns rows removed."""
        c = self._conn()
        c.execute("BEGIN IMMEDIATE")
        try:
            now = time.time()
            c.execute("INSERT INTO events_quarantine SELECT session_id, seq, type, payload, prev_hash, hash,"
                      " created_at, ? FROM events WHERE session_id = ? AND seq >= ?", (now, session_id, from_seq))
            n = c.execute("DELETE FROM events WHERE session_id = ? AND seq >= ?", (session_id, from_seq)).rowcount
            row = c.execute("SELECT seq, hash FROM events WHERE session_id = ? ORDER BY seq DESC LIMIT 1",
                            (session_id,)).fetchone()
            seq, h = row if row else (0, GENESIS)
            c.execute("UPDATE sessions SET head_seq = ?, head_hash = ?, updated_at = ? WHERE id = ?",
                      (seq, h, now, session_id))
            c.execute("COMMIT")
        except BaseException:
            c.execute("ROLLBACK")
            raise
        return int(n)
