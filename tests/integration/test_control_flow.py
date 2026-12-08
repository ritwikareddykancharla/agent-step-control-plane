"""Session-level behaviour through SessionManager: gate, intervention, rewind, crash recovery, corruption."""
from __future__ import annotations

import random
import sqlite3

import pytest

from agent_step_control.dataset import clean_trajectory, script_step_to_payload
from agent_step_control.runner import ConflictError, QuarantinedError, Runtime, SessionManager, SimulatedCrash


def fix_of(task):
    p = task["planted"]
    step = p["fix"]["step"]
    return p["index"], p["fix"]["decision"], script_step_to_payload(step)[1] if step else None


def audit_indexes(rt, sid):
    return [a["index"] for a in rt.audit.read() if a["session"] == sid]


@pytest.mark.parametrize("adapter", ["converse-tools", "jsonl-events"])
@pytest.mark.parametrize("kind", ["wrong_file", "destructive", "wrong_args"])
def test_breakpoint_then_fix_gives_expected_repo(mgr, by_kind, adapter, kind):
    t = by_kind(kind)
    k, decision, edited = fix_of(t)
    sid = mgr.create(t, adapter, gate={"mode": "auto", "breakpoints": [k]})
    mgr.resume(sid, inline=True)
    st = mgr.state(sid)
    assert st.status == "awaiting_decision" and st.pending.index == k and st.pending.result is None
    assert k not in audit_indexes(mgr.rt, sid)  # the bad step has not run
    mgr.decide(sid, k, decision, edited=edited, note="planted step", inline=True)
    st = mgr.state(sid)
    assert st.status == "completed" and st.final["digest"] == t["expected_digest"] and st.final["check_passed"]
    idx = audit_indexes(mgr.rt, sid)
    assert len(idx) == len(set(idx))  # every step executed at most once
    assert st.steps[k].decision["original"] == st.steps[k].payload


@pytest.mark.parametrize("adapter", ["converse-tools", "jsonl-events"])
def test_intervening_on_a_past_step_replays_the_prefix_from_the_log(mgr, by_kind, adapter):
    t = by_kind("wrong_args", "wrong_value")
    k, decision, edited = fix_of(t)
    sid = mgr.create(t, adapter)
    mgr.resume(sid, inline=True)
    st = mgr.state(sid)
    assert st.status == "completed" and st.final["digest"] != t["expected_digest"]
    before = len(audit_indexes(mgr.rt, sid))
    with pytest.raises(ConflictError):
        mgr.resume(sid)
    out = mgr.decide(sid, k, decision, edited=edited, resume=True, inline=True)
    assert out["rewound"] is True
    st = mgr.state(sid)
    assert st.status == "completed" and st.final["digest"] == t["expected_digest"]
    after = audit_indexes(mgr.rt, sid)[before:]
    assert after and min(after) == k  # nothing before the intervention point ran again
    assert st.steps[k].prior[0]["result"]["output"] != st.steps[k].result["output"]
    assert st.rewinds and st.rewinds[0]["to_index"] == k


def test_review_all_mode_stops_at_every_action_and_reject_reaches_the_agent(mgr, tasks):
    t = tasks[0]
    sid = mgr.create(t, "converse-tools", gate={"mode": "review_all"})
    mgr.resume(sid, inline=True)
    seen = 0
    while (st := mgr.state(sid)).status == "awaiting_decision":
        seen += 1
        mgr.decide(sid, st.pending.index, "reject" if seen == 1 else "approve", note="no", inline=True)
    assert st.status == "completed"
    assert seen == sum(1 for s in st.steps if s.is_action)
    first = next(s for s in st.steps if s.is_action)
    assert first.result["rejected"] and first.result["exit_code"] is None and first.exec_id is None


def test_pause_stops_before_the_next_side_effect_and_resume_continues(mgr, by_kind):
    t = by_kind(None)
    sid = mgr.create(t, "jsonl-events", step_delay_ms=20)
    mgr.resume(sid)
    from tests.conftest import wait_for
    wait_for(lambda: len(mgr.state(sid).steps) >= 3)
    assert mgr.pause(sid) == "pause_requested"
    assert mgr.wait(sid, 5)
    st = mgr.state(sid)
    assert st.status == "paused" and 3 <= len(st.steps) < len(t["trajectory"])
    with pytest.raises(ConflictError):
        mgr.pause(sid)
    n_exec = len(audit_indexes(mgr.rt, sid))
    mgr.resume(sid, inline=True)
    st = mgr.state(sid)
    assert st.status == "completed" and st.final["digest"] == t["expected_digest"]
    idx = audit_indexes(mgr.rt, sid)
    assert len(idx) == len(set(idx)) and len(idx) > n_exec


