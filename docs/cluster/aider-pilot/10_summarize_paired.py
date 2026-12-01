"""Paired S0 vs S1 table for pilot 2: per-task outcomes, discordant-pair counts, S1 tool usage. Descriptive only.

Protocol: docs/experiments/aider-pilot2-protocol-2026-12.md. No p-values, no test statistic, no confidence interval
for the difference and no "better/worse" wording: a 2 x 2 table of counts (the exact McNemar-style counts b and c) and
the per-task rows. Pure standard library; reuses 06_summarize.py for the per-arm views and intervals.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import statistics
import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent


def _load_summ() -> Any:
    spec = importlib.util.spec_from_file_location("_aas_summarize_06_for_pilot2", _HERE / "06_summarize.py")
    if spec is None or spec.loader is None:
        raise SystemExit("06_summarize.py unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules["_aas_summarize_06_for_pilot2"] = module
    spec.loader.exec_module(module)
    return module


summ = _load_summ()
SCORED = ("PASS", "FAIL")
# Fields of meta.json that may differ between the arms; every other field must be equal (same draw, seed, cap, ...).
ARM_FIELDS = frozenset({"arm", "strategy_sha256", "system_prompt_sha256", "run_tests"})


def check_pairing_meta(meta_s0: dict[str, Any], meta_s1: dict[str, Any]) -> None:
    """Refuse unless the two results directories ran the same draw/cap/seed/commit/model and differ only by arm."""
    if meta_s0.get("arm") != "S0" or meta_s1.get("arm") != "S1":
        raise ValueError("meta.json arm labels must be S0 and S1")
    if meta_s0.get("mode") != meta_s1.get("mode") or meta_s0.get("mode") != "scored":
        raise ValueError("both arms must be scored-mode results")
    keys = (set(meta_s0) | set(meta_s1)) - ARM_FIELDS
    different = sorted(k for k in keys if meta_s0.get(k) != meta_s1.get(k))
    if different:
        raise ValueError(f"arms differ in more than the arm-specific fields: {different}")
    if meta_s0.get("strategy_sha256") == meta_s1.get("strategy_sha256"):
        raise ValueError("S0 and S1 have the same strategy hash")
    if meta_s0.get("run_tests") is not None or not isinstance(meta_s1.get("run_tests"), dict):
        raise ValueError("only S1 may carry run_tests parameters")


def check_replicate_meta(meta_s0: dict[str, Any], meta_s0r: dict[str, Any]) -> None:
    """S0r must be S0 again: same strategy and prompt, same everything except the arm label and the model seed root."""
    if meta_s0.get("arm") != "S0" or meta_s0r.get("arm") != "S0r":
        raise ValueError("replicate meta.json arm labels must be S0 and S0r")
    if meta_s0.get("mode") != "scored" or meta_s0r.get("mode") != "scored":
        raise ValueError("both must be scored-mode results")
    different = sorted(k for k in (set(meta_s0) | set(meta_s0r)) - {"arm", "seed_root"}
                       if meta_s0.get(k) != meta_s0r.get(k))
    if different:
        raise ValueError(f"S0 and S0r differ in more than the arm and the seed root: {different}")
    if meta_s0.get("seed_root") == meta_s0r.get("seed_root"):
        raise ValueError("S0r must use a different model seed root than S0")


def _check_same_tasks(labelled: dict[str, list[dict[str, Any]]]) -> None:
    sets = {name: {r["task_id"] for r in rows} for name, rows in labelled.items()}
    names = list(sets)
    for other in names[1:]:
        if sets[other] != sets[names[0]]:
            raise ValueError(
                f"task sets differ: only in {names[0]}: {sorted(sets[names[0]] - sets[other])}; "
                f"only in {other}: {sorted(sets[other] - sets[names[0]])}")
    for name, rows in labelled.items():
        if len({r["task_id"] for r in rows}) != len(rows):
            raise ValueError(f"duplicate task rows in {name}")


def _check_rows(rows: list[dict[str, Any]], arm: str) -> None:
    for key in ("arm", "strategy_sha256", "system_prompt_sha256"):
        values = {row.get(key) for row in rows}
        if len(values) != 1 or None in values:
            raise ValueError(f"{arm} rows are not uniform in {key}: {sorted(map(str, values))}")
    if rows[0]["arm"] != arm:
        raise ValueError(f"rows labelled {rows[0]['arm']} found in the {arm} results")
    origin = {row.get("edit_origin") for row in rows}
    if origin != ({"hand_written"} if arm == "S1" else {None}):
        raise ValueError(f"{arm} rows have unexpected edit_origin {sorted(map(str, origin))}")


def _tokens(row: dict[str, Any]) -> int:
    return sum((row.get("tokens") or {}).values())


def _two_by_two(per_task: list[dict[str, Any]], passed0: Any, passed1: Any) -> dict[str, int]:
    both = sum(1 for t in per_task if passed0(t) and passed1(t))
    b = sum(1 for t in per_task if passed0(t) and not passed1(t))
    c = sum(1 for t in per_task if not passed0(t) and passed1(t))
    neither = len(per_task) - both - b - c
    return {"n": len(per_task), "both_pass": both, "s0_pass_s1_not": b, "s1_pass_s0_not": c, "neither_pass": neither,
            "discordant_pairs": b + c}


def paired_summary(rows_s0: list[dict[str, Any]], rows_s1: list[dict[str, Any]], *, planned_ids: list[str],
                   safety_excluded: list[str] | None = None,
                   rows_s0r: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """Counts only. Refuses unless each arm has exactly the planned tasks and uniform arm/strategy/prompt labels.

    ``rows_s0r`` (optional) is the S0 replicate: the same S0 strategy under another model seed root, run as a separate
    pass. S0 versus S0r is the noise reference for S0 versus S1 (what flips with no edit at all).
    """
    labelled = {"S0": rows_s0, "S1": rows_s1, **({"S0r": rows_s0r} if rows_s0r is not None else {})}
    _check_same_tasks(labelled)
    _check_rows(rows_s0, "S0")
    _check_rows(rows_s1, "S1")
    if rows_s0r is not None:
        _check_rows(rows_s0r, "S0r")
        for key in ("strategy_sha256", "system_prompt_sha256"):
            if rows_s0r[0][key] != rows_s0[0][key]:
                raise ValueError(f"S0r must carry the same {key} as S0")
    arm_summaries = {
        "S0": summ.summarize(rows_s0, planned_ids=planned_ids, safety_excluded=safety_excluded),
        "S1": summ.summarize(rows_s1, planned_ids=planned_ids, safety_excluded=safety_excluded),
    }
    if rows_s0r is not None:
        arm_summaries["S0r"] = summ.summarize(rows_s0r, planned_ids=planned_ids, safety_excluded=safety_excluded)
    by0 = {r["task_id"]: r for r in rows_s0}
    by1 = {r["task_id"]: r for r in rows_s1}
    byr = {r["task_id"]: r for r in rows_s0r} if rows_s0r is not None else {}
    per_task = []
    for task_id in sorted(by0):
        r0, r1 = by0[task_id], by1[task_id]
        rt = r1.get("run_tests") or {}
        per_task.append({
            "task_id": task_id, "draw_index": r0.get("draw_index"),
            "first_arm": None if r0.get("draw_index") is None else ("S0" if r0["draw_index"] % 2 == 0 else "S1"),
            "s0r_class": byr[task_id]["class"] if byr else None,
            "s0r_pass": bool(byr) and byr[task_id]["class"] == "PASS",
            "s0r_provider_retries": byr[task_id].get("provider_retries", 0) if byr else None,
            "s0_class": r0["class"], "s1_class": r1["class"],
            "s0_pass": r0["class"] == "PASS", "s1_pass": r1["class"] == "PASS",
            "s0_tokens": _tokens(r0), "s1_tokens": _tokens(r1),
            "s0_wall_s": r0.get("wall_seconds"), "s1_wall_s": r1.get("wall_seconds"),
            "s0_review": bool(r0.get("needs_review")), "s1_review": bool(r1.get("needs_review")),
            "s0_provider_retries": r0.get("provider_retries", 0), "s1_provider_retries": r1.get("provider_retries", 0),
            "s1_run_tests_calls": rt.get("run_tests_calls"), "s1_run_tests_ran": rt.get("run_tests_ran"),
            "s1_run_tests_successes": r1.get("run_tests_successes"), "s1_submit_refusals": r1.get("submit_refusals"),
            "s1_gate_exit": (r1.get("submit_gate") or {}).get("exit"), "s1_tool_use": r1.get("run_tests_use"),
            "s1_first_run_failed": rt.get("run_tests_first_failed"), "s1_first_run_passed": rt.get("run_tests_first_passed"),
            "s1_last_run_failed": rt.get("run_tests_last_failed"), "s1_last_run_passed": rt.get("run_tests_last_passed"),
            "s1_last_run_errors": rt.get("run_tests_last_errors"),
            "s1_last_run_all_green_but_not_pass": bool(
                rt.get("run_tests_ran") and rt.get("run_tests_last_failed") == 0 and rt.get("run_tests_last_errors") == 0
                and r1["class"] != "PASS"),
        })
    both_scored = [t for t in per_task if t["s0_class"] in SCORED and t["s1_class"] in SCORED]
    noise: dict[str, Any] | None = None
    if byr:
        both_r = [t for t in per_task if t["s0_class"] in SCORED and t["s0r_class"] in SCORED]
        noise = {
            "scored_in_both_passes": _two_by_two(both_r, lambda t: t["s0_pass"], lambda t: t["s0r_pass"]),
            "all_attempted_unscored_counted_as_not_passed": _two_by_two(
                per_task, lambda t: t["s0_pass"], lambda t: t["s0r_pass"]),
            "note": ("S0 versus S0r: the same strategy twice, different model seed root, separate pass in time. Its "
                     "discordant pairs show how often a task flips with no edit; they are the reference for reading "
                     "S0 versus S1. Counts only, no significance claim."),
        }
    unscored_any = [t for t in per_task if t["s0_class"] not in SCORED or t["s1_class"] not in SCORED]
    tool_tasks = [t for t in per_task if t["s1_run_tests_calls"]]
    tokens0, tokens1 = [t["s0_tokens"] for t in per_task], [t["s1_tokens"] for t in per_task]
    return {
        "planned_ids": sorted(planned_ids), "safety_excluded_after_draw": sorted(safety_excluded or []),
        "arm_summaries": arm_summaries,
        "paired_views": {
            "scored_in_both_arms": _two_by_two(both_scored, lambda t: t["s0_pass"], lambda t: t["s1_pass"]),
            "all_attempted_unscored_counted_as_not_passed": _two_by_two(
                per_task, lambda t: t["s0_pass"], lambda t: t["s1_pass"]),
        },
        "tasks_with_an_unscored_arm": [
            {k: t[k] for k in ("task_id", "s0_class", "s1_class")} for t in unscored_any],
        "per_task": per_task,
        "s1_tool_use": {
            "tasks_with_at_least_one_run_tests_call": len(tool_tasks),
            "run_tests_calls_total": sum(t["s1_run_tests_calls"] or 0 for t in per_task),
            "tool_use_counts": {k: sum(1 for t in per_task if t["s1_tool_use"] == k)
                                for k in ("forced", "voluntary", "none")},
            "forced_tasks": sorted(t["task_id"] for t in per_task if t["s1_tool_use"] == "forced"),
            "voluntary_tasks": sorted(t["task_id"] for t in per_task if t["s1_tool_use"] == "voluntary"),
            "tasks_without_a_successful_run": sorted(t["task_id"] for t in per_task if t["s1_tool_use"] == "none"),
            "submit_refusals_total": sum(t["s1_submit_refusals"] or 0 for t in per_task),
            "gate_exit_counts": {k: sum(1 for t in per_task if t["s1_gate_exit"] == k) for k in sorted(
                {t["s1_gate_exit"] for t in per_task if t["s1_gate_exit"]})},
            "tasks_with_calls_but_no_successful_run": sorted(
                t["task_id"] for t in per_task if t["s1_run_tests_calls"] and not t["s1_run_tests_ran"]),
            "tasks_last_run_all_green_but_not_pass": sorted(
                t["task_id"] for t in per_task if t["s1_last_run_all_green_but_not_pass"]),
        },
        "tokens_total": {"S0": sum(tokens0), "S1": sum(tokens1)},
        "tokens_median": {"S0": statistics.median(tokens0), "S1": statistics.median(tokens1)},
        "provider_retries_total": {"S0": sum(t["s0_provider_retries"] or 0 for t in per_task),
                                   "S1": sum(t["s1_provider_retries"] or 0 for t in per_task),
                                   **({"S0r": sum(t["s0r_provider_retries"] or 0 for t in per_task)} if byr else {})},
        "tasks_with_provider_retries": {
            "S0": sorted(t["task_id"] for t in per_task if t["s0_provider_retries"]),
            "S1": sorted(t["task_id"] for t in per_task if t["s1_provider_retries"]),
            **({"S0r": sorted(t["task_id"] for t in per_task if t["s0r_provider_retries"])} if byr else {})},
        "s0_first_tasks": sorted(t["task_id"] for t in per_task if t["first_arm"] == "S0"),
        "s1_first_tasks": sorted(t["task_id"] for t in per_task if t["first_arm"] == "S1"),
        "noise_reference_s0_vs_s0r": noise,
        "note": ("descriptive counts only. s0_pass_s1_not and s1_pass_s0_not are the exact discordant-pair counts "
                 "(the b and c of a McNemar table). No p-value, no interval for the difference and no significance "
                 "claim is made; the 15 tasks were seen in pilot 1 and the pairing exists only inside pilot 2."),
    }


def markdown_table(result: dict[str, Any]) -> str:
    has_r = result.get("noise_reference_s0_vs_s0r") is not None
    lines = ["| task | first arm | S0 | " + ("S0r | " if has_r else "") + "S1 | retries S0/S1 | S1 run_tests calls | "
             "S1 tool use (successes / submit refusals / gate exit) | S1 first run (passed/failed) | S1 last run (passed/failed) |",
             "|---|---|---|" + ("---|" if has_r else "") + "---|---|---:|---|---|---|"]
    for t in result["per_task"]:
        first = f"{t['s1_first_run_passed']}/{t['s1_first_run_failed']}" if t["s1_run_tests_ran"] else "-"
        last = f"{t['s1_last_run_passed']}/{t['s1_last_run_failed']}" if t["s1_run_tests_ran"] else "-"
        mid = f"{t['s0r_class']} | " if has_r else ""
        lines.append(f"| {t['task_id']} | {t['first_arm']} | {t['s0_class']} | {mid}{t['s1_class']} | "
                     f"{t['s0_provider_retries']}/{t['s1_provider_retries']} | {t['s1_run_tests_calls'] or 0} | "
                     f"{t['s1_tool_use']} ({t['s1_run_tests_successes']} / {t['s1_submit_refusals']} / {t['s1_gate_exit']}) | "
                     f"{first} | {last} |")
    for name, view in result["paired_views"].items():
        lines += ["", f"S0 vs S1, {name}: n={view['n']} both_pass={view['both_pass']} "
                      f"s0_pass_s1_not={view['s0_pass_s1_not']} s1_pass_s0_not={view['s1_pass_s0_not']} "
                      f"neither={view['neither_pass']}"]
    noise = result.get("noise_reference_s0_vs_s0r")
    if noise:
        for name in ("scored_in_both_passes", "all_attempted_unscored_counted_as_not_passed"):
            view = noise[name]
            lines += ["", f"S0 vs S0r (noise reference), {name}: n={view['n']} both_pass={view['both_pass']} "
                          f"s0_pass_s0r_not={view['s0_pass_s1_not']} s0r_pass_s0_not={view['s1_pass_s0_not']} "
                          f"neither={view['neither_pass']}"]
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--s0-dir", type=Path, required=True, help="results dir of the S0 arm (has final/ and meta.json)")
    parser.add_argument("--s1-dir", type=Path, required=True, help="results dir of the S1 arm")
    parser.add_argument("--draw", type=Path, required=True, help="frozen draw JSON: planned ids = its sample")
    parser.add_argument("--s0r-dir", type=Path, help="results dir of the S0 replicate pass (optional)")
    parser.add_argument("--safety-excluded", default="")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args(argv)
    planned = json.loads(args.draw.read_text(encoding="utf-8"))["sample"]
    excluded = [x for x in args.safety_excluded.split(",") if x]
    try:
        meta0 = json.loads((args.s0_dir / "meta.json").read_text(encoding="utf-8"))
        check_pairing_meta(meta0, json.loads((args.s1_dir / "meta.json").read_text(encoding="utf-8")))
        rows_r = None
        if args.s0r_dir:
            check_replicate_meta(meta0, json.loads((args.s0r_dir / "meta.json").read_text(encoding="utf-8")))
            rows_r = summ.load_rows(args.s0r_dir / "final")
        result = paired_summary(summ.load_rows(args.s0_dir / "final"), summ.load_rows(args.s1_dir / "final"),
                                planned_ids=planned, safety_excluded=excluded, rows_s0r=rows_r)
    except (ValueError, OSError) as exc:
        raise SystemExit(f"refused: {exc}") from None
    text = json.dumps(result, indent=2, sort_keys=True) + "\n"
    if args.output:
        args.output.write_text(text, encoding="utf-8")
        args.output.with_suffix(".md").write_text(markdown_table(result), encoding="utf-8")
    else:
        sys.stdout.write(text)
        sys.stdout.write(markdown_table(result))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
