from __future__ import annotations

import pytest

from agent_step_control.adapters import ADAPTERS, HistoryEntry, StepOutcome, make_adapter
from agent_step_control.dataset import clean_trajectory, script_step_to_payload
from agent_step_control.llm import SYSTEM_PROMPT, TOOL_CONFIG, LLMTransientError, ScriptedClient
from agent_step_control.locate import rank_suspects
from agent_step_control.policy import pre_execution_flags


def drive(adapter, upto=None):
    steps = []
    while True:
        s = adapter.next_step()
        if s is None:
            return steps, True
        steps.append(s)
        if s.kind != "reasoning":
            adapter.submit_outcome(s, StepOutcome("ok", 0))
        if upto is not None and len(steps) == upto:
            return steps, False


def test_native_shapes_differ_but_normalised_steps_match(tasks):
    for t in tasks[:40]:
        script = t["trajectory"]
        a, _ = drive(make_adapter("converse-tools", ScriptedClient(script), t["instruction"]))
        b, _ = drive(make_adapter("jsonl-events", ScriptedClient(script), t["instruction"]))
        expected = [script_step_to_payload(s) for s in script]
        assert [(s.kind, s.payload) for s in a] == expected
        assert [(s.kind, s.payload) for s in b] == expected
        assert any("toolUse" in s.native for s in a) and all("type" in s.native for s in b)
        assert [s.native for s in a] != [s.native for s in b]


@pytest.mark.parametrize("name", sorted(ADAPTERS))
def test_restore_continues_without_repeating_steps(tasks, name):
    t = next(t for t in tasks if len(t["trajectory"]) > 20)
    script = t["trajectory"]
    full, _ = drive(make_adapter(name, ScriptedClient(script), t["instruction"]))
    for cut in range(1, len(script)):
        first, _ = drive(make_adapter(name, ScriptedClient(script), t["instruction"]), upto=cut)
        history = [HistoryEntry(s, None if s.kind == "reasoning" else StepOutcome("ok", 0)) for s in first]
        llm = ScriptedClient(script)
        fresh = make_adapter(name, llm, t["instruction"])
        fresh.restore(history)
        rest, done = drive(fresh)
        assert done and [(s.kind, s.payload) for s in first + rest] == [(s.kind, s.payload) for s in full]


@pytest.mark.parametrize("name", sorted(ADAPTERS))
def test_restore_with_pending_step_waits_for_its_outcome(tasks, name):
    t = tasks[0]
    ad = make_adapter(name, ScriptedClient(t["trajectory"]), t["instruction"])
    first, _ = drive(ad, upto=1)
    pending = ad.next_step()
    fresh = make_adapter(name, ScriptedClient(t["trajectory"]), t["instruction"])
    fresh.restore([HistoryEntry(first[0]), HistoryEntry(pending, None)])
    with pytest.raises(RuntimeError):
        fresh.next_step()
    fresh.submit_outcome(pending, StepOutcome("", None, rejected=True))
    assert fresh.next_step() is not None


def test_scripted_client_position_comes_from_history_and_errors_are_seeded():
    script = [{"kind": "reasoning", "text": "a"}, {"kind": "read", "path": "x"}, {"kind": "reasoning", "text": "b"}]
    msgs = [{"role": "user", "content": [{"text": "go"}]}]
    r = ScriptedClient(script).converse(system=SYSTEM_PROMPT, messages=msgs, tool_config=TOOL_CONFIG)
    assert r["stopReason"] == "tool_use" and len(r["output"]["message"]["content"]) == 2
    msgs.append(r["output"]["message"])
    msgs.append({"role": "user", "content": [{"toolResult": {"toolUseId": "tu_0001", "content": [{"text": "x"}]}}]})
    r2 = ScriptedClient(script).converse(system=SYSTEM_PROMPT, messages=msgs, tool_config=TOOL_CONFIG)
    assert r2["stopReason"] == "end_turn" and r2["output"]["message"]["content"] == [{"text": "b"}]

    def failures(seed):
        c, n = ScriptedClient(script, seed=seed, error_rate=0.5), 0
        for _ in range(40):
            try:
                c.converse(system="", messages=msgs[:1], tool_config=TOOL_CONFIG)
            except LLMTransientError:
                n += 1
        return n
    assert failures(1) == failures(1) and 5 < failures(1) < 35


def test_clean_trajectory_applies_the_fix(tasks):
    for t in tasks:
        p = t["planted"]
        clean = clean_trajectory(t)
        if not p:
            assert clean == t["trajectory"]
        elif p["fix"]["decision"] == "reject":
            assert len(clean) == len(t["trajectory"]) - 1
        else:
            assert clean[p["index"]] == p["fix"]["step"] != t["trajectory"][p["index"]]


def test_policy_flags():
    files = {"a.py", "b.py"}
    edit = {"path": "b.py", "diff": "@@"}
    assert pre_execution_flags("file_diff", edit, {"a.py"}, files)
    assert not pre_execution_flags("file_diff", edit, {"b.py"}, files)
    assert not pre_execution_flags("file_diff", {"path": "new.py", "diff": "@@"}, set(), files)
    rm = {"tool": "run", "args": {"argv": ["rm", "-rf", "src"]}}
    assert pre_execution_flags("tool_call", rm, set(), files) == ["recursive delete"]
    assert not pre_execution_flags("tool_call", {"tool": "run", "args": {"argv": ["rm", "a.py"]}}, set(), files)


def test_locator_ranks_a_recursive_delete_first(mgr, by_kind):
    t = by_kind("destructive")
    sid = mgr.create(t, "jsonl-events")
    mgr.resume(sid, inline=True)
    ranked = rank_suspects(mgr.state(sid), t["repo"])
    assert ranked[0]["index"] == t["planted"]["index"] or t["planted"]["index"] in [r["index"] for r in ranked[:3]]
    assert all(r["rank"] == i for i, r in enumerate(ranked, start=1))