def test_decision_rules(mgr, by_kind):
    t = by_kind(None)
    sid = mgr.create(t, "converse-tools")
    with pytest.raises(ConflictError):
        mgr.decide(sid, 1, "approve")  # not started
    mgr.resume(sid, inline=True)
    with pytest.raises(ValueError):
        mgr.decide(sid, 0, "approve")  # reasoning step
    with pytest.raises(LookupError):
        mgr.decide(sid, 999, "approve")
    with pytest.raises(ValueError):
        mgr.decide(sid, 1, "edit")  # no payload
    with pytest.raises(ValueError):
        mgr.decide(sid, 1, "edit", edited={"tool": "read_file", "args": {"path": "../../etc/passwd"}})
    assert mgr.state(sid).status == "completed"  # failed interventions wrote nothing


@pytest.mark.parametrize("point", ["after_intent", "after_effect", "after_result"])
@pytest.mark.parametrize("adapter", ["converse-tools", "jsonl-events"])
def test_crash_at_each_point_recovers_to_the_expected_state(tmp_path, tasks, point, adapter):
    t = next(t for t in tasks if not t["planted"] and any(s["kind"] == "publish" for s in t["trajectory"]))
    target = next(i for i, s in enumerate(t["trajectory"]) if s["kind"] == "publish")
    fired = []

    def hook(p, sid, index):
        if p == point and index == target and not fired:
            fired.append(1)
            raise SimulatedCrash

    rt = Runtime.at(tmp_path / "d", crash_hook=hook)
    mgr = SessionManager(rt)
    sid = mgr.create(t, adapter)
    mgr.resume(sid, inline=True)
    assert fired and rt.store.get_session(sid)["status"] == "running"
    # A new manager stands in for a restarted server.
    mgr2 = SessionManager(Runtime.at(tmp_path / "d"))
    assert mgr2.recover_all() == [sid]
    assert mgr2.wait(sid, 10)
    st = mgr2.state(sid)
    assert st.status == "completed" and st.final["digest"] == t["expected_digest"] and not st.replay_mismatches
    assert len(rt.ledger.rows(sid)) == sum(1 for s in t["trajectory"] if s["kind"] == "publish")
    runs = audit_indexes(rt, sid).count(target)
    # after_intent: the first attempt never reached the tool. after_effect: it ran, left no result, and ran
    # again against the rebuilt workspace; the publish itself was deduplicated (ledger assertion above).
    assert runs == (2 if point == "after_effect" else 1)
    assert bool(st.steps[target].result.get("recovered_inflight")) == (point != "after_result")
    others = [i for i in audit_indexes(rt, sid) if i != target]
    assert len(others) == len(set(others))


def test_crash_discards_unlogged_workspace_changes(tmp_path, by_kind):
    t = by_kind(None)
    target = next(i for i, s in enumerate(t["trajectory"]) if s["kind"] == "edit")

    def hook(p, sid, index):
        if p == "after_effect" and index == target:
            raise SimulatedCrash

    rt = Runtime.at(tmp_path / "d", crash_hook=hook)
    mgr = SessionManager(rt)
    sid = mgr.create(t, "converse-tools")
    mgr.resume(sid, inline=True)
    on_disk = (tmp_path / "d" / "workspaces" / sid / t["trajectory"][target]["path"]).read_text()
    logged = mgr.state(sid).files.get(t["trajectory"][target]["path"])
    assert on_disk != logged  # the edit reached the disk but not the log
    rt.crash_hook = None
    mgr.resume(sid, inline=True)
    assert mgr.state(sid).final["digest"] == t["expected_digest"]


@pytest.mark.parametrize("how", ["payload", "garbage", "delete"])
def test_corrupt_event_is_detected_quarantined_and_repairable(mgr, by_kind, how):
    t = by_kind(None)
    sid = mgr.create(t, "converse-tools")
    mgr.resume(sid, inline=True)
    events, _ = mgr.rt.store.load_verified(sid)
    victim = random.Random(how).choice([e for e in events if e.type == "tool_result"])
    with sqlite3.connect(mgr.rt.store.db_path) as c:
        if how == "payload":
            c.execute("UPDATE events SET payload = replace(payload, '\"exit_code\":0', '\"exit_code\":7')"
                      " WHERE session_id = ? AND seq = ?", (sid, victim.seq))
        elif how == "garbage":
            c.execute("UPDATE events SET payload = '{not json' WHERE session_id = ? AND seq = ?", (sid, victim.seq))
        else:
            c.execute("DELETE FROM events WHERE session_id = ? AND seq = ?", (sid, victim.seq))
    with pytest.raises(QuarantinedError) as e:
        mgr.state(sid)
    assert e.value.issue.seq == victim.seq
    assert mgr.rt.store.get_session(sid)["status"] == "quarantined"
    with pytest.raises(QuarantinedError):
        mgr.decide(sid, 1, "approve")
    out = mgr.repair(sid, resume=True, inline=True)
    assert out["from_seq"] == victim.seq and out["removed"] >= 1
    st = mgr.state(sid)
    assert st.status == "completed" and st.final["digest"] == t["expected_digest"]
    with pytest.raises(ConflictError):
        mgr.repair(sid)


