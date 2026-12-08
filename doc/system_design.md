# System design

## Purpose

Run coding-agent sessions so that a reviewer (a person, or another program through the API) can see every
step, stop the session at any step, approve, edit or reject that step and resume, without the system
repeating side effects that already happened. Sessions must survive a server restart.

## Components

```mermaid
flowchart LR
    subgraph backends[Agent backends]
        A[ConverseToolAgent<br/>message + tool-use blocks]
        B[JsonlEventAgent<br/>JSON lines, shell strings]
    end
    L[LLMClient<br/>ScriptedClient or BedrockClient] -.-> A
    L -.-> B
    A --> AD[Adapters<br/>one step format]
    B --> AD
    AD --> R[Session runner]
    R <--> G[Gate<br/>breakpoints, review-all, policy rules]
    R <--> T[Tool executor]
    T --> W[(Workspace directory)]
    T --> X[(External ledger<br/>publish, idempotency key)]
    R -->|append| E[(Event log<br/>SQLite, hash-chained)]
    API[REST + SSE API] <--> E
    API --> M[Session manager]
    M -->|start runner| R
    U[Reviewer / UI] <--> API
    E ==>|fold: no tool runs| RP[Replay]
    RP ==>|agent history| AD
    RP ==>|files| W
    RP ==>|pending step| R
```

Thick arrows are the recovery path. It is used after every stop, not only after failures.

| Component | File | Responsibility |
| --- | --- | --- |
| LLM clients | `llm.py` | One interface (`converse`, Bedrock Converse shapes). `ScriptedClient` replays a trajectory and derives its position from the conversation, so it holds no state across restarts. `BedrockClient` calls Bedrock. |
| Agent backends | `agents/` | Two agent loops with different native formats. |
| Adapters | `adapters/` | `next_step`, `submit_outcome`, `restore`. Convert native events to steps and outcomes back. |
| Event store | `store.py` | Append with a per-session hash chain; verified load; truncate to quarantine. |
| Replay | `replay.py` | Pure fold of events into session state (files, steps, status, pending step). |
| Runner and manager | `runner.py` | The step loop, gate, crash-safe write order; pause, resume, decide, rewind, repair, recovery at start. |
| Tools | `tools.py`, `workspace.py`, `diffs.py` | In-process command set confined to the workspace, strict unified-diff application, external ledger, audit file. |
| Policy and locator | `policy.py`, `locate.py` | Rules that flag steps; ranking of suspect steps in a finished session. |
| API | `api.py` | REST endpoints, SSE stream, static UI. |
| Baseline | `baseline/naive_runner.py` | Same agents and tools, no log, no gate. |

## Data model

SQLite, WAL mode, one database file.

```sql
sessions(id PK, task_id, adapter, status, head_seq, head_hash, pause_flag, created_at, updated_at)
events(session_id, seq, type, payload JSON text, prev_hash, hash, created_at, PRIMARY KEY(session_id, seq))
events_quarantine(session_id, seq, type, payload, prev_hash, hash, created_at, quarantined_at)
```

`hash = sha256(prev_hash | seq | type | payload_text)`. `sessions.head_seq/head_hash` pin the end of the
chain, so a removed tail is detected as well as a changed or missing record. `sessions.status` is a cache for
listing and for finding sessions to continue at start; the authoritative status is the fold of the log.

An append is one `BEGIN IMMEDIATE` transaction: read head, insert event, update head (and the cached status
when the event changes it). The API thread and a runner thread can append to the same session safely.

The first record, `session_created`, holds the initial repository, the check, the gate configuration and the
model configuration (for scripted sessions, the script). A session is therefore rebuildable from its log
with no other input.

State is a fold:

* files = initial files + `delta` of each effective `tool_result`, in order
* steps = proposals with their decision, start marker and result attached
* status = last status-changing event
* a `rewind{to_seq}` event drops every effective event after `to_seq`; the raw log keeps them

Each `tool_result` stores the digest of the workspace directory after the step. The fold recomputes the digest
from the deltas and records any disagreement as a replay mismatch.

## Sequence: one action step

