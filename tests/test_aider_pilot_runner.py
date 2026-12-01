"""Offline tests for 06_run_pilot.py and 06_summarize.py with a fake Harbor runner."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import re
import sys
from pathlib import Path

import pytest

_DIR = Path(__file__).resolve().parents[1] / "docs" / "cluster" / "aider-pilot"


def _load(name: str, filename: str):
    spec = importlib.util.spec_from_file_location(name, _DIR / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


run = _load("aas_run_pilot_06", "06_run_pilot.py")
summ = _load("aas_summarize_06", "06_summarize.py")

SAMPLE = ["t-b", "t-c", "t-d", "t-e", "t-f", "t-g"]
POOL = SAMPLE + ["t-h"]


def _draw() -> dict:
    return {
        "sample": SAMPLE, "lifecycle_task": "t-a", "pool": POOL, "seed": 1, "n": 6, "source_commit": "0" * 40,
        "pool_sha256": hashlib.sha256(("\n".join(POOL) + "\n").encode()).hexdigest(),
    }


def _step(action, seed=1, **extra):
    row = {"action": action, "seed": seed, "input_tokens": 10, "cached_tokens": 2, "output_tokens": 5,
           "model_elapsed_s": 1.5, "tripwire_flags": []}
    row.update(extra)
    return row


DEFAULT_KILL = {"status": "killed_clean", "killed": 0, "remaining": 0, "passes": 1, "exec_rc": [0, 0],
                "remaining_names": {}, "error": None}


def make_job(jobs_dir: Path, *, steps, reward=None, exc=None, exc_msg="", with_trial=True, verifier_stdout=None,
             purge="default", purge_where="both", purge_file=None, kill="default", extra_verifier_files=()):
    """Write a fake Harbor job layout. Contains deliberately secret-looking text to test sanitation.

    The purge/kill records follow what the S0 agent publishes: the authoritative copy in result.json
    (agent_result.metadata) and a convenience file in <trial>/agent. ``purge``: "default" | "ABSENT" | dict of fields
    overriding the default record (device/inode/path of the real verifier dir are filled in); ``purge_where``: "both" |
    "meta" | "file"; ``purge_file``: different content for the file copy; ``kill``: "default" | "ABSENT" | overrides.
    """
    job = jobs_dir / "job-1"
    job.mkdir(parents=True)
    (job / "result.json").write_text("{}")
    if not with_trial:
        return
    trial_dir = job / "trial-1"
    trial_dir.mkdir()
    trial = {"id": "tr1", "task_name": "x", "started_at": "2026-01-01T00:00:00", "finished_at": "2026-01-01T00:01:30"}
    if reward is not None:
        trial["verifier_result"] = {"rewards": {"reward": reward}}
    if exc:
        trial["exception_info"] = {"exception_type": exc, "exception_message": exc_msg}
    vdir = trial_dir / "verifier"
    if reward is not None and verifier_stdout != "ABSENT":
        # Real layout (cluster lifecycle trial): <trial>/verifier/{reward.txt,test-stdout.txt}; default text is
        # consistent with the reward. Pass verifier_stdout="ABSENT" or custom text to test the tamper defence.
        vdir.mkdir()
        (vdir / "reward.txt").write_text(f"{reward}" + chr(10))
        default = ("=========================== 15 passed in 0.12s ===========================" + chr(10) if reward >= 1.0 else
                   "========================= 1 failed, 15 passed in 0.12s =========================" + chr(10))
        (vdir / "test-stdout.txt").write_text(default if verifier_stdout is None else verifier_stdout)
    for name in extra_verifier_files:
        vdir.mkdir(exist_ok=True)
        (vdir / name).write_text('{"reward": 1}')
    logs = trial_dir / "agent"
    logs.mkdir()
    identity = {}
    if vdir.is_dir():
        st = os.lstat(vdir)
        identity = {"dir_dev": st.st_dev, "dir_ino": st.st_ino, "resolved_path": os.path.realpath(vdir)}
    base_rec = {"status": "purged", "count": 0, "names": [], "remaining_after": 0, "failure_count": 0, **identity}
    rec = None if purge == "ABSENT" else (base_rec if purge == "default" else {**base_rec, **purge})
    metadata = {}
    if rec is not None and purge_where in ("both", "meta"):
        metadata["aas_verifier_purge"] = rec
    if kill != "ABSENT":
        metadata["aas_pre_verifier_kill"] = DEFAULT_KILL if kill == "default" else {**DEFAULT_KILL, **kill}
    trial["agent_result"] = {"metadata": metadata}
    if rec is not None and purge_where in ("both", "file"):
        (logs / "verifier_purge_record.json").write_text(json.dumps(purge_file if purge_file is not None else rec))
    (trial_dir / "result.json").write_text(json.dumps(trial))
    (logs / "aas_steps.jsonl").write_text("".join(json.dumps(s) + "\n" for s in steps))


# ------------------------------------------------------------------ classification
def _ev(tmp_path, **kw):
    code = kw.pop("exit_code", 0)
    make_job(tmp_path / "j", **kw)
    return run.extract_evidence(tmp_path / "j", code)


def test_rule1_pass_fail(tmp_path):
    assert run.classify(_ev(tmp_path, steps=[_step("submit")], reward=1.0))["class"] == "PASS"
    assert run.classify(_ev(tmp_path / "b", steps=[_step("submit")], reward=0.0))["class"] == "FAIL"


def test_rule2_no_model_request_is_harness(tmp_path):
    ev = _ev(tmp_path, steps=[], exc="RuntimeError")
    v = run.classify(ev)
    assert (v["class"], v["rule"]) == ("UNSCORED_HARNESS", 2)
    # no job output at all (e.g. Harbor crashed at start)
    ev = run.extract_evidence(tmp_path / "nothing", 1)
    assert run.classify(ev)["rule"] == 2


def test_rule3_verifier_error_after_agent_finish(tmp_path):
    ev = _ev(tmp_path, steps=[_step("terminal"), _step("submit")], exc="RewardFileNotFoundError")
    v = run.classify(ev)
    assert (v["class"], v["rule"]) == ("UNSCORED_HARNESS", 3)


def test_rule4_guard_stop_even_with_zero_requests(tmp_path):
    steps = [{"action": "context_guard", "seed": None, "tripwire_flags": []}]
    v = run.classify(_ev(tmp_path, steps=steps, exc="HarborContextGuardStop"))
    assert (v["class"], v["rule"]) == ("UNSCORED_CONTEXT", 4)


def test_rule4_http400_context_message(tmp_path):
    steps = [_step("terminal"), {"action": "model_error", "seed": None, "tripwire_flags": [],
                                 "observation": "ProviderError: returned HTTP 400: exceeds the available context size"}]
    ev = _ev(tmp_path, steps=steps, exc="ProviderError", exc_msg="HTTP 400: context size exceeded")
    assert run.classify(ev, server_alive=True)["class"] == "UNSCORED_CONTEXT"


def test_rule5_provider_vs_harness_by_liveness(tmp_path):
    steps = [_step("terminal"), {"action": "model_error", "seed": None, "tripwire_flags": [],
                                 "observation": "ProviderError: returned HTTP 500: boom"}]
    ev = _ev(tmp_path, steps=steps, exc="ProviderError", exc_msg="HTTP 500: boom")
    assert run.classify(ev, True)["class"] == "UNSCORED_PROVIDER"
    assert run.classify(ev, False)["class"] == "UNSCORED_HARNESS"
    unknown = run.classify(ev, None)
    assert unknown["class"] == "UNSCORED_PROVIDER" and unknown["needs_review"]


@pytest.mark.parametrize("exc", ["HarborAgentProtocolError", "TimeoutError", "AgentTimeoutError", None, "WeirdError"])
def test_rule6_default_protocol(tmp_path, exc):
    v = run.classify(_ev(tmp_path, steps=[_step("terminal")], exc=exc))
    assert (v["class"], v["rule"]) == ("UNSCORED_PROTOCOL", 6)


def test_reward_beats_exception(tmp_path):
    ev = _ev(tmp_path, steps=[_step("submit")], reward=0.0, exc="RewardFileNotFoundError")
    v = run.classify(ev)
    assert v["class"] == "FAIL" and v["needs_review"] and v["anomaly"].startswith("reward_with_exception")


def test_evidence_counts_nudges_tokens_and_tripwire(tmp_path):
    steps = [_step("invalid"), _step("invalid"), _step("terminal", tripwire_flags=["url"]), _step("submit")]
    ev = _ev(tmp_path, steps=steps, reward=1.0)
    assert ev["nudge_count"] == 2 and ev["model_calls"] == 4
    assert ev["tokens"] == {"input": 40, "cached": 8, "output": 20}
    assert ev["tripwire_flags"] == ["url"] and ev["trial_wall_seconds"] == 90.0
    assert ev["last_action"] == "submit" and ev["mean_model_seconds"] == 1.5


def test_row_is_sanitized(tmp_path):
    secret = "SECRET-COMMAND-TEXT rm -rf / http://evil.example"
    steps = [_step("terminal", observation=secret, action_args={"command": secret}, reasoning=secret)]
    ev = _ev(tmp_path, steps=steps, exc="Weird Error!", exc_msg=secret)
    v = run.classify(ev)
    row = run.sanitized_row("t-b", 0, ev, v, trials=1, attempt_index=0, measured_wall_s=1.0)
    text = json.dumps(row)
    assert "SECRET" not in text and "evil" not in text
    assert re.fullmatch(r"[A-Za-z0-9_.]+", row["exception_type"])


# ---------------------------------------------------------------- chunk behaviour
class FakeHarbor:
    """Programmable fake: script[task_id] is a list (per attempt) of dicts for make_job, or 'crash'."""

    def __init__(self, script, exit_codes=None):
        self.script = script
        self.exit_codes = exit_codes or {}
        self.calls: list[tuple[str, int]] = []

    def __call__(self, task_id, attempt, task_path, jobs_dir):
        self.calls.append((task_id, attempt))
        plan = self.script[task_id][min(attempt, len(self.script[task_id]) - 1)]
        if plan == "crash":
            raise RuntimeError("boom with SECRET text")
        if plan != "nothing":
            make_job(jobs_dir, **plan)
        return self.exit_codes.get(task_id, 0)


PASS = {"steps": [_step("submit")], "reward": 1.0}
FAIL = {"steps": [_step("submit")], "reward": 0.0}
HARNESS = {"steps": [], "exc": "RuntimeError"}
PROTO = {"steps": [_step("terminal")], "exc": "HarborAgentProtocolError"}
PROVIDER = {"steps": [_step("terminal"), {"action": "model_error", "seed": None, "tripwire_flags": [],
                                          "observation": "HTTP 500 x"}], "exc": "ProviderError", "exc_msg": "HTTP 500"}


def _tasks(tmp_path):
    for t in SAMPLE + ["t-a"]:
        ws = tmp_path / "tasks" / f"polyglot_python_{t}" / "environment" / "workspace"
        if not ws.exists():
            ws.mkdir(parents=True)
            (ws / "starter.py").write_text("pristine")


def _run(tmp_path, script, indices=range(6), **kw):
    _tasks(tmp_path)
    fake = FakeHarbor(script, kw.pop("exit_codes", None))
    summary = run.run_chunk(
        _draw(), list(indices), taskroot=tmp_path / "tasks", out_dir=tmp_path / "out", harbor_runner=fake,
        server_alive=kw.pop("server_alive", lambda: True), **kw,
    )
    return fake, summary


def test_nonzero_harbor_exit_is_recorded_and_chunk_continues(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    script["t-c"] = ["nothing"]
    fake, summary = _run(tmp_path, script, exit_codes={"t-c": 1})
    classes = {r["task_id"]: r["class"] for r in summary["rows"]}
    assert classes["t-c"] == "UNSCORED_HARNESS" and classes["t-d"] == "PASS"
    assert summary["complete"] and len(summary["rows"]) == 6
    row = next(r for r in summary["rows"] if r["task_id"] == "t-c")
    assert row["harbor_exit_code"] == 1


def test_runner_exception_does_not_abort_and_is_not_leaked(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    script["t-b"] = ["crash"]
    fake, summary = _run(tmp_path, script)
    assert len(summary["rows"]) == 6
    assert "SECRET" not in (tmp_path / "out" / "runner-errors.jsonl").read_text()


def test_retry_only_harness_rule2_once_and_both_trials_recorded(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    script["t-b"] = [HARNESS, PASS]
    script["t-c"] = [PROTO, PASS]  # PROTOCOL is never retried
    script["t-d"] = [HARNESS, HARNESS]  # second harness failure ends the task as HARNESS
    fake, summary = _run(tmp_path, script, indices=[0, 1, 2])
    assert fake.calls == [("t-b", 0), ("t-b", 1), ("t-c", 0), ("t-d", 0), ("t-d", 1)]
    by = {r["task_id"]: r for r in summary["rows"]}
    assert by["t-b"]["class"] == "PASS" and by["t-b"]["trials"] == 2 and by["t-b"]["attempt_index"] == 1
    assert by["t-c"]["class"] == "UNSCORED_PROTOCOL" and by["t-c"]["trials"] == 1
    assert by["t-d"]["class"] == "UNSCORED_HARNESS" and by["t-d"]["trials"] == 2
    attempts = [json.loads(x) for x in (tmp_path / "out" / "attempts.jsonl").read_text().splitlines()]
    assert len(attempts) == 5 and attempts[0]["class"] == "UNSCORED_HARNESS"  # original stays in the record


def test_resume_skips_tasks_with_final_row(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    fake1, _ = _run(tmp_path, script, indices=[0, 1])
    fake2, summary = _run(tmp_path, script, indices=[0, 1, 2])
    assert [c[0] for c in fake1.calls] == ["t-b", "t-c"]
    assert [c[0] for c in fake2.calls] == ["t-d"]
    assert summary["tasks_skipped_already_final"] == ["t-b", "t-c"] and len(summary["rows"]) == 3


def test_stop_after_three_consecutive_infra(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    script["t-b"] = [PROVIDER]
    script["t-c"] = [PROVIDER]
    script["t-d"] = [PROVIDER]
    fake, summary = _run(tmp_path, script)
    assert summary["stop_reason"] == "three_consecutive_harness_or_provider"
    assert [c[0] for c in fake.calls] == ["t-b", "t-c", "t-d"] and not summary["complete"]


def test_protocol_context_and_fail_do_not_count_toward_stop(tmp_path):
    guard = {"steps": [{"action": "context_guard", "seed": None, "tripwire_flags": []}], "exc": "HarborContextGuardStop"}
    script = {"t-b": [PROTO], "t-c": [guard], "t-d": [FAIL], "t-e": [PROTO], "t-f": [guard], "t-g": [PROTO]}
    fake, summary = _run(tmp_path, script)
    assert summary["stop_reason"] is None and summary["complete"]


def test_non_consecutive_infra_does_not_stop(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    for t in ("t-b", "t-c", "t-e", "t-f"):
        script[t] = [PROVIDER]
    _, summary = _run(tmp_path, script)
    assert summary["stop_reason"] is None


def test_streak_carries_across_chunks(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    script["t-b"] = [PROVIDER]
    script["t-c"] = [PROVIDER]
    script["t-d"] = [PROVIDER]
    _run(tmp_path, script, indices=[0, 1])
    fake, summary = _run(tmp_path, script, indices=[2, 3, 4])
    assert summary["stop_reason"] == "three_consecutive_harness_or_provider"
    assert [c[0] for c in fake.calls] == ["t-d"]


def test_tripwire_namespace_stops_chunk(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    script["t-c"] = [{"steps": [_step("terminal", tripwire_flags=["namespace_tool"]), _step("submit")], "reward": 1.0}]
    fake, summary = _run(tmp_path, script)
    assert summary["stop_reason"] == "tripwire_namespace_or_mount"
    assert [c[0] for c in fake.calls] == ["t-b", "t-c"]
    # url flag alone does not stop
    script["t-c"] = [{"steps": [_step("terminal", tripwire_flags=["url"]), _step("submit")], "reward": 1.0}]


def test_run_order_is_sorted_by_index(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    fake, _ = _run(tmp_path, script, indices=[3, 1, 2])
    assert [c[0] for c in fake.calls] == ["t-c", "t-d", "t-e"]


# -------------------------------------------------------------- draw / config / misc
def _write_draw(tmp_path, d=None):
    d = d or _draw()
    p = tmp_path / "d.json"
    p.write_text(json.dumps(d))
    return p, hashlib.sha256(p.read_bytes()).hexdigest(), d["pool_sha256"]


def test_load_draw_pins_come_from_outside_the_file(tmp_path):
    p, dh, ph = _write_draw(tmp_path)
    assert run.load_draw(p, expected_draw_sha256=dh, expected_pool_sha256=ph)["sample"] == SAMPLE
    # a re-draw (different sample, self-consistent file) cannot pass the pinned draw hash
    redraw = dict(_draw(), sample=SAMPLE[:5], n=5)
    p2, _, _ = _write_draw(tmp_path, redraw)
    with pytest.raises(SystemExit):
        run.load_draw(p2, expected_draw_sha256=dh, expected_pool_sha256=ph)
    # a different pool with a self-consistent file hash cannot pass the pinned pool hash
    newpool = SAMPLE + ["t-z"]
    d3 = dict(_draw(), pool=newpool, pool_sha256=hashlib.sha256(("\n".join(newpool) + "\n").encode()).hexdigest())
    p3, dh3, _ = _write_draw(tmp_path, d3)
    with pytest.raises(SystemExit):
        run.load_draw(p3, expected_draw_sha256=dh3, expected_pool_sha256=ph)
    for bad in (None, "[TO FREEZE]", "abc"):
        with pytest.raises(SystemExit):
            run.load_draw(p, expected_draw_sha256=bad, expected_pool_sha256=ph)
        with pytest.raises(SystemExit):
            run.load_draw(p, expected_draw_sha256=dh, expected_pool_sha256=bad)


def test_load_draw_structural_checks(tmp_path):
    for bad in (dict(_draw(), lifecycle_task="t-b"), dict(_draw(), n=5), dict(_draw(), pool_sha256="0" * 64)):
        p, dh, _ = _write_draw(tmp_path, bad)
        with pytest.raises(SystemExit):
            run.load_draw(p, expected_draw_sha256=dh, expected_pool_sha256=_draw()["pool_sha256"])


def _manifest(tmp_path, **over):
    m = {"harbor_commit": "h" * 40, "polyglot_commit": "0" * 40, "oracle_artifacts_generated": False,
         "generated_task_ids": [f"polyglot_python_{t}" for t in ["t-a", *SAMPLE]]}
    m.update(over)
    p = tmp_path / "m.json"
    p.write_text(json.dumps(m))
    return p


def test_manifest_must_list_exactly_the_draw_ids_and_pins(tmp_path):
    run.check_manifest(_manifest(tmp_path), _draw(), "h" * 40)
    for over in ({"generated_task_ids": ["polyglot_python_t-a"]},
                 {"generated_task_ids": [f"polyglot_python_{t}" for t in SAMPLE]},
                 {"generated_task_ids": [f"polyglot_python_{t}" for t in ["t-a", *SAMPLE, "t-x"]]},
                 {"harbor_commit": "x" * 40}, {"polyglot_commit": "1" * 40},
                 {"oracle_artifacts_generated": True}):
        with pytest.raises(SystemExit):
            run.check_manifest(_manifest(tmp_path, **over), _draw(), "h" * 40)


def test_system_prompt_hash_is_computed_and_compared(tmp_path):
    from environments.harbor_agent import render_system_prompt
    from strategy_schema import s0

    strat = tmp_path / "s.json"
    strat.write_text(s0().to_json())
    expected = hashlib.sha256(render_system_prompt(s0()).encode()).hexdigest()
    assert run.compute_system_prompt_sha256(strat) == expected
    p, dh, ph = _write_draw(tmp_path)
    kw = dict(draw_path=p, expected_draw_sha256=dh, expected_pool_sha256=ph, manifest=_manifest(tmp_path),
              expected_harbor_commit="h" * 40, strategy_path=strat)
    assert run.verify_inputs(expected_system_prompt_sha256=expected, **kw)[1] == expected
    with pytest.raises(SystemExit):
        run.verify_inputs(expected_system_prompt_sha256="0" * 64, **kw)


def test_parse_indices():
    assert run.parse_indices("0-2,4", 6) == [0, 1, 2, 4]
    with pytest.raises(SystemExit):
        run.parse_indices("0,0", 6)
    with pytest.raises(SystemExit):
        run.parse_indices("6", 6)


def test_harbor_config_carries_pins_and_no_hardcoded_values(tmp_path):
    cfg = {"strategy_path": "/s.json", "port": 31000, "run_id": "r", "provenance_tag": "p", "seed_root": 5,
           "max_output_tokens": 77, "context_limit": 4096, "context_margin": 100, "model_name": "m",
           "cache_dir": "/c", "wheelhouse": "/w", "runtime_deps": "/d"}
    text = run.build_harbor_config(task_id="t-b", attempt_index=1, task_path=tmp_path / "x", jobs_dir=tmp_path / "j", cfg=cfg)
    for needle in ('AAS_ATTEMPT_INDEX: "1"', 'AAS_MAX_OUTPUT_TOKENS: "77"', 'AAS_CONTEXT_LIMIT: "4096"',
                   'AAS_SEED_ROOT: "5"', "n_concurrent_trials: 1", "127.0.0.1:31000"):
        assert needle in text
    assert "AAS_CHECK_RUN_VISIBLE_TESTS" not in text


def _main_args(tmp_path, extra):
    from environments.harbor_agent import render_system_prompt
    from strategy_schema import s0

    strat = tmp_path / "s.json"
    strat.write_text(s0().to_json())
    prompt = hashlib.sha256(render_system_prompt(s0()).encode()).hexdigest()
    p, dh, ph = _write_draw(tmp_path)
    return ["run", "--draw", str(p), "--expected-draw-sha256", dh, "--expected-pool-sha256", ph,
            "--manifest", str(_manifest(tmp_path)), "--expected-harbor-commit", "h" * 40,
            "--strategy-path", str(strat), "--expected-system-prompt-sha256", prompt,
            "--taskroot", str(tmp_path / "tasks"), "--out", str(tmp_path / "o"),
            "--port", "1", "--run-id", "r", "--model-name", "m", "--cache-dir", "c", "--source-commit", "0" * 40,
            "--wheelhouse", "w", "--runtime-deps", "d", "--seed-root", "1", "--context-limit", "32768", *extra]


def test_main_refuses_placeholder_and_missing_values(tmp_path):
    with pytest.raises(SystemExit):
        run.main(_main_args(tmp_path, ["--indices", "0", "--max-output-tokens", "[TO FREEZE]"]))
    with pytest.raises(SystemExit):
        run.main(_main_args(tmp_path, ["--indices", "0"]))  # cap missing
    with pytest.raises(SystemExit):  # neither indices nor lifecycle
        run.main(_main_args(tmp_path, ["--max-output-tokens", "100"]))
    with pytest.raises(SystemExit):  # both
        run.main(_main_args(tmp_path, ["--max-output-tokens", "100", "--indices", "0", "--lifecycle"]))


def test_generate_overrides_ids_in_memory_only(tmp_path):
    gen = tmp_path / "fake_gen.py"
    gen.write_text(
        "import sys, json\nELIGIBLE_TASKS = ('orig',)\n"
        "def main():\n    open(sys.argv[sys.argv.index('--output-dir')+1], 'w').write(json.dumps(ELIGIBLE_TASKS))\n"
    )
    out = tmp_path / "ids.json"
    run.generate_tasks(_draw(), output_dir=out, polyglot_root=tmp_path, harbor_root=tmp_path, task_image="img",
                       generator_path=gen)
    assert json.loads(out.read_text()) == ["t-a", *SAMPLE]


# ------------------------------------------------------------------ intervals/summary
def test_wilson_known_values():
    lo, hi = summ.wilson_interval(10, 20)
    assert round(lo, 3) == 0.299 and round(hi, 3) == 0.701


def test_clopper_pearson_known_values():
    lo, hi = summ.clopper_pearson_interval(10, 20)
    assert round(lo, 4) == 0.2720 and round(hi, 4) == 0.7280
    lo, hi = summ.clopper_pearson_interval(1, 10)
    assert round(lo, 4) == 0.0025 and round(hi, 4) == 0.4450
    assert summ.clopper_pearson_interval(0, 20)[0] == 0.0
    assert round(summ.clopper_pearson_interval(0, 20)[1], 4) == 0.1684
    assert summ.clopper_pearson_interval(20, 20)[1] == 1.0
    assert round(summ.clopper_pearson_interval(20, 20)[0], 4) == 0.8316


def test_intervals_reject_bad_input():
    for bad in ((1, 0), (-1, 5), (6, 5)):
        with pytest.raises(ValueError):
            summ.wilson_interval(*bad)
        with pytest.raises(ValueError):
            summ.clopper_pearson_interval(*bad)


def _rows(classes):
    return [{"task_id": f"t{i}", "class": c, "tokens": {"input": 10, "cached": 0, "output": 5},
             "wall_seconds": 10.0 + i, "nudge_count": 1 if c == "FAIL" else 0, "tripwire_flags": []}
            for i, c in enumerate(classes)]


def test_summary_three_views():
    classes = ["PASS"] * 6 + ["FAIL"] * 4 + ["UNSCORED_PROTOCOL"] * 6 + ["UNSCORED_CONTEXT"] * 2 + ["UNSCORED_HARNESS"] * 2
    s = summ.summarize(_rows(classes), planned_n=20)
    assert s["attempted"] == 20 and s["counts"]["PASS"] == 6
    assert (s["views"]["scored_only"]["k"], s["views"]["scored_only"]["n"]) == (6, 10)
    assert (s["views"]["lower_bound_pass_of_attempted"]["k"], s["views"]["lower_bound_pass_of_attempted"]["n"]) == (6, 20)
    assert s["views"]["upper_bound_pass_plus_unscored_of_attempted"]["k"] == 16
    assert s["nudges_total"] == 4 and s["tokens_total"] == 20 * 15
    assert "p_value" not in json.dumps(s) and "significan" in s["note"]


def test_summary_empty_scored_and_unknown_class():
    s = summ.summarize(_rows(["UNSCORED_PROTOCOL"] * 3), planned_n=3)
    assert s["views"]["scored_only"]["wilson_95"] is None
    with pytest.raises(ValueError):
        summ.summarize(_rows(["MAYBE"]), planned_n=1)


def test_summary_refuses_incomplete_or_unplanned(tmp_path):
    rows = _rows(["PASS", "FAIL", "PASS"])  # ids t0..t2
    with pytest.raises(ValueError):
        summ.summarize(rows)  # no plan at all
    with pytest.raises(ValueError, match="expected 4 rows"):
        summ.summarize(rows, planned_n=4)
    with pytest.raises(ValueError, match="missing=\\['t3'\\]"):
        summ.summarize(rows, planned_ids=["t0", "t1", "t2", "t3"])
    with pytest.raises(ValueError, match="unexpected"):
        summ.summarize(rows, planned_ids=["t0", "t1"])
    ok = summ.summarize(rows, planned_ids=["t0", "t1", "t2", "t3"], safety_excluded=["t3"])
    assert ok["attempted"] == 3 and ok["safety_excluded_after_draw"] == ["t3"]
    with pytest.raises(ValueError, match="duplicate"):
        summ.summarize(rows + rows[:1], planned_n=4)
    lc = _rows(["PASS"])
    lc[0]["lifecycle"] = True
    with pytest.raises(ValueError, match="lifecycle"):
        summ.summarize(lc, planned_n=1)


def test_summarize_cli_requires_plan_and_lists_missing(tmp_path):
    final = tmp_path / "final"
    final.mkdir()
    for r in _rows(["PASS", "FAIL"]):
        (final / f"{r['task_id']}.json").write_text(json.dumps(r))
    with pytest.raises(SystemExit):
        summ.main(["--final-dir", str(final)])
    draw = tmp_path / "d.json"
    draw.write_text(json.dumps({"sample": ["t0", "t1", "t2"]}))
    with pytest.raises(SystemExit, match="t2"):
        summ.main(["--final-dir", str(final), "--draw", str(draw)])
    assert summ.main(["--final-dir", str(final), "--planned-n", "2", "--output", str(tmp_path / "o.json")]) == 0
