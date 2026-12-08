/* Static UI. Reads data/results.json and data/traces/*.json. When the API is reachable on the same
   origin it also offers live sessions (start, pause, approve, edit, reject, resume) over REST and SSE. */
"use strict";

const $ = (sel, root = document) => root.querySelector(sel);
const put = (n, ...kids) => {
  for (const c of kids.flat(Infinity)) if (c !== null && c !== undefined && c !== false) n.append(c);
  return n;
};
const el = (tag, attrs = {}, ...children) => {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) {
    if (v === null || v === undefined || v === false) continue;
    if (k === "class") n.className = v;
    else if (k === "text") n.textContent = v;
    else if (k.startsWith("on")) n.addEventListener(k.slice(2), v);
    else n.setAttribute(k, v === true ? "" : v);
  }
  put(n, children);
  return n;
};
const getJSON = async (url, opts) => {
  const r = await fetch(url, opts);
  if (!r.ok) throw new Error(`${url}: ${r.status} ${(await r.text()).slice(0, 300)}`);
  return r.json();
};

const state = { mode: "recorded", traces: [], current: null, open: new Set(), live: false, liveId: null, stream: null, tasks: [] };

/* ---------- theme ---------- */
const themeBtn = $("#theme");
const syncTheme = () => { themeBtn.textContent = document.documentElement.dataset.theme === "dark" ? "Light theme" : "Dark theme"; };
themeBtn.addEventListener("click", () => {
  const next = document.documentElement.dataset.theme === "dark" ? "light" : "dark";
  document.documentElement.dataset.theme = next;
  localStorage.setItem("ascp-theme", next);
  syncTheme();
});
syncTheme();

/* ---------- step rendering ---------- */
const KIND = { reasoning: "Reasoning", file_diff: "File diff", tool_call: "Tool call" };

function describe(kind, p) {
  if (!p) return "";
  if (kind === "reasoning") return p.text;
  if (kind === "file_diff") {
    const lines = (p.diff || "").split("\n");
    const add = lines.filter(l => l.startsWith("+") && !l.startsWith("+++")).length;
    const del = lines.filter(l => l.startsWith("-") && !l.startsWith("---")).length;
    return `${p.path}  +${add} -${del}`;
  }
  if (p.tool === "read_file") return `read ${p.args.path}`;
  if (p.tool === "publish") return `publish ${p.args.artifact}`;
  return (p.args.argv || []).join(" ");
}

function diffView(diff) {
  const pre = el("pre", { class: "diff" });
  for (const line of (diff || "").replace(/\n$/, "").split("\n")) {
    let cls = "";
    if (line.startsWith("+++") || line.startsWith("---")) cls = "file";
    else if (line.startsWith("@@")) cls = "hunk";
    else if (line.startsWith("+")) cls = "add";
    else if (line.startsWith("-")) cls = "del";
    put(pre, el("span", { class: cls, text: line || " " }));
  }
  return pre;
}

function payloadView(kind, p) {
  if (kind === "file_diff") return [el("p", { class: "mono", text: p.path }), diffView(p.diff)];
  if (p.tool === "run") return el("pre", { class: "wrap", text: "$ " + p.args.argv.join(" ") });
  return el("pre", { class: "wrap", text: JSON.stringify({ tool: p.tool, ...p.args }, null, 2) });
}

function resultView(r) {
  if (!r) return el("p", { class: "small", text: "No result yet." });
  if (r.rejected) return el("p", { class: "small", text: "Not executed. The agent was told the step was rejected" + (r.output ? `: "${r.output}"` : ".") });
  const out = (r.output || "").length > 1400 ? r.output.slice(0, 1400) + "\n[truncated]" : (r.output || "(no output)");
  const bits = [el("pre", { class: "wrap", text: out })];
  const meta = [`exit code ${r.exit_code}`];
  if (r.files_changed && r.files_changed.length) meta.push(`changed: ${r.files_changed.join(", ")}`);
  if (r.meta && r.meta.dedup) meta.push("external publish deduplicated by idempotency key");
  if (r.recovered_inflight) meta.push("ran again after a crash left the first attempt without a result");
  bits.push(el("p", { class: "small", text: meta.join("; ") }));
  return bits;
}

