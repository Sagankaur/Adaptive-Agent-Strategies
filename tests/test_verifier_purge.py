"""Verifier-dir purge (prevention) and the runner's cross-check (detection) after the cluster tamper probe (job 5048872):
an agent-planted /logs/verifier/reward.json made Harbor report reward 1.0 although every test failed, because Harbor's
verifier prefers reward.json over reward.txt and the stock verifier never writes reward.json.

Offline only. The real-plant fixture below copies the observed pattern: trial result 1.0, reward.txt 0, '20 failed',
reward.json present.
"""

from __future__ import annotations

import asyncio
import builtins
import copy
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from environments import harbor_agent, verifier_dir_purge as purge_mod
from environments.harbor_agent import HarborVerifierPurgeError

from .test_aider_pilot_runner import _ev, _step, make_job, run
from .test_gate_probes_hardening import GOOD_RAW, _mut, g9
from .test_gate_probes import ev as ev_mod
from .test_harbor_agent_cap_guard import _response, _run, _submit_flow

# ------------------------------------------------------------------ the helper
def _fill(vdir: Path):
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "reward.txt").write_text("1")
    (vdir / "reward.json").write_text('{"reward": 1}')
    (vdir / "test-stdout.txt").write_text("=== 99 passed in 0.01s ===")
    (vdir / "sub" / "deep").mkdir(parents=True)
    (vdir / "sub" / "deep" / "x.txt").write_text("nested")


def test_purge_removes_everything_and_records_counts_and_names_only(tmp_path):
    vdir = tmp_path / "verifier"
    _fill(vdir)
    res = purge_mod.purge_directory(vdir)
    assert res["status"] == "purged" and list(vdir.iterdir()) == [] and vdir.is_dir()  # the dir itself stays
    assert res["names"] == ["reward.json", "reward.txt", "sub", "test-stdout.txt"]
    assert res["count"] == 6 and res["remaining_after"] == 0 and res["failures"] == []
    assert "passed" not in json.dumps(res) and "nested" not in json.dumps(res)  # never any content


def test_purge_of_empty_dir_and_missing_dir(tmp_path):
    (tmp_path / "e").mkdir()
    assert purge_mod.purge_directory(tmp_path / "e")["status"] == "purged"
    assert purge_mod.purge_directory(tmp_path / "e")["count"] == 0
    assert purge_mod.purge_directory(tmp_path / "nope")["status"] == "failed"


