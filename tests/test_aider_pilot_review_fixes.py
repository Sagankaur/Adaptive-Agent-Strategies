"""Offline tests for the review fixes: classification hardening, fingerprint/lock, pristine
workspace, lifecycle mode, static preflight. Reuses the fixtures of test_aider_pilot_runner."""

from __future__ import annotations

import json

import pytest

from tests.test_aider_pilot_runner import (
    PASS,
    PROVIDER,
    SAMPLE,
    FakeHarbor,
    _draw,
    _ev,
    _run,
    _step,
    _tasks,
    make_job,
    run,
)


# ---------------------------------------------------------------- (7) rule 2/3 hardening
def test_rule3_requires_exact_name_not_substring(tmp_path):
    ev = _ev(tmp_path, steps=[_step("terminal"), _step("submit")], exc="MyVerifierThing")
    v = run.classify(ev)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["rule"] == 6
    ev = _ev(tmp_path / "b", steps=[_step("submit")], exc="RewardFileNotFoundErrorX")
    assert run.classify(ev)["class"] == "UNSCORED_PROTOCOL"


def test_rule3_requires_step_log_and_submit(tmp_path):
    # exact name but the agent never submitted: not a clean "normal finish" -> PROTOCOL, needs review
    ev = _ev(tmp_path, steps=[_step("terminal")], exc="VerifierOutputParseError")
    v = run.classify(ev)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["needs_review"]
    # model errors present: model-side failure, never HARNESS via rule 3
    steps = [_step("submit"), {"action": "model_error", "seed": None, "tripwire_flags": [], "observation": "x"}]
    ev = _ev(tmp_path / "c", steps=steps, exc="RewardFileEmptyError")
    assert run.classify(ev)["rule"] != 3


def test_missing_step_log_with_model_evidence_is_protocol_not_harness(tmp_path):
    make_job(tmp_path / "j", steps=[], exc="SomethingError")
    # remove the step log and report model tokens in the trial result
    trial_dir = next((tmp_path / "j" / "job-1").glob("trial-*"))
    for f in trial_dir.rglob("aas_steps.jsonl"):
        f.unlink()
    result = json.loads((trial_dir / "result.json").read_text())
    result["agent_result"] = {"n_input_tokens": 500, "n_output_tokens": 20}
    (trial_dir / "result.json").write_text(json.dumps(result))
    ev = run.extract_evidence(tmp_path / "j", 1)
    v = run.classify(ev)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["needs_review"] and v["rule"] == 6


def test_non_unique_step_logs_with_no_other_evidence_still_protocol(tmp_path):
    make_job(tmp_path / "j", steps=[_step("terminal")], exc="SomethingError")
    trial_dir = next((tmp_path / "j" / "job-1").glob("trial-*"))
    (trial_dir / "agent" / "other").mkdir()
    (trial_dir / "agent" / "other" / "aas_steps.jsonl").write_text("")
    ev = run.extract_evidence(tmp_path / "j", 1)
    assert ev["step_logs_found"] == 2 and not ev["step_log_present"]
    assert run.classify(ev)["class"] == "UNSCORED_PROTOCOL"


def test_missing_step_log_and_no_model_evidence_is_harness_rule2(tmp_path):
    ev = run.extract_evidence(tmp_path / "nothing", 1)
    assert run.classify(ev)["class"] == "UNSCORED_HARNESS"


# ------------------------------------------------------- (8) llama.cpp 500 parse failure
PARSE_500 = {"steps": [_step("terminal"), {"action": "model_error", "seed": None, "tripwire_flags": [],
                       "observation": "ProviderError: x returned HTTP 500: Failed to parse tool call arguments as JSON"}],
             "exc": "ProviderError", "exc_msg": "HTTP 500: Failed to parse tool call arguments as JSON"}