function chips(s) {
  const out = [];
  const d = s.decision, r = s.result;
  if (s.awaiting) out.push(el("span", { class: "chip mark", text: "waiting for a decision" }));
  if (d && d.decision === "edit") out.push(el("span", { class: "chip mark", text: "edited" }));
  if (d && d.decision === "reject") out.push(el("span", { class: "chip bad", text: "rejected" }));
  if (d && d.decision === "approve" && d.actor !== "auto") out.push(el("span", { class: "chip mark", text: "approved by reviewer" }));
  if (r && r.recovered_inflight) out.push(el("span", { class: "chip mark", text: "in flight at crash" }));
  if (r && !r.rejected && r.exit_code !== null && s.kind !== "reasoning")
    out.push(el("span", { class: "chip " + (r.exit_code === 0 ? "ok" : "bad"), text: r.exit_code === 0 ? "ok" : `exit ${r.exit_code}` }));
  return out;
}

function stepBody(s) {
  const body = el("div", { class: "body" });
  if (s.kind === "reasoning") {
    put(body, el("p", { text: s.payload.text }));
  } else {
    const d = s.decision || {};
    const prior = (s.prior || [])[s.prior.length - 1];
    if (d.decision === "edit" || prior) {
      const before = el("div", {}, el("h5", { text: d.decision === "edit" ? "Proposed by the agent" : "First attempt" }), payloadView(s.kind, s.payload));
      if (prior && prior.result) put(before, el("h4", { text: "What happened when it ran" }), resultView(prior.result));
      else if (d.decision === "edit") put(before, el("p", { class: "small", text: "Never executed in this form." }));
      const label = d.decision === "edit" ? "Edited by " + d.actor : d.decision === "reject" ? "Rejected by " + d.actor : "Run again after rewind";
      const after = el("div", { class: "now" }, el("h5", { text: label }));
      if (d.decision === "edit") put(after, payloadView(s.kind, d.edited));
      if (d.note) put(after, el("p", { class: "small", text: `Note: "${d.note}"` }));
      put(after, el("h4", { text: "Result" }), resultView(s.result));
      put(body, el("h4", { text: "Original and replacement" }), el("div", { class: "versus" }, before, after));
    } else {
      put(body, el("h4", { text: s.kind === "file_diff" ? "Proposed change" : "Call" }), payloadView(s.kind, s.payload));
      if (d.decision) {
        const who = d.actor === "auto" ? "Approved automatically (no gate applied to this step)." : `${d.decision === "reject" ? "Rejected" : "Approved"} by ${d.actor}.`;
        put(body, el("p", { class: "small", text: who + (d.note ? ` Note: "${d.note}"` : "") }));
      }
      if (s.awaiting) put(body, el("p", { class: "small", text: "Stopped here: " + s.awaiting.join("; ") + "." }));
      put(body, el("h4", { text: "Result" }), resultView(s.result));
    }
    if (state.mode === "live") put(body, actionsFor(s));
  }
  if (s.native) put(body, el("details", { class: "native" }, el("summary", { text: "Native event from the agent backend" }), el("pre", { class: "wrap", text: JSON.stringify(s.native, null, 2) })));
  return body;
}

function stepItem(s) {
  const touched = s.awaiting || (s.decision && s.decision.actor !== "auto") || (s.prior && s.prior.length) || (s.result && s.result.recovered_inflight);
  const open = state.open.has(s.index);
  const li = el("li", { class: `step kind-${s.kind}${touched ? " touched" : ""}`, "data-open": String(open) });
  const what = describe(s.kind, s.payload);
  const btn = el("button", { type: "button", "aria-expanded": String(open), onclick: () => { open ? state.open.delete(s.index) : state.open.add(s.index); renderTape(); } },
    el("span", { class: "kind", text: KIND[s.kind] }),
    el("span", { class: "what" + (s.kind === "reasoning" ? "" : " mono"), text: what }),
    el("span", { class: "chips" }, chips(s)));
  put(li, el("span", { class: "n", text: String(s.index), "aria-hidden": "true" }), btn);
  if (open) put(li, stepBody(s));
  return li;
}

