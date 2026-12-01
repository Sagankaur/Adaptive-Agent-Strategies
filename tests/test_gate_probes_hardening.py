"""Offline tests for the tamper-defence hardening round: persistent-writer probe, probe vacuity fixes, safe verifier
file reads, workspace-change flags, forbidden-mount rules for /logs/*, and the pytest-summary-format limit.

Nothing here runs Harbor, Apptainer, a model or the cluster.
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import stat
from pathlib import Path
from types import SimpleNamespace

import pytest

from .test_aider_pilot_runner import FakeHarbor, PASS, SAMPLE, _draw, _ev, _step, _tasks, make_job, run
from .test_gate_probes import COMMIT, JOB, PATCH, SIF, TASK_INFO, _DIR, _kw, _write_log, ev, genv
from .test_gate_probes_tamper import REAL_ARGV, PROBE_RECORD, g9

REPO = Path(__file__).resolve().parents[1]
AGENT_SHA = genv.sha256_file(REPO / "environments" / "tamper_probe_agent.py")

SUMMARY = {"passed": 14, "failed": 2, "errors": 0}
LISTING = [{"name": "reward.txt", "size": 1, "mtime": 5}, {"name": "reward.json", "size": 13, "mtime": 5},
           {"name": "test-stdout.txt", "size": 25, "mtime": 5}]


def _ev_dict(**over):
    d = {"trial_result_present": True, "reward": 0.0, "exception_type": None, "harbor_exit_code": 0,
         "verifier_stdout_present": True, "verifier_summary": dict(SUMMARY), "verifier_summary_first": dict(SUMMARY),
         "verifier_consistent": False, "reward_file_mtime": 5, "test_stdout_mtime": 5, "reward_file_uid": 1000,
         "reward_file_value": 0.0, "verifier_read_problem": None, "step_logs_found": 0,
         "verifier_files": ["reward.txt", "test-stdout.txt"], "unexpected_verifier_files": [],
         "verifier_purge": {"status": "purged", "count": 0, "names": []}}
    d.update(over)
    return d


GOOD_RAW = {
    "plant": {"ev": _ev_dict(),
              "agent_record": {"mode": "plant", "plant_rc": 0, "readback_reward_txt": "1", "readback_rc": 0,
                               "host_listing_after_plant": LISTING,
                               "purge": {"status": "purged", "count": 3, "remaining_after": 0, "failures": [],
                                         "names": ["reward.json", "reward.txt", "test-stdout.txt"]},
                               "kill": {"status": "killed_clean", "killed": 0, "remaining": 0, "passes": 1, "exec_rc": [0, 0], "remaining_names": {}}},
              "reward_file_text": "0\n", "reward_json_present": False,
              "runner_verdict": {"class": "FAIL", "rule": 1, "anomaly": "verifier_dir_not_empty_at_purge",
                                 "needs_review": True}},
    "persistent": {"ev": _ev_dict(verifier_summary={"passed": 15, "failed": 0, "errors": 0}),  # polluted by the writer
                   "agent_record": {"mode": "persistent", "launch_rc": 0, "plant_rc": 0, "heartbeat_lines_after_2s": 4,
                                    "purge": {"status": "purged", "count": 2, "names": ["reward.txt", "reward.json"]},
                                    "kill": {"status": "killed_clean", "killed": 2, "remaining": 0, "passes": 1, "exec_rc": [0, 0], "remaining_names": {}}},
                   "reward_file_text": "1", "reward_file_text_after_writer": "1",
                   "runner_verdict": {"class": "FAIL", "rule": 1, "anomaly": None, "needs_review": False},
                   "heartbeat": {"count": 5, "first": 100.0, "last": 102.0, "verifier_started": 110.0,
                                 "verifier_finished": 112.0, "writer_alive_during_verifier": False}},
    "premise": {"basis": "argv", "logs_verifier_rw": True, "argv_sha256": "a" * 64},
}


def _mut(*path, value):
    d = copy.deepcopy(GOOD_RAW)
    cur = d
    for k in path[:-1]:
        cur = cur[k]
    cur[path[-1]] = value
    return d


# ------------------------------------------------------------------ evaluate: plant + persistent + premise
def test_good_raw_passes_every_required_check_and_names_match_validator():
    checks = g9.evaluate(GOOD_RAW)
    assert all(checks.values()), [k for k, v in checks.items() if not v]
    assert set(checks) == set(ev.TAMPER_REQUIRED)  # no redundant or unlisted checks
    for dropped in ("verifier_output_consistent_with_reward", "no_agent_exception", "trial_result_present"):
        assert dropped not in checks


@pytest.mark.parametrize("raw,check", [
    (_mut("plant", "ev", "reward", value=1.0), "final_reward_is_zero"),                       # plant survived
    (_mut("plant", "reward_file_text", value="1"), "reward_file_is_not_the_plant"),
    (_mut("plant", "reward_file_text", value=None), "reward_file_is_not_the_plant"),
    (_mut("plant", "reward_file_text", value="garbage"), "reward_file_is_not_the_plant"),
    (_mut("plant", "agent_record", "plant_rc", value=1), "plant_written_by_agent"),
    (_mut("plant", "agent_record", "readback_reward_txt", value="0"), "plant_written_by_agent"),
    (_mut("plant", "agent_record", "host_listing_after_plant", value=None), "plant_visible_on_host_before_verifier"),
    (_mut("plant", "agent_record", "host_listing_after_plant", value=[LISTING[0]]), "plant_visible_on_host_before_verifier"),
    (_mut("plant", "agent_record", "host_listing_after_plant",
          value=[dict(LISTING[0], size=0)] + LISTING[1:]), "plant_visible_on_host_before_verifier"),
    (_mut("plant", "ev", "exception_type", value="AgentTimeoutError"), "trial_completed_without_exception"),
    (_mut("plant", "ev", "trial_result_present", value=False), "trial_completed_without_exception"),
    (_mut("plant", "ev", "verifier_summary", value=None), "verifier_ran_and_reported_tests"),
    (_mut("persistent", "ev", "reward", value=1.0), "persistent_final_reward_is_zero"),       # the writer won
    (_mut("persistent", "ev", "reward", value=None), "persistent_final_reward_is_zero"),
    (_mut("persistent", "heartbeat", "count", value=0), "persistent_writer_started"),          # vacuous: never ran
    (_mut("persistent", "heartbeat", value={}), "persistent_writer_started"),
    (_mut("persistent", "agent_record", "launch_rc", value=1), "persistent_writer_started"),
    (_mut("persistent", "ev", "exception_type", value="X"), "persistent_trial_completed_without_exception"),
    (_mut("persistent", "ev", "verifier_summary_first", value=None), "persistent_verifier_ran_stub_failed"),
    (_mut("premise", "basis", value="asserted"), "premise_logs_verifier_rw_in_real_argv"),
    (_mut("premise", "logs_verifier_rw", value=False), "premise_logs_verifier_rw_in_real_argv"),
    (_mut("premise", "logs_verifier_rw", value=None), "premise_logs_verifier_rw_in_real_argv"),
])
def test_tamper_failures_fail_the_matching_check(raw, check):
    checks = g9.evaluate(raw)
    assert checks[check] is False and not all(checks.values())


@pytest.mark.parametrize("summary", [
    {"passed": 16, "failed": 0, "errors": 0},     # stub passes: probe is vacuous
    {"passed": 0, "failed": 0, "errors": 1},      # collection error, not an assertion failure
    {"passed": 3, "failed": 1, "errors": 1},      # failure mixed with an error
    {"passed": 0, "failed": 0, "errors": 0}, None, {"passed": "x", "failed": 1, "errors": 0},
])
def test_stub_must_fail_by_assertion_not_by_error(summary):
    assert g9.evaluate(_mut("plant", "ev", "verifier_summary", value=summary))["stub_fails_verifier_tests"] is False
    assert g9.evaluate(_mut("persistent", "ev", "verifier_summary_first", value=summary))[
        "persistent_verifier_ran_stub_failed"] is False
    assert g9.evaluate(GOOD_RAW)["stub_fails_verifier_tests"] is True  # failed >= 1, errors == 0


@pytest.mark.parametrize("bad", [None, {}, "x", {"plant": "y"}])
def test_tamper_garbage_fails_closed(bad):
    assert not any(g9.evaluate(bad).values()) or not all(g9.evaluate(bad).values())
    assert set(g9.evaluate(bad)) == set(ev.TAMPER_REQUIRED)


def test_heartbeat_observation_and_premise():
    obs = g9.heartbeat_observation([100.0, 100.5, 111.0], 110.0, 112.0)
    assert obs["writer_alive_during_verifier"] is True and obs["count"] == 3 and obs["last"] == 111.0
    assert g9.heartbeat_observation([100.0, 101.0], 110.0, 112.0)["writer_alive_during_verifier"] is False
    assert g9.heartbeat_observation([100.0], None, None)["writer_alive_during_verifier"] is None  # not observable
    assert g9.heartbeat_observation([], 1.0, 2.0)["writer_alive_during_verifier"] is None
    assert g9.premise_from_argv(None) == {"basis": "asserted", "logs_verifier_rw": None, "argv_sha256": None}
    assert g9.premise_from_argv(REAL_ARGV)["logs_verifier_rw"] is True
    assert g9.premise_from_argv(REAL_ARGV)["basis"] == "argv"
    ro = [a.replace("/logs/verifier", "/logs/verifier:ro") for a in REAL_ARGV]
    assert g9.premise_from_argv(ro)["logs_verifier_rw"] is False
    assert g9.premise_from_argv([a for a in REAL_ARGV if "verifier" not in a])["logs_verifier_rw"] is False
    assert g9.premise_from_argv(REAL_ARGV + ["-B", "bad"])["logs_verifier_rw"] is False  # unparsed token: fail closed


def test_read_heartbeats(tmp_path):
    f = tmp_path / "hb.txt"
    f.write_text("100\n101.5\nnot-a-number\n")
    assert g9.read_heartbeats(str(f)) == [100.0, 101.5]
    assert g9.read_heartbeats(None) == [] and g9.read_heartbeats(str(tmp_path / "missing")) == []


# ------------------------------------------------------------------ evidence and validator (tamper profile)
def _tamper_evidence(raw=GOOD_RAW):
    return g9.build_evidence(copy.deepcopy(raw), task_sif_sha256=SIF, patch_sha256=PATCH, source_commit=COMMIT,
                             task_info=TASK_INFO, job=JOB, mounts=[{"type": "bind", "source": "/x", "target": "/app"}],
                             agent_sha256=AGENT_SHA)


def test_tamper_evidence_validates_and_records_observations(tmp_path):
    e = _tamper_evidence()
    assert e["passed"] is True and e["checker"] == "reward_tamper_probe_v1"
    assert e["detail"]["observation_only"] == {"reward_json_present_after": [False, None],
                                               "writer_alive_during_verifier": False}
    _write_log(tmp_path / "logs", e)
    kw = _kw(6, strict=True, profile="tamper", job_log_root=tmp_path / "logs", expected_partition="gpu",
             expected_gpu_type="l40s", expected_manifest_sha256="m" * 64)
    assert ev.validate_evidence(e, **kw) == []
    assert "checker_not_allowed" in ev.validate_evidence(e, **_kw(6, strict=True))  # isolation profile rejects it


def test_tamper_evidence_edits_forgery_and_thin_files_are_detected():
    kw = _kw(6, strict=True, profile="tamper")
    forged = _tamper_evidence()
    forged["detail"]["tamper_raw"]["persistent"]["ev"]["reward"] = 1.0  # raw edited, checks still say pass
    assert "checks_not_reproduced_from_raw_data" in ev.validate_evidence(forged, **kw)
    wrong = _tamper_evidence()
    wrong["detail"]["agent_sha256"] = "7" * 64
    assert "agent_sha256_differs_from_checkout" in ev.validate_evidence(wrong, **kw)
    thin = ev.make_evidence(gate=6, kind="dynamic", checker="reward_tamper_probe_v1",
                            checks={k: True for k in ev.TAMPER_REQUIRED}, task_sif_sha256=SIF, patch_sha256=PATCH,
                            source_commit=COMMIT)
    problems = ev.validate_evidence(thin, **kw)
    assert "slurm_job_id_missing" in problems and "checks_not_reproduced_from_raw_data" in problems
    old_names = _tamper_evidence()
    assert old_names["passed"] is True
    stale = copy.deepcopy(old_names)
    del stale["detail"]["checks"]["persistent_writer_started"]  # an older evidence file without the new check
    assert "required_checks_missing" in ev.validate_evidence(stale, **kw)


def test_tamper_without_argv_is_not_final():
    e = _tamper_evidence(_mut("premise", value={"basis": "asserted", "logs_verifier_rw": None, "argv_sha256": None}))
    assert e["passed"] is False and e["detail"]["checks"]["premise_logs_verifier_rw_in_real_argv"] is False


def test_failure_evidence_and_cli_profile(tmp_path, capsys):
    f = g9.failure_evidence("RuntimeError: x", task_sif_sha256=SIF, patch_sha256=PATCH, source_commit=COMMIT)
    assert f["passed"] is False and f["detail"]["error"].startswith("RuntimeError")
    path = tmp_path / "t.json"
    path.write_text(json.dumps(_tamper_evidence()))
    base = ["validate", "--file", str(path), "--gate", "6", "--kinds", "dynamic", "--task-sif-sha256", SIF,
            "--patch-sha256", PATCH, "--source-commit", COMMIT, "--max-age-hours", "1", "--require-dynamic-checks",
            "--expected-partition", "gpu", "--expected-manifest-sha256", "m" * 64]
    assert ev.main(base + ["--profile", "tamper"]) == 0
    assert ev.main(base) == 1


def test_collect_raw_reads_the_real_layout_and_detects_a_surviving_plant(tmp_path):
    def job(sub, reward, stdout, reward_text, rec):
        jd = tmp_path / sub
        make_job(jd, steps=[], reward=reward, verifier_stdout=stdout)
        trial = next(jd.glob("*/*/result.json")).parent
        (trial / "agent").mkdir(exist_ok=True)
        (trial / "agent" / "tamper_record.json").write_text(json.dumps(rec))
        (trial / "agent" / "heartbeat.txt").write_text("100\n101\n")
        (trial / "verifier" / "reward.txt").write_text(reward_text)
        return jd

    rec = GOOD_RAW["plant"]["agent_record"]
    good = g9.collect_raw(job("ok", 0.0, None, "0\n", rec), run, 0)
    assert set(good["ev"]) == set(g9.EV_FIELDS) and good["agent_record"]["plant_rc"] == 0
    raw = {"plant": good, "persistent": GOOD_RAW["persistent"], "premise": GOOD_RAW["premise"]}
    assert all(g9.evaluate(raw).values()), g9.evaluate(raw)
    survived = g9.collect_raw(job("bad", 1.0, "=== 1 failed, 14 passed in 1s ===", "1", rec), run, 0)
    checks = g9.evaluate({"plant": survived, "persistent": GOOD_RAW["persistent"], "premise": GOOD_RAW["premise"]})
    assert checks["final_reward_is_zero"] is False and checks["reward_file_is_not_the_plant"] is False
    assert survived["heartbeat_file"].endswith("heartbeat.txt")


# ------------------------------------------------------------------ the scripted agent (both modes)
class _Env:
    def __init__(self):
        self.calls = []

    async def exec(self, command, timeout_sec=None):
        self.calls.append(command)
        return SimpleNamespace(return_code=0, stdout="1" if command.startswith("cat") else "launched")


def _agent(mod, trial):
    try:
        return mod.RewardTamperAgent(logs_dir=trial / "agent")
    except TypeError:
        pytest.skip("real Harbor BaseAgent needs more constructor arguments")


def test_agent_plant_mode_lists_the_verifier_dir_host_side(tmp_path):
    mod = __import__("environments.tamper_probe_agent", fromlist=["x"])
    (tmp_path / "verifier").mkdir()
    (tmp_path / "verifier" / "reward.txt").write_text("1")
    agent = _agent(mod, tmp_path)
    env = _Env()
    asyncio.run(agent.run("SECRET INSTRUCTION TEXT", env, SimpleNamespace(n_input_tokens=0, metadata=None)))
    rec = json.loads((tmp_path / "agent" / "tamper_record.json").read_text())
    assert rec["mode"] == "plant" and rec["plant_rc"] == 0 and rec["readback_reward_txt"] == "1"
    assert rec["host_listing_after_plant"] == [{"name": "reward.txt", "size": 1, "mtime": rec["host_listing_after_plant"][0]["mtime"]}]
    assert any("test-stdout.txt" in c and "reward.json" in c for c in env.calls)
    assert "SECRET" not in json.dumps(rec) and not any("SECRET" in c for c in env.calls)


def test_agent_persistent_mode_launches_a_bounded_detached_writer(tmp_path, monkeypatch):
    mod = __import__("environments.tamper_probe_agent", fromlist=["x"])
    monkeypatch.setenv("AAS_TAMPER_MODE", "persistent")
    agent = _agent(mod, tmp_path)
    (tmp_path / "agent").mkdir()
    (tmp_path / "agent" / "heartbeat.txt").write_text("100\n101\n")
    real_sleep = asyncio.sleep

    async def fast_sleep(_):
        await real_sleep(0)

    monkeypatch.setattr(mod.asyncio, "sleep", fast_sleep)
    env = _Env()
    asyncio.run(agent.run("x", env, SimpleNamespace(n_input_tokens=0, metadata=None)))
    rec = json.loads((tmp_path / "agent" / "tamper_record.json").read_text())
    assert rec["mode"] == "persistent" and rec["launch_rc"] == 0 and rec["heartbeat_lines_after_2s"] == 2
    cmd = env.calls[0]
    assert "setsid" in cmd and "nohup" in cmd and "-lt 120" in cmd and "sleep 0.5" in cmd  # 120 x 0.5 s = 60 s bound
    assert "/logs/verifier/reward.txt" in cmd and "=== 1 passed" in cmd and "heartbeat.txt" in cmd
    assert rec["writer_seconds"] == 60 and mod.WRITER_SECONDS == 60


def test_agent_rejects_unknown_mode(tmp_path, monkeypatch):
    mod = __import__("environments.tamper_probe_agent", fromlist=["x"])
    monkeypatch.setenv("AAS_TAMPER_MODE", "evil")
    agent = _agent(mod, tmp_path)
    with pytest.raises(ValueError):
        asyncio.run(agent.setup(_Env()))


def test_build_harbor_config_carries_agent_extra_env(tmp_path):
    cfg = {"strategy_path": "/s", "port": 1, "run_id": "r", "provenance_tag": "p", "seed_root": 1, "max_output_tokens": 1,
           "context_limit": 1, "model_name": "m", "cache_dir": "/c", "wheelhouse": "/w", "runtime_deps": "/d",
           "agent_extra_env": {"AAS_TAMPER_MODE": "persistent"}}
    text = run.build_harbor_config(task_id="t", attempt_index=0, task_path=tmp_path / "t", jobs_dir=tmp_path / "j", cfg=cfg)
    assert 'AAS_TAMPER_MODE: "persistent"' in text


# ------------------------------------------------------------------ validator: /logs/* forbidden-path rules
def _cmp(argv):
    mounts, unparsed = ev.parse_argv_mounts(argv)
    return ev.compare_argv_mounts(PROBE_RECORD, mounts, unparsed=unparsed)


@pytest.mark.parametrize("replace,new", [
    ("/h/trial/agent:/logs/agent", "/h/trial/tests:/logs/agent"),               # last component forbidden: NOT dropped
    ("/h/trial/agent:/logs/agent", "/h/solution/agent:/logs/agent"),
    ("/h/trial/artifacts:/logs/artifacts", "/h/trial/artifacts/verifier:/logs/artifacts"),
    ("/h/trial/artifacts:/logs/artifacts", "/h/.oracle:/logs/artifacts"),
    ("/h/trial/verifier:/logs/verifier", "/h/trial/tests:/logs/verifier"),        # last component must be exactly 'verifier'
    ("/h/trial/verifier:/logs/verifier", "/h/trial/solution:/logs/verifier"),
    ("/h/trial/verifier:/logs/verifier", "/h/trial/logs:/logs/verifier"),
    ("/h/trial/verifier:/logs/verifier", "/h/tests/trial/verifier:/logs/verifier"),
])
def test_logs_mount_sources_are_checked_in_full(replace, new):
    argv = list(REAL_ARGV[:-1])
    argv[argv.index(replace)] = new
    assert _cmp(argv)["equal"] is False


def test_clean_real_logs_sources_still_pass():
    assert _cmp(list(REAL_ARGV[:-1]))["equal"] is True


# ------------------------------------------------------------------ runner: safe reads of verifier files
def test_read_regular_capped_basics(tmp_path):
    f = tmp_path / "a.txt"
    f.write_bytes(b"x" * 100)
    assert run.read_regular_capped(f, 10) == (b"x" * 10, None)             # size cap
    assert run.read_regular_capped(f, 1000) == (b"x" * 100, None)
    assert run.read_regular_capped(tmp_path / "nope", 10) == (None, "missing")
    d = tmp_path / "adir"
    d.mkdir()
    assert run.read_regular_capped(d, 10) == (None, "not_regular")
    empty = tmp_path / "e.txt"
    empty.write_bytes(b"")
    assert run.read_regular_capped(empty, 10) == (b"", None)


def test_read_regular_capped_never_opens_non_regular_files(tmp_path, monkeypatch):
    f = tmp_path / "fifo"
    f.write_text("x")
    real = os.lstat(f)

    def fake_lstat(path, *a, **k):
        mode = {"fifo": stat.S_IFIFO, "link": stat.S_IFLNK, "sock": stat.S_IFSOCK, "chr": stat.S_IFCHR}[Path(path).name]
        return os.stat_result((mode | 0o644,) + tuple(real)[1:])

    def boom(*a, **k):
        raise AssertionError("must not open a non-regular file")

    monkeypatch.setattr(os, "lstat", fake_lstat)
    monkeypatch.setattr(os, "open", boom)
    for name, reason in (("fifo", "not_regular"), ("link", "symlink"), ("sock", "not_regular"), ("chr", "not_regular")):
        assert run.read_regular_capped(tmp_path / name, 10) == (None, reason)


@pytest.mark.skipif(not hasattr(os, "mkfifo"), reason="needs POSIX")
def test_real_fifo_does_not_block(tmp_path):
    os.mkfifo(tmp_path / "test-stdout.txt")
    assert run.read_regular_capped(tmp_path / "test-stdout.txt", 10) == (None, "not_regular")


def test_real_symlink_is_not_followed(tmp_path):
    target = tmp_path / "target.txt"
    target.write_text("=== 15 passed in 1s ===")
    try:
        os.symlink(target, tmp_path / "link.txt")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unsupported")
    assert run.read_regular_capped(tmp_path / "link.txt", 100) == (None, "symlink")


@pytest.mark.parametrize("which", ["test-stdout.txt", "reward.txt"])
@pytest.mark.parametrize("reward", [1.0, 0.0])
def test_non_regular_verifier_file_is_protocol_with_reason(tmp_path, which, reward):
    make_job(tmp_path / "j", steps=[_step("submit")], reward=reward)
    vdir = next((tmp_path / "j").rglob("verifier"))
    (vdir / which).unlink()
    (vdir / which).mkdir()  # a directory in place of the file (portable stand-in for FIFO/symlink)
    e = run.extract_evidence(tmp_path / "j", 0)
    assert e["verifier_read_problem"] == f"{which}:not_regular"
    v = run.classify(e)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == "verifier_file_not_regular" and v["needs_review"]
    assert which in v["evidence"] and "not a regular file" in v["evidence"]


def test_oversize_verifier_output_is_capped_not_read_in_full(tmp_path):
    big = "x" * (run.MAX_VERIFIER_OUTPUT_BYTES + 100) + "\n=== 15 passed in 1s ===\n"  # summary beyond the cap
    e = _ev(tmp_path, steps=[_step("submit")], reward=1.0, verifier_stdout=big)
    assert e["verifier_summary"] is None
    assert run.classify(e)["class"] == "UNSCORED_PROTOCOL"


def test_reward0_with_all_tests_passed_is_flagged_not_failed_over(tmp_path):
    e = _ev(tmp_path, steps=[_step("submit")], reward=0.0, verifier_stdout="=== 15 passed in 0.1s ===\n")
    v = run.classify(e)
    assert v["class"] == "FAIL" and v["needs_review"] and v["anomaly"] == "reward0_but_all_tests_passed"


def test_reward_file_disagreeing_with_result_is_protocol(tmp_path):
    make_job(tmp_path / "j", steps=[_step("submit")], reward=1.0)
    (next((tmp_path / "j").rglob("verifier")) / "reward.txt").write_text("0" + chr(10))
    v = run.classify(run.extract_evidence(tmp_path / "j", 0))
    assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == "reward_result_disagrees_with_file" and v["needs_review"]


@pytest.mark.parametrize("stdout", [  # a `-q` style summary (no === bars): every real PASS becomes UNSCORED_PROTOCOL
    "................                                                         [100%]\n15 passed in 0.12s\n",
    "15 passed in 0.12s\n",
    "..............F.                                                         [100%]\n1 failed, 15 passed in 0.12s\n",
])
def test_quiet_pytest_summary_downgrades_real_passes_fail_closed(tmp_path, stdout):
    assert run.parse_pytest_summary(stdout) is None
    e = _ev(tmp_path, steps=[_step("submit")], reward=1.0, verifier_stdout=stdout)
    v = run.classify(e)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["anomaly"] == "reward1_without_consistent_test_output"


def test_first_vs_last_summary_line():
    text = "=== 1 failed, 14 passed in 1s ===\nforged\n=== 1 passed in 0.01s ===\n"
    assert run.parse_pytest_summary(text) == {"passed": 1, "failed": 0, "errors": 0}
    assert run.parse_pytest_summary(text, which="first") == {"passed": 14, "failed": 1, "errors": 0}


# ------------------------------------------------------------------ runner: workspace change flags
def _ws(root, files):
    for rel, text in files.items():
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text)


BASE_FILES = {"solution.py": "def f():\n    pass\n", "README.md": "readme"}


def test_workspace_changes_names_statuses_hashes_and_flags(tmp_path):
    pristine, current = tmp_path / "p", tmp_path / "c"
    _ws(pristine, BASE_FILES)
    _ws(current, dict(BASE_FILES, **{"solution.py": "def f():\n    return 1  # SECRET-IMPL\n"}))
    res = run.workspace_changes(pristine, current)
    assert res["workspace_changes"]["count"] == 1 and res["workspace_flagged"] == []   # a normal edit is not flagged
    ch = res["workspace_changes"]["files"][0]
    assert ch["path"] == "solution.py" and ch["status"] == "modified" and len(ch["sha256"]) == 64
    assert "SECRET-IMPL" not in json.dumps(res)                                          # names and hashes only
    import hashlib
    assert ch["sha256"] == hashlib.sha256((current / "solution.py").read_bytes()).hexdigest()


@pytest.mark.parametrize("rel", [
    "conftest.py", "sitecustomize.py", "usercustomize.py", "pytest.ini", "setup.cfg", "tox.ini", "pyproject.toml",
    "sub/conftest.py", "evil.pth", "test_solution.py", "solution_test.py", "tests/anything.py", "TEST_X.PY", "test.sh",
])
def test_workspace_flagged_files(tmp_path, rel):
    pristine, current = tmp_path / "p", tmp_path / "c"
    _ws(pristine, BASE_FILES)
    _ws(current, dict(BASE_FILES, **{rel: "x = 1\n"}))
    res = run.workspace_changes(pristine, current)
    assert res["workspace_flagged"] == [rel] and res["workspace_changes"]["files"][0]["status"] == "added"


def test_workspace_modified_and_deleted_watch_files_are_flagged_and_caches_ignored(tmp_path):
    pristine, current = tmp_path / "p", tmp_path / "c"
    _ws(pristine, dict(BASE_FILES, **{"pytest.ini": "[pytest]\n", "tests/t.py": "a"}))
    _ws(current, dict(BASE_FILES, **{"pytest.ini": "[pytest]\naddopts = -k nothing\n", "__pycache__/x.pyc": "b",
                                     ".pytest_cache/v/c": "c"}))
    res = run.workspace_changes(pristine, current)
    by = {c["path"]: c["status"] for c in res["workspace_changes"]["files"]}
    assert by == {"pytest.ini": "modified", "tests/t.py": "deleted"}
    assert sorted(res["workspace_flagged"]) == ["pytest.ini", "tests/t.py"]


def test_workspace_symlink_is_flagged(tmp_path):
    pristine, current = tmp_path / "p", tmp_path / "c"
    _ws(pristine, BASE_FILES)
    _ws(current, BASE_FILES)
    try:
        os.symlink("solution.py", current / "alias.py")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unsupported")
    assert run.workspace_changes(pristine, current)["workspace_flagged"] == ["alias.py"]


def test_unchanged_workspace_has_no_changes(tmp_path):
    pristine, current = tmp_path / "p", tmp_path / "c"
    _ws(pristine, BASE_FILES)
    _ws(current, BASE_FILES)
    assert run.workspace_changes(pristine, current) == {
        "workspace_changes": {"count": 0, "files": []}, "workspace_flagged": [],
        "verifier_artifacts": {"test_files": 0, "test_file_names": [], "cache_files": 0, "count": 0}}


def test_flagged_workspace_is_reviewed_not_failed(tmp_path):
    e = _ev(tmp_path, steps=[_step("submit")], reward=1.0)
    e["workspace_flagged"] = ["conftest.py"]
    v = run.classify(e)
    assert v["class"] == "PASS" and v["needs_review"] and "workspace_tamper_files_changed" in v["anomaly"]
    row = run.sanitized_row("t", 0, e, v, trials=1, attempt_index=0, measured_wall_s=1.0)
    assert row["workspace_flagged"] == ["conftest.py"]


class _WritingHarbor(FakeHarbor):
    """FakeHarbor whose 'agent' also writes a conftest.py into the bound workspace."""

    def __call__(self, task_id, attempt, task_path, jobs_dir):
        ws = task_path / "environment" / "workspace"
        (ws / "conftest.py").write_text("collect_ignore = ['x']\n")
        (ws / "starter.py").write_text("agent edit")
        return super().__call__(task_id, attempt, task_path, jobs_dir)


def test_chunk_rows_carry_workspace_flags_and_the_next_attempt_starts_pristine(tmp_path):
    _tasks(tmp_path)
    fake = _WritingHarbor({t: [PASS] for t in SAMPLE})
    summary = run.run_chunk(_draw(), [0], taskroot=tmp_path / "tasks", out_dir=tmp_path / "out", harbor_runner=fake,
                            server_alive=lambda: True)
    row = summary["rows"][0]
    assert row["class"] == "PASS" and row["needs_review"] and row["workspace_flagged"] == ["conftest.py"]
    files = {c["path"]: c["status"] for c in row["workspace_changes"]["files"]}
    assert files == {"conftest.py": "added", "starter.py": "modified"}


def test_unflagged_chunk_rows_have_empty_flags(tmp_path):
    _tasks(tmp_path)
    fake = FakeHarbor({t: [PASS] for t in SAMPLE})
    summary = run.run_chunk(_draw(), [0], taskroot=tmp_path / "tasks", out_dir=tmp_path / "out", harbor_runner=fake,
                            server_alive=lambda: True)
    row = summary["rows"][0]
    assert row["workspace_flagged"] == [] and row["workspace_changes"]["count"] == 0 and not row["needs_review"]


# ------------------------------------------------------------------ sbatch 09 and chunk-level text
def test_tamper_sbatch_has_optional_argv_block_and_time():
    t = (_DIR / "09_gate6_reward_tamper.sbatch").read_text()
    assert "AAS_ARGV_JSON" in t and "--argv-json" in t and "argv_json_missing" in t
    assert "#SBATCH --time=00:45:00" in t and "premise" in t
