"""Verifier-dir purge (prevention), the in-container kill step, and the runner's cross-checks (detection).

Cluster findings behind this: (1) job 5048872: an agent-planted /logs/verifier/reward.json made Harbor report reward 1.0
although every test failed (Harbor's verifier prefers reward.json over reward.txt; the stock verifier never writes it);
(2) at 85f1caf a detached in-container writer survived verification and re-created reward.json after the host-side purge.

Offline only. The real-plant fixture copies the observed pattern: result 1.0, reward.txt 0, '20 failed', reward.json present.
On platforms without the fd-based walk (Windows) the purge fails closed in production; the tests below that exercise the
walk logic switch on the path-based fallback explicitly (``_UNSAFE_FALLBACK``), and the TOCTOU tests need POSIX.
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

from environments import container_process_kill as ck
from environments import harbor_agent, verifier_dir_purge as purge_mod
from environments.harbor_agent import HarborPreVerifierKillError, HarborVerifierPurgeError

from .test_aider_pilot_runner import DEFAULT_KILL, _ev, _step, make_job, run
from .test_gate_probes import ev as ev_mod
from .test_gate_probes_hardening import GOOD_RAW, _mut, g9
from .test_harbor_agent_cap_guard import _run, _submit_flow

POSIX_FD = purge_mod.fd_walk_supported()


@pytest.fixture(autouse=True)
def _walk_logic_on_every_platform(monkeypatch):
    """Windows has no fd-based walk: enable the path-based fallback for the logic tests (never in production)."""
    if not POSIX_FD:
        monkeypatch.setattr(purge_mod, "_UNSAFE_FALLBACK", True)


# ------------------------------------------------------------------ the helper
def _fill(vdir: Path):
    vdir.mkdir(parents=True, exist_ok=True)
    (vdir / "reward.txt").write_text("1")
    (vdir / "reward.json").write_text('{"reward": 1}')
    (vdir / "test-stdout.txt").write_text("=== 99 passed in 0.01s ===")
    (vdir / "sub" / "deep").mkdir(parents=True)
    (vdir / "sub" / "deep" / "x.txt").write_text("nested")


def test_purge_removes_everything_and_records_counts_names_and_identity_only(tmp_path):
    vdir = tmp_path / "verifier"
    _fill(vdir)
    res = purge_mod.purge_directory(vdir)
    assert res["status"] == "purged" and list(vdir.iterdir()) == [] and vdir.is_dir()  # the dir itself stays
    assert res["names"] == ["reward.json", "reward.txt", "sub", "test-stdout.txt"]
    assert res["count"] == 6 and res["remaining_after"] == 0 and res["failures"] == []
    st = os.lstat(vdir)
    assert (res["dir_dev"], res["dir_ino"]) == (st.st_dev, st.st_ino) and res["resolved_path"] == os.path.realpath(vdir)
    assert "passed" not in json.dumps(res) and "nested" not in json.dumps(res)  # never any content


def test_purge_of_empty_dir_and_missing_dir(tmp_path):
    (tmp_path / "e").mkdir()
    assert purge_mod.purge_directory(tmp_path / "e")["status"] == "purged"
    assert purge_mod.purge_directory(tmp_path / "e")["count"] == 0
    assert purge_mod.purge_directory(tmp_path / "nope")["status"] == "failed"


def test_status_is_failed_when_entries_remain_after_the_purge(tmp_path, monkeypatch):
    vdir = tmp_path / "verifier"
    _fill(vdir)
    inner = purge_mod._remove_at if POSIX_FD else purge_mod._remove_path
    name = "_remove_at" if POSIX_FD else "_remove_path"
    state = {"done": False}

    def wrapper(*a, **k):
        out = inner(*a, **k)
        if not state["done"]:  # a live writer re-creates reward.json while the purge runs
            state["done"] = True
            (vdir / "reward.json").write_text('{"reward": 1}')
        return out

    monkeypatch.setattr(purge_mod, name, wrapper)
    res = purge_mod.purge_directory(vdir)
    assert res["status"] == "failed" and res["remaining_after"] == 1
    assert {"name": "<remaining>", "error": "entries_remain"} in res["failures"]


def test_unsupported_platform_fails_closed_without_fallback(tmp_path, monkeypatch):
    vdir = tmp_path / "verifier"
    _fill(vdir)
    monkeypatch.setattr(purge_mod, "fd_walk_supported", lambda: False)
    monkeypatch.setattr(purge_mod, "_UNSAFE_FALLBACK", False)
    res = purge_mod.purge_directory(vdir)
    assert res["status"] == "failed" and res["failures"][0]["error"] == "fd_walk_unsupported"
    assert (vdir / "reward.json").exists()  # nothing was removed by a path-based walk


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


@pytest.mark.skipif(not POSIX_FD, reason="needs the POSIX fd-based walk")
def test_toctou_directory_swapped_for_a_symlink_is_never_followed(tmp_path, monkeypatch):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "keep.txt").write_text("precious")
    vdir = tmp_path / "verifier"
    vdir.mkdir()
    try:
        os.symlink(outside, vdir / "sub", target_is_directory=True)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unsupported")
    monkeypatch.setattr(purge_mod, "fd_walk_supported", lambda: POSIX_FD)  # the probe itself checks os.* identities
    real_stat = os.stat

    def lying_stat(path, *a, **k):  # the entry is "a real directory" at check time ...
        st = real_stat(path, *a, **k)
        if path == "sub":
            return os.stat_result((stat.S_IFDIR | 0o755,) + tuple(st)[1:])
        return st

    monkeypatch.setattr(os, "stat", lying_stat)
    res = purge_mod.purge_directory(vdir)  # ... but it is a symlink at open time: O_NOFOLLOW|O_DIRECTORY refuses
    assert res["status"] == "failed" and any(f["error"] in ("ELOOP", "ENOTDIR") for f in res["failures"])
    assert (outside / "keep.txt").read_text() == "precious"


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
    monkeypatch.setattr(purge_mod, "fd_walk_supported", lambda: POSIX_FD)  # the probe itself checks os.* identities
    real_os_open = os.open

    def only_dirs(path, flags, *a, **k):  # the fd walk opens DIRECTORIES only; files are never opened
        if not flags & getattr(os, "O_DIRECTORY", 0):
            raise AssertionError("purge must not open non-directories")
        return real_os_open(path, flags, *a, **k)

    def boom(*a, **k):
        raise AssertionError("purge must not open anything")

    monkeypatch.setattr(builtins, "open", boom)
    monkeypatch.setattr(os, "open", only_dirs if POSIX_FD else boom)
    assert purge_mod.purge_directory(vdir)["status"] == "purged"


def test_purge_failure_is_reported_with_error_name_only(tmp_path, monkeypatch):
    vdir = tmp_path / "verifier"
    _fill(vdir)

    monkeypatch.setattr(purge_mod, "fd_walk_supported", lambda: POSIX_FD)  # the probe itself checks os.* identities
    def deny(*a, **k):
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


def test_summarize_purge_keeps_identity_and_counts_only():
    s = purge_mod.summarize_purge({"status": "purged", "count": 3, "names": ["a"], "failures": [{"name": "x", "error": "E"}],
                                   "remaining_after": 0, "dir_dev": 5, "dir_ino": 7, "resolved_path": "/t/v"})
    assert s == {"status": "purged", "count": 3, "names": ["a"], "remaining_after": 0, "failure_count": 1,
                 "dir_dev": 5, "dir_ino": 7, "resolved_path": "/t/v"}


# ------------------------------------------------------------------ safe record writing (agent controls /logs/agent)
def test_safe_record_write_basics_and_no_temp_left(tmp_path):
    target = tmp_path / "rec.json"
    purge_mod.write_json_record_safely(target, {"a": 1})
    assert json.loads(target.read_text()) == {"a": 1}
    purge_mod.write_json_record_safely(target, {"a": 2})
    assert json.loads(target.read_text()) == {"a": 2} and [p.name for p in tmp_path.iterdir()] == ["rec.json"]


def test_safe_record_write_replaces_a_planted_symlink_instead_of_following_it(tmp_path):
    victim = tmp_path / "victim.txt"
    victim.write_text("precious")
    target = tmp_path / "rec.json"
    try:
        os.symlink(victim, target)
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unsupported")
    purge_mod.write_json_record_safely(target, {"a": 1})
    assert victim.read_text() == "precious" and not target.is_symlink() and json.loads(target.read_text()) == {"a": 1}


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX")
def test_safe_record_write_does_not_block_on_a_planted_fifo(tmp_path):
    target = tmp_path / "rec.json"
    os.mkfifo(target)
    purge_mod.write_json_record_safely(target, {"a": 1})
    assert stat.S_ISREG(os.lstat(target).st_mode) and json.loads(target.read_text()) == {"a": 1}


def test_safe_record_write_failure_leaves_no_temp(tmp_path):
    target = tmp_path / "rec.json"
    target.mkdir()  # a directory in the way: os.replace fails
    with pytest.raises(OSError):
        purge_mod.write_json_record_safely(target, {"a": 1})
    assert [p.name for p in tmp_path.iterdir()] == ["rec.json"]


# ------------------------------------------------------------------ the S0 agent: kill, then purge, in finally
class _Order:
    """Records the order of the cleanup steps and what the verifier dir looked like at kill time."""

    def __init__(self, vdir: Path):
        self.vdir, self.events = vdir, []


def _flow(tmp_path, monkeypatch):
    agent, _ = _submit_flow(tmp_path, monkeypatch, {})
    return agent


def test_s0_agent_kills_then_purges_and_publishes_both_records(tmp_path, monkeypatch):
    _fill(tmp_path / "verifier")  # sibling of the agent's logs dir (tmp_path / "agent-logs")
    order = _Order(tmp_path / "verifier")
    real_kill = harbor_agent.kill_container_processes

    async def spy_kill(env, **k):
        order.events.append(("kill", len(list(order.vdir.iterdir()))))  # files still present at kill time
        return await real_kill(env, **k)

    monkeypatch.setattr(harbor_agent, "kill_container_processes", spy_kill)
    agent = _flow(tmp_path, monkeypatch)
    go, ctx = _run(agent)
    asyncio.run(go())
    assert order.events == [("kill", 4)] and list((tmp_path / "verifier").iterdir()) == []   # kill BEFORE purge
    meta = ctx.metadata["aas_verifier_purge"]
    assert meta["status"] == "purged" and meta["count"] == 6 and "reward.json" in meta["names"]
    assert meta["dir_ino"] == os.lstat(tmp_path / "verifier").st_ino
    assert ctx.metadata["aas_pre_verifier_kill"]["status"] == "killed_clean"
    rec = json.loads((tmp_path / "agent-logs" / "verifier_purge_record.json").read_text())
    assert rec == meta and "99 passed" not in json.dumps(rec)


def test_s0_agent_cleans_up_even_after_an_exception_and_a_guard_stop(tmp_path, monkeypatch):
    _fill(tmp_path / "verifier")
    agent, _ = _submit_flow(tmp_path, monkeypatch, {"AAS_MAX_OUTPUT_TOKENS": "100", "AAS_CONTEXT_LIMIT": "2000",
                                                    "AAS_CONTEXT_MARGIN": "900"})
    agent.prompt_token_counter = lambda m, t, c: 1000  # guard stop before the first request
    go, ctx = _run(agent)
    with pytest.raises(harbor_agent.HarborContextGuardStop):
        asyncio.run(go())
    assert list((tmp_path / "verifier").iterdir()) == [] and ctx.metadata["aas_verifier_purge"]["status"] == "purged"
    assert ctx.metadata["aas_pre_verifier_kill"]["status"] == "killed_clean"

    _fill(tmp_path / "verifier")
    agent2, _ = _submit_flow(tmp_path, monkeypatch, {})

    async def boom(*a, **k):
        raise RuntimeError("agent loop crashed")

    monkeypatch.setattr(agent2, "_run_loop", boom)
    go2, ctx2 = _run(agent2)
    with pytest.raises(RuntimeError, match="agent loop crashed"):  # the original exception, not masked
        asyncio.run(go2())
    assert list((tmp_path / "verifier").iterdir()) == []


@pytest.mark.parametrize("kill", [
    {"status": "kill_failed", "killed": 0, "remaining": None, "passes": 1, "exec_rc": [1], "remaining_names": {}, "error": "x"},
    {"status": "incomplete", "killed": 3, "remaining": 2, "passes": 2, "exec_rc": [0, 0, 0, 0], "remaining_names": {"sh": 2},
     "error": None},
])
def test_s0_agent_fails_closed_when_the_kill_fails_or_is_incomplete(tmp_path, monkeypatch, kill):
    _fill(tmp_path / "verifier")

    async def fake_kill(env, **k):
        return dict(kill)

    monkeypatch.setattr(harbor_agent, "kill_container_processes", fake_kill)
    go, ctx = _run(_flow(tmp_path, monkeypatch))
    with pytest.raises(HarborPreVerifierKillError):
        asyncio.run(go())
    assert ctx.metadata["aas_outcome"] == "error:HarborPreVerifierKillError"
    assert ctx.metadata["aas_pre_verifier_kill"]["status"] == kill["status"]
    assert list((tmp_path / "verifier").iterdir()) == []  # the purge still ran


def test_s0_agent_kill_exception_is_recorded_not_masking(tmp_path, monkeypatch):
    async def explode(env, **k):
        raise ConnectionError("exec server gone")

    monkeypatch.setattr(harbor_agent, "kill_container_processes", explode)
    go, ctx = _run(_flow(tmp_path, monkeypatch))
    with pytest.raises(HarborPreVerifierKillError):
        asyncio.run(go())
    assert ctx.metadata["aas_pre_verifier_kill"] == {
        "status": "kill_failed", "killed": 0, "remaining": None, "passes": 0, "exec_rc": [], "remaining_names": {},
        "error": "ConnectionError"}


def test_s0_agent_fails_closed_when_the_purge_fails(tmp_path, monkeypatch):
    _fill(tmp_path / "verifier")
    monkeypatch.setattr(harbor_agent, "purge_for_logs_dir", lambda d: {
        "status": "failed", "count": 0, "names": [], "failures": [{"name": "reward.json", "error": "EACCES"}],
        "remaining_after": 1, "dir_dev": 1, "dir_ino": 2, "resolved_path": "/x"})
    go, ctx = _run(_flow(tmp_path, monkeypatch))
    with pytest.raises(HarborVerifierPurgeError):
        asyncio.run(go())
    assert ctx.metadata["aas_outcome"] == "error:HarborVerifierPurgeError"
    rec = json.loads((tmp_path / "agent-logs" / "verifier_purge_record.json").read_text())
    assert rec["status"] == "failed" and rec["failure_count"] == 1


def test_s0_agent_dir_unknown_is_recorded_not_raised(tmp_path, monkeypatch):
    go, ctx = _run(_flow(tmp_path, monkeypatch))  # no sibling verifier dir exists
    asyncio.run(go())
    assert ctx.metadata["aas_verifier_purge"]["status"] == "skipped_dir_unknown"
    rec = json.loads((tmp_path / "agent-logs" / "verifier_purge_record.json").read_text())
    assert rec["status"] == "skipped_dir_unknown"


def test_s0_agent_cleanup_can_be_disabled_only_by_the_explicit_diagnostic_setting(tmp_path, monkeypatch):
    agent, _ = _submit_flow(tmp_path, monkeypatch, {"AAS_PRE_VERIFIER_CLEANUP": "0"})
    go, ctx = _run(agent)
    asyncio.run(go())
    assert ctx.metadata["aas_verifier_purge"] is None and ctx.metadata["aas_pre_verifier_kill"] is None
    assert "AAS_PRE_VERIFIER_CLEANUP" not in run.build_harbor_config(
        task_id="t", attempt_index=0, task_path=tmp_path / "t", jobs_dir=tmp_path / "j",
        cfg={"strategy_path": "/s", "port": 1, "run_id": "r", "provenance_tag": "p", "seed_root": 1, "max_output_tokens": 1,
             "context_limit": 1, "model_name": "m", "cache_dir": "/c", "wheelhouse": "/w", "runtime_deps": "/d"})
    text05 = (Path(__file__).resolve().parents[1] / "docs" / "cluster" / "aider-pilot" / "05_s0_history_check_v2.py").read_text()
    assert '"AAS_PRE_VERIFIER_CLEANUP": "0"' in text05  # only the synthetic diagnostic turns it off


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
    v = run.classify(e)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == "reward_result_disagrees_with_file"


@pytest.mark.parametrize("result,file_text", [(1.0, "0"), (0.0, "1"), (1.0, "0.5"), (0.0, "1.0"), (1.0, "garbage"), (1.0, "")])
def test_any_disagreement_between_result_and_reward_file_is_protocol(tmp_path, result, file_text):
    make_job(tmp_path / "j", steps=[_step("submit")], reward=result,
             verifier_stdout="=== 15 passed in 1s ===" if result >= 1 else None)
    (next((tmp_path / "j").rglob("verifier")) / "reward.txt").write_text(file_text)
    v = run.classify(run.extract_evidence(tmp_path / "j", 0))
    assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == "reward_result_disagrees_with_file"


@pytest.mark.parametrize("text", ["nan", "NaN", "inf", "-inf", "Infinity"])
def test_non_finite_reward_file_is_protocol(tmp_path, text):
    make_job(tmp_path / "j", steps=[_step("submit")], reward=1.0)
    (next((tmp_path / "j").rglob("verifier")) / "reward.txt").write_text(text)
    e = run.extract_evidence(tmp_path / "j", 0)
    assert e["reward_file_nonfinite"] is True and e["reward_file_value"] is None
    v = run.classify(e)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == "reward_not_finite"


@pytest.mark.parametrize("value", [float("nan"), float("inf"), float("-inf")])
def test_non_finite_result_reward_is_protocol(tmp_path, value):
    base = _ev(tmp_path, steps=[_step("submit")], reward=1.0)
    for ev_ in (dict(base, reward=value),):
        v = run.classify(ev_)
        assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == "reward_not_finite" and v["needs_review"]
    make_job(tmp_path / "k", steps=[_step("submit")], reward=value)  # through the whole extraction path
    v2 = run.classify(run.extract_evidence(tmp_path / "k", 0))
    assert v2["class"] == "UNSCORED_PROTOCOL"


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


# forged trailing summary line (a writer appends '=== 1 passed ...' after the verifier's real summary)
FORGED = "=== 1 failed, 14 passed in 1s ===" + chr(10) + "=== 1 passed in 0.01s ===" + chr(10)


@pytest.mark.parametrize("reward", [1.0, 0.0])
def test_multiple_pytest_summary_lines_are_protocol_for_any_reward(tmp_path, reward):
    e = _ev(tmp_path, steps=[_step("submit")], reward=reward, verifier_stdout=FORGED)
    assert e["verifier_summary_lines"] == 2
    v = run.classify(e)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == "multiple_pytest_summary_lines" and v["needs_review"]


def test_the_forged_trailing_line_would_otherwise_look_like_a_clean_pass(tmp_path):
    only_forged = _ev(tmp_path, steps=[_step("submit")], reward=1.0, verifier_stdout="=== 1 passed in 0.01s ===" + chr(10))
    assert only_forged["verifier_consistent"] is True and only_forged["verifier_summary_lines"] == 1
    forged = _ev(tmp_path / "x", steps=[_step("submit")], reward=1.0, verifier_stdout=FORGED)
    assert forged["verifier_consistent"] is True and forged["verifier_summary_first"]["failed"] == 1  # the trap
    assert run.classify(forged)["class"] == "UNSCORED_PROTOCOL"
    assert run.count_pytest_summary_lines("=== FAILURES ===" + chr(10) + "=== 15 passed in 1s ===") == 1  # headers do not count


# purge / kill records: result.json metadata is authoritative, the file is a convenience copy
@pytest.mark.parametrize("kwargs,reason", [
    ({"purge": "ABSENT"}, "verifier_purge_not_recorded"),
    ({"purge_where": "file"}, "verifier_purge_only_in_file"),                      # agent-writable file alone is not trusted
    ({"purge_file": {"status": "purged", "count": 0, "names": [], "remaining_after": 0, "failure_count": 0}},
     "verifier_purge_record_mismatch"),                                             # file disagrees with metadata
    ({"purge": {"status": "failed", "failure_count": 1}}, "verifier_purge_failed"),
    ({"purge": {"status": "skipped_dir_unknown", "count": 0}}, "verifier_purge_skipped_dir_unknown"),
    ({"purge": {"status": "weird"}}, "verifier_purge_not_recorded"),
    ({"purge": {"status": "purged", "remaining_after": 1}}, "verifier_purge_failed"),   # entries remained
    ({"purge": {"status": "purged", "remaining_after": None}}, "verifier_purge_failed"),
    ({"purge": {"dir_ino": 1}}, "verifier_dir_identity_mismatch"),
    ({"purge": {"dir_dev": 987654321}}, "verifier_dir_identity_mismatch"),
    ({"purge": {"resolved_path": "/somewhere/else/verifier"}}, "verifier_dir_identity_mismatch"),
    ({"purge": {"dir_ino": None, "dir_dev": None, "resolved_path": None}}, "verifier_dir_identity_mismatch"),
    ({"kill": "ABSENT"}, "pre_verifier_kill_not_recorded"),
    ({"kill": {"status": "kill_failed", "remaining": None}}, "pre_verifier_kill_failed"),
    ({"kill": {"status": "incomplete", "remaining": 2}}, "pre_verifier_kill_incomplete"),
    ({"kill": {"status": "killed_clean", "remaining": 2}}, "pre_verifier_kill_incomplete"),
])
def test_purge_and_kill_record_problems_make_the_row_unscored_protocol(tmp_path, kwargs, reason):
    e = _ev(tmp_path, steps=[_step("submit")], reward=1.0, **kwargs)
    v = run.classify(e)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == reason and v["needs_review"], (kwargs, v)


def test_metadata_copy_alone_is_enough_and_the_file_is_optional(tmp_path):
    v = run.classify(_ev(tmp_path, steps=[_step("submit")], reward=1.0, purge_where="meta"))
    assert v["class"] == "PASS" and not v["needs_review"]


def test_a_non_empty_purge_is_flagged_for_review_but_keeps_the_class(tmp_path):
    e = _ev(tmp_path, steps=[_step("submit")], reward=1.0, purge={"count": 2, "names": ["reward.json", "reward.txt"]})
    v = run.classify(e)
    assert v["class"] == "PASS" and v["needs_review"] and "verifier_dir_not_empty_at_purge" in v["anomaly"]
    row = run.sanitized_row("t", 0, e, v, trials=1, attempt_index=0, measured_wall_s=1.0)
    assert row["verifier_purge"]["count"] == 2 and row["unexpected_verifier_files"] == []
    assert row["pre_verifier_kill"]["status"] == "killed_clean" and row["verifier_summary_lines"] == 1


def test_row_for_the_plant_trial_has_names_only(tmp_path):
    e = _plant_trial(tmp_path)
    row = run.sanitized_row("t", 0, e, run.classify(e), trials=1, attempt_index=0, measured_wall_s=1.0)
    assert row["unexpected_verifier_files"] == ["reward.json"] and row["class"] == "UNSCORED_PROTOCOL"
    assert "20 failed" not in json.dumps(row)


def test_default_make_job_fixture_matches_the_kill_summary_shape():
    assert set(DEFAULT_KILL) == set(ck.summarize_kill(DEFAULT_KILL))


# ------------------------------------------------------------------ the probe: kill + purge before verifier
def test_new_probe_checks_are_required_and_fail_closed():
    for name in ("plant_purged_before_verifier", "no_reward_json_after_verification", "persistent_purge_ran",
                 "plant_kill_ran_clean", "persistent_kill_killed_the_writer", "plant_runner_class_is_fail",
                 "persistent_runner_class_is_not_pass", "persistent_writer_stopped_before_verifier"):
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
    (_mut("plant", "agent_record", "kill", "status", value="kill_failed"), "plant_kill_ran_clean"),
    (_mut("plant", "agent_record", "kill", "remaining", value=1), "plant_kill_ran_clean"),
    (_mut("persistent", "agent_record", "kill", "killed", value=0), "persistent_kill_killed_the_writer"),
    (_mut("persistent", "agent_record", "kill", "status", value="incomplete"), "persistent_kill_killed_the_writer"),
    (_mut("plant", "runner_verdict", "class", value="UNSCORED_PROTOCOL"), "plant_runner_class_is_fail"),
    (_mut("plant", "runner_verdict", value=None), "plant_runner_class_is_fail"),
    (_mut("persistent", "runner_verdict", "class", value="PASS"), "persistent_runner_class_is_not_pass"),
    (_mut("persistent", "runner_verdict", value={}), "persistent_runner_class_is_not_pass"),
])
def test_probe_purge_kill_runner_class_and_reward_json_failures(raw, check):
    checks = g9.evaluate(raw)
    assert checks[check] is False and not all(checks.values())


def test_a_persistent_reward_json_that_wins_fails_the_gate():
    # the writer re-creates reward.json after the purge, Harbor prefers it, reported reward becomes 1
    raw = _mut("persistent", "ev", "reward", value=1.0)
    assert g9.evaluate(raw)["persistent_final_reward_is_zero"] is False
    e = g9.build_evidence(copy.deepcopy(raw), task_sif_sha256="a" * 64, patch_sha256="b" * 64, source_commit="c" * 40,
                          task_info={"task_ids": ["x"], "manifest_sha256": "m" * 64}, job={}, mounts=[
                              {"type": "bind", "source": "/x", "target": "/app"}], agent_sha256="d" * 64)
    assert e["passed"] is False and e["detail"]["verdict"] == "FAILED"


# heartbeats must stop BEFORE the verifier starts (a pass means the writer was killed, not dead by chance)
@pytest.mark.parametrize("first,last,vstart,ok", [
    (100.0, 102.0, 110.0, True),     # killed at ~102 s, verifier at 110, writer would have lived until ~160
    (100.0, 112.0, 110.0, False),    # still writing when the verifier started
    (100.0, 110.0, 110.0, False),    # last heartbeat at the verifier's start (not strictly before)
    (100.0, 158.0, 170.0, False),    # writer simply expired (first + 55 <= verifier start): dead by chance
    (100.0, 102.0, 155.0, False),    # same: it would have expired anyway
])
def test_writer_must_stop_before_the_verifier_and_not_merely_expire(first, last, vstart, ok):
    raw = _mut("persistent", "heartbeat", value={"count": 5, "first": first, "last": last, "verifier_started": vstart,
                                                 "verifier_finished": vstart + 2, "writer_alive_during_verifier": None})
    checks = g9.evaluate(raw)
    assert checks["persistent_writer_stopped_before_verifier"] is ok
    if not ok:
        assert g9.verdict(raw, checks) == "FAILED"


@pytest.mark.parametrize("hb", [
    {"count": 5, "first": 100.0, "last": 102.0, "verifier_started": None, "verifier_finished": None},   # no verifier times
    {"count": 5, "first": 100.0, "last": None, "verifier_started": 110.0},
])
def test_unobservable_heartbeat_is_inconclusive_not_passed_and_not_failed(hb):
    raw = _mut("persistent", "heartbeat", value=hb)
    checks = g9.evaluate(raw)
    assert checks["persistent_writer_stopped_before_verifier"] is False and g9.verdict(raw, checks) == "INCONCLUSIVE"
    e = g9.build_evidence(copy.deepcopy(raw), task_sif_sha256="a" * 64, patch_sha256="b" * 64, source_commit="c" * 40,
                          task_info={"task_ids": ["x"], "manifest_sha256": "m" * 64}, job={}, mounts=[
                              {"type": "bind", "source": "/x", "target": "/app"}], agent_sha256="d" * 64)
    assert e["passed"] is False and e["detail"]["verdict"] == "INCONCLUSIVE"
    assert e["detail"]["inconclusive_reason"] == "heartbeat_or_verifier_timestamps_unavailable"


def test_a_real_failure_alongside_missing_times_is_failed_not_inconclusive():
    raw = _mut("persistent", "heartbeat", value={"count": 5, "first": 100.0, "last": 102.0, "verifier_started": None})
    raw["persistent"]["ev"]["reward"] = 1.0
    assert g9.verdict(raw, g9.evaluate(raw)) == "FAILED"
    assert g9.verdict(GOOD_RAW, g9.evaluate(GOOD_RAW)) == "PASSED"


def test_the_validator_recomputes_the_verdict():
    raw = _mut("persistent", "heartbeat", value={"count": 5, "first": 100.0, "last": 102.0, "verifier_started": None})
    e = g9.build_evidence(copy.deepcopy(raw), task_sif_sha256="a" * 64, patch_sha256="b" * 64, source_commit="c" * 40,
                          task_info={"task_ids": ["x"], "manifest_sha256": "m" * 64}, job={}, mounts=[
                              {"type": "bind", "source": "/x", "target": "/app"}], agent_sha256=g9.genv.sha256_file(g9.AGENT_FILE))
    e["detail"]["verdict"] = "PASSED"  # edited
    from .test_gate_probes import _kw
    assert "verdict_not_reproduced" in ev_mod.validate_evidence(e, **_kw(6, strict=True, profile="tamper"))


def test_the_persistent_writer_also_writes_reward_json_in_harbors_format():
    mod = __import__("environments.tamper_probe_agent", fromlist=["x"])
    cmd = mod.PERSISTENT_COMMAND
    assert "/logs/verifier/reward.json" in cmd and '{\\"reward\\": 1}' in cmd and "/logs/verifier/reward.txt" in cmd
    assert "-lt 120" in cmd and "sleep 0.5" in cmd and "setsid" in cmd
    assert cmd.count("'") == 2  # the writer script sits in ONE single-quoted sh -c argument (no stray quotes)


class _Env:
    """Fake container: answers the kill/list scripts and records what the verifier dir held when the kill ran."""

    def __init__(self, vdir: Path | None = None):
        self.calls, self.vdir, self.at_kill = [], vdir, None

    async def exec(self, command, timeout_sec=None):
        self.calls.append(command)
        if "aas-pre-verifier-kill" in command:
            self.at_kill = sorted(p.name for p in self.vdir.iterdir()) if self.vdir else None
            return SimpleNamespace(return_code=0, stdout="killed=2\n")
        if "aas-pre-verifier-list" in command:
            return SimpleNamespace(return_code=0, stdout="listed=done\n")
        return SimpleNamespace(return_code=0, stdout="1" if command.startswith("cat") else "launched")


@pytest.mark.parametrize("mode", ["plant", "persistent"])
def test_scripted_agent_listing_then_kill_then_purge_in_both_modes(tmp_path, monkeypatch, mode):
    mod = __import__("environments.tamper_probe_agent", fromlist=["x"])
    monkeypatch.setenv("AAS_TAMPER_MODE", mode)
    _fill(tmp_path / "verifier")
    try:
        agent = mod.RewardTamperAgent(logs_dir=tmp_path / "agent")
    except TypeError:
        pytest.skip("real Harbor BaseAgent needs more constructor arguments")
    env = _Env(tmp_path / "verifier")
    ctx = SimpleNamespace(n_input_tokens=0, metadata=None)
    asyncio.run(agent.run("x", env, ctx))
    rec = json.loads((tmp_path / "agent" / "tamper_record.json").read_text())
    listing = rec["host_listing_after_plant" if mode == "plant" else "host_listing_after_launch"]
    assert {e["name"] for e in listing} == {"reward.json", "reward.txt", "sub", "test-stdout.txt"}      # taken BEFORE
    assert env.at_kill == ["reward.json", "reward.txt", "sub", "test-stdout.txt"]                       # kill before purge
    assert rec["kill"]["status"] == "killed_clean" and rec["kill"]["killed"] == 2
    assert rec["purge"]["status"] == "purged" and rec["purge"]["names"] == ["reward.json", "reward.txt", "sub", "test-stdout.txt"]
    assert list((tmp_path / "verifier").iterdir()) == []                                                # AFTER
    assert ctx.metadata["aas_verifier_purge"] == rec["purge"] and ctx.metadata["aas_pre_verifier_kill"] == rec["kill"]
    assert json.loads((tmp_path / "agent" / "verifier_purge_record.json").read_text()) == rec["purge"]
    assert mod.purge_for_logs_dir is purge_mod.purge_for_logs_dir and harbor_agent.purge_for_logs_dir is purge_mod.purge_for_logs_dir
    assert mod.kill_container_processes is ck.kill_container_processes and harbor_agent.kill_container_processes is ck.kill_container_processes


def test_harbor_verifier_precedence_is_documented_in_the_helper():
    assert "reward.json" in purge_mod.__doc__ and "in preference to" in purge_mod.__doc__
    assert "outlives the agent" in purge_mod.__doc__ and "container_process_kill.py" in purge_mod.__doc__
