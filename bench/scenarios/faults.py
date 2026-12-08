"""Injected failures: crash points, kill -9 of the server process, corrupted event records."""

from __future__ import annotations

import hashlib
import json
import random
import sqlite3
import time
from typing import Any

import httpx

from agent_step_control.dataset import clean_trajectory
from agent_step_control.replay import fold
from agent_step_control.runner import QuarantinedError, Runtime, SessionManager, SimulatedCrash
from agent_step_control.store import EventStore
from bench.common import ADAPTER_NAMES, WORK, Server, audit_for, fresh_runtime, norm_steps, publishes, stats

POINTS = ("after_intent", "after_effect", "after_result")


def crash_points(tasks: list[dict[str, Any]], seed: int) -> dict[str, Any]:
    """Abort the runner at a chosen point of a random action step, then recover with a new manager."""
    rng = random.Random(f"{seed}:crash")
    out: dict[str, Any] = {}
    for point in POINTS:
        target: dict[str, int] = {}
        fired: set[str] = set()

        def hook(p: str, sid: str, index: int, point=point, target=target, fired=fired) -> None:
            if p == point and target.get(sid) == index and sid not in fired:
                fired.add(sid)
                raise SimulatedCrash

        rt = fresh_runtime(f"crash_{point}", crash_hook=hook)
        mgr = SessionManager(rt)
        r = {"sessions": 0, "crashes_injected": 0, "state_reconstructed_exactly": 0, "correct_final_repo": 0,
             "inflight_steps_rerun": 0, "completed_steps_reexecuted": 0, "extra_external_effects": 0,
             "external_publish_deduplicated": 0}
        for i, t in enumerate(tasks):
            clean = clean_trajectory(t)
            a = ADAPTER_NAMES[i % 2]
            actions = [j for j, s in enumerate(clean) if s["kind"] != "reasoning"]
            # Prefer a publish step now and then so that external effects are exercised.
            pubs = [j for j in actions if clean[j]["kind"] == "publish"]
            k = rng.choice(pubs) if pubs and rng.random() < 0.5 else rng.choice(actions)
            sid = mgr.create(t, a, llm={"kind": "scripted", "script": clean})
            target[sid] = k
            mgr.resume(sid, inline=True)
            r["sessions"] += 1
            r["crashes_injected"] += int(sid in fired)
            # Recovery: a manager with no memory of the session, as after a process restart.
            rt2 = Runtime.at(rt.data_dir)
            mgr2 = SessionManager(rt2)
            at_crash = mgr2.state(sid)
            # Independent reference: the same prefix of an uninterrupted run.
            ref = _reference(t, a, clean)
            n_results = sum(1 for s in at_crash.steps if s.result is not None)
            exact = (at_crash.digest == ref["digests"][n_results] and not at_crash.replay_mismatches
                     and norm_steps(at_crash) == ref["steps"][:len(at_crash.steps)])
            r["state_reconstructed_exactly"] += int(exact)
            mgr2.recover_all()
            mgr2.wait(sid, 30)
            st = mgr2.state(sid)
            r["correct_final_repo"] += int(st.status == "completed" and st.final["digest"] == t["expected_digest"])
            aud = [x["index"] for x in audit_for(rt2).get(sid, [])]
            extra = len(aud) - len(set(aud))
            inflight = sum(1 for s in st.steps if s.result and s.result.get("recovered_inflight")
                           and aud.count(s.index) == 2)
            r["inflight_steps_rerun"] += inflight
            r["completed_steps_reexecuted"] += extra - inflight
            r["extra_external_effects"] += len(rt2.ledger.rows(sid)) - publishes(clean)
            r["external_publish_deduplicated"] += sum(
                1 for s in st.steps if s.result and (s.result.get("meta") or {}).get("dedup"))
        out[point] = r
    return out


_REF: dict[str, dict[str, Any]] = {}


def _reference(task: dict[str, Any], adapter: str, script: list[dict[str, Any]]) -> dict[str, Any]:
    """Uninterrupted run of the same script: normalised steps and the repository digest after each result."""
    key = f"{task['task_id']}|{adapter}|{hashlib.sha256(json.dumps(script, sort_keys=True).encode()).hexdigest()}"
    if key not in _REF:
        rt = Runtime.at(WORK / "reference")
        mgr = SessionManager(rt)
        sid = mgr.create(task, adapter, llm={"kind": "scripted", "script": script})
        mgr.resume(sid, inline=True)
        events, _ = rt.store.load_verified(sid)
        st = fold(sid, events)
        digests = [fold(sid, events[:1]).digest] + [e.payload["digest"] for e in events if e.type == "tool_result"]
        _REF[key] = {"steps": norm_steps(st), "digests": digests, "executions": len(audit_for(rt).get(sid, [])),
                     "final": st.final["digest"]}
    return _REF[key]


