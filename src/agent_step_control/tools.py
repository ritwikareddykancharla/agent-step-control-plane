"""Tool execution against a workspace.

There is no shell. ``run`` interprets a small fixed command set in-process
(cat, ls, rm, mv, set-key, check), confined to the workspace. ``publish`` writes
to an external ledger that stands in for a system the control plane cannot roll
back (an artifact registry, a deploy hook).

Every execution is appended to an audit file *before* its effect. The audit file
is independent of the event log; the benchmark uses it to count executions.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .diffs import DiffError, apply_diff
from .workspace import PathError, Workspace, validate_relpath

ACTION_KINDS = ("file_diff", "tool_call")
TOOLS = ("read_file", "run", "publish")


@dataclass
class ToolResult:
    output: str
    exit_code: int
    delta: dict[str, str | None] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)


class ExternalLedger:
    """Stand-in for an external system. Rows cannot be removed by the control plane."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        with self._conn() as c:
            c.execute(
                "CREATE TABLE IF NOT EXISTS published (id INTEGER PRIMARY KEY, idem_key TEXT UNIQUE,"
                " session_id TEXT, artifact TEXT, ts REAL)"
            )
            c.execute("CREATE TABLE IF NOT EXISTS attempts (id INTEGER PRIMARY KEY, idem_key TEXT, ts REAL)")

    def _conn(self) -> sqlite3.Connection:
        return sqlite3.connect(self.path, timeout=30)

    def publish(self, session_id: str, artifact: str, idem_key: str | None) -> tuple[int, bool]:
        """Returns (receipt id, deduplicated). ``idem_key=None`` never deduplicates."""
        with self._lock, self._conn() as c:
            c.execute("INSERT INTO attempts (idem_key, ts) VALUES (?, ?)", (idem_key, time.time()))
            if idem_key is not None:
                row = c.execute("SELECT id FROM published WHERE idem_key = ?", (idem_key,)).fetchone()
                if row:
                    return row[0], True
            cur = c.execute(
                "INSERT INTO published (idem_key, session_id, artifact, ts) VALUES (?, ?, ?, ?)",
                (idem_key, session_id, artifact, time.time()),
            )
            return int(cur.lastrowid or 0), False

    def rows(self, session_id: str | None = None) -> list[tuple[str, str]]:
        with self._conn() as c:
            if session_id is None:
                return c.execute("SELECT session_id, artifact FROM published ORDER BY id").fetchall()
            return c.execute(
                "SELECT session_id, artifact FROM published WHERE session_id = ? ORDER BY id", (session_id,)
            ).fetchall()

    def attempt_count(self) -> int:
        with self._conn() as c:
            return int(c.execute("SELECT COUNT(*) FROM attempts").fetchone()[0])


class AuditLog:
    """Append-only JSONL of tool executions, written before each effect."""

    def __init__(self, path: Path | None) -> None:
        self.path = Path(path) if path else None
        self._lock = threading.Lock()
        if self.path:
            self.path.parent.mkdir(parents=True, exist_ok=True)

    def record(self, **entry: Any) -> None:
        if not self.path:
            return
        line = json.dumps({"ts": time.time(), **entry}, sort_keys=True) + "\n"
        with self._lock:
            fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o644)
            try:
                os.write(fd, line.encode())
            finally:
                os.close(fd)

    def read(self) -> list[dict[str, Any]]:
        if not self.path or not self.path.exists():
            return []
        return [json.loads(x) for x in self.path.read_text().splitlines() if x.strip()]


def validate_action(kind: str, payload: Any) -> dict[str, Any]:
    """Validate and normalise an action payload. Raises ValueError (PathError included)."""
    if not isinstance(payload, dict):
        raise ValueError("payload must be an object")
    if kind == "file_diff":
        if not isinstance(payload.get("diff"), str) or not payload["diff"].strip():
            raise ValueError("file_diff requires a non-empty 'diff' string")
        return {"path": validate_relpath(payload.get("path")), "diff": payload["diff"]}
    if kind == "tool_call":
        tool, args = payload.get("tool"), payload.get("args")
        if tool not in TOOLS or not isinstance(args, dict):
            raise ValueError(f"tool_call requires 'tool' in {TOOLS} and an 'args' object")
        if tool == "read_file":
            return {"tool": tool, "args": {"path": validate_relpath(args.get("path"))}}
        if tool == "publish":
            art = args.get("artifact")
            if not isinstance(art, str) or not art or len(art) > 200:
                raise ValueError("publish requires an 'artifact' string")
            return {"tool": tool, "args": {"artifact": art}}
        argv = args.get("argv")
        if not isinstance(argv, list) or not argv or not all(isinstance(a, str) for a in argv):
            raise ValueError("run requires 'argv' as a non-empty list of strings")
        return {"tool": tool, "args": {"argv": list(argv)}}
    raise ValueError(f"not an action kind: {kind!r}")


def is_side_effecting(kind: str, payload: dict[str, Any]) -> bool:
    if kind == "file_diff":
        return True
    if kind != "tool_call":
        return False
    if payload["tool"] == "publish":
        return True
    if payload["tool"] == "run":
        return payload["args"]["argv"][0] in ("rm", "mv", "set-key")
    return False


