# agent-step-control-plane

A control plane for coding-agent sessions. Every step an agent takes (reasoning text, a proposed file diff, a
tool call, a tool result) is appended to an event log before anything runs. A reviewer can pause the session,
inspect any step, approve it, edit it (change the diff or the tool arguments) or reject it, and resume from
that point. Resuming does not repeat the side effects of earlier steps: their results are replayed from the
log. Sessions are stored in SQLite and continue after a server restart. Two agent backends with different
output formats feed the same event format through an adapter interface.

The comparison baseline is the same agents and tools run with no log and no intervention, where the only way
to correct a bad step is to start again from the beginning.

## What this demonstrates

Job-posting wording this project answers:

- "the transparency and control plane that lets builders inspect agent reasoning, understand proposed
  changes, and intervene at any step" and "the integration layer that connects Kiro, Claude Code, and Codex"
  (Amazon AgentSpaces). Here: the event log, the step timeline, approve / edit / reject with resume, and the
  adapter interface with two differently shaped agent backends.
- "create tools that serve both human developers and autonomous agents" (Apple Agentic Developer Platform).
  Here: everything a person can do in the UI is a REST call, and the step stream is server-sent events, so a
  supervising program can use it the same way.
- "human-in-the-loop" review (Deloitte). Here: review-all mode, breakpoints, a policy gate that stops flagged
  steps, and a log of who decided what.

The two backends are scripted stand-ins with different wire formats. This project does not integrate Kiro,
Claude Code or Codex themselves.

## Architecture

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

Thick arrows are the recovery path. A runner exits whenever a session stops (pause, waiting for a decision,
crash), and continuing always means starting a new runner that rebuilds everything from the log. Resume after
an intervention and recovery after `kill -9` are the same code.

- Low-level design, data model, sequences and failure modes: [doc/system_design.md](doc/system_design.md)
- API specification: [doc/api.md](doc/api.md)
- Hand-editable diagram (open at excalidraw.com): [doc/architecture.excalidraw](doc/architecture.excalidraw)

### How a step is made safe to resume

For each action step the runner writes, in order: the proposal, the decision, `exec_started`, then the
`tool_result` with the exact file delta the tool produced and a digest of the workspace. Workspace content is
defined as the initial repository plus the logged deltas. If the process dies after a tool's effect and before
its result is logged, the next runner rebuilds the workspace directory from logged deltas (which discards the
unlogged change) and runs that one step again. Publishes to the external ledger carry an idempotency key
derived from the session, the step index and the payload, so the retry does not publish twice.

Intervening on a step that already ran writes a `rewind` record. Events after that step leave the effective
history (the raw log keeps them), earlier steps are replayed from the log, and the session continues from the
edited step.

## Quickstart