def kill_restart(tasks: list[dict[str, Any]], seed: int, n_tasks: int = 40, kills: int = 3) -> dict[str, Any]:
    """SIGKILL the real server process while sessions are running, restart it, repeat."""
    rng = random.Random(f"{seed}:kill")
    chosen = [t for t in tasks if len(t["trajectory"]) >= 14][:n_tasks]
    data = WORK / "kill_restart"
    fresh_runtime("kill_restart")  # wipe
    server = Server(data)
    boot = [server.start()]
    ids: dict[str, tuple[dict[str, Any], str]] = {}
    rounds = []
    try:
        with httpx.Client(base_url=server.base, timeout=30) as c:
            for t in chosen:
                for a in ADAPTER_NAMES:
                    sid = c.post("/api/sessions", json={"task_id": t["task_id"], "adapter": a,
                                                        "step_delay_ms": 60}).json()["id"]
                    ids[sid] = (t, a)
        for _ in range(kills):
            time.sleep(rng.uniform(0.12, 0.3))
            server.kill()
            # With the server dead, rebuild every session from the database alone and compare with a reference.
            store = EventStore(data / "sessions.db")
            rd = {"sessions": len(ids), "running_at_kill": 0, "inflight_at_kill": 0, "reconstructed_exactly": 0,
                  "integrity_failures": 0}
            for sid, (t, a) in ids.items():
                events, issue = store.load_verified(sid)
                if issue:
                    rd["integrity_failures"] += 1
                    continue
                st = fold(sid, events)
                ref = _reference(t, a, t["trajectory"])
                n_results = sum(1 for s in st.steps if s.result is not None)
                rd["running_at_kill"] += int(st.status == "running")
                p = st.pending
                rd["inflight_at_kill"] += int(bool(p and p.exec_id))
                rd["reconstructed_exactly"] += int(
                    st.digest == ref["digests"][n_results] and not st.replay_mismatches
                    and norm_steps(st) == ref["steps"][:len(st.steps)])
            boot.append(server.start())
            rd["restart_to_healthy_ms"] = round(boot[-1] * 1e3, 1)
            rd["sessions_resumed_by_server"] = len(httpx.get(f"{server.base}/api/health").json()["recovered_at_start"])
            rounds.append(rd)
        deadline = time.time() + 120
        with httpx.Client(base_url=server.base, timeout=30) as c:
            while time.time() < deadline:
                if all(s["status"] == "completed" for s in c.get("/api/sessions").json()):
                    break
                time.sleep(0.1)
            trace_sid = max(ids, key=lambda s: sum(
                (e["type"] == "recovered") + 2 * bool(e["payload"].get("recovered_inflight"))
                for e in c.get(f"/api/sessions/{s}/events").json()))
            trace = c.get(f"/api/sessions/{trace_sid}/export").json()
    finally:
        server.stop()
    rt = Runtime.at(data)
    mgr = SessionManager(rt)
    aud = audit_for(rt)
    res = {"sessions": len(ids), "kills": kills, "completed": 0, "correct_final_repo": 0,
           "identical_to_uninterrupted_run": 0, "extra_executions": 0, "inflight_steps_rerun": 0,
           "completed_steps_reexecuted": 0, "extra_external_effects": 0, "recovered_events": 0}
    for sid, (t, a) in ids.items():
        st = mgr.state(sid)
        ref = _reference(t, a, t["trajectory"])
        res["completed"] += int(st.status == "completed")
        res["correct_final_repo"] += int(bool(st.final) and st.final["digest"] == ref["final"])
        res["identical_to_uninterrupted_run"] += int(norm_steps(st) == ref["steps"] and st.digest == ref["final"])
        extra = len(aud.get(sid, [])) - ref["executions"]
        inflight = sum(1 for s in st.steps if s.result and s.result.get("recovered_inflight")
                       and [x["index"] for x in aud.get(sid, [])].count(s.index) == 2)
        res["extra_executions"] += extra
        res["inflight_steps_rerun"] += inflight
        res["completed_steps_reexecuted"] += extra - inflight
        res["extra_external_effects"] += len(rt.ledger.rows(sid)) - publishes(t["trajectory"])
        events, _ = rt.store.load_verified(sid)
        res["recovered_events"] += sum(1 for e in events if e.type == "recovered")
    res["rounds"] = rounds
    res["reconstructed_exactly_total"] = sum(r["reconstructed_exactly"] for r in rounds)
    res["reconstruction_checks_total"] = sum(r["sessions"] for r in rounds)
    res["running_at_kill_total"] = sum(r["running_at_kill"] for r in rounds)
    res["restart_to_healthy_ms"] = stats([r["restart_to_healthy_ms"] for r in rounds], 1)
    res["note"] = ("Reference = an uninterrupted run of the same script. 'restart_to_healthy' includes Python "
                   "start-up and importing the application.")
    res["_trace"] = trace
    res["_trace_task"] = ids[trace_sid][0]["task_id"]
    return res


