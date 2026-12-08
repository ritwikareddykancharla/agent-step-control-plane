"""Agent backend 2: a CLI-style agent that emits one JSON document per line.

Native output (strings):
    {"type":"item.completed","item":{"id":"item_3","type":"reasoning","text":"..."}}
    {"type":"item.completed","item":{"id":"item_4","type":"command_execution","call_id":"call_4",
                                     "command":"cat src/app.py"}}
    {"type":"item.completed","item":{"id":"item_5","type":"file_change","call_id":"call_5",
                                     "path":"src/app.py","unified_diff":"..."}}
    {"type":"turn.completed"}
Native input: ``submit_output(call_id, output, exit_code)``.
State is a "rollout" (list of items and outputs) that can be loaded to resume.

Commands are single shell-style strings, reads are ``cat``, and publishing is a
``publish <artifact>`` command, so the shape differs from the Converse agent in
envelope, identifiers, command representation and result submission.
"""

from __future__ import annotations

import json
import shlex
from typing import Any

from ..llm import SYSTEM_PROMPT, TOOL_CONFIG, LLMClient


def _block_to_item(block: dict[str, Any], n: int) -> dict[str, Any]:
    if "text" in block:
        return {"id": f"item_{n}", "type": "reasoning", "text": block["text"]}
    tu = block["toolUse"]
    name, inp = tu["name"], tu["input"]
    base = {"id": f"item_{n}", "call_id": f"call_{n}"}
    if name == "apply_patch":
        return {**base, "type": "file_change", "path": inp.get("path", ""), "unified_diff": inp.get("diff", "")}
    if name == "read_file":
        cmd = shlex.join(["cat", str(inp.get("path", ""))])
    elif name == "publish_artifact":
        cmd = shlex.join(["publish", str(inp.get("artifact", ""))])
    else:
        cmd = shlex.join([str(a) for a in inp.get("argv", [])] or ["true"])
    return {**base, "type": "command_execution", "command": cmd}


def _item_to_block(item: dict[str, Any]) -> dict[str, Any]:
    if item["type"] == "reasoning":
        return {"text": item["text"]}
    if item["type"] == "file_change":
        name, inp = "apply_patch", {"path": item["path"], "diff": item["unified_diff"]}
    else:
        argv = shlex.split(item["command"])
        if argv[:1] == ["cat"] and len(argv) == 2:
            name, inp = "read_file", {"path": argv[1]}
        elif argv[:1] == ["publish"] and len(argv) == 2:
            name, inp = "publish_artifact", {"artifact": argv[1]}
        else:
            name, inp = "run_command", {"argv": argv}
    return {"toolUse": {"toolUseId": item["call_id"], "name": name, "input": inp}}


class JsonlEventAgent:
    def __init__(self, llm: LLMClient, instruction: str) -> None:
        self.llm = llm
        self.instruction = instruction
        self.rollout: list[dict[str, Any]] = []  # items and {"type":"call_output",...}
        self._queue: list[dict[str, Any]] = []
        self._awaiting: str | None = None
        self.finished = False
        self._msgs: list[dict[str, Any]] = [{"role": "user", "content": [{"text": instruction}]}]
        self._msg_upto = 0
        self._items = 0

    def _messages(self) -> list[dict[str, Any]]:
        """Conversation for the model, built incrementally from the rollout."""
        if self._msg_upto > len(self.rollout):
            self._msgs, self._msg_upto = [{"role": "user", "content": [{"text": self.instruction}]}], 0
        msgs = self._msgs
        for entry in self.rollout[self._msg_upto:]:
            if entry["type"] == "call_output":
                msgs.append({"role": "user", "content": [{"toolResult": {
                    "toolUseId": entry["call_id"], "content": [{"text": entry["output"] or "(no output)"}],
                    "status": "success" if entry["exit_code"] == 0 else "error"}}]})
            else:
                if msgs[-1]["role"] != "assistant":
                    msgs.append({"role": "assistant", "content": []})
                msgs[-1]["content"].append(_item_to_block(entry))
        self._msg_upto = len(self.rollout)
        return msgs

    def read_line(self) -> str:
        """Return the next native event as a JSON line."""
        if not self._queue:
            if self.finished:
                return json.dumps({"type": "turn.completed"})
            if self._awaiting:
                raise RuntimeError(f"output for {self._awaiting} has not been submitted")
            resp = self.llm.converse(system=SYSTEM_PROMPT, messages=self._messages(), tool_config=TOOL_CONFIG)
            blocks = [b for b in resp["output"]["message"]["content"] if "text" in b or "toolUse" in b]
            n = self._items
            self._queue = [_block_to_item(b, n + i) for i, b in enumerate(blocks)]
            if not any("toolUse" in b for b in blocks):
                self.finished = True
            if not self._queue:
                return json.dumps({"type": "turn.completed"})
        item = self._queue.pop(0)
        self._items += 1
        self.rollout.append(item)
        if "call_id" in item:
            self._awaiting = item["call_id"]
        return json.dumps({"type": "item.completed", "item": item})

    def submit_output(self, call_id: str, output: str, exit_code: int) -> None:
        self.rollout.append({"type": "call_output", "call_id": call_id, "output": output, "exit_code": exit_code})
        if self._awaiting == call_id:
            self._awaiting = None

    def load_rollout(self, rollout: list[dict[str, Any]], awaiting: str | None) -> None:
        self.rollout = rollout
        self._msgs, self._msg_upto = [{"role": "user", "content": [{"text": self.instruction}]}], 0
        self._items = sum(1 for e in rollout if e["type"] != "call_output")
        self._queue = []
        self._awaiting = awaiting
        self.finished = False
