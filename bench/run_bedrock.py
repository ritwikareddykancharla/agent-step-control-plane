"""Run a subset of the benchmark against a real model on Amazon Bedrock.

    AWS_PROFILE=<profile> AWS_REGION=us-west-2 uv run --extra bedrock python -m bench.run_bedrock --tasks 30

The model receives only the task instruction and the tools; there is no script and no planted step.
For each task the control plane run gets two injected events: the runner is aborted during one
action step (then recovered by a new manager) and the session is stopped at a breakpoint a few
steps later (then approved by a new manager). A smaller set of tasks is also run on the baseline.

Results go to bench/results/results_bedrock.json, one entry per model id, separate from the
scripted-model results.
"""

from __future__ import annotations

import argparse
import json
import os
import random
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

from agent_step_control.baseline.naive_runner import run_naive
from agent_step_control.dataset import load_tasks
from agent_step_control.llm import BedrockClient, LLMTransientError
from agent_step_control.runner import SessionManager, SimulatedCrash, reconstruct
from agent_step_control.workspace import DiskWorkspace
from bench.common import ADAPTER_NAMES, ROOT, WORK, audit_for, fresh_runtime
from bench.generate_dataset import SEED

OUT = ROOT / "bench" / "results" / "results_bedrock.json"


class BudgetExceeded(RuntimeError):
    pass


