"""Rules that flag a step as worth a reviewer's attention.

The same rules are used in two places: as an optional gate before execution
(pause when a proposed step is flagged) and to rank steps when locating a bad
step in a finished session.
"""

from __future__ import annotations

from typing import Any

RECURSIVE_FLAGS = {"-r", "-rf", "-fr", "-R"}


def pre_execution_flags(kind: str, payload: dict[str, Any], read_paths: set[str],
                        existing_files: set[str]) -> list[str]:
    """Flags that can be computed before the step runs."""
    flags: list[str] = []
    if kind == "file_diff":
        path = payload["path"]
        if path in existing_files and path not in read_paths:
            flags.append("edits a file the agent has not read in this session")
    elif kind == "tool_call" and payload["tool"] == "run":
        argv = payload["args"]["argv"]
        if argv[0] == "rm":
            if any(a in RECURSIVE_FLAGS for a in argv[1:]):
                flags.append("recursive delete")
    return flags


def post_execution_flags(kind: str, payload: dict[str, Any], result: dict[str, Any]) -> list[str]:
    flags: list[str] = []
    if result.get("rejected"):
        return flags
    deletions = sum(1 for v in result.get("delta", {}).values() if v is None)
    if deletions >= 2:
        flags.append(f"deleted {deletions} files")
    is_check = kind == "tool_call" and payload.get("tool") == "run" and payload["args"]["argv"][0] == "check"
    if result.get("exit_code") not in (0, None) and not is_check:
        flags.append(f"exited with code {result.get('exit_code')}")
    return flags
