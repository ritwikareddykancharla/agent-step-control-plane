"""State reconstruction time by session length, and a concurrent load test over HTTP and SSE."""

from __future__ import annotations

import json
import statistics
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any

import httpx

from agent_step_control.runner import SessionManager, reconstruct
from bench.common import ADAPTER_NAMES, WORK, Server, fresh_runtime, pct, stats
from bench.generate_dataset import make_long_task

LENGTHS = (10, 50, 100, 500, 1000, 2500, 5000)


def reconstruction_scaling(repeats: int = 7) -> dict[str, Any]:
    rt = fresh_runtime("scaling")
    mgr = SessionManager(rt)
    rows = []
    for n in LENGTHS:
        task = make_long_task(n)
        for a in ADAPTER_NAMES:
            sid = mgr.create(task, a, max_steps=n + 10)
            t0 = time.perf_counter()
            mgr.resume(sid, inline=True)
            run_s = time.perf_counter() - t0
            st = mgr.state(sid)
            assert st.status == "completed" and st.final["digest"] == task["expected_digest"]
            samples = [reconstruct(rt, sid).timings for _ in range(repeats)]
            med = {k: round(statistics.median(s[k] for s in samples), 3)
                   for k in ("load_verify_ms", "fold_ms", "materialize_ms", "adapter_restore_ms", "total_ms")}
            rows.append({"steps": len(st.steps), "events": st.event_count, "adapter": a, **med,
                         "us_per_event": round(med["total_ms"] * 1e3 / st.event_count, 1),
                         "original_run_ms": round(run_s * 1e3, 1)})
    return {"repeats": repeats, "rows": rows,
            "note": "Median of repeated reconstructions of a finished session: verify the hash chain, fold the "
                    "events, write the workspace to disk, restore the agent backend. No tool runs."}


def load_test(tasks: list[dict[str, Any]], unattended_digests: dict[str, str], sessions: int = 120,
              creators: int = 16) -> dict[str, Any]:
    fresh_runtime("load")
    server = Server(WORK / "load")
    server.start()
    lags: list[float] = []
    create_ms: list[float] = []
    results: list[tuple[str, str, int, bool]] = []
    lock = threading.Lock()

    def one(i: int) -> None:
        t = tasks[i % len(tasks)]
        a = ADAPTER_NAMES[i % 2]
        with httpx.Client(base_url=server.base, timeout=60) as c:
            t0 = time.perf_counter()
            sid = c.post("/api/sessions", json={"task_id": t["task_id"], "adapter": a}).json()["id"]
            dt = (time.perf_counter() - t0) * 1e3
            n, mine, last = 0, [], None
            in_order = True
            with c.stream("GET", f"/api/sessions/{sid}/stream", params={"close_when_idle": True}) as r:
                for line in r.iter_lines():
                    if line.startswith("data: ") and '"seq"' in line:
                        e = json.loads(line[6:])
                        mine.append((time.time() - e["created_at"]) * 1e3)
                        in_order &= e["seq"] == n + 1
                        n += 1
                        last = e
            ok = bool(last and last["type"] == "completed"
                      and last["payload"]["digest"] == unattended_digests[f"{t['task_id']}|{a}"])
            with lock:
                create_ms.append(dt)
                lags.extend(mine)
                results.append((sid, a, n, ok and in_order))

    t0 = time.perf_counter()
    try:
        with ThreadPoolExecutor(creators) as pool:
            list(pool.map(one, range(sessions)))
        wall = time.perf_counter() - t0
        with httpx.Client(base_url=server.base, timeout=60) as c:
            steps = sum(c.get(f"/api/sessions/{sid}").json()["steps"] for sid, *_ in results)
    finally:
        server.stop()
    events = sum(r[2] for r in results)
    return {"sessions": sessions, "concurrent_clients": creators, "wall_s": round(wall, 2),
            "sessions_completed_with_expected_repo_and_ordered_stream": sum(1 for r in results if r[3]),
            "events_streamed": events, "steps": steps, "steps_per_s": round(steps / wall, 1),
            "events_per_s": round(events / wall, 1), "create_session_ms": stats(create_ms, 2),
            "sse_delivery_lag_ms": {"p50": round(pct(lags, 50), 1), "p95": round(pct(lags, 95), 1),
                                    "p99": round(pct(lags, 99), 1), "max": round(max(lags), 1)},
            "note": "Each client creates a session and reads its whole SSE stream. Tasks run as scripted with no "
                    "delay between steps. The stream polls SQLite every 50 ms, which bounds the delivery lag."}