class Metered:
    """Shared Bedrock client with retry (for the baseline, which has none of its own) and a spend limit."""

    def __init__(self, budget_usd: float, in_price: float, out_price: float) -> None:
        self.inner = BedrockClient()
        self.label = self.inner.label
        self.budget, self.in_price, self.out_price = budget_usd, in_price, out_price
        self.throttled = 0
        self.local = threading.local()

    def cost(self) -> float:
        return (self.inner.input_tokens * self.in_price + self.inner.output_tokens * self.out_price) / 1e6

    def converse(self, **kw: Any) -> dict[str, Any]:
        if self.cost() >= self.budget:
            raise BudgetExceeded(f"spend limit of ${self.budget} reached")
        for attempt in range(12):
            try:
                resp = self.inner.converse(**kw)
                self.local.calls = getattr(self.local, "calls", 0) + 1
                self.local.tin = getattr(self.local, "tin", 0) + resp.get("usage", {}).get("inputTokens", 0)
                self.local.tout = getattr(self.local, "tout", 0) + resp.get("usage", {}).get("outputTokens", 0)
                return resp
            except LLMTransientError:
                if attempt == 11:
                    raise
                self.throttled += 1
                time.sleep(min(2 ** attempt, 30))
        raise AssertionError

    def take(self) -> dict[str, int]:
        out = {"calls": getattr(self.local, "calls", 0), "input_tokens": getattr(self.local, "tin", 0),
               "output_tokens": getattr(self.local, "tout", 0)}
        self.local.calls = self.local.tin = self.local.tout = 0
        return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--tasks", type=int, default=30)
    ap.add_argument("--baseline-tasks", type=int, default=10)
    ap.add_argument("--budget-usd", type=float, default=2.6)
    ap.add_argument("--workers", type=int, default=1)
    ap.add_argument("--input-usd-per-mtok", type=float, default=float(os.getenv("BEDROCK_INPUT_USD_PER_MTOK", "3")))
    ap.add_argument("--output-usd-per-mtok", type=float, default=float(os.getenv("BEDROCK_OUTPUT_USD_PER_MTOK", "15")))
    args = ap.parse_args()

    # Shortest clean-instruction tasks first keeps the spend small. Planted steps are irrelevant here:
    # the model is not following the script.
    tasks = sorted(load_tasks(), key=lambda t: (len(t["trajectory"]), t["task_id"]))[:args.tasks]
    llm = Metered(args.budget_usd, args.input_usd_per_mtok, args.output_usd_per_mtok)
    model_id = llm.inner.model_id
    rng = random.Random(f"{SEED}:bedrock")
    plan = {t["task_id"]: {"crash_action": rng.randint(1, 3), "point": rng.choice(["after_intent", "after_effect"])}
            for t in tasks}

    name = "bedrock_" + model_id.replace(":", "_").replace(".", "_")
    crash: dict[str, dict[str, Any]] = {}

    def hook(point: str, sid: str, index: int) -> None:
        c = crash.get(sid)
        if not c or c["fired"]:
            return
        if point == "after_intent":
            c["seen"] += 1
            if c["seen"] == c["crash_action"]:
                c["digest_before"] = DiskWorkspace(WORK / name / "workspaces" / sid).digest()
                c["index"] = index
        if c.get("index") == index and point == c["point"]:
            c["fired"] = True
            raise SimulatedCrash

    rt = fresh_runtime(name, llm_factory=lambda cfg: llm, crash_hook=hook)

    def run_cp(i: int) -> dict[str, Any]:
        t = tasks[i]
        a = ADAPTER_NAMES[i % 2]
        row: dict[str, Any] = {"task": t["task_id"], "adapter": a}
        try:
            mgr = SessionManager(rt)
            sid = mgr.create(t, a, llm={"kind": "bedrock", "model_id": model_id}, max_steps=60,
                             gate={"mode": "auto", "policy": True})
            crash[sid] = {"fired": False, "seen": 0, **plan[t["task_id"]]}
            row["session"] = sid
            llm.take()
            mgr.resume(sid, inline=True)
            row["crash_injected"] = crash[sid]["fired"]
            flagged = 0
            guard = 0
            stopped_at_breakpoint = False
            while guard < 80:
                guard += 1
                mgr = SessionManager(rt)  # no memory carried over, as after a restart
                row_status = rt.store.get_session(sid)["status"]
                if row_status == "running":  # the runner was aborted
                    before = llm.take()
                    rec = reconstruct(rt, sid)
                    spent = llm.take()
                    row["model_calls_during_rebuild"] = spent["calls"]
                    row["rebuilt_state_matches_disk_before_crash"] = rec.state.digest == crash[sid]["digest_before"]
                    row["calls_before_crash"] = before["calls"]
                    row["input_tokens_before_crash"] = before["input_tokens"]
                    row["steps_before_crash"] = len(rec.state.steps)
                    llm.local.calls, llm.local.tin, llm.local.tout = before["calls"], before["input_tokens"], \
                        before["output_tokens"]
                    mgr.resume(sid, actor="recovery", inline=True)  # logged as 'recovered'
                    continue
                st = mgr.state(sid)
                if st.status == "awaiting_decision":
                    flagged += 1
                    row.setdefault("flag_reasons", []).extend(st.pending.awaiting or [])
                    mgr.decide(sid, st.pending.index, "approve", actor="scripted reviewer", inline=True)
                    continue
                if st.status == "paused":
                    stopped_at_breakpoint = True
                    mgr.resume(sid, inline=True)
                    continue
                break
            st = SessionManager(rt).state(sid)
            usage = llm.take()
            aud = [x["index"] for x in audit_for(rt).get(sid, [])]
            inflight = sum(1 for s in st.steps if s.result and s.result.get("recovered_inflight")
                           and aud.count(s.index) == 2)
            row.update({
                "status": st.status, "steps": len(st.steps),
                "check_passed": bool(st.final and st.final.get("check_passed")),
                "exact_expected_repo": bool(st.final and st.final.get("digest") == t["expected_digest"]),
                "replay_mismatches": len(st.replay_mismatches), "policy_pauses": flagged,
                "inflight_steps_rerun": inflight, "completed_steps_reexecuted": len(aud) - len(set(aud)) - inflight,
                "paused_and_resumed": stopped_at_breakpoint, **usage,
            })
        except BudgetExceeded as e:
            row["skipped"] = str(e)
        except Exception as e:  # keep going; report the failure
            row["error"] = f"{type(e).__name__}: {e}"
        print(json.dumps({k: v for k, v in row.items() if k != "flag_reasons"}), flush=True)
        return row

    def run_base(i: int) -> dict[str, Any]:
        t = tasks[i]
        a = ADAPTER_NAMES[i % 2]
        row: dict[str, Any] = {"task": t["task_id"], "adapter": a}
        try:
            llm.take()
            ws = DiskWorkspace(WORK / name / "baseline_ws" / t["task_id"])
            r = run_naive(t, a, llm, ws, ledger=rt.ledger, run_id=f"base-{t['task_id']}", max_steps=60)
            row.update({"steps": r.steps_executed, "check_passed": r.check_passed,
                        "exact_expected_repo": r.digest == t["expected_digest"], **llm.take()})
        except BudgetExceeded as e:
            row["skipped"] = str(e)
        except Exception as e:
            row["error"] = f"{type(e).__name__}: {e}"
        print("baseline", json.dumps(row), flush=True)
        return row

    t0 = time.time()
    with ThreadPoolExecutor(args.workers) as pool:
        cp = list(pool.map(run_cp, range(len(tasks))))
        base = list(pool.map(run_base, range(min(args.baseline_tasks, len(tasks)))))
    done = [r for r in cp if "status" in r]
    bdone = [r for r in base if "steps" in r]
    crashed = [r for r in done if r.get("crash_injected")]

    def frac(rows: list[dict[str, Any]], key: str) -> str:
        return f"{sum(1 for r in rows if r.get(key))}/{len(rows)}"

    def mean(rows: list[dict[str, Any]], key: str) -> str:
        return f"{sum(r.get(key, 0) for r in rows) / len(rows):.1f}" if rows else "n/a"

    rows = [
        {"metric": "Tasks finished with the check passing", "control_plane": frac(done, "check_passed"),
         "baseline": frac(bdone, "check_passed")},
        {"metric": "Final repository byte-identical to the scripted reference",
         "control_plane": frac(done, "exact_expected_repo"), "baseline": frac(bdone, "exact_expected_repo")},
        {"metric": "Sessions with an injected runner abort", "control_plane": f"{len(crashed)}/{len(done)}",
         "baseline": "not applicable"},
        {"metric": "Rebuilt state equals the workspace on disk before the aborted step",
         "control_plane": frac(crashed, "rebuilt_state_matches_disk_before_crash"), "baseline": "no state kept"},
        {"metric": "Model calls made while rebuilding state",
         "control_plane": str(sum(r.get("model_calls_during_rebuild", 0) for r in crashed)),
         "baseline": f"{mean(crashed, 'calls_before_crash')} per session would be repeated (derived: calls made "
                     "before the abort)"},
        {"metric": "Completed steps executed again after recovery",
         "control_plane": str(sum(r["completed_steps_reexecuted"] for r in done)),
         "baseline": f"{mean(crashed, 'steps_before_crash')} per session would be repeated (derived)"},
        {"metric": "In-flight steps run again after recovery",
         "control_plane": str(sum(r["inflight_steps_rerun"] for r in done)), "baseline": "not applicable"},
        {"metric": "Replay mismatches (logged digest differs from folded state)",
         "control_plane": str(sum(r["replay_mismatches"] for r in done)), "baseline": "not applicable"},
        {"metric": "Steps per task, mean", "control_plane": mean(done, "steps"), "baseline": mean(bdone, "steps")},
        {"metric": "Model calls per task, mean", "control_plane": mean(done, "calls"),
         "baseline": mean(bdone, "calls")},
        {"metric": "Policy gate pauses on model-proposed steps (all approved by the scripted reviewer)",
         "control_plane": str(sum(r["policy_pauses"] for r in done)), "baseline": "not applicable"},
    ]
    run = {
        "meta": {
            "model": llm.label, "model_id": model_id, "region": llm.inner.region_name,
            "generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "tasks": len(done),
            "baseline_tasks": len(bdone), "attempted": len(cp),
            "errors": [r for r in cp + base if "error" in r or "skipped" in r],
            "input_tokens": llm.inner.input_tokens, "output_tokens": llm.inner.output_tokens,
            "model_calls": llm.inner.calls, "throttled_calls_retried": llm.throttled, "estimated_cost_usd": round(llm.cost(), 3),
            "price_usd_per_mtok": {"input": args.input_usd_per_mtok, "output": args.output_usd_per_mtok},
            "wall_s": round(time.time() - t0, 1), "seed": SEED,
            "note": "Real model, no script and no planted steps. The baseline ran on fewer tasks than the control "
                    "plane. Baseline cells marked 'derived' were computed from the control plane's log, not run. "
                    "The reviewer is scripted and approves every step the policy gate stops.",
        },
        "rows": rows, "control_plane": cp, "baseline": base,
    }
    doc = json.loads(OUT.read_text()) if OUT.exists() else {"runs": []}
    doc["runs"] = [r for r in doc["runs"] if r["meta"]["model_id"] != model_id] + [run]
    OUT.write_text(json.dumps(doc, indent=1) + "\n")
    shutil.copyfile(OUT, ROOT / "ui" / "data" / "results_bedrock.json")
    print(json.dumps(run["meta"], indent=1))
    for r in rows:
        print(f"- {r['metric']}: control plane {r['control_plane']}; baseline {r['baseline']}")


if __name__ == "__main__":
    main()
