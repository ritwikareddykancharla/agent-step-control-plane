"""Intervention scenarios and the restart-from-scratch baseline they are compared with."""

from __future__ import annotations

import random
import time
from typing import Any

from agent_step_control.baseline.naive_runner import run_naive
from agent_step_control.dataset import clean_trajectory
from agent_step_control.llm import ScriptedClient
from agent_step_control.locate import rank_suspects
from agent_step_control.runner import SessionManager
from agent_step_control.workspace import DiskWorkspace
from bench.common import (
    ADAPTER_NAMES,
    WORK,
    audit_for,
    fix_payload,
    fresh_runtime,
    norm_steps,
    publishes,
    side_effect_steps,
    stats,
)


def adapter_equivalence(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    rt = fresh_runtime("equivalence")
    mgr = SessionManager(rt)
    same_steps = same_state = correct = 0
    for t in tasks:
        clean = clean_trajectory(t)
        states = []
        for a in ADAPTER_NAMES:
            sid = mgr.create(t, a, llm={"kind": "scripted", "script": clean})
            mgr.resume(sid, inline=True)
            states.append(mgr.state(sid))
        same_steps += int(norm_steps(states[0]) == norm_steps(states[1]))
        same_state += int(states[0].digest == states[1].digest)
        correct += int(all(s.status == "completed" and s.final["digest"] == t["expected_digest"] for s in states))
    return {"tasks": len(tasks), "adapters": list(ADAPTER_NAMES), "identical_normalised_step_sequences": same_steps,
            "identical_final_repository": same_state, "both_match_expected_repository": correct}


def unattended(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Run every task as scripted (planted steps included) with nobody intervening."""
    rt = fresh_runtime("unattended")
    mgr = SessionManager(rt)
    brt = fresh_runtime("unattended_baseline")
    cp_ms, base_ms, cp_ok, base_ok, events, steps = [], [], 0, 0, 0, 0
    digests: dict[str, str] = {}
    for t in tasks:
        for a in ADAPTER_NAMES:
            sid = mgr.create(t, a)
            t0 = time.perf_counter()
            mgr.resume(sid, inline=True)
            dt = time.perf_counter() - t0
            st = mgr.state(sid)
            n = len(st.steps)
            cp_ms.append(dt * 1e3 / n)
            cp_ok += int(st.final["digest"] == t["expected_digest"])
            events += st.event_count
            steps += n
            digests[f"{t['task_id']}|{a}"] = st.final["digest"]
            ws = DiskWorkspace(WORK / "unattended_baseline" / "ws" / f"{t['task_id']}-{a}")
            t0 = time.perf_counter()
            r = run_naive(t, a, ScriptedClient(t["trajectory"]), ws, ledger=brt.ledger, audit=brt.audit,
                          run_id=f"{t['task_id']}-{a}")
            base_ms.append((time.perf_counter() - t0) * 1e3 / r.steps_executed)
            base_ok += int(r.digest == t["expected_digest"])
            assert r.digest == st.final["digest"]
    db = (WORK / "unattended" / "sessions.db")
    size = db.stat().st_size + sum(p.stat().st_size for p in db.parent.glob("sessions.db-*"))
    return {"sessions": len(tasks) * 2, "planted_tasks": sum(1 for t in tasks if t["planted"]),
            "control_plane_correct_final_repo": cp_ok, "baseline_correct_final_repo": base_ok,
            "control_plane_ms_per_step": stats(cp_ms), "baseline_ms_per_step": stats(base_ms),
            "events_per_step": round(events / steps, 2), "log_bytes_per_step": round(size / steps),
            "note": "Without intervention both runs end in the same state; the control plane adds logging cost.",
            "_digests": digests}


def planted_fixes(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Tasks with a planted bad step: gate before execution, fix after the fact, and the restart baseline."""
    planted = [t for t in tasks if t["planted"]]
    rt_gate, rt_after, rt_base = fresh_runtime("gate"), fresh_runtime("after_the_fact"), fresh_runtime("restart_baseline")
    gate_mgr, after_mgr = SessionManager(rt_gate), SessionManager(rt_after)
    rows = []
    for t in planted:
        k, decision, edited = fix_payload(t)
        clean = clean_trajectory(t)
        n_bad, n_clean = len(t["trajectory"]), len(clean)
        want_pub = publishes(clean)
        for a in ADAPTER_NAMES:
            row: dict[str, Any] = {"task": t["task_id"], "adapter": a, "kind": t["planted"]["kind"],
                                   "variant": t["planted"]["variant"], "index": k, "steps_bad": n_bad,
                                   "steps_clean": n_clean}
            # 1. Gate: breakpoint on the planted step, reviewer fixes it before it runs.
            sid = gate_mgr.create(t, a, gate={"mode": "auto", "breakpoints": [k]})
            gate_mgr.resume(sid, inline=True)
            st = gate_mgr.state(sid)
            stopped = st.status == "awaiting_decision" and st.pending.index == k
            gate_mgr.decide(sid, k, decision, edited=edited, note="planted step", inline=True)
            st = gate_mgr.state(sid)
            aud = audit_for(rt_gate).get(sid, [])
            idx = [x["index"] for x in aud]
            row["gate"] = {"stopped_before_execution": stopped,
                           "correct": st.status == "completed" and st.final["digest"] == t["expected_digest"],
                           "steps_run": len(st.steps), "duplicate_executions": len(idx) - len(set(idx)),
                           "bad_step_executed": decision == "reject" and k in idx,
                           "extra_external_effects": len(rt_gate.ledger.rows(sid)) - want_pub}
            # 2. After the fact: run unattended, find the step in the log, intervene on it, resume.
            sid = after_mgr.create(t, a)
            after_mgr.resume(sid, inline=True)
            st = after_mgr.state(sid)
            t0 = time.perf_counter()
            ranked = rank_suspects(st, t["repo"])
            locate_ms = (time.perf_counter() - t0) * 1e3
            rank = next((r["rank"] for r in ranked if r["index"] == k), None)
            before = len(audit_for(rt_after).get(sid, []))
            after_mgr.decide(sid, k, decision, edited=edited, note="planted step", resume=True, inline=True)
            st = after_mgr.state(sid)
            later = audit_for(rt_after).get(sid, [])[before:]
            row["after_the_fact"] = {
                "correct": st.status == "completed" and st.final["digest"] == t["expected_digest"],
                "steps_run": n_bad + (len(st.steps) - k),
                "prefix_steps_reexecuted": sum(1 for x in later if x["index"] < k),
                "prefix_side_effects_reexecuted": sum(1 for x in later if x["index"] < k and x["side_effect"]),
                "steps_replayed_from_log": k,
                "extra_external_effects": len(rt_after.ledger.rows(sid)) - want_pub,
                "locate_rank": rank, "locate_ms": locate_ms, "candidates": len(ranked),
                "top_reasons": next((r["reasons"] for r in ranked if r["index"] == k), []),
            }
            # 3. Baseline: no log. Either notice at the end, or notice right after the bad step ran; then restart.
            for name, stop in (("baseline_restart_at_end", None), ("baseline_restart_at_bad_step", k)):
                run_id = f"{t['task_id']}-{a}-{name}"
                ws = DiskWorkspace(WORK / "restart_baseline" / "ws" / run_id)
                first = run_naive(t, a, ScriptedClient(t["trajectory"]), ws, ledger=rt_base.ledger,
                                  audit=rt_base.audit, run_id=run_id, stop_after_index=stop)
                second = run_naive(t, a, ScriptedClient(clean), ws, ledger=rt_base.ledger, audit=rt_base.audit,
                                   run_id=run_id)
                row[name] = {"correct": second.digest == t["expected_digest"],
                             "first_run_correct": first.digest == t["expected_digest"],
                             "steps_run": first.steps_executed + second.steps_executed,
                             "prefix_steps_reexecuted": k,
                             "prefix_side_effects_reexecuted": side_effect_steps(clean, before=k),
                             "extra_external_effects": len(rt_base.ledger.rows(run_id)) - want_pub}
            rows.append(row)

    def agg(key: str) -> dict[str, Any]:
        xs = [r[key] for r in rows]
        return {"sessions": len(xs), "correct_final_repo": sum(x["correct"] for x in xs),
                "steps_run_total": sum(x["steps_run"] for x in xs),
                "steps_run_mean": round(sum(x["steps_run"] for x in xs) / len(xs), 2),
                "prefix_side_effects_reexecuted": sum(x.get("prefix_side_effects_reexecuted", 0) for x in xs),
                "prefix_steps_reexecuted": sum(x.get("prefix_steps_reexecuted", 0) for x in xs),
                "extra_external_effects": sum(x["extra_external_effects"] for x in xs)}

    out = {k: agg(k) for k in ("gate", "after_the_fact", "baseline_restart_at_end", "baseline_restart_at_bad_step")}
    out["gate"]["stopped_before_execution"] = sum(r["gate"]["stopped_before_execution"] for r in rows)
    out["gate"]["duplicate_executions"] = sum(r["gate"]["duplicate_executions"] for r in rows)
    out["gate"]["rejected_steps_executed"] = sum(r["gate"]["bad_step_executed"] for r in rows)
    out["after_the_fact"]["steps_replayed_from_log"] = sum(r["after_the_fact"]["steps_replayed_from_log"] for r in rows)
    for base in ("baseline_restart_at_end", "baseline_restart_at_bad_step"):
        for mode in ("gate", "after_the_fact"):
            saved = out[base]["steps_run_total"] - out[mode]["steps_run_total"]
            out[mode][f"steps_saved_vs_{base}"] = saved
            out[mode][f"steps_saved_pct_vs_{base}"] = round(100 * saved / out[base]["steps_run_total"], 1)
    # Locating the bad step with the log.
    loc: dict[str, Any] = {}
    for kind in ("wrong_file", "destructive", "wrong_args", "all"):
        xs = [r for r in rows if kind in ("all", r["kind"])]
        ranks = [r["after_the_fact"]["locate_rank"] for r in xs]
        found = [x for x in ranks if x is not None]
        loc[kind] = {
            "sessions": len(xs), "found_in_ranking": len(found),
            "rank_1": sum(1 for x in found if x == 1), "rank_le_3": sum(1 for x in found if x <= 3),
            "steps_opened_with_ranking": stats([float(x) for x in found], 2),
            "steps_opened_reading_log_in_order": stats([float(r["index"] + 1) for r in xs], 2),
            "steps_rerun_without_log": stats([float(r["steps_bad"]) for r in xs], 2),
            "ranking_compute_ms": stats([r["after_the_fact"]["locate_ms"] for r in xs], 4),
        }
    by_variant: dict[str, list[int]] = {}
    for r in rows:
        v = r["variant"] if r["kind"] == "wrong_args" else r["kind"]
        by_variant.setdefault(v, []).append(r["after_the_fact"]["locate_rank"])
    loc["rank_by_variant"] = {v: {"n": len(x), "mean_rank": round(sum(x) / len(x), 2), "rank_1": x.count(1)}
                              for v, x in sorted(by_variant.items())}
    out["locate"] = loc
    out["planted_sessions"] = len(rows)
    out["reviewer"] = "scripted reviewer that knows the planted position and applies the recorded correction"
    return out


def random_intervention(tasks: list[dict[str, Any]], seed: int) -> dict[str, Any]:
    """Clean trajectories; intervene at a random step and resume. The final repository must be unchanged."""
    rng = random.Random(f"{seed}:random-intervention")
    rt = fresh_runtime("random_intervention")
    res = {"pause_at_random_step": {"sessions": 0, "correct_final_repo": 0, "duplicate_executions": 0,
                                    "extra_external_effects": 0},
           "rewind_to_random_step": {"sessions": 0, "correct_final_repo": 0, "prefix_steps_reexecuted": 0,
                                     "prefix_side_effects_reexecuted": 0, "extra_external_effects": 0,
                                     "steps_replayed_from_log": 0, "steps_reexecuted_after_point": 0,
                                     "stopped_again_at_the_configured_breakpoint": 0}}
    for i, t in enumerate(tasks):
        clean = clean_trajectory(t)
        a = ADAPTER_NAMES[i % 2]
        actions = [j for j, s in enumerate(clean) if s["kind"] != "reasoning"]
        llm = {"kind": "scripted", "script": clean}
        # (a) breakpoint at a random action; a new manager (as after a restart) approves it.
        r = rng.choice(actions)
        mgr = SessionManager(rt)
        sid = mgr.create(t, a, gate={"mode": "auto", "breakpoints": [r]}, llm=llm)
        mgr.resume(sid, inline=True)
        mgr = SessionManager(rt)
        mgr.decide(sid, r, "approve", inline=True)
        st = mgr.state(sid)
        idx = [x["index"] for x in audit_for(rt).get(sid, [])]
        p = res["pause_at_random_step"]
        p["sessions"] += 1
        p["correct_final_repo"] += int(st.status == "completed" and st.final["digest"] == t["expected_digest"])
        p["duplicate_executions"] += len(idx) - len(set(idx))
        p["extra_external_effects"] += len(rt.ledger.rows(sid)) - publishes(clean)
        # (b) after completion, re-approve a random earlier action: rewind and resume from there.
        r = rng.choice(actions)
        before = len(idx)
        mgr.decide(sid, r, "approve", resume=True, inline=True)
        st = mgr.state(sid)
        w = res["rewind_to_random_step"]
        # The breakpoint from (a) is still configured. If the rewind point is before it, its earlier
        # approval is no longer in the effective history and the session stops there again.
        if st.status == "awaiting_decision":
            w["stopped_again_at_the_configured_breakpoint"] += 1
            mgr.decide(sid, st.pending.index, "approve", inline=True)
            st = mgr.state(sid)
        later = audit_for(rt).get(sid, [])[before:]
        w["sessions"] += 1
        w["correct_final_repo"] += int(st.status == "completed" and st.final["digest"] == t["expected_digest"])
        w["prefix_steps_reexecuted"] += sum(1 for x in later if x["index"] < r)
        w["prefix_side_effects_reexecuted"] += sum(1 for x in later if x["index"] < r and x["side_effect"])
        w["steps_replayed_from_log"] += r
        w["steps_reexecuted_after_point"] += len(later)
        w["extra_external_effects"] += len(rt.ledger.rows(sid)) - publishes(clean)
    return res


def policy_gate(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    """Policy rules as the only gate (no knowledge of planted positions). Everything else is approved."""
    rt = fresh_runtime("policy_gate")
    mgr = SessionManager(rt)
    caught: dict[str, list[int]] = {}
    false_pauses = actions = correct = 0
    for t in tasks:
        sid = mgr.create(t, "converse-tools", gate={"mode": "auto", "policy": True})
        mgr.resume(sid, inline=True)
        k = t["planted"]["index"] if t["planted"] else None
        hit = False
        while (st := mgr.state(sid)).status == "awaiting_decision":
            s = st.pending
            if s.index == k:
                hit = True
                _, decision, edited = fix_payload(t)
                mgr.decide(sid, k, decision, edited=edited, inline=True)
            else:
                false_pauses += 1
                mgr.decide(sid, s.index, "approve", inline=True)
        actions += sum(1 for s in st.steps if s.is_action)
        correct += int(st.final["digest"] == t["expected_digest"])
        if t["planted"]:
            v = t["planted"]["variant"] if t["planted"]["kind"] == "wrong_args" else t["planted"]["kind"]
            caught.setdefault(v, []).append(int(hit))
    return {"tasks": len(tasks), "action_steps": actions, "pauses_on_steps_that_were_fine": false_pauses,
            "planted_steps_paused_before_execution": {v: {"caught": sum(x), "of": len(x)}
                                                      for v, x in sorted(caught.items())},
            "planted_caught_total": sum(sum(x) for x in caught.values()),
            "planted_total": sum(len(x) for x in caught.values()), "correct_final_repo": correct,
            "rules": ["recursive delete", "edit of an existing file the agent has not read"],
            "note": "The rules and the dataset were written together; this shows what the rules cover, "
                    "not how they would do on real agent traffic."}


def transient_errors(tasks: list[dict[str, Any]], rate: float = 0.2) -> dict[str, Any]:
    rt = fresh_runtime("transient")
    mgr = SessionManager(rt)
    ok = errors = failed = 0
    for i, t in enumerate(tasks):
        clean = clean_trajectory(t)
        sid = mgr.create(t, ADAPTER_NAMES[i % 2], llm={"kind": "scripted", "script": clean, "seed": t["seed"],
                                                       "error_rate": rate})
        mgr.resume(sid, inline=True)
        st = mgr.state(sid)
        events, _ = rt.store.load_verified(sid)
        errors += sum(1 for e in events if e.type == "agent_error")
        ok += int(st.status == "completed" and st.final["digest"] == t["expected_digest"])
        failed += int(st.status == "failed")
    return {"sessions": len(tasks), "scripted_error_rate": rate, "transient_errors_injected": errors,
            "completed_with_expected_repo": ok, "failed_after_5_consecutive_errors": failed}
