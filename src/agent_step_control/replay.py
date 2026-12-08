"""Fold an event log into session state.

The log is the only source of truth. Workspace content is the initial repository
plus the file deltas of logged tool results, in order. Nothing is executed during
a fold, so reconstructing a session never repeats a side effect.

A ``rewind`` event (written when a reviewer intervenes on a step that already
ran) removes everything after that step's proposal from the *effective* history.
The raw log keeps the superseded events.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from .adapters import HistoryEntry, Step, StepOutcome
from .store import Event
from .workspace import apply_delta, digest_files

STEP_TYPES = ("reasoning", "file_diff", "tool_call")
TERMINAL = ("completed", "failed")


@dataclass
class StepView:
    index: int
    kind: str
    payload: dict[str, Any]
    call_id: str | None
    native: Any
    seq: int
    decision: dict[str, Any] | None = None
    decision_seq: int | None = None
    exec_id: str | None = None
    result: dict[str, Any] | None = None
    result_seq: int | None = None
    awaiting: list[str] | None = None
    prior: list[dict[str, Any]] = field(default_factory=list)  # attempts superseded by a rewind

    @property
    def is_action(self) -> bool:
        return self.kind != "reasoning"

    @property
    def effective_payload(self) -> dict[str, Any]:
        if self.decision and self.decision.get("decision") == "edit":
            return self.decision["edited"]
        return self.payload

    def to_dict(self, include_native: bool = True, include_delta: bool = True) -> dict[str, Any]:
        result = self.result
        if result and not include_delta:
            result = {k: v for k, v in result.items() if k != "delta"}
            result["files_changed"] = sorted(self.result.get("delta", {})) if self.result else []
        d = {"index": self.index, "kind": self.kind, "payload": self.payload, "seq": self.seq,
             "decision": self.decision, "decision_seq": self.decision_seq, "result": result,
             "result_seq": self.result_seq, "awaiting": self.awaiting, "prior": self.prior,
             "call_id": self.call_id}
        if include_native:
            d["native"] = self.native
        return d


@dataclass
class SessionState:
    session_id: str
    status: str = "created"
    config: dict[str, Any] = field(default_factory=dict)
    files: dict[str, str] = field(default_factory=dict)
    steps: list[StepView] = field(default_factory=list)
    digest: str = ""
    last_seq: int = 0
    rewinds: list[dict[str, Any]] = field(default_factory=list)
    replay_mismatches: list[int] = field(default_factory=list)
    final: dict[str, Any] | None = None
    read_paths: set[str] = field(default_factory=set)
    event_count: int = 0

    @property
    def pending(self) -> StepView | None:
        """The action step that has been proposed but has no result yet, if any."""
        if self.steps and self.steps[-1].is_action and self.steps[-1].result is None:
            return self.steps[-1]
        return None

    def history(self) -> list[HistoryEntry]:
        out = []
        for s in self.steps:
            outcome = None
            if s.result is not None:
                edited = s.effective_payload if (s.decision or {}).get("decision") == "edit" else None
                outcome = StepOutcome(s.result["output"], s.result["exit_code"],
                                      rejected=bool(s.result.get("rejected")), edited_payload=edited)
            out.append(HistoryEntry(Step(s.kind, s.payload, s.call_id, s.native), outcome))
        return out

    def summary(self) -> dict[str, Any]:
        p = self.pending
        return {
            "id": self.session_id, "status": self.status, "task_id": self.config.get("task_id"),
            "adapter": self.config.get("adapter"), "gate": self.config.get("gate"),
            "model": self.config.get("model_label"), "steps": len(self.steps), "events": self.event_count,
            "last_seq": self.last_seq, "digest": self.digest,
            "instruction": self.config.get("instruction"), "pending_step": p.index if p else None,
            "rewinds": self.rewinds, "final": self.final, "replay_mismatches": self.replay_mismatches,
        }


def effective_events(events: list[Event]) -> list[Event]:
    out: list[Event] = []
    for e in events:
        if e.type == "rewind":
            cut = e.payload["to_seq"]
            while out and out[-1].seq > cut:
                out.pop()
        out.append(e)
    return out


def fold(session_id: str, events: list[Event]) -> SessionState:
    st = SessionState(session_id, event_count=len(events))
    # Attempts dropped by rewinds, keyed by step index, so the UI can show original vs replacement.
    dropped: dict[int, list[dict[str, Any]]] = {}
    raw_steps: dict[int, dict[str, Any]] = {}  # proposal seq -> attempt info gathered from the raw log
    by_index_seq: dict[int, int] = {}
    for e in events:
        if e.type in STEP_TYPES:
            by_index_seq[e.payload["index"]] = e.seq
            raw_steps[e.seq] = {"decision": None, "result": None}
        elif e.type in ("decision", "tool_result"):
            seq = by_index_seq.get(e.payload["index"])
            if seq is not None:
                key = "decision" if e.type == "decision" else "result"
                val = dict(e.payload)
                val.pop("delta", None)
                raw_steps[seq][key] = val
        elif e.type == "rewind":
            seq = e.payload["to_seq"]
            att = raw_steps.get(seq)
            if att and (att["decision"] or att["result"]):
                dropped.setdefault(e.payload["to_index"], []).append(
                    {"rewind_seq": e.seq, "decision": att["decision"], "result": att["result"]})
                raw_steps[seq] = {"decision": None, "result": None}

    for e in effective_events(events):
        t, p = e.type, e.payload
        st.last_seq = e.seq
        if t == "session_created":
            st.config = {k: v for k, v in p.items() if k != "files"}
            st.files = dict(p["files"])
            st.digest = digest_files(st.files)
        elif t in STEP_TYPES:
            st.steps.append(StepView(p["index"], t, p["payload"], p.get("call_id"), p.get("native"), e.seq,
                                     prior=dropped.get(p["index"], [])))
        elif t == "awaiting_decision":
            st.steps[p["index"]].awaiting = p.get("reasons", [])
            st.status = "awaiting_decision"
        elif t == "decision":
            s = st.steps[p["index"]]
            s.decision, s.decision_seq, s.awaiting = p, e.seq, None
            if st.status == "awaiting_decision":
                st.status = "running"
        elif t == "exec_started":
            st.steps[p["index"]].exec_id = p["exec_id"]
        elif t == "tool_result":
            s = st.steps[p["index"]]
            s.result, s.result_seq = p, e.seq
            apply_delta(st.files, p.get("delta", {}))
            st.digest = digest_files(st.files)
            if p.get("digest") and p["digest"] != st.digest:
                st.replay_mismatches.append(e.seq)
            eff = s.effective_payload
            if s.kind == "tool_call" and eff.get("tool") == "read_file" and not p.get("rejected"):
                st.read_paths.add(eff["args"]["path"])
        elif t in ("resumed", "recovered"):
            st.status = "running"
        elif t == "paused":
            st.status = "paused"
        elif t == "rewind":
            st.status = "paused"
            st.final = None
            st.rewinds.append({"seq": e.seq, "to_index": p["to_index"], "reason": p.get("reason", "")})
        elif t == "completed":
            st.status, st.final = "completed", p
        elif t == "failed":
            st.status, st.final = "failed", p
    return st