def test_http500_parse_failure_is_protocol_and_body_not_stored(tmp_path):
    ev = _ev(tmp_path, **PARSE_500)
    v = run.classify(ev, server_alive=True)
    assert v["class"] == "UNSCORED_PROTOCOL"
    row = run.sanitized_row("t", 0, ev, v, trials=1, attempt_index=0, measured_wall_s=1)
    assert row["provider_error_category"] == "tool_call_parse"
    assert "Failed to parse" not in json.dumps(row)


def test_plain_http500_stays_provider(tmp_path):
    assert run.classify(_ev(tmp_path, **PROVIDER), server_alive=True)["class"] == "UNSCORED_PROVIDER"


def test_protocol_outcomes_never_trigger_infra_stop(tmp_path):
    script = {t: [PARSE_500] for t in SAMPLE}
    _, summary = _run(tmp_path, script)
    assert summary["stop_reason"] is None
    assert {r["class"] for r in summary["rows"]} == {"UNSCORED_PROTOCOL"}


# ----------------------------------------------------------- (9) reward + anomaly
def test_reward_with_guard_stop_is_flagged(tmp_path):
    steps = [{"action": "context_guard", "seed": None, "tripwire_flags": []}]
    v = run.classify(_ev(tmp_path, steps=steps, reward=1.0, exc="HarborContextGuardStop"))
    assert v["class"] == "PASS" and v["needs_review"] and v["anomaly"] == "reward_with_guard_stop"


def test_clean_reward_has_no_anomaly(tmp_path):
    v = run.classify(_ev(tmp_path, steps=[_step("submit")], reward=1.0))
    assert v["anomaly"] is None and not v["needs_review"]


# ---------------------------------------------------------- (5) fingerprint and lock
FP = {"mode": "scored", "draw_sha256": "a" * 64, "max_output_tokens": 100}