CORRUPTIONS = ("payload_value_changed", "payload_not_json", "row_deleted", "type_changed", "hash_overwritten")


def corruption(tasks: list[dict[str, Any]], seed: int) -> dict[str, Any]:
    """Finish a session, damage one event record directly in SQLite, then detect and repair."""
    rng = random.Random(f"{seed}:corrupt")
    rt = fresh_runtime("corruption")
    mgr = SessionManager(rt)
    res: dict[str, Any] = {"sessions": 0, "detected": 0, "detected_at_exact_record": 0,
                           "valid_prefix_reconstructed_exactly": 0, "unrecoverable_first_record": 0,
                           "repaired_and_completed_correct": 0, "extra_external_effects": 0,
                           "by_type": {c: {"n": 0, "detected": 0} for c in CORRUPTIONS}}
    lost, kept, detect_ms = [], [], []
    trace = None
    for i, t in enumerate(tasks):
        clean = clean_trajectory(t)
        a = ADAPTER_NAMES[i % 2]
        sid = mgr.create(t, a, llm={"kind": "scripted", "script": clean})
        mgr.resume(sid, inline=True)
        events, _ = rt.store.load_verified(sid)
        how = CORRUPTIONS[i % len(CORRUPTIONS)]
        victim = rng.choice(events)
        prefix_digest = fold(sid, events[:victim.seq - 1]).digest if victim.seq > 1 else None
        steps_before = len(fold(sid, events).steps)
        with sqlite3.connect(rt.store.db_path) as c:
            where = (sid, victim.seq)
            if how == "payload_value_changed":
                row = c.execute("SELECT payload FROM events WHERE session_id=? AND seq=?", where).fetchone()[0]
                pos = rng.randrange(len(row))
                flipped = row[:pos] + ("x" if row[pos] != "x" else "y") + row[pos + 1:]
                c.execute("UPDATE events SET payload=? WHERE session_id=? AND seq=?", (flipped, *where))
            elif how == "payload_not_json":
                c.execute("UPDATE events SET payload=substr(payload, 1, length(payload)/2) WHERE session_id=?"
                          " AND seq=?", where)
            elif how == "row_deleted":
                c.execute("DELETE FROM events WHERE session_id=? AND seq=?", where)
            elif how == "type_changed":
                c.execute("UPDATE events SET type='tool_result_x' WHERE session_id=? AND seq=?", where)
            else:
                c.execute("UPDATE events SET hash=? WHERE session_id=? AND seq=?", ("f" * 64, *where))
        res["sessions"] += 1
        res["by_type"][how]["n"] += 1
        t0 = time.perf_counter()
        try:
            mgr.state(sid)
            continue  # not detected
        except QuarantinedError as e:
            detect_ms.append((time.perf_counter() - t0) * 1e3)
            res["detected"] += 1
            res["by_type"][how]["detected"] += 1
            res["detected_at_exact_record"] += int(e.issue.seq == victim.seq)
        valid, _ = rt.store.load_verified(sid)
        if victim.seq == 1:
            out = mgr.repair(sid, resume=True, inline=True)
            res["unrecoverable_first_record"] += int(out["status"] == "unrecoverable")
            continue
        res["valid_prefix_reconstructed_exactly"] += int(fold(sid, valid).digest == prefix_digest)
        out = mgr.repair(sid, resume=True, inline=True)
        st = mgr.state(sid)
        ok = st.status == "completed" and st.final["digest"] == t["expected_digest"]
        res["repaired_and_completed_correct"] += int(ok)
        res["extra_external_effects"] += len(rt.ledger.rows(sid)) - publishes(clean)
        kept.append(float(out["steps_kept"]))
        lost.append(float(steps_before - out["steps_kept"]))
        if trace is None and ok and how == "payload_value_changed" and 4 <= out["steps_kept"] <= steps_before - 4:
            trace = (sid, t["task_id"])
    res["steps_kept_from_log"] = stats(kept, 2)
    res["steps_run_again_after_repair"] = stats(lost, 2)
    res["detection_ms"] = stats(detect_ms, 3)
    res["note"] = ("One record per session is damaged at a random position. Repair truncates the log at the damaged "
                   "record and the session continues from the valid prefix. If the first record (which holds the "
                   "initial repository) is damaged the session cannot be rebuilt.")
    if trace:
        from agent_step_control.api import export_session
        res["_trace"] = export_session(mgr, trace[0])
        res["_trace_task"] = trace[1]
    return res