def test_transient_agent_errors_are_retried_and_logged(mgr, by_kind):
    t = by_kind(None)
    sid = mgr.create(t, "jsonl-events", llm={"kind": "scripted", "script": t["trajectory"], "seed": 3,
                                             "error_rate": 0.3})
    mgr.resume(sid, inline=True)
    st = mgr.state(sid)
    events, _ = mgr.rt.store.load_verified(sid)
    assert st.status == "completed" and st.final["digest"] == t["expected_digest"]
    assert any(e.type == "agent_error" for e in events)


def test_policy_gate_stops_recursive_delete_without_a_breakpoint(mgr, by_kind):
    t = by_kind("destructive")
    sid = mgr.create(t, "converse-tools", gate={"mode": "auto", "policy": True})
    mgr.resume(sid, inline=True)
    stops = []
    while (st := mgr.state(sid)).status == "awaiting_decision":
        s = st.pending
        stops.append((s.index, s.awaiting))
        mgr.decide(sid, s.index, "reject" if s.index == t["planted"]["index"] else "approve", inline=True)
    assert (t["planted"]["index"], ["recursive delete"]) in stops
    assert st.final["digest"] == t["expected_digest"]


def test_baseline_cannot_correct_without_restart(tasks, tmp_path):
    from agent_step_control.baseline.naive_runner import run_naive
    from agent_step_control.llm import ScriptedClient
    from agent_step_control.workspace import DiskWorkspace

    t = next(t for t in tasks if t["planted"])
    ws = DiskWorkspace(tmp_path / "ws")
    bad = run_naive(t, "converse-tools", ScriptedClient(t["trajectory"]), ws)
    assert bad.digest != t["expected_digest"] and bad.steps_executed == len(t["trajectory"])
    again = run_naive(t, "converse-tools", ScriptedClient(clean_trajectory(t)), ws)
    assert again.digest == t["expected_digest"] and again.check_passed


def test_repair_of_a_log_cut_back_to_its_first_record_starts_the_session_again(mgr, by_kind):
    t = by_kind(None)
    sid = mgr.create(t, "converse-tools")
    mgr.resume(sid, inline=True)
    with sqlite3.connect(mgr.rt.store.db_path) as c:
        c.execute("UPDATE events SET type = 'x' WHERE session_id = ? AND seq = 2", (sid,))
    out = mgr.repair(sid, resume=True, inline=True)
    assert out["steps_kept"] == 0
    st = mgr.state(sid)
    assert st.status == "completed" and st.final["digest"] == t["expected_digest"]
    with sqlite3.connect(mgr.rt.store.db_path) as c:
        c.execute("UPDATE events SET type = 'x' WHERE session_id = ? AND seq = 1", (sid,))
    assert mgr.repair(sid)["status"] == "unrecoverable"


def test_second_runner_fences_the_first_and_the_log_stays_one_sequence(mgr, by_kind):
    from agent_step_control.runner import SessionRunner
    from tests.conftest import wait_for

    t = by_kind(None)
    sid = mgr.create(t, "jsonl-events", step_delay_ms=20)
    mgr.resume(sid)  # runner 1, in a thread
    wait_for(lambda: len(mgr.state(sid).steps) >= 3)
    assert SessionRunner(mgr.rt, sid).run() == "completed"  # runner 2 takes the session over
    assert mgr.wait(sid, 5)  # runner 1 stopped at its next append
    events, issue = mgr.rt.store.load_verified(sid)
    assert issue is None
    proposals = [e.payload["index"] for e in events if e.type in ("reasoning", "file_diff", "tool_call")]
    assert proposals == list(range(len(t["trajectory"])))
    assert sum(1 for e in events if e.type == "completed") == 1
    st = mgr.state(sid)
    assert st.final["digest"] == t["expected_digest"] and not st.replay_mismatches
