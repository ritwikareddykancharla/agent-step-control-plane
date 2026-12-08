"""Session runner and manager.

A runner is short-lived: it rebuilds everything from the log, runs until the
session pauses, waits for a decision, finishes or fails, then exits. Resuming
after a pause, after an intervention and after a server restart is the same
code path: start a new runner.

Write order for an action step:
    step proposed -> decision -> exec_started -> (tool runs) -> tool_result
If the process dies after ``exec_started`` and before ``tool_result``, the next
runner rebuilds the workspace from logged results only (discarding the
unlogged effect) and runs that one step again. External effects of that step
are deduplicated by an idempotency key.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .adapters import ADAPTERS, AgentAdapter, Step, StepOutcome, make_adapter
from .llm import SCRIPTED_LABEL, BedrockClient, LLMClient, LLMTransientError, ScriptedClient
from .policy import pre_execution_flags
from .replay import TERMINAL, SessionState, StepView, fold
from .store import EventStore, FencedError, IntegrityIssue
from .tools import AuditLog, ExternalLedger, ToolExecutor, run_check, validate_action
from .workspace import DiskWorkspace


class SimulatedCrash(BaseException):
    """Raised by a fault-injection hook to abort a runner as if the process had died."""


class ConflictError(RuntimeError):
    pass


class QuarantinedError(RuntimeError):
    def __init__(self, issue: IntegrityIssue) -> None:
        super().__init__(f"event log failed verification at seq {issue.seq}: {issue.reason}")
        self.issue = issue


def default_llm_factory(config: dict[str, Any]) -> LLMClient:
    spec = config["llm"]
    if spec["kind"] == "scripted":
        return ScriptedClient(spec["script"], seed=spec.get("seed", 0), error_rate=spec.get("error_rate", 0.0))
    if spec["kind"] == "bedrock":
        return BedrockClient(model_id=spec.get("model_id"))
    raise ValueError(f"unknown llm kind: {spec['kind']}")


@dataclass
class Runtime:
    store: EventStore
    data_dir: Path
    ledger: ExternalLedger
    audit: AuditLog
    llm_factory: Callable[[dict[str, Any]], LLMClient] = default_llm_factory
    crash_hook: Callable[[str, str, int], None] | None = None

    @classmethod
    def at(cls, data_dir: Path | str, **kw: Any) -> Runtime:
        d = Path(data_dir)
        d.mkdir(parents=True, exist_ok=True)
        return cls(EventStore(d / "sessions.db"), d, ExternalLedger(d / "external_ledger.db"),
                   AuditLog(d / "exec_audit.jsonl"), **kw)


MAX_LLM_ATTEMPTS = 5


@dataclass
class Reconstruction:
    state: SessionState | None
    issue: IntegrityIssue | None = None
    ws: DiskWorkspace | None = None
    adapter: AgentAdapter | None = None
    timings: dict[str, float] | None = None


def reconstruct(rt: Runtime, session_id: str, *, only_if_running: bool = False) -> Reconstruction:
    """Rebuild a session from its log: verify, fold, write the workspace, restore the agent backend.

    No tool is executed and the model is not called.
    """
    t0 = time.perf_counter()
    events, issue = rt.store.load_verified(session_id)
    if issue:
        return Reconstruction(None, issue)
    t1 = time.perf_counter()
    st = fold(session_id, events)
    t2 = time.perf_counter()
    timings = {"load_verify_ms": (t1 - t0) * 1e3, "fold_ms": (t2 - t1) * 1e3, "events": len(events),
               "steps": len(st.steps)}
    if only_if_running and st.status != "running":
        return Reconstruction(st, timings=timings)
    ws = DiskWorkspace(rt.data_dir / "workspaces" / session_id)
    ws.materialize(st.files)
    t3 = time.perf_counter()
    adapter = make_adapter(st.config["adapter"], rt.llm_factory(st.config), st.config["instruction"])
    adapter.restore(st.history())
    t4 = time.perf_counter()
    timings.update({"materialize_ms": (t3 - t2) * 1e3, "adapter_restore_ms": (t4 - t3) * 1e3,
                    "total_ms": (t4 - t0) * 1e3})
    return Reconstruction(st, None, ws, adapter, timings)


class SessionRunner:
    def __init__(self, rt: Runtime, session_id: str) -> None:
        self.rt = rt
        self.sid = session_id
        self.timings: dict[str, float] | None = {}

    def _append(self, type_: str, payload: dict[str, Any], status: str | None = None):
        return self.rt.store.append(self.sid, type_, payload, status=status, runner_token=self.token)

    def _hook(self, point: str, index: int) -> None:
        if self.rt.crash_hook:
            self.rt.crash_hook(point, self.sid, index)

    def run(self) -> str:
        store, sid = self.rt.store, self.sid
        self.token = uuid.uuid4().hex
        store.acquire_runner(sid, self.token)
        rec = reconstruct(self.rt, sid, only_if_running=True)
        if rec.issue:
            store.set_status(sid, "quarantined")
            return "quarantined"
        st = rec.state
        self.timings = rec.timings
        if rec.adapter is None:
            return st.status
        cfg = st.config
        self.cfg = cfg
        self.ws, self.adapter = rec.ws, rec.adapter
        self.executor = ToolExecutor(self.ws, session_id=sid, check_spec=cfg["check"], ledger=self.rt.ledger,
                                     audit=self.rt.audit)
        self.read_paths = set(st.read_paths)
        self.gate = cfg.get("gate") or {"mode": "auto"}
        delay = cfg.get("step_delay_ms", 0) / 1000.0
        try:
            pending = st.pending
            if pending is not None and not self._process_action(pending):
                return self._status()
            index = len(st.steps)
            while True:
                if store.pause_flag(sid):
                    return self._pause("pause requested")
                if index >= cfg.get("max_steps", 400):
                    self._append("failed", {"reason": "step limit reached"}, status="failed")
                    return "failed"
                step = self._next_step()
                if step is None:
                    check = run_check(self.ws, cfg["check"])
                    self._append("completed", {"digest": self.ws.digest(), "check_passed": check.exit_code == 0,
                                                    "check_output": check.output, "steps": index},
                                 status="completed")
                    return "completed"
                ev = self._append(step.kind, {"index": index, "payload": step.payload,
                                                   "call_id": step.call_id, "native": step.native})
                if step.kind != "reasoning":
                    view = StepView(index, step.kind, step.payload, step.call_id, step.native, ev.seq)
                    if not self._process_action(view):
                        return self._status()
                index += 1
                if delay:
                    time.sleep(delay)
        except _AgentFailed as e:
            self._append("failed", {"reason": str(e)}, status="failed")
            return "failed"

    def _status(self) -> str:
        row = self.rt.store.get_session(self.sid)
        return row["status"] if row else "unknown"

    def _pause(self, reason: str) -> str:
        self.rt.store.set_pause_flag(self.sid, False)
        self._append("paused", {"reason": reason}, status="paused")
        return "paused"

    def _next_step(self) -> Step | None:
        for attempt in range(1, MAX_LLM_ATTEMPTS + 1):
            try:
                return self.adapter.next_step()
            except LLMTransientError as e:
                self._append("agent_error", {"message": str(e), "attempt": attempt})
                time.sleep(min(0.002 * 2 ** attempt, 2.0) if self.cfg["llm"]["kind"] == "scripted"
                           else min(2 ** attempt, 20))
            except Exception as e:  # non-retryable backend failure
                raise _AgentFailed(f"agent backend error: {type(e).__name__}: {e}") from e
        raise _AgentFailed(f"agent backend failed {MAX_LLM_ATTEMPTS} times in a row")

    def _gate_reasons(self, s: StepView) -> list[str]:
        mode = self.gate.get("mode", "auto")
        reasons: list[str] = []
        if mode == "review_all":
            reasons.append("review of every action is required")
        if s.index in (self.gate.get("breakpoints") or []):
            reasons.append("breakpoint")
        if self.gate.get("policy"):
            try:
                payload = validate_action(s.kind, s.payload)
                reasons += pre_execution_flags(s.kind, payload, self.read_paths, set(self.ws.list_files()))
            except ValueError:
                reasons.append("step payload is invalid")
        return reasons

    def _process_action(self, s: StepView) -> bool:
        """Decide, execute and log one action step. Returns False when the runner must stop."""
        store, sid = self.rt.store, self.sid
        decision = s.decision
        if decision is None:
            if store.pause_flag(sid):
                self._pause(f"pause requested before step {s.index} ran")
                return False
            reasons = self._gate_reasons(s)
            if reasons:
                self._append("awaiting_decision", {"index": s.index, "reasons": reasons},
                             status="awaiting_decision")
                return False
            decision = {"index": s.index, "decision": "approve", "actor": "auto"}
            self._append("decision", decision)
        edited = decision.get("edited") if decision["decision"] == "edit" else None
        effective = edited if edited is not None else s.payload
        if decision["decision"] == "reject":
            note = decision.get("note") or ""
            result: dict[str, Any] = {"index": s.index, "rejected": True, "output": note, "exit_code": None,
                                      "delta": {}, "digest": self.ws.digest()}
        else:
            try:
                effective = validate_action(s.kind, effective)
            except ValueError as e:
                result = {"index": s.index, "output": f"invalid step, not executed: {e}", "exit_code": 2,
                          "delta": {}, "digest": self.ws.digest(), "invalid": True}
            else:
                exec_id = uuid.uuid4().hex[:12]
                self._append("exec_started", {"index": s.index, "exec_id": exec_id})
                self._hook("after_intent", s.index)
                res = self.executor.execute(s.kind, effective, index=s.index, exec_id=exec_id)
                self._hook("after_effect", s.index)
                result = {"index": s.index, "exec_id": exec_id, "output": res.output,
                          "exit_code": res.exit_code, "delta": res.delta, "digest": self.ws.digest()}
                if res.meta:
                    result["meta"] = res.meta
                if s.exec_id is not None:
                    result["recovered_inflight"] = True  # an earlier attempt started and left no result
        self._append("tool_result", result)
        self._hook("after_result", s.index)
        if s.kind == "tool_call" and effective.get("tool") == "read_file" and result.get("exit_code") == 0:
            self.read_paths.add(effective["args"]["path"])
        outcome = StepOutcome(result["output"], result["exit_code"], rejected=bool(result.get("rejected")),
                              edited_payload=edited)
        self.adapter.submit_outcome(Step(s.kind, s.payload, s.call_id, s.native), outcome)
        return True


class _AgentFailed(RuntimeError):
    pass


class SessionManager:
    def __init__(self, rt: Runtime) -> None:
        self.rt = rt
        self._threads: dict[str, threading.Thread] = {}
        self._lock = threading.Lock()
        self.last_timings: dict[str, dict[str, float]] = {}

    # -- creation ---------------------------------------------------------
    def create(self, task: dict[str, Any], adapter: str, *, gate: dict[str, Any] | None = None,
               step_delay_ms: int = 0, llm: dict[str, Any] | None = None, session_id: str | None = None,
               max_steps: int = 400) -> str:
        if adapter not in ADAPTERS:
            raise KeyError(f"unknown adapter {adapter!r}")
        sid = session_id or f"s_{uuid.uuid4().hex[:12]}"
        llm = llm or {"kind": "scripted", "script": task["trajectory"], "seed": task.get("seed", 0)}
        label = SCRIPTED_LABEL if llm["kind"] == "scripted" else f"Amazon Bedrock Converse: {llm.get('model_id')}"
        self.rt.store.create_session(sid, task["task_id"], adapter)
        self.rt.store.append(sid, "session_created", {
            "task_id": task["task_id"], "adapter": adapter, "instruction": task["instruction"],
            "files": task["repo"], "check": task["check"], "gate": gate or {"mode": "auto"},
            "step_delay_ms": step_delay_ms, "llm": llm, "model_label": label, "max_steps": max_steps,
        }, status="created")
        return sid

    # -- reading ----------------------------------------------------------
    def state(self, session_id: str) -> SessionState:
        events, issue = self.rt.store.load_verified(session_id)
        if issue:
            self.rt.store.set_status(session_id, "quarantined")
            raise QuarantinedError(issue)
        return fold(session_id, events)

    def is_active(self, session_id: str) -> bool:
        t = self._threads.get(session_id)
        return bool(t and t.is_alive())

    # -- running ----------------------------------------------------------
    def _run(self, session_id: str) -> None:
        runner = SessionRunner(self.rt, session_id)
        try:
            runner.run()
        except (SimulatedCrash, FencedError):
            pass  # FencedError: a newer runner owns the session; this one stops without writing
        finally:
            self.last_timings[session_id] = runner.timings

    def start(self, session_id: str, inline: bool = False) -> None:
        with self._lock:
            if self.is_active(session_id):
                return
            if inline:
                self._threads.pop(session_id, None)
            else:
                t = threading.Thread(target=self._run, args=(session_id,), daemon=True, name=f"run-{session_id}")
                self._threads[session_id] = t
                t.start()
                return
        self._run(session_id)

    def wait(self, session_id: str, timeout: float = 30.0) -> bool:
        t = self._threads.get(session_id)
        if t:
            t.join(timeout)
            return not t.is_alive()
        return True

    def resume(self, session_id: str, actor: str = "reviewer", inline: bool = False) -> str:
        if self.is_active(session_id):
            raise ConflictError("session is already running")
        st = self.state(session_id)
        if st.status in TERMINAL:
            raise ConflictError(f"session is {st.status}; intervene on a step to rewind it first")
        if st.status == "awaiting_decision":
            raise ConflictError(f"step {st.pending.index if st.pending else '?'} is waiting for a decision")
        self.rt.store.set_pause_flag(session_id, False)
        kind = "recovered" if st.status == "running" else "resumed"
        self.rt.store.append(session_id, kind, {"actor": actor, "from_status": st.status}, status="running")
        self.start(session_id, inline=inline)
        return "running"

    def pause(self, session_id: str, actor: str = "reviewer") -> str:
        st = self.state(session_id)
        if st.status == "running":
            self.rt.store.set_pause_flag(session_id, True)
            self.rt.store.append(session_id, "pause_requested", {"actor": actor})
            if not self.is_active(session_id):  # nothing will consume the flag
                self.rt.store.set_pause_flag(session_id, False)
                self.rt.store.append(session_id, "paused", {"reason": "paused while no runner was active"},
                                     status="paused")
                return "paused"
            return "pause_requested"
        if st.status == "awaiting_decision":
            self.rt.store.append(session_id, "paused", {"reason": "paused while waiting for a decision"},
                                 status="paused")
            return "paused"
        raise ConflictError(f"cannot pause a session that is {st.status}")

    def decide(self, session_id: str, index: int, decision: str, *, edited: dict[str, Any] | None = None,
               note: str = "", actor: str = "reviewer", resume: bool = False, inline: bool = False
               ) -> dict[str, Any]:
        if decision not in ("approve", "edit", "reject"):
            raise ValueError("decision must be approve, edit or reject")
        if self.is_active(session_id):
            raise ConflictError("session is running; pause it before intervening")
        st = self.state(session_id)
        if st.status == "running":
            raise ConflictError("session is marked running; pause or resume it first")
        if st.status == "created":
            raise ConflictError("session has not started")
        if not 0 <= index < len(st.steps):
            raise LookupError(f"no step {index}")
        step = st.steps[index]
        if not step.is_action:
            raise ValueError("reasoning steps have no effect to approve, edit or reject")
        if decision == "edit":
            if edited is None:
                raise ValueError("an edit requires the edited payload")
            edited = validate_action(step.kind, edited)
        payload = {"index": index, "decision": decision, "actor": actor, "note": note, "original": step.payload,
                   "edited": edited if decision == "edit" else None}
        store = self.rt.store
        was_awaiting = st.status == "awaiting_decision"
        rewound = False
        if step is st.pending and step.decision is None:
            store.append(session_id, "decision", payload, status="running" if was_awaiting else None)
        else:
            dropped = len(st.steps) - 1 - index
            store.append(session_id, "rewind", {"to_seq": step.seq, "to_index": index, "reason": note,
                                                "actor": actor, "superseded_steps": dropped}, status="paused")
            store.append(session_id, "decision", payload)
            was_awaiting, rewound = False, True
        if was_awaiting:
            self.start(session_id, inline=inline)
        elif resume:
            self.resume(session_id, actor=actor, inline=inline)
        return {"index": index, "decision": decision, "rewound": rewound}

    def repair(self, session_id: str, resume: bool = False, inline: bool = False) -> dict[str, Any]:
        """Truncate a log at its first invalid event; the session can then continue from the valid prefix."""
        if self.is_active(session_id):
            raise ConflictError("session is running")
        store = self.rt.store
        events, issue = store.load_verified(session_id)
        if issue is None:
            raise ConflictError("log verifies; nothing to repair")
        if not events:
            store.set_status(session_id, "unrecoverable")
            return {"status": "unrecoverable", "removed": 0, "from_seq": issue.seq, "reason": issue.reason}
        removed = store.truncate_from(session_id, issue.seq)
        store.append(session_id, "repaired", {"removed_from_seq": issue.seq, "removed": removed,
                                              "reason": issue.reason, "strategy": "truncate"})
        st = self.state(session_id)
        store.set_status(session_id, st.status)
        if resume and st.status in ("created", "running", "paused"):
            self.resume(session_id, actor="repair", inline=inline)
        return {"status": st.status, "removed": removed, "from_seq": issue.seq, "reason": issue.reason,
                "steps_kept": len(st.steps)}

    def recover_all(self) -> list[str]:
        """Called at server start: continue every session that was running when the process stopped."""
        recovered = []
        for row in self.rt.store.list_sessions(status="running"):
            sid = row["id"]
            if self.is_active(sid):
                continue
            _, issue = self.rt.store.load_verified(sid)
            if issue:
                self.rt.store.set_status(sid, "quarantined")
                continue
            self.rt.store.append(sid, "recovered", {"actor": "server_start", "from_status": "running"},
                                 status="running")
            self.start(sid)
            recovered.append(sid)
        return recovered
