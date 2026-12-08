from __future__ import annotations

from ..llm import LLMClient
from .base import AdapterInfo, AgentAdapter, HistoryEntry, Step, StepOutcome
from .converse import ConverseAdapter
from .jsonl import JsonlAdapter

ADAPTERS: dict[str, type[AgentAdapter]] = {
    ConverseAdapter.info.name: ConverseAdapter,
    JsonlAdapter.info.name: JsonlAdapter,
}


def make_adapter(name: str, llm: LLMClient, instruction: str) -> AgentAdapter:
    if name not in ADAPTERS:
        raise KeyError(f"unknown adapter {name!r}; available: {sorted(ADAPTERS)}")
    return ADAPTERS[name](llm, instruction)


__all__ = ["ADAPTERS", "AdapterInfo", "AgentAdapter", "HistoryEntry", "Step", "StepOutcome", "make_adapter"]