/* ---------- markers: things that happened to the session ---------- */
function markerItem(e, doc) {
  const p = e.payload;
  let cls = "", content;
  if (e.type === "recovered") {
    content = [el("strong", { text: "Server restarted. " }), "State was rebuilt from the log and the session continued from this point."];
  } else if (e.type === "rewind") {
    const gone = doc.events.filter(x => ["reasoning", "file_diff", "tool_call"].includes(x.type) && x.seq < e.seq && x.payload.index > p.to_index && !doc.steps.some(s => s.seq === x.seq));
    const list = el("ul", { class: "superseded", hidden: true }, gone.map(x => el("li", { text: `${x.payload.index}  ${describe(x.type, x.payload.payload)}` })));
    const toggle = el("button", { class: "link", type: "button", text: `Show the ${gone.length} superseded steps`, onclick: () => { list.hidden = !list.hidden; } });
    content = [el("strong", { text: `Reviewer intervened on step ${p.to_index}. ` }),
      `Steps 0 to ${p.to_index - 1} were replayed from the log, not run again. Everything after step ${p.to_index} from the earlier run was set aside. `, gone.length ? toggle : null, list];
  } else if (e.type === "paused") {
    cls = "plain"; content = `Paused: ${p.reason}.`;
  } else if (e.type === "resumed") {
    cls = "plain"; content = `Resumed by ${p.actor}.`;
  } else if (e.type === "repaired") {
    content = [el("strong", { text: "Log repaired. " }), `Verification failed at record ${p.removed_from_seq} (${p.reason}). ${p.removed} records from there on were moved to quarantine; the steps below ran again from the valid prefix.`];
  } else if (e.type === "agent_error") {
    cls = "plain"; content = `Agent backend error, attempt ${p.attempt}: ${p.message}`;
  } else if (e.type === "completed") {
    cls = p.check_passed ? "end" : "fail";
    content = [el("strong", { text: p.check_passed ? "Finished. Check passed. " : "Finished. Check failed. " }),
      doc.task ? (p.digest === doc.task.expected_digest ? "Repository matches the expected state." : "Repository does not match the expected state.") : "",
      p.check_passed ? null : el("pre", { class: "wrap", text: p.check_output })];
  } else if (e.type === "failed") {
    cls = "fail"; content = [el("strong", { text: "Failed. " }), p.reason];
  } else return null;
  return el("li", { class: "marker " + cls }, el("div", {}, content));
}

function renderTape() {
  const doc = state.current;
  const tape = $("#tape");
  tape.replaceChildren();
  if (!doc) return;
  const bySeq = new Map(doc.steps.map(s => [s.seq, s]));
  let first = true;
  for (const e of doc.events) {
    if (bySeq.has(e.seq)) { put(tape, stepItem(bySeq.get(e.seq))); continue; }
    if (e.type === "resumed" && first) { first = false; continue; }
    // a 'completed' that was later rewound is still worth showing: it is why the reviewer stepped in
    const m = markerItem(e, doc);
    if (m) put(tape, m);
  }
  if (!doc.events.length) put(tape, el("li", { class: "marker plain" }, el("div", { text: "No events yet." })));
}

