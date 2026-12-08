from __future__ import annotations

from typing import Any

from ..agents.converse_agent import ConverseToolAgent
from ..llm import LLMClient
from .base import AdapterInfo, AgentAdapter, HistoryEntry, Step, StepOutcome


def tool_use_to_step(name: str, inp: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    if name == "apply_patch":
        return "file_diff", {"path": inp.get("path", ""), "diff": inp.get("diff", "")}
    if name == "read_file":
        return "tool_call", {"tool": "read_file", "args": {"path": inp.get("path", "")}}
    if name == "publish_artifact":
        return "tool_call", {"tool": "publish", "args": {"artifact": inp.get("artifact", "")}}
    if name == "run_command":
        return "tool_call", {"tool": "run", "args": {"argv": inp.get("argv", [])}}
    return "tool_call", {"tool": "run", "args": {"argv": [name]}}


class ConverseAdapter(AgentAdapter):
    info = AdapterInfo(
        name="converse-tools",
        description="Message loop with tool-use content blocks (Bedrock Converse shape).",
        native_format="assistant content blocks: {text} / {toolUse:{toolUseId,name,input}}; results as toolResult",
    )

    def __init__(self, llm: LLMClient, instruction: str) -> None:
        super().__init__(llm, instruction)
        self.agent = ConverseToolAgent(llm, instruction)

    def next_step(self) -> Step | None:
        block = self.agent.poll()
        if block is None:
            return None
        if "text" in block:
            return Step("reasoning", {"text": block["text"]}, native=block)
        tu = block["toolUse"]
        kind, payload = tool_use_to_step(tu["name"], tu["input"])
        return Step(kind, payload, call_id=tu["toolUseId"], native=block)

    def submit_outcome(self, step: Step, outcome: StepOutcome) -> None:
        self.agent.submit_tool_result(step.call_id or "", outcome.text(), outcome.ok)

    def restore(self, history: list[HistoryEntry]) -> None:
        messages: list[dict[str, Any]] = [{"role": "user", "content": [{"text": self.instruction}]}]
        awaiting: str | None = None
        for h in history:
            if messages[-1]["role"] != "assistant":
                messages.append({"role": "assistant", "content": []})
            messages[-1]["content"].append(h.step.native)
            if h.step.kind == "reasoning":
                continue
            if h.outcome is None:
                awaiting = h.step.call_id
                continue
            messages.append({"role": "user", "content": [{"toolResult": {
                "toolUseId": h.step.call_id, "content": [{"text": h.outcome.text() or "(no output)"}],
                "status": "success" if h.outcome.ok else "error"}}]})
        self.agent.load_messages(messages, awaiting)