def test_fingerprint_written_then_mismatch_refused(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    _run(tmp_path, script, indices=[0], fingerprint=FP)
    assert json.loads((tmp_path / "out" / "meta.json").read_text()) == FP
    assert not (tmp_path / "out" / ".lock").exists()  # released
    _run(tmp_path, script, indices=[0, 1], fingerprint=FP)  # same fingerprint resumes
    for changed in (dict(FP, max_output_tokens=101), dict(FP, mode="lifecycle"), dict(FP, draw_sha256="b" * 64)):
        with pytest.raises(SystemExit):
            _run(tmp_path, script, indices=[2], fingerprint=changed)
        assert not (tmp_path / "out" / ".lock").exists()


def test_concurrent_lock_refused_and_stale_lock_needs_manual_removal(tmp_path):
    out = tmp_path / "out"
    out.mkdir()
    (out / ".lock").write_text("pid=1")
    with pytest.raises(SystemExit):
        _run(tmp_path, {t: [PASS] for t in SAMPLE}, indices=[0], fingerprint=FP)
    assert (out / ".lock").exists()  # not removed by the refused job


def test_results_without_meta_cannot_be_adopted(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    _run(tmp_path, script, indices=[0])  # no fingerprint: creates final rows, no meta.json
    with pytest.raises(SystemExit):
        _run(tmp_path, script, indices=[1], fingerprint=FP)


# ------------------------------------------------------------ (6) pristine workspace
class DirtyingHarbor(FakeHarbor):
    """Writes into the workspace on every call and records what it saw at the start."""

    def __init__(self, script, tmp_path):
        super().__init__(script)
        self.tmp_path = tmp_path
        self.seen: list[list[str]] = []

    def __call__(self, task_id, attempt, task_path, jobs_dir):
        ws = task_path / "environment" / "workspace"
        self.seen.append(sorted(p.name for p in ws.iterdir()))
        (ws / f"dirty-{attempt}.py").write_text("model edit")
        (ws / "starter.py").write_text("modified")
        return super().__call__(task_id, attempt, task_path, jobs_dir)


HARNESS = {"steps": [], "exc": "RuntimeError"}


def test_retry_starts_from_pristine_workspace(tmp_path):
    _tasks(tmp_path)
    fake = DirtyingHarbor({"t-b": [HARNESS, PASS]}, tmp_path)
    run.run_chunk(_draw(), [0], taskroot=tmp_path / "tasks", out_dir=tmp_path / "out", harbor_runner=fake)
    assert fake.seen == [["starter.py"], ["starter.py"]]  # attempt 1 did not see attempt 0's edits
    ws = tmp_path / "tasks" / "polyglot_python_t-b" / "environment" / "workspace"
    assert (ws / "starter.py").read_text() == "pristine"  # task root is left clean at rest ...
    kept = tmp_path / "out" / "agent_workspaces" / "t-b-attempt1"  # ... and the last attempt's workspace is kept for review
    assert (kept / "starter.py").read_text() == "modified" and (kept / "dirty-1.py").exists()
    assert (tmp_path / "out" / "pristine" / "t-b" / "starter.py").read_text() == "pristine"


def test_unknown_pristine_state_stops_instead_of_guessing(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    _run(tmp_path, script, indices=[0])
    # simulate a crash after an attempt was recorded but before a final row, with the snapshot lost
    (tmp_path / "out" / "final" / "t-b.json").unlink()
    import shutil
    shutil.rmtree(tmp_path / "out" / "pristine")
    _, summary = _run(tmp_path, script, indices=[0])
    assert summary["stop_reason"] == "pristine_workspace_unavailable"


# -------------------------------------------------------------- static preflight
def test_failed_preflight_runs_nothing(tmp_path):
    script = {t: [PASS] for t in SAMPLE}
    fake, summary = _run(
        tmp_path, script, indices=[0, 1],
        preflight=lambda tid, path: {"workspace_has_no_tests": tid != "t-c", "other": True},
    )
    assert fake.calls == [] and summary["stop_reason"] == "static_isolation_preflight_failed"
    assert summary["preflight_failed_checks"] == {"t-c": ["workspace_has_no_tests"]}


# ------------------------------------------------------------------- (10) lifecycle mode
def test_lifecycle_runs_only_lifecycle_task_in_separate_dir_and_is_flagged(tmp_path):
    _tasks(tmp_path)
    fake = FakeHarbor({"t-a": [PASS]})
    lc_draw = {"sample": ["t-a"]}
    summary = run.run_chunk(
        lc_draw, [0], taskroot=tmp_path / "tasks", out_dir=tmp_path / "lifecycle_out", harbor_runner=fake,
        fingerprint=dict(FP, mode="lifecycle"), label="lifecycle", row_extra={"lifecycle": True},
    )
    assert fake.calls == [("t-a", 0)]
    assert summary["rows"][0]["lifecycle"] is True
    assert (tmp_path / "lifecycle_out" / "chunk-summaries" / "chunk-lifecycle.json").is_file()
    # the scored results directory cannot be reused for the lifecycle run (fingerprint mode differs)
    _run(tmp_path, {t: [PASS] for t in SAMPLE}, indices=[0], fingerprint=FP)
    with pytest.raises(SystemExit):
        run.run_chunk(lc_draw, [0], taskroot=tmp_path / "tasks", out_dir=tmp_path / "out",
                      harbor_runner=fake, fingerprint=dict(FP, mode="lifecycle"), label="lifecycle")


def test_rows_record_system_prompt_and_instruction_hashes(tmp_path):
    _tasks(tmp_path)
    (tmp_path / "tasks" / "polyglot_python_t-b" / "instruction.md").write_text("some instruction")
    fake = FakeHarbor({"t-b": [PASS]})
    s = run.run_chunk(_draw(), [0], taskroot=tmp_path / "tasks", out_dir=tmp_path / "out", harbor_runner=fake,
                      system_prompt_sha256="c" * 64)
    row = s["rows"][0]
    assert row["system_prompt_sha256"] == "c" * 64 and len(row["instruction_sha256"]) == 64
    assert "some instruction" not in json.dumps(row)
