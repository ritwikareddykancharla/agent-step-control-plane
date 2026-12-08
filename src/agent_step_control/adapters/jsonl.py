from __future__ import annotations

import json
import shlex
from typing import Any

from ..agents.jsonl_agent import JsonlEventAgent
from ..llm import LLMClient
from .base import AdapterInfo, AgentAdapter, HistoryEntry, Step, StepOutcome


def item_to_step(item: dict[str, Any]) -> Step:
    if item["type"] == "reasoning":
        return Step("reasoning", {"text": item["text"]}, native=item)
    if item["type"] == "file_change":
        return Step("file_diff", {"path": item["path"], "diff": item["unified_diff"]},
                    call_id=item["call_id"], native=item)
    if item["type"] == "command_execution":
        argv = shlex.split(item["command"])
        if argv[:1] == ["cat"] and len(argv) == 2:
            payload: dict[str, Any] = {"tool": "read_file", "args": {"path": argv[1]}}
        elif argv[:1] == ["publish"] and len(argv) == 2:
            payload = {"tool": "publish", "args": {"artifact": argv[1]}}
        else:
            payload = {"tool": "run", "args": {"argv": argv}}
        return Step("tool_call", payload, call_id=item["call_id"], native=item)
    raise ValueError(f"unknown item type: {item['type']}")


class JsonlAdapter(AgentAdapter):
    info = AdapterInfo(
        name="jsonl-events",
        description="CLI-style agent emitting one JSON event per line with shell-string commands.",
        native_format='lines: {"type":"item.completed","item":{reasoning | command_execution | file_change}};'
                      " results via submit_output(call_id, output, exit_code)",
    )

    def __init__(self, llm: LLMClient, instruction: str) -> None:
        super().__init__(llm, instruction)
        self.agent = JsonlEventAgent(llm, instruction)

    def next_step(self) -> Step | None:
        event = json.loads(self.agent.read_line())
        if event["type"] == "turn.completed":
            return None
        return item_to_step(event["item"])

    def submit_outcome(self, step: Step, outcome: StepOutcome) -> None:
        code = 1 if outcome.rejected or outcome.exit_code is None else outcome.exit_code
        self.agent.submit_output(step.call_id or "", outcome.text(), code)

    def restore(self, history: list[HistoryEntry]) -> None:
        rollout: list[dict[str, Any]] = []
        awaiting: str | None = None
        for h in history:
            rollout.append(h.step.native)
            if h.step.kind == "reasoning":
                continue
            if h.outcome is None:
                awaiting = h.step.call_id
                continue
            code = 1 if h.outcome.rejected or h.outcome.exit_code is None else h.outcome.exit_code
            rollout.append({"type": "call_output", "call_id": h.step.call_id,
                            "output": h.outcome.text(), "exit_code": code})
        self.agent.load_rollout(rollout, awaiting)
