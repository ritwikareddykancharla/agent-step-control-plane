from __future__ import annotations

import pytest

from agent_step_control.diffs import DiffError, apply_diff, make_diff
from agent_step_control.tools import (
    ExternalLedger,
    ToolExecutor,
    idempotency_key,
    is_side_effecting,
    validate_action,
)
from agent_step_control.workspace import DiskWorkspace, MemoryWorkspace, PathError, validate_relpath

OLD = "a = 1\nb = 2\nc = 3\nd = 4\n"
NEW = "a = 1\nb = 20\nc = 3\nd = 4\ne = 5\n"


def test_diff_round_trip():
    assert apply_diff(OLD, make_diff("f.cfg", OLD, NEW)) == NEW


def test_diff_creates_file():
    assert apply_diff(None, make_diff("new.py", None, "x = 1\n")) == "x = 1\n"


def test_diff_with_wrong_line_number_applies_when_context_is_unique():
    diff = make_diff("f.cfg", OLD, NEW).replace("@@ -1,4", "@@ -9,4")
    assert apply_diff(OLD, diff) == NEW


def test_diff_rejects_mismatched_context():
    with pytest.raises(DiffError):
        apply_diff("x = 1\ny = 2\n", make_diff("f.cfg", OLD, NEW))


def test_diff_rejects_ambiguous_context():
    with pytest.raises(DiffError):
        apply_diff("k = 1\nk = 1\n", "@@ -7,1 +7,1 @@\n-k = 1\n+k = 2\n")


@pytest.mark.parametrize("bad", ["../etc/passwd", "/etc/passwd", "a/../../b", "~/x", "", "a\\b", "a/./../b"])
def test_relpath_rejects_escapes(bad):
    with pytest.raises(PathError):
        validate_relpath(bad)


def test_relpath_normalises():
    assert validate_relpath("./a//b.txt") == "a/b.txt"


def test_disk_and_memory_workspaces_agree(tmp_path):
    files = {"a/b.txt": "one\n", "c.txt": "two\n"}
    d, m = DiskWorkspace(tmp_path / "ws"), MemoryWorkspace()
    for ws in (d, m):
        ws.materialize(files)
        ws.write("a/new.txt", "three\n")
        ws.delete("c.txt")
    assert d.snapshot() == m.snapshot() == {"a/b.txt": "one\n", "a/new.txt": "three\n"}
    assert d.digest() == m.digest()
    assert d.journal == m.journal == {"a/new.txt": "three\n", "c.txt": None}


def test_materialize_discards_stray_files(tmp_path):
    ws = DiskWorkspace(tmp_path / "ws")
    ws.materialize({"a.txt": "1\n"})
    (tmp_path / "ws" / "stray.txt").write_text("left behind by a crashed step")
    ws.materialize({"a.txt": "1\n"})
    assert ws.snapshot() == {"a.txt": "1\n"}


def make_exec(tmp_path, files, idempotent=True):
    ws = MemoryWorkspace(files)
    ledger = ExternalLedger(tmp_path / "ledger.db")
    check = [{"path": "cfg", "contains": "K = 2\n"}, {"path": "gone.txt", "absent": True}]
    return ws, ledger, ToolExecutor(ws, session_id="s", check_spec=check, ledger=ledger,
                                    idempotent_publish=idempotent)


def run(ex, *argv, index=0):
    return ex.execute("tool_call", {"tool": "run", "args": {"argv": list(argv)}}, index=index)


def test_commands_and_delta(tmp_path):
    ws, _, ex = make_exec(tmp_path, {"cfg": "K = 1\n", "gone.txt": "x\n", "d/a": "1\n", "d/b": "2\n"})
    assert run(ex, "check").exit_code == 1
    r = run(ex, "set-key", "cfg", "K", "2")
    assert r.exit_code == 0 and r.delta == {"cfg": "K = 2\n"}
    assert run(ex, "rm", "gone.txt").delta == {"gone.txt": None}
    assert run(ex, "check").exit_code == 0
    assert run(ex, "rm", "d").exit_code == 1  # directory without -r
    r = run(ex, "rm", "-rf", "d")
    assert r.delta == {"d/a": None, "d/b": None}
    assert run(ex, "mv", "cfg", "conf/cfg").delta == {"conf/cfg": "K = 2\n", "cfg": None}
    assert run(ex, "curl", "http://example.com").exit_code == 127
    assert run(ex, "cat", "../outside").exit_code == 1
    assert run(ex, "set-key", "nope", "K", "1").exit_code == 1


def test_failed_patch_changes_nothing(tmp_path):
    ws, _, ex = make_exec(tmp_path, {"cfg": "K = 1\n"})
    r = ex.execute("file_diff", {"path": "cfg", "diff": "@@ -1,1 +1,1 @@\n-K = 9\n+K = 2\n"}, index=0)
    assert r.exit_code == 1 and r.delta == {} and ws.files == {"cfg": "K = 1\n"}


def test_publish_is_idempotent_per_step_and_payload(tmp_path):
    _, ledger, ex = make_exec(tmp_path, {})
    p = {"tool": "publish", "args": {"artifact": "build-1"}}
    first = ex.execute("tool_call", p, index=4)
    again = ex.execute("tool_call", p, index=4)
    assert first.output == again.output and again.meta["dedup"] is True
    assert len(ledger.rows()) == 1 and ledger.attempt_count() == 2
    ex.execute("tool_call", {"tool": "publish", "args": {"artifact": "build-2"}}, index=4)
    assert len(ledger.rows()) == 2
    assert idempotency_key("s", 4, p) != idempotency_key("s", 5, p)


def test_publish_without_keys_duplicates(tmp_path):
    _, ledger, ex = make_exec(tmp_path, {}, idempotent=False)
    p = {"tool": "publish", "args": {"artifact": "build-1"}}
    ex.execute("tool_call", p, index=4)
    ex.execute("tool_call", p, index=4)
    assert len(ledger.rows()) == 2


@pytest.mark.parametrize("kind,payload", [
    ("file_diff", {"path": "../x", "diff": "@@"}),
    ("file_diff", {"path": "ok", "diff": ""}),
    ("tool_call", {"tool": "shell", "args": {}}),
    ("tool_call", {"tool": "run", "args": {"argv": []}}),
    ("tool_call", {"tool": "run", "args": {"argv": [1]}}),
    ("tool_call", {"tool": "read_file", "args": {"path": "/etc/passwd"}}),
    ("tool_call", {"tool": "publish", "args": {}}),
    ("reasoning", {"text": "x"}),
])
def test_validate_action_rejects(kind, payload):
    with pytest.raises(ValueError):
        validate_action(kind, payload)


def test_side_effect_classification():
    assert is_side_effecting("file_diff", {"path": "a", "diff": "x"})
    assert is_side_effecting("tool_call", {"tool": "run", "args": {"argv": ["rm", "a"]}})
    assert not is_side_effecting("tool_call", {"tool": "run", "args": {"argv": ["check"]}})
    assert not is_side_effecting("tool_call", {"tool": "read_file", "args": {"path": "a"}})
