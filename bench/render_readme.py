"""Rewrite the generated sections of README.md from the results files. No number is typed by hand.

    uv run python -m bench.render_readme
"""

from __future__ import annotations

import json
import re

from bench.common import ROOT


def md_table(head: list[str], rows: list[list[object]]) -> str:
    out = ["| " + " | ".join(head) + " |", "| " + " | ".join("---" for _ in head) + " |"]
    out += ["| " + " | ".join(str(c).replace("|", "\\|") for c in r) + " |" for r in rows]
    return "\n".join(out)


def scripted() -> str:
    doc = json.loads((ROOT / "bench" / "results" / "results.json").read_text())
    m, s = doc["meta"], doc["scenarios"]
    parts = [
        f"Model: **{m['model']}**. {m['model_note']}",
        f"Run {m['generated_at']}, Python {m['python']}, {m['platform']}; dataset seed {m['seed']}, "
        f"{m['dataset']['tasks']} tasks ({m['dataset']['by_kind']['clean']} clean, "
        f"{m['dataset']['tasks'] - m['dataset']['by_kind']['clean']} with one planted bad step), "
        f"{m['dataset']['min_steps']} to {m['dataset']['max_steps']} steps each; code at commit "
        f"`{m['code_commit']}`. Source: [`bench/results/results.json`](bench/results/results.json).",
        md_table(["Measure", "Control plane", "Baseline (no log, restart to correct)", "Note"],
                 [[r["metric"], r["control_plane"], r["baseline"], r["note"]] for r in doc["summary"]]),
    ]
    rows = [r for r in s["reconstruction_scaling"]["rows"]]
    parts.append("### State reconstruction time by session length\n\n" + md_table(
        ["Steps", "Log records", "Adapter", "Total ms", "Verify + load", "Fold", "Write files", "Restore agent"],
        [[r["steps"], r["events"], r["adapter"], r["total_ms"], r["load_verify_ms"], r["fold_ms"],
          r["materialize_ms"], r["adapter_restore_ms"]] for r in rows])
        + f"\n\nMedian of {s['reconstruction_scaling']['repeats']} reconstructions. "
        + s["reconstruction_scaling"]["note"])
    cp, kr, co = s["crash_points"], s["kill_restart"], s["corruption"]
    frows = [[f"Runner aborted `{k}`", v["sessions"], f"{v['state_reconstructed_exactly']}/{v['sessions']}",
              f"{v['correct_final_repo']}/{v['sessions']}", v["inflight_steps_rerun"],
              v["completed_steps_reexecuted"], v["extra_external_effects"]] for k, v in cp.items()]
    frows.append([f"Server killed with SIGKILL ({kr['kills']} kills)", kr["sessions"],
                  f"{kr['reconstructed_exactly_total']}/{kr['reconstruction_checks_total']} checks",
                  f"{kr['correct_final_repo']}/{kr['sessions']}", kr["inflight_steps_rerun"],
                  kr["completed_steps_reexecuted"], kr["extra_external_effects"]])
    parts.append("### Injected failures\n\n" + md_table(
        ["Failure", "Sessions", "State rebuilt exactly", "Final repo correct", "In-flight steps run again",
         "Completed steps run again", "Extra external effects"], frows)
        + f"\n\nKill -9: {kr['running_at_kill_total']} session-kills hit a running session; "
          f"{kr['identical_to_uninterrupted_run']}/{kr['sessions']} sessions finished with the same steps and "
          f"repository as an uninterrupted run; server restart to healthy took a median of "
          f"{kr['restart_to_healthy_ms']['p50']} ms (includes Python start-up). The kill times are random, so "
          "these counts vary between runs.\n\n"
        + md_table(["Corruption type", "Sessions", "Detected"],
                   [[k, v["n"], v["detected"]] for k, v in co["by_type"].items()])
        + f"\n\nCorruption: {co['detected']}/{co['sessions']} detected, {co['detected_at_exact_record']} at the "
          f"exact record. Valid prefix rebuilt exactly in {co['valid_prefix_reconstructed_exactly']} sessions; "
          f"{co['repaired_and_completed_correct']} repaired and finished with the expected repository; "
          f"{co['unrecoverable_first_record']} unrecoverable (first record damaged). After repair a mean of "
          f"{co['steps_kept_from_log']['mean']} steps were kept from the log and "
          f"{co['steps_run_again_after_repair']['mean']} ran again.")
    pf = s["planted_fixes"]
    loc = pf["locate"]
    parts.append("### Locating the planted bad step\n\n" + md_table(
        ["Kind", "Sessions", "Ranked first", "Ranked in top 3", "Steps opened with ranking (mean)",
         "Steps opened reading in order (mean)", "Steps re-run with no log (mean)"],
        [[k, loc[k]["sessions"], loc[k]["rank_1"], loc[k]["rank_le_3"], loc[k]["steps_opened_with_ranking"]["mean"],
          loc[k]["steps_opened_reading_log_in_order"]["mean"], loc[k]["steps_rerun_without_log"]["mean"]]
         for k in ("wrong_file", "destructive", "wrong_args", "all")])
        + f"\n\nComputing the ranking took a median of {loc['all']['ranking_compute_ms']['p50']} ms. That is "
          "machine time; the time a person needs to read a step was not measured. Mean rank by variant: "
        + ", ".join(f"{k} {v['mean_rank']}" for k, v in loc["rank_by_variant"].items()) + ".")
    ri, pg, te, ld, eq, un = (s["random_intervention"], s["policy_gate"], s["transient_errors"], s["load"],
                              s["adapter_equivalence"], s["unattended"])
    p, w = ri["pause_at_random_step"], ri["rewind_to_random_step"]
    parts.append("### Other scenarios\n\n" + md_table(["Scenario", "Result"], [
        ["Two adapters, same tasks", f"{eq['identical_normalised_step_sequences']}/{eq['tasks']} identical step "
         f"sequences; {eq['both_match_expected_repository']}/{eq['tasks']} both reach the expected repository"],
        ["Stop at a random step, approve from a new manager, continue",
         f"{p['correct_final_repo']}/{p['sessions']} correct; {p['duplicate_executions']} duplicate executions"],
        ["Rewind a finished session to a random step and resume",
         f"{w['correct_final_repo']}/{w['sessions']} correct; {w['prefix_steps_reexecuted']} steps before the "
         f"point executed again; {w['steps_replayed_from_log']} steps replayed from the log; "
         f"{w['extra_external_effects']} extra external effects; {w['stopped_again_at_the_configured_breakpoint']} "
         "sessions stopped again at the breakpoint that was still configured and were approved again"],
        ["Policy gate only (no knowledge of planted positions)",
         f"{pg['planted_caught_total']}/{pg['planted_total']} planted steps stopped before running; "
         f"{pg['pauses_on_steps_that_were_fine']} pauses on steps that were fine out of {pg['action_steps']} "
         f"actions; {pg['correct_final_repo']}/{pg['tasks']} tasks end correct"],
        [f"Scripted transient model errors at {te['scripted_error_rate']:.0%}",
         f"{te['transient_errors_injected']} errors injected; {te['completed_with_expected_repo']}/"
         f"{te['sessions']} sessions completed correctly"],
        [f"Load: {ld['sessions']} sessions, {ld['concurrent_clients']} concurrent clients, one SSE reader each",
         f"{ld['sessions_completed_with_expected_repo_and_ordered_stream']}/{ld['sessions']} correct with an "
         f"ordered stream; {ld['steps_per_s']} steps/s; SSE lag p50 {ld['sse_delivery_lag_ms']['p50']} ms, "
         f"p95 {ld['sse_delivery_lag_ms']['p95']} ms, max {ld['sse_delivery_lag_ms']['max']} ms"],
        ["Cost of logging", f"{un['control_plane_ms_per_step']['p50']} ms per step against "
         f"{un['baseline_ms_per_step']['p50']} ms for the baseline (median); {un['events_per_step']} log records "
         f"and about {un['log_bytes_per_step']} bytes per step"],
    ]) + "\n\n" + pg["note"])
    return "\n\n".join(parts)