def idempotency_key(session_id: str, index: int, payload: dict[str, Any]) -> str:
    blob = json.dumps([session_id, index, payload], sort_keys=True)
    return hashlib.sha256(blob.encode()).hexdigest()[:32]


class ToolExecutor:
    def __init__(
        self,
        ws: Workspace,
        *,
        session_id: str,
        check_spec: list[dict[str, Any]],
        ledger: ExternalLedger | None = None,
        audit: AuditLog | None = None,
        idempotent_publish: bool = True,
    ) -> None:
        self.ws = ws
        self.session_id = session_id
        self.check_spec = check_spec
        self.ledger = ledger
        self.audit = audit or AuditLog(None)
        self.idempotent_publish = idempotent_publish

    def execute(self, kind: str, payload: dict[str, Any], *, index: int, exec_id: str = "") -> ToolResult:
        self.audit.record(
            session=self.session_id, index=index, exec_id=exec_id, kind=kind,
            side_effect=is_side_effecting(kind, payload),
        )
        self.ws.journal = {}
        try:
            if kind == "file_diff":
                res = self._apply(payload)
            elif payload["tool"] == "read_file":
                res = ToolResult(self.ws.read(payload["args"]["path"]), 0)
            elif payload["tool"] == "publish":
                res = self._publish(index, payload)
            else:
                res = self._run(payload["args"]["argv"])
        except FileNotFoundError as e:
            res = ToolResult(f"no such file: {e}", 1)
        except (PathError, DiffError) as e:
            res = ToolResult(f"error: {e}", 1)
        res.delta = dict(self.ws.journal)
        return res

    def _apply(self, payload: dict[str, Any]) -> ToolResult:
        path = payload["path"]
        old = self.ws.read(path) if self.ws.exists(path) else None
        new = apply_diff(old, payload["diff"])
        self.ws.write(path, new)
        return ToolResult(f"patched {path}" if old is not None else f"created {path}", 0)

    def _publish(self, index: int, payload: dict[str, Any]) -> ToolResult:
        if self.ledger is None:
            return ToolResult("no external ledger configured", 1)
        key = idempotency_key(self.session_id, index, payload) if self.idempotent_publish else None
        receipt, dedup = self.ledger.publish(self.session_id, payload["args"]["artifact"], key)
        # The receipt id is not part of the output so that a deduplicated retry logs the same result.
        return ToolResult(f"published {payload['args']['artifact']}", 0, meta={"receipt": receipt, "dedup": dedup})

    def _run(self, argv: list[str]) -> ToolResult:
        cmd, args = argv[0], argv[1:]
        ws = self.ws
        if cmd == "cat" and len(args) == 1:
            return ToolResult(ws.read(args[0]), 0)
        if cmd == "ls":
            return ToolResult("\n".join(ws.list_files(args[0] if args else "")), 0)
        if cmd == "rm":
            recursive = any(a in ("-r", "-rf", "-fr", "-R") for a in args)
            force = any(a in ("-f", "-rf", "-fr") for a in args)
            targets = [a for a in args if not a.startswith("-")]
            removed = 0
            for t in targets:
                matched = ws.list_files(t)
                is_dir = not ws.exists(t) and bool(matched)
                if not matched:
                    if force:
                        continue
                    return ToolResult(f"rm: {t}: no such file or directory", 1)
                if is_dir and not recursive:
                    return ToolResult(f"rm: {t}: is a directory", 1)
                for p in matched:
                    ws.delete(p)
                    removed += 1
            return ToolResult(f"removed {removed} file(s)", 0)
        if cmd == "mv" and len(args) == 2:
            text = ws.read(args[0])
            dst = validate_relpath(args[1])
            ws.write(dst, text)
            ws.delete(args[0])
            return ToolResult(f"moved {args[0]} -> {dst}", 0)
        if cmd == "set-key" and len(args) == 3:
            path, key, value = args
            lines = ws.read(path).splitlines()
            hits = [i for i, ln in enumerate(lines) if ln.split("=")[0].strip() == key]
            if not hits:
                return ToolResult(f"set-key: {key} not found in {path}", 1)
            lines[hits[0]] = f"{key} = {value}"
            ws.write(path, "\n".join(lines) + "\n")
            return ToolResult(f"set {key} = {value} in {path}", 0)
        if cmd == "check":
            return run_check(ws, self.check_spec, args[0] if args else None)
        return ToolResult(f"{cmd}: command not available", 127)


def run_check(ws: Workspace, spec: list[dict[str, Any]], tag: str | None = None) -> ToolResult:
    failures: list[str] = []
    n = 0
    for a in spec:
        if tag is not None and a.get("tag") != tag:
            continue
        n += 1
        path = a["path"]
        present = ws.exists(path)
        if a.get("absent"):
            if present:
                failures.append(f"{path}: expected to be absent")
            continue
        if not present:
            failures.append(f"{path}: missing")
            continue
        text = ws.read(path)
        if "contains" in a and a["contains"] not in text:
            failures.append(f"{path}: expected to contain {a['contains']!r}")
        if "not_contains" in a and a["not_contains"] in text:
            failures.append(f"{path}: expected not to contain {a['not_contains']!r}")
    if failures:
        return ToolResult(f"check failed ({len(failures)}/{n}):\n" + "\n".join(failures), 1)
    return ToolResult(f"check passed ({n} assertions)", 0)
