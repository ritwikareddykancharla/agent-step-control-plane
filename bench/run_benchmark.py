"""Run every benchmark scenario with the scripted model and write bench/results/results.json.

    uv run python -m bench.run_benchmark            # all scenarios
    uv run python -m bench.run_benchmark --only planted_fixes,kill_restart

All numbers in the README and the UI come from the file this writes. Sample
traces for the UI are written to ui/data/traces/.
"""

from __future__ import annotations

import argparse
import json
import platform
import shutil
import subprocess
import sys
import time
from typing import Any

from agent_step_control.api import export_session
from agent_step_control.dataset import load_tasks, task_summary
from agent_step_control.llm import SCRIPTED_LABEL
from agent_step_control.runner import SessionManager
from bench.common import ROOT, fix_payload, fresh_runtime
from bench.generate_dataset import SEED
from bench.scenarios import faults, intervention, scale

RESULTS = ROOT / "bench" / "results" / "results.json"
UI_DATA = ROOT / "ui" / "data"


def trace_doc(name: str, title: str, description: str, task: dict[str, Any], trace: dict[str, Any]
              ) -> dict[str, Any]:
    return {"name": name, "title": title, "description": description, "model": SCRIPTED_LABEL,
            "task": {**task_summary(task), "expected_digest": task["expected_digest"]}, **trace}


