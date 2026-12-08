# API specification

Base URL: `http://localhost:8000`. All request and response bodies are JSON. There is no authentication
(see "Trade-offs" in the README). Interactive OpenAPI docs are served at `/docs`.

## Error format

Errors are `{"detail": "<message>"}` with these status codes:

| Status | Meaning |
| --- | --- |
| 404 | Session, task or step does not exist. |
| 409 | The request conflicts with the session's state (for example deciding on a step while the session is running, resuming a finished session, or any read of a session whose log failed verification). For a failed verification the body also has `"issue": {"seq": n, "reason": "..."}`. |
| 422 | The body is invalid: unknown decision, missing or malformed edited payload, a path that is absolute or contains `..`, a decision on a reasoning step. |

## Step format

Every adapter produces steps in this format.

| `kind` | `payload` |
| --- | --- |
| `reasoning` | `{"text": "..."}` |
| `file_diff` | `{"path": "src/app.py", "diff": "<unified diff for one file>"}` |
| `tool_call` | `{"tool": "read_file", "args": {"path": "..."}}`, `{"tool": "run", "args": {"argv": ["set-key", "config/prod.cfg", "TIMEOUT", "30"]}}` or `{"tool": "publish", "args": {"artifact": "..."}}` |

`run` has no shell. `argv[0]` must be one of `cat`, `ls`, `rm`, `mv`, `set-key`, `check`; anything else returns
exit code 127. All paths are relative to the session workspace.

## Event types

Events are the records of the log. `seq` starts at 1 and has no gaps.

