"""Unified diff creation and strict application for single text files.

Files are treated as newline-terminated lists of lines. A hunk is applied at
the line number in its header; if the context does not match there, the old
block is searched for and applied only when it occurs exactly once. Anything
else is an error: a patch never applies "approximately".
"""

from __future__ import annotations

import difflib
import re

_HUNK = re.compile(r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


class DiffError(ValueError):
    pass


def make_diff(path: str, old: str | None, new: str) -> str:
    old_lines = [] if old is None else old.splitlines()
    new_lines = new.splitlines()
    src = "/dev/null" if old is None else f"a/{path}"
    out = difflib.unified_diff(old_lines, new_lines, src, f"b/{path}", lineterm="", n=2)
    return "\n".join(out) + "\n"


def _find_block(lines: list[str], block: list[str], hint: int) -> int:
    if lines[hint : hint + len(block)] == block:
        return hint
    if not block:
        raise DiffError("hunk has no context and its position does not match")
    hits = [i for i in range(len(lines) - len(block) + 1) if lines[i : i + len(block)] == block]
    if len(hits) != 1:
        raise DiffError(f"hunk context matches {len(hits)} locations; expected exactly 1")
    return hits[0]


def apply_diff(old: str | None, diff: str) -> str:
    """Apply a unified diff to ``old`` (None means the file does not exist)."""
    lines = [] if old is None else old.splitlines()
    hunks: list[tuple[int, list[str], list[str]]] = []
    current: tuple[int, list[str], list[str]] | None = None
    for raw in diff.splitlines():
        m = _HUNK.match(raw)
        if m:
            current = (int(m.group(1)), [], [])
            hunks.append(current)
            continue
        if current is None:
            continue  # file headers before the first hunk
        if raw.startswith("\\"):
            continue  # "\ No newline at end of file"
        tag, text = (raw[:1], raw[1:]) if raw else (" ", "")
        if tag == " ":
            current[1].append(text)
            current[2].append(text)
        elif tag == "-":
            current[1].append(text)
        elif tag == "+":
            current[2].append(text)
        else:
            raise DiffError(f"unexpected diff line: {raw!r}")
    if not hunks:
        raise DiffError("diff contains no hunks")
    offset = 0
    for start, old_block, new_block in hunks:
        hint = max(start - 1, 0) + offset if old_block else (start + offset if lines else 0)
        hint = min(hint, len(lines))
        at = _find_block(lines, old_block, hint)
        lines[at : at + len(old_block)] = new_block
        offset += len(new_block) - len(old_block)
    return "\n".join(lines) + "\n" if lines else ""