function renderFacts() {
  const doc = state.current;
  const box = $("#facts");
  box.replaceChildren();
  if (!doc) return;
  const s = doc.session;
  const touched = doc.steps.filter(x => x.decision && x.decision.actor !== "auto").map(x => x.index);
  put(box, el("h3", { text: doc.title || `Live session ${s.id}` }));
  if (doc.description) put(box, el("p", { text: doc.description }));
  put(box, el("p", { class: "task", text: s.instruction || (doc.task && doc.task.instruction) || "" }));
  const rows = [["Status", s.status], ["Adapter", s.adapter], ["Model", s.model], ["Steps", String(s.steps)], ["Log records", String(s.events)],
    ["Reviewer acted on", touched.length ? "step " + touched.join(", ") : "nothing"]];
  if (doc.task && doc.task.planted) rows.push(["Planted bad step", `step ${doc.task.planted.index} (${doc.task.planted.kind.replace("_", " ")})`]);
  if (s.final) rows.push(["Final repository", doc.task ? (s.final.digest === doc.task.expected_digest ? "matches expected" : "differs from expected") : s.final.digest.slice(0, 12)]);
  const dl = el("dl");
  for (const [k, v] of rows) put(dl, el("dt", { text: k }), el("dd", { text: v }));
  put(box, dl);
}

function show(doc, openDefaults = true) {
  state.current = doc;
  if (openDefaults) {
    state.open = new Set();
    const t = doc.steps.find(x => (x.decision && x.decision.actor !== "auto") || x.awaiting) || doc.steps.find(x => x.result && x.result.recovered_inflight);
    if (t) state.open.add(t.index);
  }
  renderFacts();
  renderTape();
}

/* ---------- picker ---------- */
function renderPicker(selected) {
  const picker = $("#picker");
  picker.replaceChildren();
  for (const t of state.traces) {
    put(picker, el("button", { type: "button", role: "tab", "aria-selected": String(selected === t.name), onclick: () => selectTrace(t.name) },
      t.title, el("small", { text: `recorded, ${t.adapter}, ${t.steps} steps` })));
  }
  if (state.live) {
    put(picker, el("button", { type: "button", role: "tab", "aria-selected": String(selected === "__live"), onclick: selectLive },
      "Live session", el("small", { text: "runs on this server" })));
  }
}

async function selectTrace(name) {
  stopStream();
  state.mode = "recorded";
  $("#live-bar").hidden = true;
  const t = state.traces.find(x => x.name === name);
  renderPicker(name);
  try {
    show(await getJSON("data/" + t.file));
  } catch (e) {
    $("#tape").replaceChildren(el("li", { class: "marker fail" }, el("div", { text: `Could not load ${t.file}. ${e.message}` })));
  }
}

/* ---------- live sessions ---------- */
function stopStream() { if (state.stream) { state.stream.close(); state.stream = null; } }

async function refreshLive() {
  if (!state.liveId) return;
  try {
    const doc = await getJSON(`/api/sessions/${state.liveId}/export`);
    show(doc, false);
    $("#live-status").textContent = doc.session.status;
    $("#btn-pause").disabled = doc.session.status !== "running" && doc.session.status !== "awaiting_decision";
    $("#btn-resume").disabled = doc.session.status !== "paused";
  } catch (e) {
    $("#live-status").textContent = e.message;
  }
}

function follow(id) {
  stopStream();
  state.liveId = id;
  let timer = null;
  const es = new EventSource(`/api/sessions/${id}/stream`);
  es.onmessage = null;
  const bump = () => { clearTimeout(timer); timer = setTimeout(refreshLive, 80); };
  for (const t of ["session_created", "reasoning", "file_diff", "tool_call", "tool_result", "decision", "awaiting_decision", "exec_started",
    "paused", "resumed", "recovered", "rewind", "completed", "failed", "repaired", "pause_requested", "agent_error"]) es.addEventListener(t, bump);
  state.stream = es;
  refreshLive();
}

const post = (path, body) => getJSON(path, { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify(body || {}) });

async function act(fn) {
  try { await fn(); } catch (e) { alert(e.message); }
  refreshLive();
}