| `type` | Written when | Payload |
| --- | --- | --- |
| `session_created` | session is created | task id, adapter, instruction, initial files, check, gate, model configuration |
| `reasoning`, `file_diff`, `tool_call` | the agent proposes a step | `index`, `payload`, `call_id`, `native` (the backend's original event) |
| `awaiting_decision` | the gate stops at a step | `index`, `reasons` |
| `decision` | a step is approved, edited or rejected | `index`, `decision`, `actor` (`auto` when no gate applied), `note`, `original`, `edited` |
| `exec_started` | just before a tool runs | `index`, `exec_id` |
| `tool_result` | the tool returned, or the step was rejected | `index`, `output`, `exit_code` (null if rejected), `rejected`, `delta` (path to new content, null for deleted), `digest` of the workspace, `recovered_inflight` |
| `pause_requested`, `paused`, `resumed` | pause and resume | `actor`, `reason` |
| `recovered` | a session that was running is continued after a server start | `actor` |
| `rewind` | a reviewer intervenes on a step that already ran | `to_index`, `to_seq`, `superseded_steps`, `reason` |
| `agent_error` | the agent backend raised a retryable error | `message`, `attempt` |
| `repaired` | a damaged log was truncated | `removed_from_seq`, `removed`, `reason` |
| `completed`, `failed` | the session ended | `digest`, `check_passed`, `check_output` / `reason` |

## Session status

`created`, `running`, `awaiting_decision`, `paused`, `completed`, `failed`, `quarantined` (log failed
verification), `unrecoverable` (the first record is damaged).

## Endpoints

### `GET /api/health`
`200 {"status": "ok", "version": "0.1.0", "tasks": 150, "recovered_at_start": ["s_..."]}`.
`recovered_at_start` lists the sessions the server continued when it started.

### `GET /api/adapters`
`200 [{"name": "converse-tools", "description": "...", "native_format": "..."}, {"name": "jsonl-events", ...}]`

### `GET /api/tasks?limit=200`
`200 [{"task_id": "task-000", "instruction": "...", "steps": 12, "files": 12, "planted": null | {"kind": "wrong_file", "variant": "...", "index": 4}}]`

### `POST /api/sessions`
Request:
```json
{"task_id": "task-003", "adapter": "converse-tools",
 "gate": {"mode": "auto", "breakpoints": [6], "policy": false},
 "step_delay_ms": 0, "llm": "scripted", "autostart": true}
```
`gate.mode` is `auto` (run without stopping) or `review_all` (stop at every action). `breakpoints` are step
indexes to stop at. `policy: true` stops at steps flagged by the rules (recursive delete; edit of an existing
file the agent has not read). `llm` is `scripted` or `bedrock`. `step_delay_ms` (0 to 5000) slows the session
down so that it can be watched.

`201 {"id": "s_3f2a9c0d1b77", "status": "running"}`. Errors: 404 unknown task, 422 unknown adapter or invalid
field.

### `GET /api/sessions`
`200 [{"id", "task_id", "adapter", "status", "head_seq", "created_at", "updated_at"}]`, newest first. Reads the
cached status only; it does not verify logs.

### `GET /api/sessions/{id}`
```json
{"id": "s_...", "status": "awaiting_decision", "task_id": "task-003", "adapter": "converse-tools",
 "gate": {...}, "model": "scripted model (deterministic simulation)", "instruction": "...",
 "steps": 7, "events": 19, "last_seq": 19, "digest": "<sha256 of workspace>", "pending_step": 6,
 "rewinds": [], "final": null, "replay_mismatches": [], "runner_active": false}
```
The log is verified on every call. Errors: 404, 409 (verification failed).

### `GET /api/sessions/{id}/steps?deltas=false`
`200 {"session": {...as above...}, "steps": [Step]}` where a step is
```json
{"index": 6, "kind": "file_diff", "payload": {...}, "seq": 17, "call_id": "tu_0006", "native": {...},
 "decision": {"decision": "edit", "actor": "reviewer", "note": "...", "original": {...}, "edited": {...}},
 "result": {"output": "patched config/prod.cfg", "exit_code": 0, "files_changed": ["config/prod.cfg"], "digest": "..."},
 "awaiting": null,
 "prior": [{"rewind_seq": 41, "decision": {...}, "result": {...}}]}
```
`prior` holds the attempts at this step that a rewind superseded, which is what a side-by-side view of
original and replacement needs. `deltas=true` returns full file contents in `result.delta` instead of
`files_changed`.

### `GET /api/sessions/{id}/events?after=0&limit=1000`
`200 [{"seq", "type", "payload", "hash", "prev_hash", "created_at"}]`, raw log records including superseded ones.

### `GET /api/sessions/{id}/stream?after=0&close_when_idle=false`
Server-sent events, one per log record:
```
id: 17
event: file_diff
data: {"seq": 17, "type": "file_diff", "payload": {...}, "hash": "...", "created_at": 1796740000.1}
```
Records are delivered in `seq` order. Reconnect with the `Last-Event-ID` header (or `after=`) to continue
without gaps or repeats. With `close_when_idle=true` the server sends `event: end` and closes once the session
is not running and everything has been sent. A comment line is sent as a keep-alive when the stream is quiet.

### `GET /api/sessions/{id}/state?at_seq=n`
Workspace reconstructed from the log, optionally as of record `n`:
`200 {"at_seq": 17, "status": "running", "digest": "...", "files": {"path": "content"}}`. Nothing is executed.

### `GET /api/sessions/{id}/verify`
`200 {"ok": true, "valid_events": 42, "issue": null}` or `{"ok": false, "valid_events": 16, "issue": {"seq": 17, "reason": "hash mismatch: ..."}}`.

### `GET /api/sessions/{id}/suspects`
Steps ranked by how likely they are to be the bad one:
`200 [{"rank": 1, "index": 9, "reasons": ["recursive delete"]}, ...]`.

### `GET /api/sessions/{id}/export`
`200 {"session": {...}, "steps": [...], "events": [...]}` with file contents removed. This is the trace format
the UI reads.

### `POST /api/sessions/{id}/pause`
Body (optional): `{"actor": "reviewer"}`. `200 {"status": "pause_requested"}` when a runner is active (it stops
before the next step runs), `{"status": "paused"}` when the session was waiting for a decision. 409 otherwise.

### `POST /api/sessions/{id}/resume`
`200 {"status": "running"}`. Allowed from `created` and `paused`, and from `running` when no runner is active
(recorded as `recovered`). 409 when the session is finished or is waiting for a decision.

### `POST /api/sessions/{id}/steps/{index}/decision`
Request:
```json
{"decision": "edit", "edited": {"path": "config/prod.cfg", "diff": "..."},
 "note": "wrong file", "actor": "reviewer", "resume": true}
```
`decision` is `approve`, `edit` or `reject`. `edited` is required for `edit` and must be a valid payload of
the step's kind.

* If the step is the one waiting for a decision, the decision is recorded and the session continues.
* If the step already has a decision or a result, the session is rewound to it first: a `rewind` record is
  written, the session becomes `paused`, and `resume: true` continues it. Steps before `index` are replayed
  from the log. `approve` on a past step means "run again from here".

`200 {"index": 6, "decision": "edit", "rewound": false}`. Errors: 404 no such step; 409 session is running or
not started; 422 invalid body, or the step is a reasoning step.

### `POST /api/sessions/{id}/repair`
Body (optional): `{"resume": true}`. Truncates a log at its first invalid record (the removed records are kept
in `events_quarantine`), writes a `repaired` record and optionally continues the session.
`200 {"status": "running", "removed": 12, "from_seq": 17, "reason": "...", "steps_kept": 6}`; status is
`unrecoverable` when the first record is the damaged one. 409 when the log verifies.

### `GET /api/results`
The benchmark results file (`bench/results/results.json`). 404 if the benchmark has not been run.

### `GET /`
The static UI from `ui/`.

## Adapter interface (Python)

```python
class AgentAdapter(ABC):
    info: AdapterInfo
    def __init__(self, llm: LLMClient, instruction: str): ...
    def next_step(self) -> Step | None: ...                      # None when the agent has finished
    def submit_outcome(self, step: Step, outcome: StepOutcome) -> None: ...
    def restore(self, history: list[HistoryEntry]) -> None: ...  # must not execute tools
```
Register an adapter in `agent_step_control.adapters.ADAPTERS`. `restore` receives every logged step with its
outcome (or `None` for a step still pending) and must leave the backend ready to continue.