def bedrock() -> str:
    p = ROOT / "bench" / "results" / "results_bedrock.json"
    if not p.exists():
        return "Bedrock results: not yet run. `bench/run_bedrock.sh` runs the subset and fills this section."
    parts = []
    for r in json.loads(p.read_text())["runs"]:
        m = r["meta"]
        parts.append(
            f"**Real model: `{m['model_id']}`** ({m['region']}), run {m['generated_at']}. {m['tasks']} tasks on the "
            f"control plane, {m['baseline_tasks']} on the baseline, {m['model_calls']} model calls "
            f"({m.get('throttled_calls_retried', 0)} throttled calls retried), {m['input_tokens']} input and "
            f"{m['output_tokens']} output tokens, estimated cost ${m['estimated_cost_usd']} at "
            f"${m['price_usd_per_mtok']['input']}/${m['price_usd_per_mtok']['output']} per million tokens. "
            f"{m['note']}" + (f" {len(m['errors'])} runs did not finish and are listed in the results file."
                             if m["errors"] else "")
            + "\n\n" + md_table(["Measure", "Control plane", "Baseline (no log)"],
                                [[x["metric"], x["control_plane"], x["baseline"]] for x in r["rows"]]))
    return ("Source: [`bench/results/results_bedrock.json`](bench/results/results_bedrock.json). These runs use a "
            "real model and are separate from the scripted results above.\n\n" + "\n\n".join(parts))


def main() -> None:
    readme = ROOT / "README.md"
    text = readme.read_text()
    for name, body in (("results", scripted()), ("bedrock", bedrock())):
        pattern = re.compile(rf"(<!-- {name}:start -->).*?(<!-- {name}:end -->)", re.S)
        assert pattern.search(text), f"README is missing the {name} markers"
        text = pattern.sub(lambda m, body=body: f"{m.group(1)}\n{body}\n{m.group(2)}", text)
    readme.write_text(text)
    print("README.md updated")


if __name__ == "__main__":
    main()
