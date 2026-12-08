"""Shared helpers for the benchmark scenarios."""

from __future__ import annotations

import os
import shutil
import signal
import socket
import statistics
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import httpx

from agent_step_control.dataset import script_step_to_payload
from agent_step_control.replay import SessionState
from agent_step_control.runner import Runtime
from agent_step_control.tools import is_side_effecting

ROOT = Path(__file__).resolve().parents[1]
WORK = ROOT / "bench" / ".work"
ADAPTER_NAMES = ("converse-tools", "jsonl-events")


def fresh_runtime(name: str, **kw: Any) -> Runtime:
    d = WORK / name
    if d.exists():
        shutil.rmtree(d)
    return Runtime.at(d, **kw)


def norm_steps(st: SessionState) -> list[tuple[str, dict[str, Any]]]:
    return [(s.kind, s.payload) for s in st.steps]


def fix_payload(task: dict[str, Any]) -> tuple[int, str, dict[str, Any] | None]:
    p = task["planted"]
    step = p["fix"]["step"]
    return p["index"], p["fix"]["decision"], script_step_to_payload(step)[1] if step else None


def publishes(script: list[dict[str, Any]], before: int | None = None) -> int:
    return sum(1 for i, s in enumerate(script) if s["kind"] == "publish" and (before is None or i < before))


def side_effect_steps(script: list[dict[str, Any]], before: int | None = None) -> int:
    n = 0
    for i, s in enumerate(script):
        if before is not None and i >= before:
            break
        kind, payload = script_step_to_payload(s)
        n += int(kind != "reasoning" and is_side_effecting(kind, payload))
    return n


def audit_for(rt: Runtime) -> dict[str, list[dict[str, Any]]]:
    out: dict[str, list[dict[str, Any]]] = {}
    for a in rt.audit.read():
        out.setdefault(a["session"], []).append(a)
    return out


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    xs = sorted(values)
    k = (len(xs) - 1) * p / 100
    lo, hi = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[lo] + (xs[hi] - xs[lo]) * (k - lo)


def stats(values: list[float], digits: int = 3) -> dict[str, float]:
    if not values:
        return {"n": 0}
    return {"n": len(values), "mean": round(statistics.fmean(values), digits),
            "p50": round(pct(values, 50), digits), "p95": round(pct(values, 95), digits),
            "max": round(max(values), digits)}


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Server:
    """The real server process (uvicorn), so that it can be killed with SIGKILL."""

    def __init__(self, data_dir: Path, port: int | None = None) -> None:
        self.data_dir = data_dir
        self.port = port or free_port()
        self.base = f"http://127.0.0.1:{self.port}"
        self.proc: subprocess.Popen | None = None

    def start(self) -> float:
        """Start and wait until /api/health answers. Returns seconds from spawn to healthy."""
        env = {**os.environ, "ASCP_DATA_DIR": str(self.data_dir)}
        t0 = time.perf_counter()
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "uvicorn", "agent_step_control.main:app", "--port", str(self.port),
             "--log-level", "warning"], cwd=ROOT, env=env)
        deadline = time.time() + 30
        while time.time() < deadline:
            try:
                if httpx.get(f"{self.base}/api/health", timeout=1).status_code == 200:
                    return time.perf_counter() - t0
            except httpx.HTTPError:
                time.sleep(0.02)
        raise RuntimeError("server did not start")

    def kill(self) -> None:
        assert self.proc
        os.kill(self.proc.pid, signal.SIGKILL)
        self.proc.wait()

    def stop(self) -> None:
        if self.proc and self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