function actionsFor(s) {
  const doc = state.current;
  const status = doc.session.status;
  const box = el("div", { class: "actions" });
  if (status === "running") { put(box, el("p", { class: "small", text: "Pause the session to intervene on this step." })); return box; }
  const pending = doc.session.pending_step === s.index && !s.decision;
  const note = el("input", { type: "text", placeholder: "Note for the log (optional)", "aria-label": "Note" });
  const editor = el("textarea", { hidden: true, "aria-label": "Edited step as JSON", spellcheck: "false" });
  editor.value = JSON.stringify((s.decision && s.decision.edited) || s.payload, null, 2);
  const send = (decision) => act(async () => {
    const body = { decision, note: note.value, resume: true };
    if (decision === "edit") body.edited = JSON.parse(editor.value);
    await post(`/api/sessions/${doc.session.id}/steps/${s.index}/decision`, body);
  });
  const editBtn = el("button", { class: "btn", type: "button", text: "Edit step", onclick: () => {
    if (editor.hidden) { editor.hidden = false; editBtn.textContent = "Run edited step"; } else send("edit");
  } });
  put(box, note,
    el("button", { class: "btn primary", type: "button", text: pending ? "Approve" : "Run again from here", onclick: () => send("approve") }),
    editBtn,
    el("button", { class: "btn danger", type: "button", text: "Reject step", onclick: () => send("reject") }),
    editor);
  if (!pending) put(box, el("p", { class: "small", text: `Acting on this step rewinds the session to it. Steps 0 to ${s.index - 1} are replayed from the log; later steps run again.` }));
  return box;
}

async function selectLive() {
  state.mode = "live";
  renderPicker("__live");
  const bar = $("#live-bar");
  bar.hidden = false;
  if (!bar.childElementCount) {
    if (!state.tasks.length) state.tasks = await getJSON("/api/tasks");
    const task = el("select", { id: "live-task", "aria-label": "Task" }, state.tasks.map(t =>
      el("option", { value: t.task_id, text: `${t.task_id}, ${t.steps} steps${t.planted ? `, planted ${t.planted.kind.replace("_", " ")} at ${t.planted.index}` : ""}` })));
    const adapter = el("select", { id: "live-adapter", "aria-label": "Adapter" }, el("option", { text: "converse-tools" }), el("option", { text: "jsonl-events" }));
    const gate = el("select", { id: "live-gate", "aria-label": "Gate" },
      el("option", { value: "policy", text: "Stop on flagged steps" }), el("option", { value: "review_all", text: "Stop on every action" }), el("option", { value: "auto", text: "Do not stop" }));
    put(bar, task, adapter, gate,
      el("button", { class: "btn primary", type: "button", text: "Start session", onclick: () => act(async () => {
        const g = gate.value === "policy" ? { mode: "auto", policy: true } : { mode: gate.value };
        const r = await post("/api/sessions", { task_id: task.value, adapter: adapter.value, gate: g, step_delay_ms: 250 });
        follow(r.id);
      }) }),
      el("button", { class: "btn", id: "btn-pause", type: "button", text: "Pause", disabled: true, onclick: () => act(() => post(`/api/sessions/${state.liveId}/pause`)) }),
      el("button", { class: "btn", id: "btn-resume", type: "button", text: "Resume", disabled: true, onclick: () => act(() => post(`/api/sessions/${state.liveId}/resume`)) }),
      el("span", { class: "status", id: "live-status", text: "no session" }));
  }
  if (state.liveId) follow(state.liveId);
  else { state.current = null; $("#facts").replaceChildren(el("p", { text: "Pick a task and start a session. Tasks with a planted bad step are labelled." })); $("#tape").replaceChildren(); }
}

/* ---------- results ---------- */
const fmt = (n, d = 1) => Number(n).toLocaleString("en-US", { maximumFractionDigits: d });
function table(caption, head, rows, cls = "") {
  const t = el("table", { class: cls }, el("caption", { text: caption }),
    el("thead", {}, el("tr", {}, head.map(h => el("th", { class: h.num ? "num" : "", text: h.t || h })))),
    el("tbody", {}, rows.map(r => el("tr", {}, r.map((c, i) => {
      const h = head[i];
      const td = el("td", { class: (h.num ? "num " : "") + (h.cls || ""), "data-l": h.l || null });
      put(td, c instanceof Node ? c : String(c));
      return td;
    })))));
  return el("div", { class: "tablewrap" }, t);
}