Requires Python 3.12+ and [uv](https://docs.astral.sh/uv/).

```bash
uv sync
uv run python -m bench.generate_dataset      # optional: the dataset is checked in; this reproduces it
uv run uvicorn agent_step_control.main:app --port 8000
# UI: http://localhost:8000    OpenAPI: http://localhost:8000/docs
```

A session with a breakpoint on a planted bad step, fixed by editing the step:

```bash
# GET /api/tasks lists every task and, where there is one, its planted step; this prints the first such task
curl -s localhost:8000/api/tasks | python3 -c "import json,sys; print([t for t in json.load(sys.stdin) if t['planted']][0])"
curl -s -X POST localhost:8000/api/sessions -H 'content-type: application/json' \
  -d '{"task_id": "<task>", "adapter": "jsonl-events", "gate": {"breakpoints": [<index>]}}'
curl -s localhost:8000/api/sessions/<id>                      # status: awaiting_decision
curl -s localhost:8000/api/sessions/<id>/steps                # every step so far, with native events
curl -s -X POST localhost:8000/api/sessions/<id>/steps/<index>/decision -H 'content-type: application/json' \
  -d '{"decision": "reject", "note": "not part of the task"}'
curl -N "localhost:8000/api/sessions/<id>/stream?close_when_idle=true"   # SSE stream of the log
```

In the UI, choose "Live session" to start a session, pause it, and approve, edit or reject steps.

Tests, lint and benchmark:

```bash
uv run pytest
uv run ruff check .
uv run python -m bench.run_benchmark     # writes bench/results/results.json, ui/data/results.json, ui/data/traces/
uv run python -m bench.render_readme     # rewrites the results sections below from the results files
```

Docker (see "Not verified" below):

```bash
docker compose up --build
```

## Benchmark

Dataset: 150 coding tasks on small synthetic repositories (12 text files: two config files, three Python
modules with tests, requirements, changelog, docs). Each task asks for one to five changes (edit a config
value, fix a function, bump a dependency, delete or rename a file, add a test) and has a scripted trajectory
of 7 to 30 steps ending in a check. 60 tasks contain one planted bad step at a recorded position: 20 edits
applied to the wrong file, 20 extra recursive deletes, 20 commands with a wrong argument. The dataset is
generated by [`bench/generate_dataset.py`](bench/generate_dataset.py) from a fixed seed and checked in at
[`bench/dataset/tasks.jsonl`](bench/dataset/tasks.jsonl); CI regenerates it and fails on any difference.

Scenarios ([`bench/scenarios/`](bench/scenarios)):

| Scenario | What is injected | What is measured |
| --- | --- | --- |
| `planted_fixes` | a scripted reviewer fixes the planted step, either at a breakpoint before it runs or after the session finished | final repository against expected, steps run, steps before the intervention point executed again, external effects, rank of the planted step in the suspect list; the baseline restarts from scratch |
| `random_intervention` | stop at a random step and continue from a new manager; rewind a finished session to a random step | final repository, executions of steps before the point |
| `crash_points` | runner aborted after intent, after effect or after result of a random action step | state rebuilt exactly, final repository, steps executed twice |
| `kill_restart` | `kill -9` of the real server process three times while 80 sessions run | state rebuilt exactly from the database with the server dead, sessions continued, comparison with an uninterrupted run |
| `corruption` | one event record per session damaged directly in SQLite (5 kinds) | detection, position, repair |
| `reconstruction_scaling` | sessions of 10 to 5,000 steps | time to rebuild state, by phase |
| `load` | 120 sessions from 16 concurrent clients, each reading its SSE stream | throughput, stream order, delivery lag |
| `policy_gate`, `transient_errors`, `adapter_equivalence`, `unattended` | rules as the only gate; scripted model errors; both adapters on every task; no intervention | see results |

How the counts are kept honest: the tool executor appends a line to an audit file before every execution,
independently of the event log. "Executed again" is counted from that file. "Rebuilt exactly" compares the
folded state with an uninterrupted reference run of the same script.

### Results: scripted model (deterministic simulation)

<!-- results:start -->
Model: **scripted model (deterministic simulation)**. Agent steps come from scripted trajectories replayed by ScriptedClient. No language model was called. Reviewer decisions are scripted too. Timings, recovery results and execution counts are measurements of this code on this machine.

Run 2026-12-08T22:04:48+0530, Python 3.13.15, macOS-26.6.2-arm64-arm-64bit-Mach-O; dataset seed 20261208, 150 tasks (90 clean, 60 with one planted bad step), 7 to 30 steps each; code at commit `5a7ec4a`. Source: [`bench/results/results.json`](bench/results/results.json).

| Measure | Control plane | Baseline (no log, restart to correct) | Note |
| --- | --- | --- | --- |
| Final repository correct with no intervention (300 sessions, 120 with a planted bad step) | 180/300 | 180/300 | Same agent, same tools. Logging alone does not fix anything. |
| Final repository correct after fixing the planted step (120 sessions) | 120/120 at a gate; 120/120 after the fact | 120/120 after a full restart | Resume correctness. |
| Side-effecting steps before the intervention point executed again | 0 (planted) / 0 (random step) | 234 | Counted from the tool audit file, not from the event log. |
| Steps run to reach a correct repository, mean per session | 18.28 at a gate; 27.05 after the fact | 36.23 restart at end; 28.47 restart at the bad step | After-the-fact saves 25.3% of steps against a restart at the end and 5.0% against a restart at the bad step. |
| Extra external effects (publishes beyond the task's own) | 0 at a gate; 0 after the fact | 134 restart at end; 60 restart at the bad step | The control plane gives each publish an idempotency key derived from the step. |
| State reconstructed exactly after kill -9 (3 kills, 80 sessions) | 240/240 checks; 80/80 finished identical to an uninterrupted run | 0 (no persisted state; every running session is lost) | Replay completeness. Baseline value follows from its design, it was not measured. |
| State reconstructed exactly after an in-process crash (450 sessions, 3 crash points) | 450/450 | 0 (no persisted state) | Crash after intent, after effect, after result. |
| Completed steps executed again after a crash or kill | 0 (in-flight steps run again: 154) | all of them (restart from the first step) | An in-flight step had started but had no logged result; its workspace effect is discarded before it runs again. |
| Corrupted event record detected (150 sessions, one record each) | 150/150; 144 repaired to a correct repository, 6 unrecoverable | not applicable (no log) | Unrecoverable = the first record was the one damaged. |
| Steps opened to find the planted bad step, mean | 1.2 with the suspect ranking; 10.52 reading the log in order | 18.28 steps re-run to observe them | Ranking put the planted step first in 96/120 sessions. |
| Time per step, median | 2.268 ms | 0.929 ms | Cost of the log: 3.17 events and about 2248 bytes per step. |

### State reconstruction time by session length

| Steps | Log records | Adapter | Total ms | Verify + load | Fold | Write files | Restore agent |
| --- | --- | --- | --- | --- | --- | --- | --- |
| 12 | 36 | converse-tools | 3.721 | 0.145 | 0.096 | 3.469 | 0.022 |
| 12 | 36 | jsonl-events | 3.235 | 0.141 | 0.093 | 2.953 | 0.019 |
| 51 | 153 | converse-tools | 4.924 | 0.553 | 0.373 | 3.921 | 0.064 |
| 51 | 153 | jsonl-events | 4.119 | 0.517 | 0.364 | 3.148 | 0.057 |
| 102 | 306 | converse-tools | 5.136 | 1.071 | 0.713 | 3.083 | 0.212 |
| 102 | 306 | jsonl-events | 5.683 | 1.077 | 0.708 | 3.451 | 0.112 |
| 501 | 1503 | converse-tools | 12.896 | 5.278 | 3.53 | 3.127 | 0.662 |
| 501 | 1503 | jsonl-events | 12.347 | 4.911 | 3.502 | 3.089 | 0.586 |
| 1002 | 3006 | converse-tools | 23.472 | 10.449 | 7.395 | 3.49 | 1.608 |
| 1002 | 3006 | jsonl-events | 22.166 | 10.26 | 7.295 | 3.439 | 1.206 |
| 2502 | 7506 | converse-tools | 59.317 | 30.873 | 20.133 | 3.568 | 3.62 |
| 2502 | 7506 | jsonl-events | 60.903 | 31.864 | 20.517 | 3.647 | 4.476 |
| 5001 | 15003 | converse-tools | 115.572 | 59.054 | 39.361 | 3.9 | 8.905 |
| 5001 | 15003 | jsonl-events | 122.827 | 63.854 | 40.229 | 3.691 | 7.627 |

Median of 7 reconstructions. Median of repeated reconstructions of a finished session: verify the hash chain, fold the events, write the workspace to disk, restore the agent backend. No tool runs.

### Injected failures

| Failure | Sessions | State rebuilt exactly | Final repo correct | In-flight steps run again | Completed steps run again | Extra external effects |
| --- | --- | --- | --- | --- | --- | --- |
| Runner aborted `after_intent` | 150 | 150/150 | 150/150 | 0 | 0 | 0 |
| Runner aborted `after_effect` | 150 | 150/150 | 150/150 | 150 | 0 | 0 |
| Runner aborted `after_result` | 150 | 150/150 | 150/150 | 0 | 0 | 0 |
| Server killed with SIGKILL (3 kills) | 80 | 240/240 checks | 80/80 | 4 | 0 | 0 |

Kill -9: 79 session-kills hit a running session; 80/80 sessions finished with the same steps and repository as an uninterrupted run; server restart to healthy took a median of 783.6 ms (includes Python start-up). The kill times are random, so these counts vary between runs.

| Corruption type | Sessions | Detected |
| --- | --- | --- |
| payload_value_changed | 30 | 30 |
| payload_not_json | 30 | 30 |
| row_deleted | 30 | 30 |
| type_changed | 30 | 30 |
| hash_overwritten | 30 | 30 |

Corruption: 150/150 detected, 150 at the exact record. Valid prefix rebuilt exactly in 144 sessions; 144 repaired and finished with the expected repository; 6 unrecoverable (first record damaged). After repair a mean of 9.53 steps were kept from the log and 8.12 ran again.

### Locating the planted bad step

| Kind | Sessions | Ranked first | Ranked in top 3 | Steps opened with ranking (mean) | Steps opened reading in order (mean) | Steps re-run with no log (mean) |
| --- | --- | --- | --- | --- | --- | --- |
| wrong_file | 40 | 34 | 40 | 1.15 | 9.35 | 16.95 |
| destructive | 40 | 32 | 40 | 1.2 | 10.25 | 19.7 |
| wrong_args | 40 | 30 | 40 | 1.25 | 11.95 | 18.2 |
| all | 120 | 96 | 120 | 1.2 | 10.52 | 18.28 |

Computing the ranking took a median of 0.0449 ms. That is machine time; the time a person needs to read a step was not measured. Mean rank by variant: bad_path 1.2, destructive 1.2, mv_wrong_destination 1.0, rm_wrong_file 1.2, wrong_file 1.15, wrong_value 1.6.

### Other scenarios

| Scenario | Result |
| --- | --- |
| Two adapters, same tasks | 150/150 identical step sequences; 150/150 both reach the expected repository |
| Stop at a random step, approve from a new manager, continue | 150/150 correct; 0 duplicate executions |
| Rewind a finished session to a random step and resume | 79/150 correct; 0 steps before the point executed again; 1179 steps replayed from the log; 0 extra external effects |
| Policy gate only (no knowledge of planted positions) | 38/60 planted steps stopped before running; 57 pauses on steps that were fine out of 1757 actions; 128/150 tasks end correct |
| Scripted transient model errors at 20% | 477 errors injected; 150/150 sessions completed correctly |
| Load: 120 sessions, 16 concurrent clients, one SSE reader each | 120/120 correct with an ordered stream; 255.3 steps/s; SSE lag p50 27.0 ms, p95 52.4 ms, max 611.6 ms |
| Cost of logging | 2.268 ms per step against 0.929 ms for the baseline (median); 3.17 log records and about 2248 bytes per step |

The rules and the dataset were written together; this shows what the rules cover, not how they would do on real agent traffic.
<!-- results:end -->

### Results: real model on Amazon Bedrock (subset)

<!-- bedrock:start -->
Source: [`bench/results/results_bedrock.json`](bench/results/results_bedrock.json). These runs use a real model and are separate from the scripted results above.

**Real model: `us.anthropic.claude-sonnet-4-6`** (us-west-2), run 2026-12-08T21:54:36+0530. 2 tasks on the control plane, 0 on the baseline, 10 model calls (0 throttled calls retried), 10586 input and 631 output tokens, estimated cost $0.041 at $3.0/$15.0 per million tokens. Real model, no script and no planted steps. The baseline ran on fewer tasks than the control plane. Baseline cells marked 'derived' were computed from the control plane's log, not run. The reviewer is scripted and approves every step the policy gate stops. 1 runs did not finish and are listed in the results file.

| Measure | Control plane | Baseline (no log) |
| --- | --- | --- |
| Tasks finished with the check passing | 2/2 | 0/0 |
| Final repository byte-identical to the scripted reference | 2/2 | 0/0 |
| Sessions with an injected runner abort | 2/2 | not applicable |
| Rebuilt state equals the workspace on disk before the aborted step | 1/2 | no state kept |
| Model calls made while rebuilding state | 0 | 0.5 per session would be repeated (derived: calls made before the abort) |
| Completed steps executed again after recovery | 1 | 1.0 per session would be repeated (derived) |
| In-flight steps run again after recovery | 0 | not applicable |
| Replay mismatches (logged digest differs from folded state) | 0 | not applicable |
| Steps per task, mean | 8.0 | n/a |
| Model calls per task, mean | 2.5 | n/a |
| Policy gate pauses on model-proposed steps (all approved by the scripted reviewer) | 0 | not applicable |
<!-- bedrock:end -->

To reproduce: `AWS_PROFILE=<profile> bench/run_bedrock.sh --tasks 24 --baseline-tasks 8`. The profile, region
(`AWS_REGION`) and model (`BEDROCK_MODEL_ID`) are read from the environment.

## Reading the results

- Logging by itself fixes nothing. With no intervention the control plane and the baseline end in the same
  state on every task; what the log buys is the ability to stop, correct and continue.
- Against a baseline that notices the problem only at the end, fixing a step after the fact saves a
  meaningful share of the steps. Against a baseline that happens to notice right after the bad step ran, the
  saving in steps is small (both percentages are in the table). The larger difference there is in what gets
  repeated: the baseline re-runs every
  earlier side effect and repeats external publishes, the control plane repeats none.
- Stopping the step at a gate before it runs is cheaper than either, but needs the gate to stop at the right
  step. The benchmark's reviewer knows the planted position. The policy rules on their own catch recursive
  deletes and most wrong-file edits and none of the wrong-argument commands.
- The suspect ranking looks good on this dataset partly because the rules and the planted steps were written
  by the same person. Treat it as a description of what the rules cover.

## Engineering trade-offs

| Decision | Why | Cost |
| --- | --- | --- |
| The log is the only source of truth; the workspace directory is derived from it | One recovery path for pause, intervention, crash and repair; unlogged effects of a crashed step are discarded by construction | Every tool result stores the full new content of each file it changed, so log size grows with file size; fine for text files of a few kilobytes, wrong for large or binary files |
| Runner exits on every stop and a new one rebuilds from the log | Resume is exercised constantly instead of only in failures | Each resume costs a full rebuild that grows linearly with the log (see the reconstruction table); no snapshots yet |
| Write `exec_started` before running a tool, accept re-running an in-flight step | Simple, no two-phase protocol with the tool | Exactly-once holds for workspace effects (rebuilt) and for external effects that accept an idempotency key; an external system without one would see the effect twice |
| Rewind instead of branching | A linear, append-only log with one chain is easy to verify and to fold | Only one line of history is live; external effects of superseded steps are not undone |
| Hash chain per session, verified on every read | Detects damaged, missing and truncated records at the exact position | Verification is O(n) per read and the largest part of rebuild time for long sessions; not tamper-proof against a writer who recomputes every hash |
| Repair by truncating at the first bad record | Keeps the valid prefix and loses nothing silently (removed records go to a quarantine table) | Steps after the damaged record run again; a damaged first record is unrecoverable because it holds the initial repository |
| SSE implemented by polling SQLite every 50 ms | Works across restarts and reconnects with `Last-Event-ID`, no in-memory broker to lose | Delivery lag up to the poll interval plus queueing under load; one query per open stream per tick |
| One thread per running session, SQLite with `BEGIN IMMEDIATE` appends | Small and easy to reason about | A single writer at a time for the whole database; see the load row for measured throughput |
| `synchronous=NORMAL` by default | Survives process kill, which is the failure tested | A power loss can drop the last transactions; `ASCP_SQLITE_SYNC=FULL` is available |
| Tools are an in-process command set, not a shell | Destructive commands in the benchmark can only touch the session workspace | It is not a real sandbox for arbitrary programs |
| Decisions apply to action steps only | A reasoning step has no effect to approve or change | To redirect an agent's plan a reviewer edits or rejects the next action |
| SQLite only | The brief asks for SQLite persistence | No Postgres option, and one server process per database: a fencing token stops two runners from interleaving one session's log, but two servers would still share workspace directories |
| No authentication | Out of scope for the measurement | The `actor` field in a decision is whatever the caller sends |

## Not verified

- Docker is not installed on the development machine. `Dockerfile` and `docker-compose.yml` have not been
  built or run.
- The CI workflow has not run (the repository has not been pushed).
- The real-model run covers a small subset and one model; see its section for exactly what ran.
- Reviewer behaviour is scripted in every benchmark. No measurement here involves a person.

## Layout

```
src/agent_step_control/   server: store, replay, runner, adapters, agents, tools, API
src/agent_step_control/baseline/   the no-log baseline
tests/unit  tests/integration
bench/      generate_dataset.py, run_benchmark.py, scenarios/, run_bedrock.sh, dataset/, results/
ui/         static UI (index.html, app.js, styles.css, data/)
doc/        system_design.md, api.md, architecture.excalidraw
```

## License

MIT
