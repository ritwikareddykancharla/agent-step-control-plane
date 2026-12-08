"""The adapter interface: how an agent backend feeds the control plane.

An adapter converts one backend's native events into normalised steps and
converts step outcomes back into whatever the backend expects. ``restore`` must
rebuild the backend's state from logged steps *without* calling tools; this is
what lets a session resume after a pause, an intervention or a server restart.

Normalised step kinds and payloads:
    reasoning   {"text": str}
    file_diff   {"path": str, "diff": unified diff}
    tool_call   {"tool": "read_file", "args": {"path"}}
                {"tool": "run",       "args": {"argv": [str, ...]}}
                {"tool": "publish",   "args": {"artifact": str}}
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any

from ..llm import LLMClient


@dataclass
class Step:
    kind: str
    payload: dict[str, Any]
    call_id: str | None = None
    native: Any = None  # the backend's original event, kept for inspection


@dataclass
class StepOutcome:
    """What happened to an action step, as reported back to the agent."""

    output: str
    exit_code: int | None  # None when the step was rejected and never ran
    rejected: bool = False
    edited_payload: dict[str, Any] | None = None  # set when a reviewer changed the step

    def text(self) -> str:
        if self.rejected:
            return f"This step was rejected by a reviewer and was not executed. {self.output}".strip()
        if self.edited_payload is not None:
            return f"A reviewer edited this step before it ran. Executed: {self.edited_payload}\n{self.output}"
        return self.output

    @property
    def ok(self) -> bool:
        return not self.rejected and self.exit_code == 0


@dataclass
class HistoryEntry:
    step: Step
    outcome: StepOutcome | None = None


@dataclass
class AdapterInfo:
    name: str
    description: str
    native_format: str
    extra: dict[str, Any] = field(default_factory=dict)


class AgentAdapter(ABC):
    info: AdapterInfo

    def __init__(self, llm: LLMClient, instruction: str) -> None:
        self.llm = llm
        self.instruction = instruction

    @abstractmethod
    def next_step(self) -> Step | None:
        """Return the agent's next step, or None when the agent has finished."""

    @abstractmethod
    def submit_outcome(self, step: Step, outcome: StepOutcome) -> None:
        """Give the outcome of an action step back to the agent in its native format."""

    @abstractmethod
    def restore(self, history: list[HistoryEntry]) -> None:
        """Rebuild backend state from logged steps. Must not execute tools."""