function renderResults(res) {
  const m = res.meta, s = res.scenarios;
  $("#model-note").textContent = `Agent steps on this page come from a ${m.model}; no language model was called for them. Recovery, replay and execution counts are measurements of the control plane itself.`;
  $("#foot-note").textContent = `Scripted-model results generated ${m.generated_at} on ${m.platform} (Python ${m.python}), dataset seed ${m.seed}, ${m.dataset.tasks} tasks, commit ${m.code_commit || "n/a"}. ${m.model_note}`;
  $("#summary").replaceChildren(table(`Control plane and baseline on the same ${m.dataset.tasks} tasks (${m.model})`,
    ["Measure", { t: "Control plane", l: "Control plane" }, { t: "Baseline: no log, restart to correct", l: "Baseline" }, { t: "Note", cls: "note" }],
    res.summary.map(r => [r.metric, r.control_plane, r.baseline, r.note]), "summary"));

  const rows = s.reconstruction_scaling.rows.filter(r => r.adapter === "converse-tools");
  const max = Math.max(...rows.map(r => r.total_ms));
  $("#scaling").replaceChildren(table("Time to rebuild a session from its log, by length",
    [{ t: "Steps", num: true }, { t: "Log records", num: true }, { t: "Total ms", num: true }, "", { t: "Verify + load", num: true }, { t: "Fold", num: true }, { t: "Write files", num: true }, { t: "Restore agent", num: true }],
    rows.map(r => [fmt(r.steps, 0), fmt(r.events, 0), fmt(r.total_ms, 2), el("span", { class: "bar", style: `width:${Math.max(2, 90 * r.total_ms / max)}px` }),
      fmt(r.load_verify_ms, 2), fmt(r.fold_ms, 2), fmt(r.materialize_ms, 2), fmt(r.adapter_restore_ms, 2)])),
    el("p", { class: "small", text: `Median of ${s.reconstruction_scaling.repeats} runs, converse-tools adapter. No tool runs and the model is not called during a rebuild.` }));

  const cp = s.crash_points, kr = s.kill_restart, co = s.corruption;
  const frows = Object.entries(cp).map(([k, v]) => [`Runner aborted ${k.replace("_", " ")}`, v.sessions, `${v.state_reconstructed_exactly}/${v.sessions}`, `${v.correct_final_repo}/${v.sessions}`, v.inflight_steps_rerun, v.completed_steps_reexecuted, v.extra_external_effects]);
  frows.push([`Server process killed with SIGKILL, ${kr.kills} times`, kr.sessions, `${kr.reconstructed_exactly_total}/${kr.reconstruction_checks_total}`, `${kr.correct_final_repo}/${kr.sessions}`, kr.inflight_steps_rerun, kr.completed_steps_reexecuted, kr.extra_external_effects]);
  $("#faults").replaceChildren(table("Injected failures",
    ["Failure", { t: "Sessions", num: true }, { t: "State rebuilt exactly", num: true }, { t: "Final repo correct", num: true }, { t: "In-flight steps run again", num: true }, { t: "Completed steps run again", num: true }, { t: "Extra external effects", num: true }], frows),
    el("p", { class: "small", text: `Corrupted records: ${co.detected}/${co.sessions} detected, ${co.detected_at_exact_record} at the exact record; ${co.repaired_and_completed_correct} repaired and finished correctly; ${co.unrecoverable_first_record} unrecoverable because the first record was damaged. Server restart to healthy: median ${fmt(kr.restart_to_healthy_ms.p50, 0)} ms including Python start-up.` }));

  const loc = s.planted_fixes.locate;
  $("#locate").replaceChildren(table("Finding the planted bad step in a finished session",
    ["Kind", { t: "Sessions", num: true }, { t: "Ranked first", num: true }, { t: "Steps opened, ranking", num: true }, { t: "Steps opened, in order", num: true }, { t: "Steps re-run, no log", num: true }],
    ["wrong_file", "destructive", "wrong_args", "all"].map(k => [k.replace("_", " "), loc[k].sessions, `${loc[k].rank_1}/${loc[k].sessions}`, fmt(loc[k].steps_opened_with_ranking.mean, 2), fmt(loc[k].steps_opened_reading_log_in_order.mean, 2), fmt(loc[k].steps_rerun_without_log.mean, 2)])),
    el("p", { class: "small", text: `Means. Computing the ranking took a median of ${fmt(loc.all.ranking_compute_ms.p50, 3)} ms; this is machine time, not the time a person needs to read a step. Policy gate alone stopped ${s.policy_gate.planted_caught_total}/${s.policy_gate.planted_total} planted steps before they ran, with ${s.policy_gate.pauses_on_steps_that_were_fine} pauses on steps that were fine out of ${fmt(s.policy_gate.action_steps, 0)} actions.` }));

  const ld = s.load, un = s.unattended;
  $("#load").replaceChildren(table("Load: concurrent sessions over HTTP with one SSE reader each",
    ["Measure", { t: "Value", num: true }],
    [["Sessions / concurrent clients", `${ld.sessions} / ${ld.concurrent_clients}`], ["Sessions finished with expected repository and ordered stream", `${ld.sessions_completed_with_expected_repo_and_ordered_stream}/${ld.sessions}`],
      ["Steps per second", fmt(ld.steps_per_s)], ["Log records streamed per second", fmt(ld.events_per_s)],
      ["Create session, p50 / p95 ms", `${fmt(ld.create_session_ms.p50)} / ${fmt(ld.create_session_ms.p95)}`],
      ["SSE delivery lag, p50 / p95 / max ms", `${fmt(ld.sse_delivery_lag_ms.p50)} / ${fmt(ld.sse_delivery_lag_ms.p95)} / ${fmt(ld.sse_delivery_lag_ms.max)}`],
      ["Time per step in process, control plane / baseline, median ms", `${fmt(un.control_plane_ms_per_step.p50, 3)} / ${fmt(un.baseline_ms_per_step.p50, 3)}`]]),
    el("p", { class: "small", text: ld.note }));
}