```mermaid
sequenceDiagram
    participant Ag as Agent (via adapter)
    participant Ru as Runner
    participant Lg as Event log
    participant Rv as Reviewer
    participant Tl as Tool executor
    Ag->>Ru: next_step()
    Ru->>Lg: append file_diff / tool_call (proposal)
    alt gate applies (review mode, breakpoint, policy rule, pause requested)
        Ru->>Lg: append awaiting_decision
        Note over Ru: runner exits
        Rv->>Lg: append decision (approve | edit | reject)
        Note over Ru: new runner: verify, fold, rebuild workspace, restore agent
    else
        Ru->>Lg: append decision (actor auto)
    end
    alt rejected
        Ru->>Lg: append tool_result (rejected, nothing ran)
    else approved or edited
        Ru->>Lg: append exec_started
        Ru->>Tl: execute (audit line, then effect)
        Tl-->>Ru: output, exit code, file delta
        Ru->>Lg: append tool_result (delta, digest)
    end
    Ru->>Ag: submit_outcome()
```

## Sequence: intervening on a step that already ran

```mermaid
sequenceDiagram
    participant Rv as Reviewer
    participant Mg as Manager
    participant Lg as Event log
    participant Ru as New runner
    Rv->>Mg: POST steps/k/decision {edit, resume}
    Mg->>Lg: append rewind(to step k)
    Mg->>Lg: append decision(edit)
    Mg->>Lg: append resumed
    Mg->>Ru: start
    Ru->>Lg: load + verify chain
    Ru->>Ru: fold effective events (steps 0..k-1 with results, step k pending)
    Ru->>Ru: write workspace = initial files + deltas of steps < k
    Ru->>Ru: adapter.restore(steps 0..k with logged outcomes)
    Ru->>Ru: execute edited step k, then continue the loop
```

Steps before `k` are never executed in this path: their results come from the log. The benchmark checks this
with the tool audit file, which is written by the executor and is independent of the log.

## Failure modes

| Failure | What happens | Evidence |
| --- | --- | --- |
| Process dies between steps | At start the manager finds sessions whose cached status is `running`, appends `recovered` and starts a runner, which rebuilds from the log. | `kill_restart` scenario; `test_sessions_survive_kill_dash_nine` |
| Process dies after `exec_started`, before the effect | Same; the step has no result, so it runs (for the first time). | `crash_points.after_intent` |
| Process dies after the effect, before `tool_result` | The workspace directory holds a change the log does not. The runner rebuilds the directory from logged deltas only, which discards it, and runs the step again. A publish in that step is deduplicated by its idempotency key (`sha256(session, step index, payload)`). The result is marked `recovered_inflight`. | `crash_points.after_effect`; `test_crash_discards_unlogged_workspace_changes` |
| Process dies after `tool_result` | Nothing to redo; the agent backend is restored with the logged outcome. | `crash_points.after_result` |
| A log record is changed, removed or unparseable | Every read verifies the chain. The session becomes `quarantined` and every operation on it returns 409. `repair` truncates at the first invalid record (removed records are kept in `events_quarantine`) and the session continues from the valid prefix; steps after it run again. | `corruption` scenario |
| The first record is damaged | The initial repository is gone; the session is `unrecoverable`. | counted in `corruption` |
| Agent backend raises a retryable error | Logged as `agent_error`, retried with backoff up to 5 times, then the session fails. | `transient_errors` scenario |
| Agent proposes an invalid step (bad path, unknown tool) | Not executed; the agent receives exit code 2 and the reason. | `validate_action`, unit tests |
| Reviewer submits an invalid edit | 422, nothing written. Paths that leave the workspace are refused at validation and again in the workspace layer. | `test_adversarial_edits_are_refused_and_change_nothing`, `test_edited_command_cannot_leave_the_workspace` |
| Two requests act on one session at once | Appends are serialised by SQLite; a decision while a runner is active returns 409. | `test_concurrent_appends_keep_one_chain`, `test_errors` |
| Two runners are started for one session | Each runner writes a fresh token to the session row when it starts and passes it on every append. An append with a stale token is refused, so the earlier runner stops at its next write and the log stays one sequence. | `test_second_runner_fences_the_first_and_the_log_stays_one_sequence` |
| A read happens while a runner appends | Head and rows are read in one transaction, so verification never sees a head newer than the rows. | `test_verified_read_is_consistent_while_another_thread_appends` |

## What is not handled

* External effects of superseded steps. After a rewind, a publish made by a step that is no longer in the
  effective history stays in the external system. Re-running the same step with the same payload is
  deduplicated; an edited payload publishes again.
* An external effect whose system has no idempotency key would be repeated when an in-flight step is re-run.
* Tampering. Someone with write access to the database can rewrite a record, every later hash and the head.
* Power loss with `synchronous=NORMAL` can lose the last transactions (the chain stays valid). Set
  `ASCP_SQLITE_SYNC=FULL` to trade throughput for that.
* Multiple server processes on one database. Runner ownership is in-process; two servers would both continue
  the same running session.
* Authentication and authorisation.
