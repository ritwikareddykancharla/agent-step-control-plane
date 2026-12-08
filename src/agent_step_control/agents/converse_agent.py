"""Agent backend 1: a message/tool-use loop in the Bedrock Converse shape.

Native output: assistant content blocks (``{"text": ...}`` or ``{"toolUse": {...}}``).
Native input: ``toolResult`` blocks in a user message.
"""

from __future__ import annotations

from typing import Any

from ..llm import SYSTEM_PROMPT, TOOL_CONFIG, LLMClient


class ConverseToolAgent:
    def __init__(self, llm: LLMClient, instruction: str) -> None:
        self.llm = llm
        self.messages: list[dict[str, Any]] = [{"role": "user", "content": [{"text": instruction}]}]
        self._queue: list[dict[str, Any]] = []
        self._awaiting: str | None = None
        self.finished = False

    def poll(self) -> dict[str, Any] | None:
        """Return the next assistant content block, or None when the agent has finished."""
        if not self._queue:
            if self.finished:
                return None
            if self._awaiting:
                raise RuntimeError(f"tool result for {self._awaiting} has not been submitted")
            resp = self.llm.converse(system=SYSTEM_PROMPT, messages=self.messages, tool_config=TOOL_CONFIG)
            msg = resp["output"]["message"]
            blocks = [b for b in msg["content"] if "text" in b or "toolUse" in b]
            if self.messages[-1]["role"] == "assistant":
                self.messages[-1]["content"].extend(blocks)  # continuation after a restore
            elif blocks:
                self.messages.append({"role": "assistant", "content": list(blocks)})
            self._queue = list(blocks)
            if not any("toolUse" in b for b in blocks):
                self.finished = True
            if not self._queue:
                return None
        block = self._queue.pop(0)
        if "toolUse" in block:
            self._awaiting = block["toolUse"]["toolUseId"]
        return block

    def submit_tool_result(self, tool_use_id: str, text: str, ok: bool) -> None:
        block = {"toolResult": {"toolUseId": tool_use_id, "content": [{"text": text or "(no output)"}],
                                "status": "success" if ok else "error"}}
        last = self.messages[-1]
        if last["role"] == "user" and last["content"] and "toolResult" in last["content"][0]:
            last["content"].append(block)  # several tool calls in one assistant message
        else:
            self.messages.append({"role": "user", "content": [block]})
        if self._awaiting == tool_use_id:
            self._awaiting = None

    def load_messages(self, messages: list[dict[str, Any]], awaiting: str | None) -> None:
        """Restore conversation state without calling the model or any tool."""
        self.messages = messages
        self._queue = []
        self._awaiting = awaiting
        self.finished = False