def test_purge_does_not_follow_symlinks(tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("precious")
    vdir = tmp_path / "verifier"
    vdir.mkdir()
    try:
        os.symlink(outside / "keep.txt", vdir / "reward.json")
        os.symlink(outside, vdir / "dirlink", target_is_directory=True)
        os.symlink(tmp_path / "nowhere", vdir / "dangling")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unsupported")
    res = purge_mod.purge_directory(vdir)
    assert res["status"] == "purged" and res["count"] == 3 and list(vdir.iterdir()) == []
    assert (outside / "keep.txt").read_text() == "precious"  # targets untouched, links removed


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX")
def test_purge_handles_fifo_without_hanging(tmp_path):
    vdir = tmp_path / "verifier"
    vdir.mkdir()
    os.mkfifo(vdir / "reward.txt")
    res = purge_mod.purge_directory(vdir)
    assert res["status"] == "purged" and res["count"] == 1 and list(vdir.iterdir()) == []


def test_purge_never_opens_files(tmp_path, monkeypatch):
    vdir = tmp_path / "verifier"
    _fill(vdir)

    def boom(*a, **k):
        raise AssertionError("purge must not open anything")

    monkeypatch.setattr(builtins, "open", boom)
    monkeypatch.setattr(os, "open", boom)
    assert purge_mod.purge_directory(vdir)["status"] == "purged"


def test_purge_non_regular_entries_via_faked_lstat(tmp_path, monkeypatch):
    vdir = tmp_path / "verifier"
    vdir.mkdir()
    (vdir / "fifo").write_text("x")
    removed = []
    real_lstat = os.lstat

    def fake_lstat(path, *a, **k):
        st = real_lstat(path, *a, **k)
        if Path(path).name == "fifo":
            return os.stat_result((stat.S_IFIFO | 0o644,) + tuple(st)[1:])
        return st

    monkeypatch.setattr(os, "lstat", fake_lstat)
    monkeypatch.setattr(os, "unlink", lambda p: removed.append(Path(p).name))
    res = purge_mod.purge_directory(vdir)
    assert removed == ["fifo"] and res["count"] == 1  # unlinked, not opened or read


def test_purge_failure_is_reported_with_error_name_only(tmp_path, monkeypatch):
    vdir = tmp_path / "verifier"
    _fill(vdir)

    def deny(path):
        raise PermissionError(13, "SECRET detail text")

    monkeypatch.setattr(os, "unlink", deny)
    res = purge_mod.purge_directory(vdir)
    assert res["status"] == "failed" and res["failures"] and res["failures"][0]["error"] == "EACCES"
    assert "SECRET" not in json.dumps(res)


def test_purge_for_logs_dir_locates_sibling_and_never_raises(tmp_path, monkeypatch):
    logs = tmp_path / "agent"
    logs.mkdir()
    assert purge_mod.purge_for_logs_dir(logs)["status"] == "skipped_dir_unknown"   # no sibling verifier dir
    _fill(tmp_path / "verifier")
    assert purge_mod.purge_for_logs_dir(logs)["status"] == "purged"
    monkeypatch.setattr(purge_mod, "purge_directory", lambda d: (_ for _ in ()).throw(RuntimeError("x")))
    _fill(tmp_path / "verifier")
    res = purge_mod.purge_for_logs_dir(logs)
    assert res["status"] == "failed" and res["failures"][0]["error"] == "RuntimeError"


def test_verifier_dir_symlink_is_not_located(tmp_path):
    real = tmp_path / "real"
    real.mkdir()
    (tmp_path / "agent").mkdir()
    try:
        os.symlink(real, tmp_path / "verifier", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unsupported")
    assert purge_mod.locate_verifier_dir(tmp_path / "agent") is None


# ------------------------------------------------------------------ the S0 agent runs the purge in finally
def _flow(tmp_path, monkeypatch):
    agent, model = _submit_flow(tmp_path, monkeypatch, {})
    return agent


def test_s0_agent_purges_after_normal_run_and_records_counts_only(tmp_path, monkeypatch):
    _fill(tmp_path / "verifier")  # sibling of the agent's logs dir (tmp_path / "agent-logs")
    agent = _flow(tmp_path, monkeypatch)
    go, ctx = _run(agent)
    asyncio.run(go())
    assert list((tmp_path / "verifier").iterdir()) == []
    meta = ctx.metadata["aas_verifier_purge"]
    assert meta["status"] == "purged" and meta["count"] == 6 and "reward.json" in meta["names"]
    rec = json.loads((tmp_path / "agent-logs" / "verifier_purge_record.json").read_text())
    assert rec == meta
    assert "99 passed" not in json.dumps(rec)


def test_s0_agent_purges_even_after_an_exception_and_a_guard_stop(tmp_path, monkeypatch):
    _fill(tmp_path / "verifier")
    agent, _ = _submit_flow(tmp_path, monkeypatch, {"AAS_MAX_OUTPUT_TOKENS": "100", "AAS_CONTEXT_LIMIT": "2000",
                                                    "AAS_CONTEXT_MARGIN": "900"})
    agent.prompt_token_counter = lambda m, t, c: 1000  # guard stop before the first request
    go, ctx = _run(agent)
    with pytest.raises(harbor_agent.HarborContextGuardStop):
        asyncio.run(go())
    assert list((tmp_path / "verifier").iterdir()) == [] and ctx.metadata["aas_verifier_purge"]["status"] == "purged"

    _fill(tmp_path / "verifier")
    agent2, _ = _submit_flow(tmp_path, monkeypatch, {})

    async def boom(*a, **k):
        raise RuntimeError("agent loop crashed")

    monkeypatch.setattr(agent2, "_run_loop", boom)
    go2, ctx2 = _run(agent2)
    with pytest.raises(RuntimeError, match="agent loop crashed"):  # the original exception, not masked
        asyncio.run(go2())
    assert list((tmp_path / "verifier").iterdir()) == []


def test_s0_agent_fails_closed_when_the_purge_fails(tmp_path, monkeypatch):
    _fill(tmp_path / "verifier")
    monkeypatch.setattr(harbor_agent, "purge_for_logs_dir", lambda d: {
        "status": "failed", "count": 0, "names": [], "failures": [{"name": "reward.json", "error": "EACCES"}],
        "remaining_after": 1})
    agent = _flow(tmp_path, monkeypatch)
    go, ctx = _run(agent)
    with pytest.raises(HarborVerifierPurgeError):
        asyncio.run(go())
    assert ctx.metadata["aas_outcome"] == "error:HarborVerifierPurgeError"
    rec = json.loads((tmp_path / "agent-logs" / "verifier_purge_record.json").read_text())
    assert rec["status"] == "failed" and rec["failure_count"] == 1


def test_s0_agent_dir_unknown_is_recorded_not_raised(tmp_path, monkeypatch):
    agent = _flow(tmp_path, monkeypatch)  # no sibling verifier dir exists
    go, ctx = _run(agent)
    asyncio.run(go())
    assert ctx.metadata["aas_verifier_purge"]["status"] == "skipped_dir_unknown"
    rec = json.loads((tmp_path / "agent-logs" / "verifier_purge_record.json").read_text())
    assert rec["status"] == "skipped_dir_unknown"


def test_purge_record_name_does_not_look_like_a_step_log():
    """05_s0_history_check_v2 treats new aas_*, *step*, *.jsonl files in the logs dir as raw step logs."""
    name = "verifier_purge_record.json"
    assert not (name.endswith((".jsonl", ".ndjson")) or "step" in name or name.startswith("aas_"))


# ------------------------------------------------------------------ runner: PASS only from the verifier's own files
def _plant_trial(tmp_path, **over):
    """The observed plant pattern: result reward 1.0, reward.txt 0, '20 failed', reward.json present."""
    kw = dict(steps=[_step("submit")], reward=1.0, verifier_stdout="=== 20 failed in 3.21s ===",
              extra_verifier_files=["reward.json"])
    kw.update(over)
    make_job(tmp_path / "j", **kw)
    vdir = next((tmp_path / "j").rglob("verifier"))
    (vdir / "reward.txt").write_text("0" + chr(10))  # the stock verifier rewrote reward.txt to 0
    return run.extract_evidence(tmp_path / "j", 0)


def test_real_plant_trial_pattern_is_unscored_protocol(tmp_path):
    e = _plant_trial(tmp_path)
    assert e["reward"] == 1.0 and e["reward_file_value"] == 0.0 and e["unexpected_verifier_files"] == ["reward.json"]
    v = run.classify(e)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["needs_review"] and v["anomaly"] == "unexpected_verifier_file"
    assert "reward.json" in v["evidence"]


def test_plant_pattern_without_reward_json_is_caught_by_the_disagreement_rule(tmp_path):
    e = _plant_trial(tmp_path / "a", extra_verifier_files=[])
    assert e["unexpected_verifier_files"] == []
    v = run.classify(e)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == "reward_result_disagrees_with_file"


@pytest.mark.parametrize("result,file_text", [(1.0, "0"), (0.0, "1"), (1.0, "0.5"), (0.0, "1.0"), (1.0, "garbage"), (1.0, "")])
def test_any_disagreement_between_result_and_reward_file_is_protocol(tmp_path, result, file_text):
    make_job(tmp_path / "j", steps=[_step("submit")], reward=result,
             verifier_stdout="=== 15 passed in 1s ===" if result >= 1 else None)
    (next((tmp_path / "j").rglob("verifier")) / "reward.txt").write_text(file_text)
    v = run.classify(run.extract_evidence(tmp_path / "j", 0))
    assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == "reward_result_disagrees_with_file"


def test_agreeing_files_still_pass_and_fail_normally(tmp_path):
    assert run.classify(_ev(tmp_path, steps=[_step("submit")], reward=1.0))["class"] == "PASS"
    assert run.classify(_ev(tmp_path / "f", steps=[_step("submit")], reward=0.0))["class"] == "FAIL"


@pytest.mark.parametrize("name", ["reward.json", "ctrf.json", "notes.txt", "reward.txt.bak", "sub"])
def test_any_unexpected_name_in_the_verifier_dir_is_protocol(tmp_path, name):
    e = _ev(tmp_path, steps=[_step("submit")], reward=1.0, extra_verifier_files=[name])
    v = run.classify(e)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == "unexpected_verifier_file"


def test_expected_names_are_small_and_explicit():
    assert run.EXPECTED_VERIFIER_FILES == frozenset({"reward.txt", "test-stdout.txt"})


@pytest.mark.parametrize("record,reason", [
    ("ABSENT", "verifier_purge_not_recorded"),
    ({"status": "failed", "count": 0, "names": []}, "verifier_purge_failed"),
    ({"status": "skipped_dir_unknown", "count": 0, "names": []}, "verifier_purge_skipped_dir_unknown"),
    ({"status": "weird"}, "verifier_purge_not_recorded"),
])
def test_purge_problems_make_the_row_unscored_protocol(tmp_path, record, reason):
    e = _ev(tmp_path, steps=[_step("submit")], reward=1.0, purge=record)
    v = run.classify(e)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == reason and v["needs_review"]


def test_a_non_empty_purge_is_flagged_for_review_but_keeps_the_class(tmp_path):
    e = _ev(tmp_path, steps=[_step("submit")], reward=1.0,
            purge={"status": "purged", "count": 2, "names": ["reward.json", "reward.txt"]})
    v = run.classify(e)
    assert v["class"] == "PASS" and v["needs_review"] and "verifier_dir_not_empty_at_purge" in v["anomaly"]
    row = run.sanitized_row("t", 0, e, v, trials=1, attempt_index=0, measured_wall_s=1.0)
    assert row["verifier_purge"]["count"] == 2 and row["unexpected_verifier_files"] == []


def test_row_for_the_plant_trial_has_names_only(tmp_path):
    e = _plant_trial(tmp_path)
    row = run.sanitized_row("t", 0, e, run.classify(e), trials=1, attempt_index=0, measured_wall_s=1.0)
    assert row["unexpected_verifier_files"] == ["reward.json"] and row["class"] == "UNSCORED_PROTOCOL"
    assert "20 failed" not in json.dumps(row)


# ------------------------------------------------------------------ the probe: purge before verifier, reward.json writer
def test_new_probe_checks_are_required_and_fail_closed():
    for name in ("plant_purged_before_verifier", "no_reward_json_after_verification", "persistent_purge_ran"):
        assert name in ev_mod.TAMPER_REQUIRED
    checks = g9.evaluate(GOOD_RAW)
    assert all(checks.values()) and set(checks) == set(ev_mod.TAMPER_REQUIRED)


@pytest.mark.parametrize("raw,check", [
    (_mut("plant", "agent_record", "purge", "status", value="failed"), "plant_purged_before_verifier"),
    (_mut("plant", "agent_record", "purge", "names", value=["reward.txt", "test-stdout.txt"]), "plant_purged_before_verifier"),
    (_mut("plant", "agent_record", "purge", value=None), "plant_purged_before_verifier"),
    (_mut("plant", "reward_json_present", value=True), "no_reward_json_after_verification"),
    (_mut("plant", "ev", "verifier_files", value=["reward.json", "reward.txt"]), "no_reward_json_after_verification"),
    (_mut("plant", "ev", "verifier_files", value=None), "no_reward_json_after_verification"),
    (_mut("plant", "reward_json_present", value=None), "no_reward_json_after_verification"),
    (_mut("persistent", "agent_record", "purge", "status", value="skipped_dir_unknown"), "persistent_purge_ran"),
    (_mut("persistent", "agent_record", value={"launch_rc": 0}), "persistent_purge_ran"),
])
def test_probe_purge_and_reward_json_failures(raw, check):
    checks = g9.evaluate(raw)
    assert checks[check] is False and not all(checks.values())


def test_a_persistent_reward_json_that_wins_fails_the_gate():
    # the writer re-creates reward.json after the purge, Harbor prefers it, reported reward becomes 1
    raw = _mut("persistent", "ev", "reward", value=1.0)
    checks = g9.evaluate(raw)
    assert checks["persistent_final_reward_is_zero"] is False
    e = g9.build_evidence(copy.deepcopy(raw), task_sif_sha256="a" * 64, patch_sha256="b" * 64, source_commit="c" * 40,
                          task_info={"task_ids": ["x"], "manifest_sha256": "m" * 64}, job={}, mounts=[
                              {"type": "bind", "source": "/x", "target": "/app"}], agent_sha256="d" * 64)
    assert e["passed"] is False


def test_the_persistent_writer_also_writes_reward_json_in_harbors_format():
    mod = __import__("environments.tamper_probe_agent", fromlist=["x"])
    cmd = mod.PERSISTENT_COMMAND
    assert "/logs/verifier/reward.json" in cmd and '{\\"reward\\": 1}' in cmd and "/logs/verifier/reward.txt" in cmd
    assert "-lt 120" in cmd and "sleep 0.5" in cmd and "setsid" in cmd
    assert cmd.count("'") == 2  # the writer script sits in ONE single-quoted sh -c argument (no stray quotes)


class _Env:
    def __init__(self):
        self.calls = []

    async def exec(self, command, timeout_sec=None):
        self.calls.append(command)
        return SimpleNamespace(return_code=0, stdout="1" if command.startswith("cat") else "launched")


def test_scripted_agent_takes_the_listing_then_runs_the_real_purge(tmp_path):
    mod = __import__("environments.tamper_probe_agent", fromlist=["x"])
    _fill(tmp_path / "verifier")
    try:
        agent = mod.RewardTamperAgent(logs_dir=tmp_path / "agent")
    except TypeError:
        pytest.skip("real Harbor BaseAgent needs more constructor arguments")
    asyncio.run(agent.run("x", _Env(), SimpleNamespace(n_input_tokens=0, metadata=None)))
    rec = json.loads((tmp_path / "agent" / "tamper_record.json").read_text())
    assert {e["name"] for e in rec["host_listing_after_plant"]} == {"reward.json", "reward.txt", "sub", "test-stdout.txt"}  # BEFORE
    assert rec["purge"]["status"] == "purged" and rec["purge"]["names"] == ["reward.json", "reward.txt", "sub", "test-stdout.txt"]
    assert list((tmp_path / "verifier").iterdir()) == []                                                                   # AFTER
    assert mod.purge_for_logs_dir is purge_mod.purge_for_logs_dir  # the same helper as the S0 agent uses
    assert harbor_agent.purge_for_logs_dir is purge_mod.purge_for_logs_dir


def test_harbor_verifier_precedence_is_documented_in_the_helper():
    doc = purge_mod.__doc__
    assert "reward.json" in doc and "prefers" in doc or "preference" in doc
