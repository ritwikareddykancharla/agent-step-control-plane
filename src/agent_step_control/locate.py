"""Rank the steps of a session by how likely they are to be the bad one.

Order: steps flagged by policy rules (earliest first), then the remaining
side-effecting steps that ran before the first failing check (latest first),
then every other side-effecting step. Read-only and reasoning steps are not
candidates. The rank of the true bad step is the number of steps a reviewer
would open when following this list.
"""

from __future__ import annotations

from typing import Any

from .policy import post_execution_flags, pre_execution_flags
from .replay import SessionState
from .tools import is_side_effecting
from .workspace import apply_delta


def rank_suspects(state: SessionState, initial_files: dict[str, str]) -> list[dict[str, Any]]:
    files = dict(initial_files)
    reads: set[str] = set()
    flagged: list[dict[str, Any]] = []
    plain: list[int] = []
    first_failed_check: int | None = None
    for s in state.steps:
        if not s.is_action or s.result is None:
            continue
        eff = s.effective_payload
        flags = pre_execution_flags(s.kind, eff, reads, set(files)) + post_execution_flags(s.kind, eff, s.result)
        if s.kind == "tool_call" and eff["tool"] == "read_file":
            reads.add(eff["args"]["path"])
        apply_delta(files, s.result.get("delta", {}))
        is_check = s.kind == "tool_call" and eff["tool"] == "run" and eff["args"]["argv"][0] == "check"
        if is_check and s.result.get("exit_code") not in (0, None) and first_failed_check is None:
            first_failed_check = s.index
        if flags:
            flagged.append({"index": s.index, "reasons": flags})
        elif is_side_effecting(s.kind, eff):
            plain.append(s.index)
    cut = first_failed_check if first_failed_check is not None else len(state.steps)
    before = [i for i in plain if i < cut]
    after = [i for i in plain if i >= cut]
    ranked = flagged
    ranked += [{"index": i, "reasons": ["side effect before the first failing check"]} for i in reversed(before)]
    ranked += [{"index": i, "reasons": ["side effect after the first failing check"]} for i in after]
    for rank, r in enumerate(ranked, start=1):
        r["rank"] = rank
    return ranked
