"""Pilot 2: arm runner (06_run_pilot.py run2 pieces), integrity cross-checks for run_tests, paired summarizer, sbatch text."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from tests.test_aider_pilot_runner import FAIL, PASS, SAMPLE, _draw, _step, _tasks, make_job, run

_DIR = Path(__file__).resolve().parents[1] / "docs" / "cluster" / "aider-pilot"


def _load(name, filename):
    spec = importlib.util.spec_from_file_location(name, _DIR / filename)
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


paired = _load("aas_summarize_paired_10", "10_summarize_paired.py")
chk = _load("aas_check_evidence_for_pilot2", "06_check_evidence.py")

def real_meta(calls: int = 2, max_calls: int = 5, remaining: float = 1000.0, last_remaining: float | None = None,
              **env_kw) -> dict:
    """The metadata the REAL tool publishes (scripted fake container), not a hand-built dict."""
    import asyncio
    import tempfile

    from environments import run_tests_tool as rt
    from tests.test_run_tests_tool import PYTEST_OUT, FakeEnv

    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "tests"  # like the real tasks: one test file plus .meta and test.sh (not staged by design)
        (src / ".meta").mkdir(parents=True)
        (src / ".meta" / "config.json").write_text("{}")
        (src / "test.sh").write_text("#!/bin/bash" + chr(10))
        (src / "x_test.py").write_text("def test_x():" + chr(10) + "    assert True" + chr(10))
        tool = rt.RunTestsTool(rt.RunTestsConfig(src, max_calls, 3000, 60))
        env = FakeEnv(run_stdout=PYTEST_OUT, **env_kw)
        for i in range(calls):
            wall = last_remaining if (last_remaining is not None and i == calls - 1) else remaining
            asyncio.run(tool.run(env, wall))
        return tool.summary()


RT_META = real_meta()


def _rt_step(outcome="ran", passed=3, failed=1, errors=0, **kw):
    row = {"action": "run_tests", "seed": 1, "input_tokens": 10, "cached_tokens": 0, "output_tokens": 5,
           "model_elapsed_s": 1.0, "tripwire_flags": [],
           "run_tests": {"call": 1, "outcome": outcome, "rc": 1, "timed_out": False, "passed": passed, "failed": failed,
                         "errors": errors, "skipped": 0, "output_chars": 900, "returned_chars": 900, "elapsed_s": 2.0,
                         "residue_hits": 0, "cleanup_ok": True}}
    row["run_tests"].update(kw)
    return row


GATE_OK = {"enabled": True, "refusals": 0, "exit": "satisfied", "run_tests_successes_at_submit": 1, "max_refusals": 3}


def _job_with_meta(jobs_dir, rt_meta, gate="default", **kw):
    make_job(jobs_dir, **kw)
    result = next(jobs_dir.glob("*/*/result.json"))
    data = json.loads(result.read_text())
    if rt_meta is not None:
        data["agent_result"]["metadata"]["aas_run_tests"] = rt_meta
        if gate == "default":
            gate = GATE_OK
    if isinstance(gate, dict):
        data["agent_result"]["metadata"]["aas_submit_gate"] = gate
    data["agent_result"]["metadata"]["aas_provider_retries"] = 1
    result.write_text(json.dumps(data))


# ------------------------------------------------------------------ strategy pins and arm order
def test_arm_order_alternates_and_is_balanced_over_15_tasks():
    firsts = [run.arm_order(i)[0] for i in range(15)]
    assert firsts[:4] == ["S0", "S1", "S0", "S1"] and firsts.count("S0") == 8 and firsts.count("S1") == 7
    assert all(set(run.arm_order(i)) == {"S0", "S1"} for i in range(15))


def test_arm_strategy_pin_requires_hash_and_typed_object(tmp_path):
    for arm in ("S0", "S1"):
        text = run.expected_arm_strategy_json(arm)
        path = tmp_path / f"{arm}.json"
        path.write_bytes(text.encode())
        digest = hashlib.sha256(text.encode()).hexdigest()
        assert run.check_arm_strategy(arm, path, digest) == digest
        with pytest.raises(SystemExit):
            run.check_arm_strategy(arm, path, "0" * 64)
    # a hand-edited S1 JSON with its own (matching) hash is still refused: it is not the typed object's output
    s1_text = run.expected_arm_strategy_json("S1")
    edited = tmp_path / "edited.json"
    edited.write_bytes(s1_text.replace("Hand-written", "hand-written!").encode())
    with pytest.raises(SystemExit, match="typed strategy objects"):
        run.check_arm_strategy("S1", edited, hashlib.sha256(edited.read_bytes()).hexdigest())
    # the S0 and S1 pins recorded in the protocol
    assert hashlib.sha256(run.expected_arm_strategy_json("S0").encode()).hexdigest() == \
        "0baa253b86c23baa50feb6269eae89227df6adea0299638ad9e704cf40d6ecac"


def test_arm_fingerprints_differ_by_arm_only():
    base = {"mode": "scored", "draw_sha256": "d", "seed_root": 1}
    cfg0 = {"provider_retry_max": 2, "run_tests": None}
    cfg1 = {"provider_retry_max": 2, "run_tests": {"max_calls": 5, "tail_chars": 3000, "timeout_s": 60}}
    f0 = run.arm_fingerprint(base, "S0", "a" * 64, "p" * 64, cfg0)
    f1 = run.arm_fingerprint(base, "S1", "b" * 64, "q" * 64, cfg1)
    assert {k for k in f0 if f0[k] != f1[k]} == {"arm", "strategy_sha256", "system_prompt_sha256", "run_tests"}


# ------------------------------------------------------------------ Harbor config
def _task_dir(tmp_path):
    task = tmp_path / "polyglot_python_t-b"
    (task / "environment" / "workspace").mkdir(parents=True)
    (task / "environment" / "workspace" / "t_b.py").write_text("x = 1\n")
    (task / "tests").mkdir()
    (task / "tests" / "t_b_test.py").write_text("def test(): pass\n")
    return task


def _cfg(**extra):
    return {"strategy_path": "/s.json", "port": 1, "run_id": "r", "provenance_tag": "p", "seed_root": 1,
            "max_output_tokens": 4096, "context_limit": 32768, "context_margin": 1024, "model_name": "m",
            "cache_dir": "/c", "wheelhouse": "/w", "runtime_deps": "/d", **extra}


def test_config_text_arm_specific_env_and_static_isolation_check(tmp_path):
    task = _task_dir(tmp_path)
    s0 = run.build_harbor_config(task_id="t-b", attempt_index=0, task_path=task, jobs_dir=tmp_path / "j",
                                 cfg=_cfg(provider_retry_max=2, run_tests=None))
    s1 = run.build_harbor_config(task_id="t-b", attempt_index=0, task_path=task, jobs_dir=tmp_path / "j",
                                 cfg=_cfg(provider_retry_max=2, run_tests={"max_calls": 5, "tail_chars": 3000, "timeout_s": 60}))
    assert 'AAS_PROVIDER_RETRY_MAX: "2"' in s0 and "AAS_RUN_TESTS" not in s0
    for line in (f'AAS_RUN_TESTS_SOURCE: "{task / "tests"}"', 'AAS_RUN_TESTS_MAX_CALLS: "5"',
                 'AAS_RUN_TESTS_TAIL_CHARS: "3000"', 'AAS_RUN_TESTS_TIMEOUT_S: "60"'):
        assert line in s1
    # the tests dir appears only as an env value, never as a mount: the static isolation check still passes
    allowed = {str(task / "environment" / "workspace"), "/w", "/d"}
    for text in (s0, s1):
        checks = chk.check_task_static(task, text, allowed)
        assert all(checks.values()), checks
    # pilot-1 config unchanged when neither option is given
    plain = run.build_harbor_config(task_id="t-b", attempt_index=0, task_path=task, jobs_dir=tmp_path / "j", cfg=_cfg())
    assert "AAS_PROVIDER_RETRY_MAX" not in plain and "AAS_RUN_TESTS" not in plain


# ------------------------------------------------------------------ evidence and classification
def test_step_summary_counts_run_tests_and_retries_only(tmp_path):
    steps = [_step("terminal"), {"action": "model_retry", "seed": None, "tripwire_flags": [],
                                 "provider_retry": {"attempt": 1, "max": 2}},
             _rt_step(passed=3, failed=2), _rt_step(passed=5, failed=0), _step("submit")]
    make_job(tmp_path / "j", steps=steps, reward=0.0)
    ev = run.extract_evidence(tmp_path / "j", 0)
    assert ev["provider_retries"] == 1 and ev["run_tests_calls"] == 2 and ev["run_tests_ran"] == 2
    assert (ev["run_tests_first_passed"], ev["run_tests_first_failed"]) == (3, 2)
    assert (ev["run_tests_last_passed"], ev["run_tests_last_failed"]) == (5, 0)
    assert ev["run_tests_output_chars"] == 1800 and ev["run_tests_cleanup_bad"] == 0
    assert ev["model_calls"] == 4  # retry rows are not model responses
    row = run.sanitized_row("t-b", 0, ev, run.classify({**ev, "arm": "S0"}), trials=1, attempt_index=0, measured_wall_s=1.0)
    assert row["provider_retries"] == 1 and row["run_tests"]["run_tests_calls"] == 2


def test_s1_row_needs_a_clean_run_tests_record(tmp_path):
    steps = [_rt_step(), _step("submit")]
    _job_with_meta(tmp_path / "ok", RT_META, steps=steps, reward=1.0)
    ev = run.extract_evidence(tmp_path / "ok", 0)
    assert run.classify({**ev, "arm": "S1"})["class"] == "PASS"
    assert ev["provider_retries_meta"] == 1
    _job_with_meta(tmp_path / "missing", None, gate=GATE_OK, steps=steps, reward=1.0)
    v = run.classify({**run.extract_evidence(tmp_path / "missing", 0), "arm": "S1"})
    assert (v["class"], v["anomaly"]) == ("UNSCORED_PROTOCOL", "run_tests_record_missing")
    for bad in ({"cleanup_failed": 1}, {"residue_hits": 2}):
        d = tmp_path / ("bad" + next(iter(bad)))
        _job_with_meta(d, {**RT_META, **bad}, steps=steps, reward=1.0)
        v = run.classify({**run.extract_evidence(d, 0), "arm": "S1"})
        assert (v["class"], v["anomaly"]) == ("UNSCORED_PROTOCOL", "run_tests_cleanup_not_verified")


def test_s0_row_with_run_tests_activity_is_refused(tmp_path):
    _job_with_meta(tmp_path / "a", RT_META, gate=None, steps=[_step("submit")], reward=0.0)
    v = run.classify({**run.extract_evidence(tmp_path / "a", 0), "arm": "S0"})
    assert v["anomaly"] == "run_tests_in_s0_arm" and v["class"] == "UNSCORED_PROTOCOL"
    _job_with_meta(tmp_path / "b", None, steps=[_rt_step(), _step("submit")], reward=0.0)
    assert run.classify({**run.extract_evidence(tmp_path / "b", 0), "arm": "S0"})["anomaly"] == "run_tests_in_s0_arm"
    _job_with_meta(tmp_path / "c", None, steps=[_step("submit")], reward=0.0)
    assert run.classify({**run.extract_evidence(tmp_path / "c", 0), "arm": "S0"})["class"] == "FAIL"


def test_run_tests_text_never_enters_the_row(tmp_path):
    secret = "SECRET-TEST-TEXT-xyz"
    step = _rt_step()
    step["observation"] = secret
    step["run_tests"]["note"] = secret
    _job_with_meta(tmp_path / "j", RT_META, steps=[step, _step("submit")], reward=0.0)
    ev = run.extract_evidence(tmp_path / "j", 0)
    row = run.sanitized_row("t-b", 0, ev, run.classify({**ev, "arm": "S1"}), trials=1, attempt_index=0, measured_wall_s=1.0)
    assert secret not in json.dumps(row)


# ------------------------------------------------------------------ paired block with a fake Harbor
class ArmFake:
    def __init__(self, arm, script, log):
        self.arm, self.script, self.log = arm, script, log

    def __call__(self, task_id, attempt, task_path, jobs_dir):
        self.log.append((self.arm, task_id, attempt))
        plan = dict(self.script[task_id])
        meta = RT_META if self.arm == "S1" else None
        _job_with_meta(jobs_dir, meta, **plan)
        return 0


def _arms(tmp_path, scripts, log, order_check=None):
    arms = {}
    for arm in ("S0", "S1"):
        arms[arm] = {
            "runner": ArmFake(arm, scripts[arm], log),
            "fingerprint": run.arm_fingerprint({"mode": "scored", "draw_sha256": "d"}, arm, arm.lower() * 32,
                                               "p" * 64, {"provider_retry_max": 2,
                                                          "run_tests": {"max_calls": 5} if arm == "S1" else None}),
            "preflight": None, "system_prompt_sha256": "p" * 64,
            "row_extra": {"arm": arm, "strategy_sha256": arm.lower() * 32,
                          "edit_origin": run.EDIT_ORIGINS[arm], "pilot": 2},
        }
    return arms


def _scripts(s0_results, s1_results):
    def plan(result):
        return {"steps": [_rt_step(), _step("submit")] if result[1] else [_step("submit")], "reward": result[0]}

    return {"S0": {t: plan((r, False)) for t, r in zip(SAMPLE, s0_results)},
            "S1": {t: plan((r, True)) for t, r in zip(SAMPLE, s1_results)}}


def test_paired_block_alternates_order_uses_separate_dirs_and_records_arm(tmp_path):
    _tasks(tmp_path)
    log = []
    scripts = _scripts([0.0] * 6, [1.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    block = run.run_paired_block(_draw(), [0, 1, 2], taskroot=tmp_path / "tasks", out_root=tmp_path / "out",
                                 arms=_arms(tmp_path, scripts, log), server_alive=lambda: True, label="0-2")
    assert block["complete"] and block["stop_reason"] is None
    assert [(a, t) for a, t, _ in log] == [("S0", "t-b"), ("S1", "t-b"), ("S1", "t-c"), ("S0", "t-c"),
                                           ("S0", "t-d"), ("S1", "t-d")]
    assert block["arm_order"] == {"0": ["S0", "S1"], "1": ["S1", "S0"], "2": ["S0", "S1"]}
    for arm in ("S0", "S1"):
        meta = json.loads((tmp_path / "out" / arm / "meta.json").read_text())
        assert meta["arm"] == arm and meta["pilot"] == 2
        rows = [json.loads(p.read_text()) for p in sorted((tmp_path / "out" / arm / "final").glob("*.json"))]
        assert len(rows) == 3 and {r["arm"] for r in rows} == {arm}
        assert {r["edit_origin"] for r in rows} == {run.EDIT_ORIGINS[arm]}
    s1_rows = {json.loads(p.read_text())["task_id"]: json.loads(p.read_text())
               for p in (tmp_path / "out" / "S1" / "final").iterdir()}
    assert s1_rows["t-b"]["class"] == "PASS" and s1_rows["t-b"]["run_tests"]["run_tests_calls"] == 1
    assert (tmp_path / "out" / "block-summaries" / "block-0-2.json").is_file()


def test_paired_block_resume_skips_finished_and_stops_on_tripwire(tmp_path):
    _tasks(tmp_path)
    log = []
    scripts = _scripts([0.0] * 6, [0.0] * 6)
    arms = _arms(tmp_path, scripts, log)
    run.run_paired_block(_draw(), [0], taskroot=tmp_path / "tasks", out_root=tmp_path / "out", arms=arms,
                         server_alive=lambda: True)
    n = len(log)
    run.run_paired_block(_draw(), [0, 1], taskroot=tmp_path / "tasks", out_root=tmp_path / "out", arms=arms,
                         server_alive=lambda: True)
    assert [x[:2] for x in log[n:]] == [("S1", "t-c"), ("S0", "t-c")]  # t-b was already final in both arms
    scripts["S0"]["t-d"] = {"steps": [_step("terminal", tripwire_flags=["namespace_tool"])], "reward": 0.0}
    block = run.run_paired_block(_draw(), [2, 3], taskroot=tmp_path / "tasks", out_root=tmp_path / "out",
                                 arms=_arms(tmp_path, scripts, log), server_alive=lambda: True)
    assert block["stop_reason"] == "tripwire_namespace_or_mount" and not block["complete"]
    assert not (tmp_path / "out" / "S0" / "final" / "t-e.json").exists()


def test_arm_results_dirs_refuse_each_others_fingerprint(tmp_path):
    _tasks(tmp_path)
    log = []
    arms = _arms(tmp_path, _scripts([0.0] * 6, [0.0] * 6), log)
    run.run_paired_block(_draw(), [0], taskroot=tmp_path / "tasks", out_root=tmp_path / "out", arms=arms)
    swapped = {"S0": arms["S1"], "S1": arms["S0"]}
    swapped["S0"]["row_extra"] = arms["S0"]["row_extra"]
    with pytest.raises(SystemExit, match="fingerprint"):
        run.run_paired_block(_draw(), [1], taskroot=tmp_path / "tasks", out_root=tmp_path / "out", arms=swapped)


# ------------------------------------------------------------------ paired summarizer
def _row(task, arm, cls, rt=None, **kw):
    row = {"task_id": task, "draw_index": SAMPLE.index(task), "class": cls, "arm": arm,
           "strategy_sha256": arm.lower() * 32, "system_prompt_sha256": "p" * 64,
           "edit_origin": "hand_written" if arm == "S1" else None, "tokens": {"input": 10, "cached": 0, "output": 5},
           "wall_seconds": 30.0, "nudge_count": 0, "needs_review": False, "tripwire_flags": [], "provider_retries": 0,
           "run_tests": rt or {}}
    row.update(kw)
    return row


def _rows(classes0, classes1, rt1=None):
    r0 = [_row(t, "S0", c) for t, c in zip(SAMPLE, classes0)]
    r1 = [_row(t, "S1", c, (rt1 or {}).get(t)) for t, c in zip(SAMPLE, classes1)]
    return r0, r1


def test_paired_counts_discordant_pairs_and_no_inference_fields():
    r0, r1 = _rows(["PASS", "FAIL", "FAIL", "PASS", "UNSCORED_PROVIDER", "FAIL"],
                   ["PASS", "PASS", "FAIL", "FAIL", "FAIL", "UNSCORED_CONTEXT"],
                   {"t-d": {"run_tests_calls": 2, "run_tests_ran": 2, "run_tests_last_failed": 0, "run_tests_last_errors": 0,
                            "run_tests_last_passed": 5}})
    res = paired.paired_summary(r0, r1, planned_ids=SAMPLE)
    both = res["paired_views"]["scored_in_both_arms"]
    assert both == {"n": 4, "both_pass": 1, "s0_pass_s1_not": 1, "s1_pass_s0_not": 1, "neither_pass": 1,
                    "discordant_pairs": 2}
    allv = res["paired_views"]["all_attempted_unscored_counted_as_not_passed"]
    assert allv["n"] == 6 and allv["s0_pass_s1_not"] == 1 and allv["s1_pass_s0_not"] == 1 and allv["both_pass"] == 1
    assert [t["task_id"] for t in res["tasks_with_an_unscored_arm"]] == ["t-f", "t-g"]
    assert res["s1_tool_use"]["tasks_last_run_all_green_but_not_pass"] == ["t-d"]
    body = {k: v for k, v in res.items() if k not in ("note", "arm_summaries")}  # notes state the negatives
    text = json.dumps(body).lower()
    for forbidden in ("p_value", "p-value", "significan", "mcnemar_p", "better", "worse", "improve"):
        assert forbidden not in text
    md = paired.markdown_table(res)
    assert "| t-b | S0 | PASS | PASS |" in md and "s0_pass_s1_not=1" in md


def test_paired_refuses_mismatched_or_mislabelled_rows():
    r0, r1 = _rows(["FAIL"] * 6, ["FAIL"] * 6)
    with pytest.raises(ValueError, match="task sets differ"):
        paired.paired_summary(r0[:-1], r1, planned_ids=SAMPLE)
    bad = [dict(r, arm="S0") for r in r1]
    with pytest.raises(ValueError, match="labelled"):
        paired.paired_summary(r0, bad, planned_ids=SAMPLE)
    mixed = [dict(r) for r in r1]
    mixed[0]["strategy_sha256"] = "z" * 64
    with pytest.raises(ValueError, match="not uniform"):
        paired.paired_summary(r0, mixed, planned_ids=SAMPLE)
    wrong_origin = [dict(r, edit_origin="agent_proposed") for r in r1]
    with pytest.raises(ValueError, match="edit_origin"):
        paired.paired_summary(r0, wrong_origin, planned_ids=SAMPLE)


def test_pairing_meta_requires_identical_setup_except_arm_fields():
    base = {"mode": "scored", "draw_sha256": "d", "pool_sha256": "p", "seed_root": 1, "max_output_tokens": 4096,
            "source_commit": "c" * 40, "pilot": 2, "provider_retry_max": 2}
    m0 = {**base, "arm": "S0", "strategy_sha256": "a", "system_prompt_sha256": "x", "run_tests": None}
    m1 = {**base, "arm": "S1", "strategy_sha256": "b", "system_prompt_sha256": "y", "run_tests": {"max_calls": 5}}
    paired.check_pairing_meta(m0, m1)
    with pytest.raises(ValueError, match="differ"):
        paired.check_pairing_meta(m0, {**m1, "source_commit": "d" * 40})
    with pytest.raises(ValueError, match="differ"):
        paired.check_pairing_meta(m0, {**m1, "provider_retry_max": 0})
    with pytest.raises(ValueError, match="arm labels"):
        paired.check_pairing_meta(m1, m0)


def test_paired_cli_end_to_end(tmp_path):
    _tasks(tmp_path)
    log = []
    scripts = _scripts([0.0] * 6, [1.0, 0.0, 0.0, 0.0, 0.0, 0.0])
    run.run_paired_block(_draw(), list(range(6)), taskroot=tmp_path / "tasks", out_root=tmp_path / "out",
                         arms=_arms(tmp_path, scripts, log), server_alive=lambda: True)
    draw = tmp_path / "draw.json"
    draw.write_text(json.dumps(_draw()))
    out = tmp_path / "paired.json"
    # the fake fingerprints differ only in arm fields except that S0 has run_tests None: valid pairing
    assert paired.main(["--s0-dir", str(tmp_path / "out" / "S0"), "--s1-dir", str(tmp_path / "out" / "S1"),
                        "--draw", str(draw), "--output", str(out)]) == 0
    res = json.loads(out.read_text())
    assert res["paired_views"]["scored_in_both_arms"]["s1_pass_s0_not"] == 1
    assert out.with_suffix(".md").is_file()


# ------------------------------------------------------------------ sbatch
SBATCH = _DIR / "10_pilot2_block.sbatch"


def test_sbatch_syntax_lf_and_required_pins():
    raw = SBATCH.read_bytes()
    assert b"\r" not in raw
    text = raw.decode()
    bash = shutil.which("bash")
    if bash:
        assert subprocess.run([bash, "-n", str(SBATCH)], capture_output=True).returncode == 0
    for name in ("AAS_EXPECTED_S0_SHA256", "AAS_EXPECTED_S1_SHA256", "AAS_EXPECTED_SYSTEM_PROMPT_SHA256_S0",
                 "AAS_EXPECTED_SYSTEM_PROMPT_SHA256_S1", "AAS_PROVIDER_RETRY_MAX", "AAS_RUN_TESTS_MAX_CALLS",
                 "AAS_RUN_TESTS_TAIL_CHARS", "AAS_RUN_TESTS_TIMEOUT_S", "AAS_RESULTS_DIR"):
        assert f': "${{{name}:?' in text or f"${{{name}:?" in text, name
    assert "from strategy_schema.defaults import s0, s1_run_tests" in text
    assert text.count('[ "$S0_HASH" = "$AAS_EXPECTED_S0_SHA256" ]') == 1
    assert text.count('[ "$S1_HASH" = "$AAS_EXPECTED_S1_SHA256" ]') == 1
    assert "06_run_pilot.py\" run2" in text and "--strategy-s1 \"$STRATEGY_S1\"" in text
    assert '--provider-retry-max "$AAS_PROVIDER_RETRY_MAX"' in text
    assert 'pilot1_results_dir_refused' in text and "--qos=short" in text and "--time=02:00:00" in text
    # comparisons and gate validation happen before the model server is started
    for marker in ("s1_hash_mismatch", "isolation_evidence_invalid", "egress_evidence_invalid", "tamper_evidence_invalid"):
        assert text.index(marker) < text.index("starting localhost-only model server")
    assert "provisional_gate6_refused_in_scored_mode" in text and "--gpus" in text


def test_pilot1_sbatch_is_untouched_by_pilot2():
    old = (_DIR / "06_pilot_chunk.sbatch").read_text()
    assert "run2" not in old and "AAS_EXPECTED_S1_SHA256" not in old


def test_second_arm_starts_from_the_pristine_workspace_not_the_first_arms_solution(tmp_path):
    _tasks(tmp_path)
    seen: list[tuple[str, str, list[str]]] = []
    scripts = _scripts([0.0] * 6, [0.0] * 6)

    class DirtyingFake(ArmFake):
        def __call__(self, task_id, attempt, task_path, jobs_dir):
            ws = task_path / "environment" / "workspace"
            seen.append((self.arm, task_id, sorted(p.name for p in ws.iterdir())))
            (ws / f"solution_by_{self.arm}.py").write_text("agent work")  # the arm's end state stays on disk
            (ws / "starter.py").write_text(f"modified by {self.arm}")
            return super().__call__(task_id, attempt, task_path, jobs_dir)

    arms = _arms(tmp_path, scripts, [])
    for arm in arms:
        arms[arm]["runner"] = DirtyingFake(arm, scripts[arm], [])
    run.run_paired_block(_draw(), [0, 1], taskroot=tmp_path / "tasks", out_root=tmp_path / "out", arms=arms)
    assert [(a, t) for a, t, _ in seen] == [("S0", "t-b"), ("S1", "t-b"), ("S1", "t-c"), ("S0", "t-c")]
    assert all(files == ["starter.py"] for _, _, files in seen)  # every trial of both arms saw only the stub
    assert (tmp_path / "out" / "pristine" / "t-b" / "starter.py").read_text() == "pristine"
    # the post-hoc workspace diff of the second arm is against the shared pristine snapshot, not against the first arm
    row = json.loads((tmp_path / "out" / "S1" / "final" / "t-b.json").read_text())
    paths = {c["path"] for c in row["workspace_changes"]["files"]}
    assert paths == {"solution_by_S1.py", "starter.py"}


def test_pristine_refuses_when_either_arm_already_ran_on_a_dirty_workspace(tmp_path):
    _tasks(tmp_path)
    task = tmp_path / "tasks" / "polyglot_python_t-b"
    (tmp_path / "out" / "S0").mkdir(parents=True)
    (tmp_path / "out" / "S0" / "attempts.jsonl").write_text(json.dumps({"task_id": "t-b"}) + "\n")
    with pytest.raises(run.PristineUnavailable):
        run.ensure_pristine(task, tmp_path / "out" / "S1", "t-b", snapshot_root=tmp_path / "out" / "pristine",
                            attempts_dirs=[tmp_path / "out" / "S0", tmp_path / "out" / "S1"])


def test_sbatch_agent_override_is_lifecycle_only_and_refused_before_any_work():
    text = SBATCH.read_text()
    refuse = text.index("agent_import_path_refused_in_scored_mode")
    assert refuse < text.index("module load apptainer") or refuse < text.index("starting localhost-only model server")
    assert refuse < text.index("sha256sum \"$MODEL\"")
    assert '--agent-import-path "$AAS_AGENT_IMPORT_PATH"' in text


def test_runner_refuses_agent_override_outside_lifecycle(tmp_path):
    with pytest.raises(SystemExit):
        run.main(["run2", "--draw", "d", "--expected-draw-sha256", "0" * 64, "--expected-pool-sha256", "0" * 64,
                  "--manifest", "m", "--expected-harbor-commit", "h", "--strategy-s0", "a", "--strategy-s1", "b",
                  "--expected-strategy-sha256-s0", "0" * 64, "--expected-strategy-sha256-s1", "0" * 64,
                  "--expected-system-prompt-sha256-s0", "0" * 64, "--expected-system-prompt-sha256-s1", "0" * 64,
                  "--taskroot", "t", "--out", "o", "--port", "1", "--run-id", "r", "--source-commit", "c",
                  "--model-name", "m", "--cache-dir", "c", "--wheelhouse", "w", "--runtime-deps", "d",
                  "--agent-import-path", "x:Y", "--indices", "0"])


def test_refused_calls_do_not_downgrade_an_s1_trial_real_tool_summary_into_real_classify(tmp_path):
    from environments import run_tests_tool as rt

    # 7 calls with a cap of 5: the 6th and 7th are refused; the last call is also near the wall budget
    meta = real_meta(calls=7, max_calls=5)
    assert meta["refused_cap"] == 2 and meta["cleanup_failed"] == 0 and meta["scan_incomplete"] == 0
    near = real_meta(calls=3, max_calls=5, last_remaining=rt.MIN_REMAINING_WALL_S - 1)
    assert near["refused_time"] == 1 and near["cleanup_failed"] == 0
    for i, m in enumerate((meta, near)):
        _job_with_meta(tmp_path / f"j{i}", m, steps=[_rt_step(), _step("submit")], reward=1.0)
        v = run.classify({**run.extract_evidence(tmp_path / f"j{i}", 0), "arm": "S1"})
        assert (v["class"], v["anomaly"]) == ("PASS", None), v


def test_scan_incomplete_has_its_own_label_and_unstaged_set_is_flagged(tmp_path):
    inc = real_meta(calls=1, incomplete=1)
    assert inc["scan_incomplete"] == 1
    _job_with_meta(tmp_path / "a", inc, steps=[_rt_step(), _step("submit")], reward=1.0)
    v = run.classify({**run.extract_evidence(tmp_path / "a", 0), "arm": "S1"})
    assert (v["class"], v["anomaly"]) == ("UNSCORED_PROTOCOL", "run_tests_scan_incomplete")
    _job_with_meta(tmp_path / "b", {**real_meta(), "unstaged_unexpected": 2}, steps=[_rt_step(), _step("submit")],
                   reward=0.0)
    v = run.classify({**run.extract_evidence(tmp_path / "b", 0), "arm": "S1"})
    assert v["class"] == "FAIL" and "run_tests_staged_set_differs_from_verifier" in v["anomaly"]
    _job_with_meta(tmp_path / "c", {**real_meta(calls=1, upload=False)}, steps=[_rt_step(), _step("submit")],
                   reward=0.0)
    v = run.classify({**run.extract_evidence(tmp_path / "c", 0), "arm": "S1"})
    assert v["class"] == "FAIL" and "run_tests_tool_never_ran" in v["anomaly"]


def _rows_r(classes, **kw):
    return [_row(t, "S0r", c, strategy_sha256="s0" * 32, **kw) for t, c in zip(SAMPLE, classes)]


def _rows_s0(classes):
    return [_row(t, "S0", c, strategy_sha256="s0" * 32) for t, c in zip(SAMPLE, classes)]


def test_task_set_mismatch_is_a_clear_refusal_not_a_keyerror():
    r0, r1 = _rows(["FAIL"] * 6, ["FAIL"] * 6)
    r1[0] = dict(r1[0], task_id="t-zzz")
    with pytest.raises(ValueError, match=r"task sets differ: only in S0: \['t-b'\]; only in S1: \['t-zzz'\]"):
        paired.paired_summary(r0, r1, planned_ids=SAMPLE)
    a0, a1 = _rows(["FAIL"] * 6, ["FAIL"] * 6)
    with pytest.raises(ValueError, match="duplicate"):
        paired.paired_summary(a0 + [a0[1]], a1 + [a1[1]], planned_ids=SAMPLE)


def test_arm_order_and_retries_reported_per_task_and_arm():
    r0, r1 = _rows(["FAIL"] * 6, ["FAIL"] * 6)
    r0[1] = dict(r0[1], provider_retries=2)
    r1[2] = dict(r1[2], provider_retries=1)
    res = paired.paired_summary(r0, r1, planned_ids=SAMPLE)
    firsts = {t["task_id"]: t["first_arm"] for t in res["per_task"]}
    assert firsts == {"t-b": "S0", "t-c": "S1", "t-d": "S0", "t-e": "S1", "t-f": "S0", "t-g": "S1"}
    assert res["provider_retries_total"] == {"S0": 2, "S1": 1}
    assert res["tasks_with_provider_retries"] == {"S0": ["t-c"], "S1": ["t-d"]}
    assert res["noise_reference_s0_vs_s0r"] is None
    assert "| first arm |" in paired.markdown_table(res) and "| S1 | FAIL | FAIL |" in paired.markdown_table(res)


def test_s0_replicate_noise_reference_next_to_s0_vs_s1():
    r0 = _rows_s0(["PASS", "FAIL", "FAIL", "FAIL", "UNSCORED_PROVIDER", "FAIL"])
    rr = _rows_r(["FAIL", "FAIL", "PASS", "FAIL", "FAIL", "FAIL"])
    r1 = [_row(t, "S1", c) for t, c in zip(SAMPLE, ["PASS", "FAIL", "FAIL", "FAIL", "FAIL", "PASS"])]
    res = paired.paired_summary(r0, r1, planned_ids=SAMPLE, rows_s0r=rr)
    noise = res["noise_reference_s0_vs_s0r"]
    assert noise["scored_in_both_passes"] == {"n": 5, "both_pass": 0, "s0_pass_s1_not": 1, "s1_pass_s0_not": 1,
                                             "neither_pass": 3, "discordant_pairs": 2}
    assert res["arm_summaries"]["S0r"]["attempted"] == 6 and res["provider_retries_total"]["S0r"] == 0
    md = paired.markdown_table(res)
    assert "S0 vs S0r (noise reference)" in md and "| S0r |" in md
    body = {k: v for k, v in res.items() if k not in ("arm_summaries", "note", "noise_reference_s0_vs_s0r")}
    text = json.dumps(body).lower()
    assert "significan" not in text and "p-value" not in text
    # S0r must be S0 again: refuse a different strategy hash or arm label
    bad = [dict(r, strategy_sha256="zz" * 32) for r in rr]
    with pytest.raises(ValueError, match="same strategy_sha256"):
        paired.paired_summary(r0, r1, planned_ids=SAMPLE, rows_s0r=bad)
    with pytest.raises(ValueError, match="labelled"):
        paired.paired_summary(r0, r1, planned_ids=SAMPLE, rows_s0r=[dict(r, arm="S0") for r in rr])


def test_replicate_meta_requires_same_setup_different_seed_root():
    base = {"mode": "scored", "draw_sha256": "d", "pool_sha256": "p", "max_output_tokens": 4096, "pilot": 2,
            "source_commit": "c" * 40, "strategy_sha256": "a", "system_prompt_sha256": "x", "run_tests": None,
            "provider_retry_max": 2}
    m0 = {**base, "arm": "S0", "seed_root": 20261201}
    mr = {**base, "arm": "S0r", "seed_root": 20261202}
    paired.check_replicate_meta(m0, mr)
    with pytest.raises(ValueError, match="different model seed root"):
        paired.check_replicate_meta(m0, {**mr, "seed_root": 20261201})
    with pytest.raises(ValueError, match="more than"):
        paired.check_replicate_meta(m0, {**mr, "strategy_sha256": "b"})
    with pytest.raises(ValueError, match="arm labels"):
        paired.check_replicate_meta(mr, m0)


def test_s0r_is_s0_again_for_strategy_and_is_a_non_tool_arm(tmp_path):
    assert run.expected_arm_strategy_json("S0r") == run.expected_arm_strategy_json("S0")
    assert run.EDIT_ORIGINS["S0r"] is None
    _job_with_meta(tmp_path / "a", real_meta(calls=1), gate=None, steps=[_step("submit")], reward=0.0)
    v = run.classify({**run.extract_evidence(tmp_path / "a", 0), "arm": "S0r"})
    assert v["anomaly"] == "run_tests_in_s0_arm"
    assert run.MAX_PAIRED_BLOCK_TASKS == 1 and run.MAX_REPLICATE_CHUNK_TASKS == 3


def test_replicate_chunk_in_its_own_dir_with_its_own_fingerprint(tmp_path):
    _tasks(tmp_path)
    fp_s0 = run.arm_fingerprint({"mode": "scored", "seed_root": 20261201}, "S0", "a" * 64, "p" * 64, {})
    fp_r = run.arm_fingerprint({"mode": "scored", "seed_root": 20261202}, "S0r", "a" * 64, "p" * 64, {})
    assert {k for k in fp_s0 if fp_s0[k] != fp_r[k]} == {"arm", "seed_root"}
    log = []
    scripts = _scripts([0.0] * 6, [0.0] * 6)
    summary = run.run_chunk(_draw(), [0, 1, 2], taskroot=tmp_path / "tasks", out_dir=tmp_path / "out" / "S0r",
                            harbor_runner=ArmFake("S0r", scripts["S0"], log), fingerprint=fp_r,
                            row_extra={"arm": "S0r", "strategy_sha256": "s0" * 32, "edit_origin": None, "pilot": 2},
                            snapshot_root=tmp_path / "out" / "pristine",
                            attempts_dirs=[tmp_path / "out" / a for a in ("S0", "S1", "S0r")])
    assert summary["complete"] and len(summary["rows"]) == 3 and {r["arm"] for r in summary["rows"]} == {"S0r"}
    with pytest.raises(SystemExit, match="fingerprint"):  # S0r results cannot be resumed as S0
        run.run_chunk(_draw(), [3], taskroot=tmp_path / "tasks", out_dir=tmp_path / "out" / "S0r",
                      harbor_runner=ArmFake("S0", scripts["S0"], log), fingerprint=fp_s0)


def test_sbatch_block_size_guards_and_replicate_option():
    text = SBATCH.read_text()
    bash = shutil.which("bash")
    assert "--replicate" in text and 'paired_block_must_be_one_task' in text and "replicate_chunk_over_3_tasks" in text
    assert text.index("paired_block_must_be_one_task") < text.index("starting localhost-only model server")
    if bash:
        start = text.index('if [ "${AAS_LIFECYCLE:-0}" != 1 ]; then\n  if [ "${AAS_REPLICATE:-0}" = 1 ]')
        end = text.index("if [ \"${AAS_REPLICATE:-0}\" = 1 ] && [ \"${AAS_LIFECYCLE:-0}\" = 1 ]")
        block = text[start:end]
        def run_guard(indices, replicate):
            script = f'AAS_CHUNK_INDICES="{indices}"; AAS_REPLICATE={replicate}; AAS_LIFECYCLE=0\n{block}\necho passed'
            return subprocess.run([bash, "-c", script], capture_output=True, text=True).stdout.strip().endswith("passed")
        assert run_guard("4", 0) and not run_guard("0-1", 0) and not run_guard("x", 0)
        assert run_guard("0-2", 1) and run_guard("5", 1) and not run_guard("0-3", 1)


# ------------------------------------------------------------------ verifier artifacts in the bound workspace
VERIFIER_TEST = "def test_x():\n    assert solution() == 1\n"


def _tasks_with_tests(tmp_path):
    _tasks(tmp_path)
    for t in SAMPLE + ["t-a"]:
        d = tmp_path / "tasks" / f"polyglot_python_{t}" / "tests"
        d.mkdir(exist_ok=True)
        (d / f"{t.replace('-', '_')}_test.py").write_text(VERIFIER_TEST)
        (d / "test.sh").write_text("#!/bin/bash\n")


def _real_preflight(tid, task_path):
    return chk.check_task_static(task_path, f'source: "{task_path / "environment" / "workspace"}"\n')


class VerifierWritingFake(ArmFake):
    """Like the real verifier: after the trial, its own test file, .pytest_cache and __pycache__ are in /app."""

    def __call__(self, task_id, attempt, task_path, jobs_dir):
        ws = task_path / "environment" / "workspace"
        (ws / "starter.py").write_text(f"solution by {self.arm}")  # the arm's own work
        rc = super().__call__(task_id, attempt, task_path, jobs_dir)
        (ws / f"{task_id.replace('-', '_')}_test.py").write_text(VERIFIER_TEST)
        (ws / ".pytest_cache" / "v").mkdir(parents=True)
        (ws / ".pytest_cache" / "v" / "x").write_text("c")
        (ws / "__pycache__").mkdir()
        (ws / "__pycache__" / "m.pyc").write_bytes(b"\0")
        return rc


def test_second_arm_passes_the_static_preflight_after_the_first_arms_verifier_artifacts(tmp_path):
    _tasks_with_tests(tmp_path)
    scripts = _scripts([0.0] * 6, [0.0] * 6)
    arms = _arms(tmp_path, scripts, [])
    for arm in arms:
        arms[arm]["runner"] = VerifierWritingFake(arm, scripts[arm], [])
        arms[arm]["preflight"] = _real_preflight
    block = run.run_paired_block(_draw(), [0], taskroot=tmp_path / "tasks", out_root=tmp_path / "out", arms=arms)
    assert block["complete"] and block["stop_reason"] is None, block
    ws = tmp_path / "tasks" / "polyglot_python_t-b" / "environment" / "workspace"
    assert not (ws / "t_b_test.py").exists() and not (ws / ".pytest_cache").exists()  # task root left clean at rest
    for arm in ("S0", "S1"):
        row = json.loads((tmp_path / "out" / arm / "final" / "t-b.json").read_text())
        assert row["workspace_flagged"] == []
        assert row["verifier_artifacts"]["test_files"] == 1 and row["verifier_artifacts"]["cache_files"] == 2
        assert {c["path"] for c in row["workspace_changes"]["files"]} == {"starter.py"}  # only the arm's own work
    # an interrupted run or an older runner leaves the artifacts at rest: the next trial must restore BEFORE its preflight
    (ws / 't_b_test.py').write_text(VERIFIER_TEST)
    (ws / '.pytest_cache').mkdir()
    # a later trial of the same task (here: the S0r pass) also starts from the restored state
    fp = run.arm_fingerprint({"mode": "scored", "seed_root": 20261202}, "S0r", "a" * 64, "p" * 64, {})
    s = run.run_chunk(_draw(), [0], taskroot=tmp_path / "tasks", out_dir=tmp_path / "out" / "S0r",
                      harbor_runner=VerifierWritingFake("S0r", scripts["S0"], []), fingerprint=fp,
                      preflight=_real_preflight, row_extra={"arm": "S0r", "strategy_sha256": "s" * 64, "edit_origin": None},
                      snapshot_root=tmp_path / "out" / "pristine",
                      attempts_dirs=[tmp_path / "out" / a for a in ("S0", "S1", "S0r")])
    assert s["complete"] and s["stop_reason"] is None


def test_a_dirty_snapshot_is_still_refused(tmp_path):
    _tasks_with_tests(tmp_path)
    # (a) a snapshot that itself contains the verifier test file (taken from a dirty workspace) fails the preflight
    snap = tmp_path / "out" / "pristine" / "t-b"
    snap.mkdir(parents=True)
    (snap / "starter.py").write_text("pristine")
    (snap / "t_b_test.py").write_text(VERIFIER_TEST)
    s = run.run_chunk(_draw(), [0], taskroot=tmp_path / "tasks", out_dir=tmp_path / "out" / "S0",
                      harbor_runner=lambda *a: pytest.fail("must not run"), preflight=_real_preflight,
                      snapshot_root=tmp_path / "out" / "pristine")
    assert s["stop_reason"] == "static_isolation_preflight_failed"
    assert "verifier_test_filenames_absent_from_workspace" in s["preflight_failed_checks"]["t-b"]
    # (b) attempts exist, no snapshot: refused (a first snapshot would capture an arm's solution)
    shutil.rmtree(tmp_path / "out" / "pristine")
    (tmp_path / "out" / "S1").mkdir()
    (tmp_path / "out" / "S1" / "attempts.jsonl").write_text(json.dumps({"task_id": "t-b"}) + "\n")
    s = run.run_chunk(_draw(), [0], taskroot=tmp_path / "tasks", out_dir=tmp_path / "out" / "S0",
                      harbor_runner=lambda *a: pytest.fail("must not run"), preflight=_real_preflight,
                      snapshot_root=tmp_path / "out" / "pristine",
                      attempts_dirs=[tmp_path / "out" / "S0", tmp_path / "out" / "S1"])
    assert s["stop_reason"] == "pristine_workspace_unavailable"


def test_restore_removes_new_entries_and_verifies_the_tree(tmp_path, monkeypatch):
    _tasks(tmp_path)
    task = tmp_path / "tasks" / "polyglot_python_t-b"
    ws = task / "environment" / "workspace"
    snap = run.ensure_pristine(task, tmp_path / "out", "t-b")
    (ws / "extra_dir" / "deep").mkdir(parents=True)
    (ws / "extra_dir" / "deep" / "f.py").write_text("x")
    (ws / ".pytest_cache").mkdir()
    (ws / "__pycache__").mkdir()
    (ws / "starter.py").write_text("changed")
    run.restore_workspace(task, snap)
    assert run.tree_digest(ws) == run.tree_digest(snap) == {"starter.py": hashlib.sha256(b"pristine").hexdigest()}
    real_copytree = shutil.copytree

    def sloppy(src, dst, *a, **k):
        real_copytree(src, dst, *a, **k)
        (Path(dst) / "stray.txt").write_text("stray")

    monkeypatch.setattr(run.shutil, "copytree", sloppy)
    with pytest.raises(run.PristineUnavailable):
        run.restore_workspace(task, snap)


def _vws(root, files):
    for rel, text in files.items():
        f = root / rel
        f.parent.mkdir(parents=True, exist_ok=True)
        f.write_text(text)


def test_workspace_diff_classifies_verifier_artifacts_and_keeps_model_written_files_flagged(tmp_path):
    pristine, current, tests = tmp_path / "p", tmp_path / "c", tmp_path / "tests"
    _vws(pristine, {"phone_number.py": "stub"})
    _vws(tests, {"phone_number_test.py": VERIFIER_TEST, "test.sh": "#!/bin/bash", ".meta/config.json": "{}"})
    _vws(current, {
        "phone_number.py": "def clean(x): ...",                  # model work, not flagged
        "phone_number_test.py": VERIFIER_TEST,                    # verifier copy: same name, same bytes -> artifact
        "test_file.py": "def test_a(): pass",                     # model-written scratch tests -> flagged
        "test_long.py": "def test_b(): pass",
        "copy_of_verifier_test.py": VERIFIER_TEST,                # same bytes, DIFFERENT name -> still flagged
        ".pytest_cache/v/cache": "x", "__pycache__/phone_number.pyc": "y",   # verifier-created caches
    })
    res = run.workspace_changes(pristine, current, tests)
    assert sorted(res["workspace_flagged"]) == ["copy_of_verifier_test.py", "test_file.py", "test_long.py"]
    assert "phone_number_test.py" not in json.dumps(res["workspace_changes"])
    assert res["verifier_artifacts"] == {"test_files": 1, "test_file_names": ["phone_number_test.py"], "cache_files": 2,
                                         "count": 3}
    # same NAME as the verifier's file but other content (a model-written or edited test file) is still flagged
    _vws(current, {"phone_number_test.py": "def test_mine(): assert True"})
    res = run.workspace_changes(pristine, current, tests)
    assert "phone_number_test.py" in res["workspace_flagged"] and res["verifier_artifacts"]["test_files"] == 0
    # without the verifier tests dir nothing is an artifact (old behaviour)
    assert "phone_number_test.py" in run.workspace_changes(pristine, current)["workspace_flagged"]


def test_chunk_row_has_no_flag_for_the_verifiers_own_test_file(tmp_path):
    _tasks_with_tests(tmp_path)
    plan = {t: {"steps": [_step("submit")], "reward": 0.0} for t in SAMPLE}
    summary = run.run_chunk(_draw(), [0], taskroot=tmp_path / "tasks", out_dir=tmp_path / "out",
                            harbor_runner=VerifierWritingFake("S0", plan, []), server_alive=lambda: True)
    row = summary["rows"][0]
    assert row["class"] == "FAIL" and row["workspace_flagged"] == [] and not row["needs_review"]
    assert row["verifier_artifacts"]["test_files"] == 1 and row["verifier_artifacts"]["cache_files"] == 2


def test_paired_table_reports_forced_versus_voluntary_tool_use_and_gate_exits():
    r0 = _rows_s0(["FAIL"] * 6)
    gate = lambda refusals, exit_: {"enabled": True, "refusals": refusals, "exit": exit_,
                                    "run_tests_successes_at_submit": 1 if exit_ == "satisfied" else 0}
    use = [("forced", 1, 1, "satisfied"), ("voluntary", 1, 0, "satisfied"), ("none", 0, 3, "refusal_limit"),
           ("forced", 2, 2, "satisfied"), ("none", 0, 0, "tool_unavailable"), ("voluntary", 3, 0, "satisfied")]
    r1 = [_row(t, "S1", "FAIL", run_tests_use=u, run_tests_successes=s, submit_refusals=ref,
               submit_gate=gate(ref, ex)) for t, (u, s, ref, ex) in zip(SAMPLE, use)]
    res = paired.paired_summary(r0, r1, planned_ids=SAMPLE)
    tu = res["s1_tool_use"]
    assert tu["tool_use_counts"] == {"forced": 2, "voluntary": 2, "none": 2}
    assert tu["forced_tasks"] == ["t-b", "t-e"] and tu["voluntary_tasks"] == ["t-c", "t-g"]
    assert tu["tasks_without_a_successful_run"] == ["t-d", "t-f"] and tu["submit_refusals_total"] == 6
    assert tu["gate_exit_counts"] == {"refusal_limit": 1, "satisfied": 4, "tool_unavailable": 1}
    md = paired.markdown_table(res)
    assert "S1 tool use (successes / submit refusals / gate exit)" in md and "forced (1 / 1 / satisfied)" in md