def record_intervention_traces(tasks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Record the sessions shown in the UI: one fix after the fact, one stop at a gate."""
    rt = fresh_runtime("traces")
    mgr = SessionManager(rt)
    docs = []
    t = next(t for t in tasks if t["planted"] and t["planted"]["kind"] == "wrong_file"
             and 14 <= len(t["trajectory"]) <= 22)
    k, decision, edited = fix_payload(t)
    sid = mgr.create(t, "converse-tools", step_delay_ms=15)
    mgr.resume(sid, inline=True)
    mgr.decide(sid, k, decision, edited=edited, actor="reviewer", resume=True, inline=True,
               note="The task names the production file; this patch targets a sibling file.")
    docs.append(trace_doc(
        "edit_after_the_fact", "Wrong file edited; fixed after the run",
        "The session ran unattended and its check failed. A reviewer opened the planted step, edited the diff to "
        "target the right file and resumed. Steps before it were replayed from the log; steps from it onward ran "
        "again.", t, export_session(mgr, sid)))
    t = next(t for t in tasks if t["planted"] and t["planted"]["kind"] == "destructive"
             and 12 <= len(t["trajectory"]) <= 20)
    k, decision, edited = fix_payload(t)
    sid = mgr.create(t, "jsonl-events", gate={"mode": "auto", "policy": True}, step_delay_ms=15)
    mgr.resume(sid, inline=True)
    while (st := mgr.state(sid)).status == "awaiting_decision":
        i = st.pending.index
        mgr.decide(sid, i, "reject" if i == k else "approve", actor="reviewer", inline=True,
                   note="Not part of the task." if i == k else "")
    docs.append(trace_doc(
        "reject_at_gate", "Recursive delete stopped before it ran",
        "The policy gate paused the session when the agent proposed a recursive delete. The reviewer rejected the "
        "step; it never executed and the agent continued with the rest of the task.", t, export_session(mgr, sid)))
    return docs


def summary_rows(s: dict[str, Any]) -> list[dict[str, Any]]:
    """The comparison table shown in the README and the UI. Every cell is read from the scenario results."""
    pf, ri, kr, cp = s["planted_fixes"], s["random_intervention"], s["kill_restart"], s["crash_points"]
    g, af, be, bs = pf["gate"], pf["after_the_fact"], pf["baseline_restart_at_end"], pf["baseline_restart_at_bad_step"]
    un, loc, co = s["unattended"], pf["locate"]["all"], s["corruption"]
    crash_sessions = sum(v["sessions"] for v in cp.values())
    crash_exact = sum(v["state_reconstructed_exactly"] for v in cp.values())
    n = pf["planted_sessions"]
    return [
        {"metric": "Final repository correct with no intervention (300 sessions, 120 with a planted bad step)",
         "control_plane": f"{un['control_plane_correct_final_repo']}/{un['sessions']}",
         "baseline": f"{un['baseline_correct_final_repo']}/{un['sessions']}",
         "note": "Same agent, same tools. Logging alone does not fix anything."},
        {"metric": f"Final repository correct after fixing the planted step ({n} sessions)",
         "control_plane": f"{g['correct_final_repo']}/{n} at a gate; {af['correct_final_repo']}/{n} after the fact",
         "baseline": f"{be['correct_final_repo']}/{n} after a full restart", "note": "Resume correctness."},
        {"metric": "Side-effecting steps before the intervention point executed again",
         "control_plane": f"{af['prefix_side_effects_reexecuted']} (planted) / "
                          f"{ri['rewind_to_random_step']['prefix_side_effects_reexecuted']} (random step)",
         "baseline": f"{be['prefix_side_effects_reexecuted']}",
         "note": "Counted from the tool audit file, not from the event log."},
        {"metric": "Steps run to reach a correct repository, mean per session",
         "control_plane": f"{g['steps_run_mean']} at a gate; {af['steps_run_mean']} after the fact",
         "baseline": f"{be['steps_run_mean']} restart at end; {bs['steps_run_mean']} restart at the bad step",
         "note": f"After-the-fact saves {af['steps_saved_pct_vs_baseline_restart_at_end']}% of steps against a "
                 f"restart at the end and {af['steps_saved_pct_vs_baseline_restart_at_bad_step']}% against a "
                 "restart at the bad step."},
        {"metric": "Extra external effects (publishes beyond the task's own)",
         "control_plane": f"{g['extra_external_effects']} at a gate; {af['extra_external_effects']} after the fact",
         "baseline": f"{be['extra_external_effects']} restart at end; {bs['extra_external_effects']} restart at "
                     "the bad step",
         "note": "The control plane gives each publish an idempotency key derived from the step."},
        {"metric": f"State reconstructed exactly after kill -9 ({kr['kills']} kills, {kr['sessions']} sessions)",
         "control_plane": f"{kr['reconstructed_exactly_total']}/{kr['reconstruction_checks_total']} checks; "
                          f"{kr['identical_to_uninterrupted_run']}/{kr['sessions']} finished identical to an "
                          "uninterrupted run",
         "baseline": "0 (no persisted state; every running session is lost)",
         "note": "Replay completeness. Baseline value follows from its design, it was not measured."},
        {"metric": f"State reconstructed exactly after an in-process crash ({crash_sessions} sessions, 3 crash points)",
         "control_plane": f"{crash_exact}/{crash_sessions}",
         "baseline": "0 (no persisted state)", "note": "Crash after intent, after effect, after result."},
        {"metric": "Completed steps executed again after a crash or kill",
         "control_plane": f"{kr['completed_steps_reexecuted'] + sum(v['completed_steps_reexecuted'] for v in cp.values())}"
                          f" (in-flight steps run again: "
                          f"{kr['inflight_steps_rerun'] + sum(v['inflight_steps_rerun'] for v in cp.values())})",
         "baseline": "all of them (restart from the first step)",
         "note": "An in-flight step had started but had no logged result; its workspace effect is discarded "
                 "before it runs again."},
        {"metric": f"Corrupted event record detected ({co['sessions']} sessions, one record each)",
         "control_plane": f"{co['detected']}/{co['sessions']}; {co['repaired_and_completed_correct']} repaired to "
                          f"a correct repository, {co['unrecoverable_first_record']} unrecoverable",
         "baseline": "not applicable (no log)", "note": "Unrecoverable = the first record was the one damaged."},
        {"metric": "Steps opened to find the planted bad step, mean",
         "control_plane": f"{loc['steps_opened_with_ranking']['mean']} with the suspect ranking; "
                          f"{loc['steps_opened_reading_log_in_order']['mean']} reading the log in order",
         "baseline": f"{loc['steps_rerun_without_log']['mean']} steps re-run to observe them",
         "note": f"Ranking put the planted step first in {loc['rank_1']}/{loc['sessions']} sessions."},
        {"metric": "Time per step, median",
         "control_plane": f"{un['control_plane_ms_per_step']['p50']} ms",
         "baseline": f"{un['baseline_ms_per_step']['p50']} ms",
         "note": f"Cost of the log: {un['events_per_step']} events and about {un['log_bytes_per_step']} bytes per step."},
    ]


SCENARIOS = ("adapter_equivalence", "unattended", "planted_fixes", "random_intervention", "policy_gate",
             "transient_errors", "crash_points", "kill_restart", "corruption", "reconstruction_scaling", "load")


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--only", default="")
    args = ap.parse_args()
    only = set(filter(None, args.only.split(",")))
    tasks = load_tasks()
    assert len(tasks) == 150, "generate the dataset first: uv run python -m bench.generate_dataset"
    manifest = json.loads((ROOT / "bench" / "dataset" / "manifest.json").read_text())
    prev = json.loads(RESULTS.read_text())["scenarios"] if RESULTS.exists() and only else {}
    s: dict[str, Any] = dict(prev)
    shutil.rmtree(ROOT / "bench" / ".work" / "reference", ignore_errors=True)
    timings: dict[str, float] = {}

    def run(name: str, fn) -> None:
        if only and name not in only:
            return
        t0 = time.perf_counter()
        print(f"[{name}] ...", flush=True)
        s[name] = fn()
        timings[name] = round(time.perf_counter() - t0, 1)
        print(f"[{name}] done in {timings[name]} s", flush=True)

    run("adapter_equivalence", lambda: intervention.adapter_equivalence(tasks))
    run("unattended", lambda: intervention.unattended(tasks))
    run("planted_fixes", lambda: intervention.planted_fixes(tasks))
    run("random_intervention", lambda: intervention.random_intervention(tasks, SEED))
    run("policy_gate", lambda: intervention.policy_gate(tasks))
    run("transient_errors", lambda: intervention.transient_errors(tasks))
    run("crash_points", lambda: faults.crash_points(tasks, SEED))
    run("kill_restart", lambda: faults.kill_restart(tasks, SEED))
    run("corruption", lambda: faults.corruption(tasks, SEED))
    run("reconstruction_scaling", scale.reconstruction_scaling)
    digests_file = ROOT / "bench" / ".work" / "unattended_digests.json"
    run("load", lambda: scale.load_test(tasks, s["unattended"].get("_digests")
                                        or json.loads(digests_file.read_text())))

    by_id = {t["task_id"]: t for t in tasks}
    traces = UI_DATA / "traces"
    traces.mkdir(parents=True, exist_ok=True)
    docs = []
    if not only or "traces" in only or not (traces / "index.json").exists():
        docs += record_intervention_traces(tasks)
    if "_trace" in s.get("kill_restart", {}):
        kr = s["kill_restart"]
        docs.append(trace_doc(
            "kill_restart", "Server killed with SIGKILL mid-session",
            "The server process was killed while this session was running and then started again. Each "
            "'recovered' marker is a restart: state was rebuilt from the log and the session continued. A step "
            "marked 'in flight' had started when the process died and left no result; it ran once more against "
            "the rebuilt workspace.", by_id[kr.pop("_trace_task")], kr.pop("_trace")))
    if "_trace" in s.get("corruption", {}):
        co = s["corruption"]
        docs.append(trace_doc(
            "corruption_repair", "One event record corrupted, then repaired",
            "After this session finished, one character of a stored event was changed directly in SQLite. "
            "Verification failed at that record, the session was quarantined, the log was truncated there and "
            "the session continued from the valid prefix.", by_id[co.pop("_trace_task")], co.pop("_trace")))
    for d in docs:
        (traces / f"{d['name']}.json").write_text(json.dumps(d, indent=1))
    if docs:
        index_path = traces / "index.json"
        index = {x["name"]: x for x in (json.loads(index_path.read_text()) if index_path.exists() else [])}
        for d in docs:
            index[d["name"]] = {"name": d["name"], "title": d["title"], "file": f"traces/{d['name']}.json",
                                "adapter": d["session"]["adapter"], "steps": len(d["steps"])}
        order = ["edit_after_the_fact", "reject_at_gate", "kill_restart", "corruption_repair"]
        index_path.write_text(json.dumps([index[k] for k in order if k in index], indent=1))

    unattended_digests = s.get("unattended", {}).get("_digests")
    public = json.loads(json.dumps(s))
    public.get("unattended", {}).pop("_digests", None)
    commit = subprocess.run(["git", "rev-parse", "--short", "HEAD"], cwd=ROOT, capture_output=True, text=True)
    doc = {
        "meta": {
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
            "model": SCRIPTED_LABEL,
            "model_note": "Agent steps come from scripted trajectories replayed by ScriptedClient. No language "
                          "model was called. Reviewer decisions are scripted too. Timings, recovery results and "
                          "execution counts are measurements of this code on this machine.",
            "dataset": manifest, "seed": SEED,
            "python": sys.version.split()[0], "platform": platform.platform(), "machine": platform.machine(),
            "sqlite_synchronous": "NORMAL (WAL)", "code_commit": commit.stdout.strip() or None,
            "scenario_seconds": timings,
        },
        "summary": summary_rows(public) if all(k in public for k in SCENARIOS) else [],
        "scenarios": public,
    }
    RESULTS.parent.mkdir(parents=True, exist_ok=True)
    RESULTS.write_text(json.dumps(doc, indent=1) + "\n")
    shutil.copyfile(RESULTS, UI_DATA / "results.json")
    if unattended_digests:  # kept beside the results so that --only load can run later
        s["unattended"]["_digests"] = unattended_digests
        (ROOT / "bench" / ".work" / "unattended_digests.json").write_text(json.dumps(unattended_digests))
    print(f"wrote {RESULTS.relative_to(ROOT)}")
    for row in doc["summary"]:
        print(f"- {row['metric']}\n    control plane: {row['control_plane']}\n    baseline:      {row['baseline']}")


if __name__ == "__main__":
    main()
