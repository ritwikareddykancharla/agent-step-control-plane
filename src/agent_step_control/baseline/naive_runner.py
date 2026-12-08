"""Baseline agent run: no log, no gate, no resume.

The same agent backends and the same tools are used, so the only difference from
the control plane is what this file leaves out. A step runs as soon as the agent
emits it. Nothing is recorded, so the only way to correct a bad step is to throw
the workspace away and run the whole task again.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from ..adapters import StepOutcome, make_adapter
from ..llm import LLMClient
from ..tools import AuditLog, ExternalLedger, ToolExecutor, is_side_effecting, run_check, validate_action
from ..workspace import Workspace


@dataclass
class NaiveResult:
    steps_executed: int
    side_effect_steps: int
    digest: str
    check_passed: bool
    stopped_early: bool


def run_naive(task: dict[str, Any], adapter_name: str, llm: LLMClient, ws: Workspace, *,
              ledger: ExternalLedger | None = None, audit: AuditLog | None = None, run_id: str = "naive",
              stop_after_index: int | None = None, max_steps: int = 400) -> NaiveResult:
    """Run to completion, or stop right after step ``stop_after_index`` has executed."""
    ws.materialize(task["repo"])
    # No idempotency keys: the baseline has no step identity that survives a restart.
    executor = ToolExecutor(ws, session_id=run_id, check_spec=task["check"], ledger=ledger, audit=audit,
                            idempotent_publish=False)
    adapter = make_adapter(adapter_name, llm, task["instruction"])
    index = side_effects = 0
    stopped = False
    while index < max_steps:
        step = adapter.next_step()
        if step is None:
            break
        if step.kind != "reasoning":
            try:
                payload = validate_action(step.kind, step.payload)
            except ValueError as e:
                adapter.submit_outcome(step, StepOutcome(f"invalid step, not executed: {e}", 2))
            else:
                res = executor.execute(step.kind, payload, index=index)
                side_effects += int(is_side_effecting(step.kind, payload))
                adapter.submit_outcome(step, StepOutcome(res.output, res.exit_code))
        index += 1
        if stop_after_index is not None and index > stop_after_index:
            stopped = True
            break
    return NaiveResult(index, side_effects, ws.digest(), run_check(ws, task["check"]).exit_code == 0, stopped)