function renderBedrock(b) {
  const box = $("#bedrock");
  if (!b) {
    box.replaceChildren(el("h3", { text: "Real model results" }), el("p", { text: "Bedrock results: not yet run. bench/run_bedrock.sh runs a subset of the tasks against Amazon Bedrock and writes data/results_bedrock.json." }));
    return;
  }
  const blocks = [el("h3", { text: "Real model subset (not scripted)" })];
  for (const r of (b.runs || [b])) {
    const c = r.control_plane, n = r.baseline;
    blocks.push(el("p", { text: `${r.meta.model}. ${r.meta.tasks} tasks, run ${r.meta.generated_at}. ${r.meta.note}` }),
      table(`Real model: ${r.meta.model_id}`, ["Measure", { t: "Control plane", num: true }, { t: "Baseline (no log)", num: true }],
        r.rows.map(x => [x.metric, x.control_plane, x.baseline])));
    void c; void n;
  }
  box.replaceChildren(...blocks);
}

/* ---------- boot ---------- */
(async function boot() {
  try { renderResults(await getJSON("data/results.json")); }
  catch (e) { $("#model-note").textContent = "data/results.json is missing. Run the benchmark to produce it."; }
  try { renderBedrock(await getJSON("data/results_bedrock.json")); } catch (e) { renderBedrock(null); }
  try { state.traces = await getJSON("data/traces/index.json"); } catch (e) { state.traces = []; }
  try { const h = await getJSON("/api/health"); state.live = h.status === "ok"; } catch (e) { state.live = false; }
  if (state.traces.length) selectTrace(state.traces[0].name);
  else renderPicker(null);
})();
