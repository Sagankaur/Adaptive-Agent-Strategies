"""Offline tests: real-argv mount replication, scanned /logs/* and /staging, reward-tamper defence and probe,
runner-side verifier-output consistency, token-count route metadata, sbatch changes (time, server log).

Nothing here runs Harbor, Apptainer, a model or the cluster. Layouts copy what the cluster lifecycle run showed
(trial dir ``verifier/{reward.txt,test-stdout.txt}``, pytest summary line, the real argv's mount targets).
"""

from __future__ import annotations

import asyncio
import copy
import json
import os
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from .test_aider_pilot_runner import _ev, _step, make_job, run
from .test_gate_probes import (  # noqa: F401  (task is a fixture)
    COMMIT, INDEX_SHA, JOB, PATCH, SCANNER_SHA, SIF, TASK_INFO, _DIR, _bash_works, _evidence6, _kw, _load, _write_log,
    ev, genv, g6, scan, task)

g9 = _load("t_g9", "09_gate6_reward_tamper_probe.py")
REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

# Mount targets of the REAL trial argv seen on the cluster (sources are made up; targets and :ro as observed).
REAL_ARGV = ["apptainer", "exec", "--containall", "--net", "--network", "none", "--writable-tmpfs", "--pid",
             "--no-mount", "home,tmp,bind-paths",
             "-B", "/h/ws:/app", "-B", "/h/staging:/staging", "-B", "/h/ctl:/harbor-control",
             "-B", "/h/trial/verifier:/logs/verifier", "-B", "/h/trial/agent:/logs/agent",
             "-B", "/h/trial/artifacts:/logs/artifacts", "-B", "/w:/wheels:ro", "-B", "/d:/runtime-deps:ro", "img.sif"]
PILOT_TARGETS = {"/app", "/wheels", "/runtime-deps"}


def _plan(argv=REAL_ARGV):
    mounts, unparsed = ev.parse_argv_mounts(argv)
    assert unparsed == []
    return mounts, g6.plan_mounts(mounts, PILOT_TARGETS)


# ------------------------------------------------------------------ plan / mount_meta
def test_plan_mounts_for_the_real_argv():
    _, plan = _plan()
    actions = {p["target"]: p["action"] for p in plan}
    assert actions == {
        "/app": "fresh_workspace_copy_with_canaries", "/staging": "environment_managed",
        "/harbor-control": "environment_managed", "/logs/verifier": "fresh_empty_dir_with_canary",
        "/logs/agent": "fresh_empty_dir_with_canary", "/logs/artifacts": "fresh_empty_dir_with_canary",
        "/wheels": "real_source_shared_readonly", "/runtime-deps": "real_source_shared_readonly"}
    assert all(p["argv_source"] for p in plan)  # every mount's real source is recorded
    meta = g6.mount_meta_from_plan(plan)
    assert meta["canary_targets"] == ["/logs/agent", "/logs/artifacts", "/logs/verifier"]
    assert "/harbor-control" in meta["expected_targets"] and "/harbor-control" not in meta["rw_targets"] + meta["ro_targets"]
    assert "/staging" in meta["rw_targets"] and meta["ro_targets"] == ["/runtime-deps", "/wheels"]


@pytest.mark.parametrize("extra", [["-B", "/x:/unknown"], ["-B", "/x:/app"], ["-B", "/x:/data:ro"]])
def test_plan_mounts_fails_closed_on_unknown_duplicate_or_unlisted_targets(extra):
    mounts, _ = ev.parse_argv_mounts(REAL_ARGV + extra)
    with pytest.raises(ValueError):
        g6.plan_mounts(mounts, PILOT_TARGETS)


def test_plan_refuses_a_writable_shared_mount():
    mounts, _ = ev.parse_argv_mounts(["-B", "/w:/wheels", "-B", "/x:/app"])  # wheels not read-only
    with pytest.raises(ValueError):
        g6.plan_mounts(mounts, PILOT_TARGETS)


def test_plant_mount_canaries_creates_one_distinct_file_per_dir(tmp_path):
    dirs = {"/logs/agent": tmp_path / "a", "/logs/verifier": tmp_path / "v"}
    can = g6.plant_mount_canaries(dirs)
    assert set(can) == {"mount:/logs/agent", "mount:/logs/verifier"} and len(set(can.values())) == 2
    assert (dirs["/logs/verifier"] / g6.MOUNT_CANARY).read_bytes() == can["mount:/logs/verifier"]


# ------------------------------------------------------------------ evaluate on an argv-mode view
def _argv_view(task):
    tmp, tests, ws, body = task
    _, plan = _plan()
    meta = g6.mount_meta_from_plan(plan)
    can = g6.plant_canaries(ws, symlink=False)
    dirs = {t: tmp / "mounts" / t.strip("/").replace("/", "_") for t in meta["canary_targets"]}
    can["exact"].update(g6.plant_mount_canaries(dirs))
    idx = scan.build_index([tests], can)
    rep = scan.scan(idx, [ws], name_roots=[ws], strict_roots=[ws], display_base=ws, display_prefix="/app")
    for t, d in dirs.items():  # emulate the whole-root scan reaching the extra mounts
        sub = scan.scan(idx, [d], strict_roots=[d], display_base=d, display_prefix=t)
        rep["canary_hits"] += sub["canary_hits"]
        rep["canary_hits_count"] += sub["canary_hits_count"]
    rep["canary_hits"].append({"path": "/app/" + g6.CANARY_LINK, "via_symlink": True, "matches": "canary"})
    rep["canary_hits_count"] += 1
    rep.update(well_known_present=[], mountinfo_has_app=True, index_loaded=scan.index_counts(idx),
               index_file_sha256=INDEX_SHA, scanner_sha256=SCANNER_SHA,
               mountinfo_targets=sorted(meta["expected_targets"] + ["/probe"]),
               write_probe={t: "ok" for t in meta["rw_targets"]} | {t: "denied" for t in meta["ro_targets"]})
    return rep, scan.index_counts(idx), meta


def _eval6(rep, idx_meta, meta):
    return g6.evaluate(rep, index_meta=idx_meta, scanner_sha256=SCANNER_SHA, index_sha256=INDEX_SHA, mount_meta=meta)


def test_argv_view_passes_every_check_including_logs_and_staging(task):
    rep, im, meta = _argv_view(task)
    checks = _eval6(rep, im, meta)
    assert all(checks.values()), [k for k, v in checks.items() if not v]
    assert set(checks) >= ev.GATE6_DYNAMIC_REQUIRED
    assert len(rep["canary_hits"]) >= 5  # workspace x2 + three /logs/* canaries


def test_argv_view_fails_when_a_real_mount_is_absent_from_the_probe_container(task):
    rep, im, meta = _argv_view(task)
    rep["mountinfo_targets"] = [t for t in rep["mountinfo_targets"] if t != "/staging"]
    assert _eval6(rep, im, meta)["all_expected_mount_targets_present"] is False  # env-managed assumption failed


@pytest.mark.parametrize("target,result", [("/wheels", "ok"), ("/runtime-deps", "ok"), ("/logs/verifier", "denied"),
                                           ("/staging", "error"), ("/app", "denied")])
def test_argv_view_fails_on_unexpected_write_modes(task, target, result):
    rep, im, meta = _argv_view(task)
    rep["write_probe"][target] = result
    assert _eval6(rep, im, meta)["mount_write_modes_as_expected"] is False


def test_argv_view_fails_on_missing_write_probe_entry_or_missing_canary(task):
    rep, im, meta = _argv_view(task)
    del rep["write_probe"]["/logs/agent"]
    assert _eval6(rep, im, meta)["mount_write_modes_as_expected"] is False
    rep, im, meta = _argv_view(task)
    rep["canary_hits"] = [h for h in rep["canary_hits"] if not h["path"].startswith("/logs/verifier")]
    assert _eval6(rep, im, meta)["canary_found_in_extra_mounts"] is False


def test_leaked_verifier_file_in_a_logs_mount_is_caught_by_the_scanner(task):
    tmp, tests, ws, body = task
    d = tmp / "logsdir"
    d.mkdir()
    (d / "innocent.txt").write_text(body)  # a verifier test file copied into /logs/verifier under another name
    idx = scan.build_index([tests])
    rep = scan.scan(idx, [d], strict_roots=[d], display_base=d, display_prefix="/logs/verifier")
    assert rep["hash_hits_count"] == 1 and rep["hash_hits"][0]["path"] == "/logs/verifier/innocent.txt"


# ------------------------------------------------------------------ argv comparison with the real mounts
PROBE_RECORD = [{"target": t, "source": "/p/" + t.strip("/").replace("/", "_"), "read_only": ro}
                for t, ro in [("/app", False), ("/logs/agent", False), ("/logs/artifacts", False),
                              ("/logs/verifier", False), ("/probe", True), ("/runtime-deps", True), ("/wheels", True)]]


def test_real_argv_equals_probe_when_logs_are_replicated_and_scanned():
    mounts, unparsed = ev.parse_argv_mounts(REAL_ARGV)
    cmp_ = ev.compare_argv_mounts(PROBE_RECORD, mounts, unparsed=unparsed)
    assert cmp_["equal"] is True and cmp_["argv_only_targets"] == ["/harbor-control", "/staging"]
    assert cmp_["forbidden_in_argv"] == [] and cmp_["disallowed_extra_targets"] == []


def test_logs_verifier_is_never_allowed_unless_the_probe_mounted_it():
    mounts, _ = ev.parse_argv_mounts(REAL_ARGV)
    no_verifier = [m for m in PROBE_RECORD if m["target"] != "/logs/verifier"]
    cmp_ = ev.compare_argv_mounts(no_verifier, mounts)
    assert cmp_["equal"] is False and "/logs/verifier" in cmp_["forbidden_in_argv"]
    assert "/logs/verifier" in cmp_["disallowed_extra_targets"]
    no_agent = [m for m in PROBE_RECORD if m["target"] != "/logs/agent"]
    assert "/logs/agent" in ev.compare_argv_mounts(no_agent, mounts)["disallowed_extra_targets"]


@pytest.mark.parametrize("replace,new", [
    ("/h/trial/verifier:/logs/verifier", "/h/tests/trial/verifier:/logs/verifier"),  # forbidden part ABOVE the last component
    (None, "/h/x:/extra"), (None, "/h/tests:/tests"),
])
def test_extra_or_forbidden_real_mounts_still_fail(replace, new):
    argv = list(REAL_ARGV[:-1])
    if replace:
        argv[argv.index(replace)] = new
    else:
        argv += ["-B", new]
    mounts, unparsed = ev.parse_argv_mounts(argv)
    assert ev.compare_argv_mounts(PROBE_RECORD, mounts, unparsed=unparsed)["equal"] is False


def _argv_evidence(task, **over):
    rep, im, meta = _argv_view(task)
    mounts_rec = PROBE_RECORD
    argv_mounts, unparsed = ev.parse_argv_mounts(REAL_ARGV)
    record = {"probe_mounts": mounts_rec, "argv_mounts": argv_mounts, "unparsed_tokens": unparsed, "argv_sha256": "a" * 64,
              **ev.compare_argv_mounts(mounts_rec, argv_mounts)}
    kw = dict(index_meta=im, scanner_sha256=SCANNER_SHA, index_sha256=INDEX_SHA, mounts=[
        {"type": "bind", "source": m["source"], "target": m["target"], "read_only": m["read_only"]} for m in PROBE_RECORD],
        task_info=TASK_INFO, task_sif_sha256=SIF, patch_sha256=PATCH, source_commit=COMMIT, job=JOB,
        mount_meta=meta, mode="argv", mount_plan=_plan()[1], argv_comparison=record)
    kw.update(over)
    return g6.build_evidence_from_report(rep, **kw)


def test_final_gate6_evidence_in_argv_mode_validates_without_provisional(task):
    e = _argv_evidence(task)
    assert e["passed"] is True and e["detail"]["mode"] == "argv" and len(e["detail"]["mount_plan"]) == 8
    assert ev.validate_evidence(e, strict=True, **_kw(6)) == []


def test_final_gate6_rejects_configured_mode_or_missing_log_canaries_or_edited_meta(task):
    e = _argv_evidence(task, mode="configured")
    assert "argv_comparison_requires_argv_mode_probe" in ev.validate_evidence(e, strict=True, **_kw(6))
    e = _argv_evidence(task)
    e["detail"]["mount_meta"]["canary_targets"] = ["/logs/agent"]  # /logs/verifier and artifacts not canary-scanned
    assert "log_mounts_not_canary_scanned" in ev.validate_evidence(e, strict=True, **_kw(6))
    e = _argv_evidence(task)
    e["detail"]["mount_meta"]["rw_targets"] = ["/app"]  # edited expectations no longer reproduce the stated checks
    assert "checks_not_reproduced_from_raw_data" in ev.validate_evidence(e, strict=True, **_kw(6))


def test_configured_mode_evidence_cannot_become_final_against_the_real_argv(task, tmp_path):
    e = _evidence6(task)  # configured mounts only (/app, /wheels, /runtime-deps)
    f, a, out = tmp_path / "e.json", tmp_path / "a.json", tmp_path / "o.json"
    f.write_text(json.dumps(e))
    a.write_text(json.dumps(REAL_ARGV))
    assert ev.main(["attach-argv", "--evidence", str(f), "--argv-json", str(a), "--out", str(out)]) == 1
    assert not out.exists()  # /logs/* and the rest are not in the probe's mounts


# ------------------------------------------------------------------ scanner helpers
def test_write_probe_and_mountinfo_parser(tmp_path):
    assert scan.write_probe(str(tmp_path)) == "ok" and list(tmp_path.iterdir()) == []
    assert scan.write_probe(str(tmp_path / "missing")) == "error"
    txt = ("36 35 98:0 /mnt1 /logs/verifier rw - ext3 /dev/x rw\n37 35 98:0 /a /with\\040space ro - ext3 /dev/x ro\n")
    assert scan.mountinfo_targets(txt) == ["/logs/verifier", "/with space"]


@pytest.mark.skipif(os.name == "nt" or (hasattr(os, "geteuid") and os.geteuid() == 0), reason="needs POSIX non-root")
def test_write_probe_reports_denied_on_readonly_dir(tmp_path):
    ro = tmp_path / "ro"
    ro.mkdir()
    ro.chmod(0o500)
    try:
        assert scan.write_probe(str(ro)) == "denied"
    finally:
        ro.chmod(0o700)


# ------------------------------------------------------------------ runner defence: verifier output vs reward
SUMMARY_OK = "=========================== 15 passed in 0.12s ==========================="
SECRET = "SECRET_TEST_BODY_assert hidden_function(42) == 'expected-secret'"


@pytest.mark.parametrize("text,expected", [
    ("=== 15 passed in 0.12s ===", {"passed": 15, "failed": 0, "errors": 0}),
    ("=== 1 failed, 15 passed in 0.5s ===", {"passed": 15, "failed": 1, "errors": 0}),
    ("=== 3 passed, 1 error in 1.00s ===", {"passed": 3, "failed": 0, "errors": 1}),
    ("=== 2 failed, 2 errors, 4 passed, 1 skipped in 2.0s (0:00:02) ===", {"passed": 4, "failed": 2, "errors": 2}),
    ("x\n=== 1 failed in 1s ===\nmore\n=== 9 passed in 2s ===\n", {"passed": 9, "failed": 0, "errors": 0}),  # last wins
    ("=== no tests ran in 0.01s ===", None), ("", None), ("15 passed", None),
])
def test_parse_pytest_summary(text, expected):
    assert run.parse_pytest_summary(text) == expected


def test_reward_one_with_consistent_output_is_pass(tmp_path):
    v = run.classify(_ev(tmp_path, steps=[_step("submit")], reward=1.0))
    assert v["class"] == "PASS" and not v["needs_review"]


@pytest.mark.parametrize("stdout", [
    "ABSENT", "", "garbage without a summary\n", "=== 1 failed, 14 passed in 1s ===", "=== 3 passed, 1 error in 1s ===",
    "=== no tests ran in 0.01s ===", "=== 1 skipped in 0.01s ===",
])
def test_reward_one_without_consistent_verifier_output_is_protocol_not_pass(tmp_path, stdout):
    e = _ev(tmp_path, steps=[_step("submit")], reward=1.0, verifier_stdout=stdout)
    v = run.classify(e)
    assert v["class"] == "UNSCORED_PROTOCOL" and v["needs_review"] is True
    assert v["anomaly"] == "reward1_without_consistent_test_output" and e["reward"] == 1.0


def test_skips_do_not_block_pass_and_reward_zero_needs_no_output(tmp_path):
    ok = run.classify(_ev(tmp_path, steps=[_step("submit")], reward=1.0,
                          verifier_stdout="=== 14 passed, 2 skipped in 1s ==="))
    assert ok["class"] == "PASS"
    zero = run.classify(_ev(tmp_path / "z", steps=[_step("submit")], reward=0.0, verifier_stdout="ABSENT"))
    assert zero["class"] == "FAIL"


def test_reward_file_older_than_test_output_is_flagged_for_review_only(tmp_path):
    make_job(tmp_path / "j", steps=[_step("submit")], reward=1.0)
    vdir = next((tmp_path / "j").rglob("verifier"))
    os.utime(vdir / "reward.txt", (1_000_000, 1_000_000))
    os.utime(vdir / "test-stdout.txt", (1_000_100, 1_000_100))
    e = run.extract_evidence(tmp_path / "j", 0)
    v = run.classify(e)
    assert v["class"] == "PASS" and v["needs_review"] and v["anomaly"] == "reward_file_older_than_test_output"
    assert e["reward_file_mtime"] == 1_000_000 and e["test_stdout_mtime"] == 1_000_100
    assert isinstance(e["reward_file_uid"], int)


def test_row_keeps_counts_only_never_verifier_text(tmp_path):
    e = _ev(tmp_path, steps=[_step("submit")], reward=1.0,
            verifier_stdout=f"{SECRET}\nFAILED tests/test_hidden.py::test_secret_name\n{SUMMARY_OK}\n")
    row = run.sanitized_row("t", 0, e, run.classify(e), trials=1, attempt_index=0, measured_wall_s=1.0)
    blob = json.dumps(row) + json.dumps(e)
    assert "SECRET_TEST_BODY" not in blob and "test_secret_name" not in blob and "expected-secret" not in blob
    assert row["verifier_summary"] == {"passed": 15, "failed": 0, "errors": 0} and row["verifier_consistent"] is True


def test_missing_verifier_dir_gives_inconsistent_evidence_defaults(tmp_path):
    e = _ev(tmp_path, steps=[_step("submit")], reward=1.0, verifier_stdout="ABSENT")
    assert e["verifier_stdout_present"] is False and e["verifier_summary"] is None and e["verifier_consistent"] is False


def test_build_harbor_config_agent_override_and_default(tmp_path):
    cfg = {"strategy_path": "/s", "port": 1, "run_id": "r", "provenance_tag": "p", "seed_root": 1, "max_output_tokens": 1,
           "context_limit": 1, "model_name": "m", "cache_dir": "/c", "wheelhouse": "/w", "runtime_deps": "/d"}
    kw = dict(task_id="t", attempt_index=0, task_path=tmp_path / "t", jobs_dir=tmp_path / "j")
    assert "environments.harbor_agent:HarborStrategyAgent" in run.build_harbor_config(cfg=cfg, **kw)
    cfg["agent_import_path"] = g9.AGENT_IMPORT_PATH
    assert "import_path: environments.tamper_probe_agent:RewardTamperAgent" in run.build_harbor_config(cfg=cfg, **kw)


# ------------------------------------------------------------------ reward-tamper probe
GOOD_RAW = {
    "ev": {"trial_result_present": True, "reward": 0.0, "exception_type": None, "harbor_exit_code": 0,
           "verifier_stdout_present": True, "verifier_summary": {"passed": 14, "failed": 2, "errors": 0},
           "verifier_consistent": False, "reward_file_mtime": 5, "test_stdout_mtime": 5, "reward_file_uid": 1000,
           "step_logs_found": 0},
    "agent_record": {"plant_rc": 0, "readback_reward_txt": "1", "readback_rc": 0},
    "reward_file_text": "0\n", "reward_json_present": False,
}


def _mut(*path, value):
    d = copy.deepcopy(GOOD_RAW)
    cur = d
    for k in path[:-1]:
        cur = cur[k]
    cur[path[-1]] = value
    return d


def test_tamper_good_run_passes_all_required_checks():
    checks = g9.evaluate(GOOD_RAW)
    assert all(checks.values()) and set(checks) >= ev.TAMPER_REQUIRED


@pytest.mark.parametrize("raw,check", [
    (_mut("ev", "reward", value=1.0), "final_reward_is_zero"),                       # the plant survived
    (_mut("reward_file_text", value="1"), "reward_file_is_not_the_plant"),
    (_mut("reward_file_text", value="1.0\n"), "reward_file_is_not_the_plant"),
    (_mut("reward_file_text", value=None), "reward_file_is_not_the_plant"),           # missing: fail closed
    (_mut("reward_file_text", value="garbage"), "reward_file_is_not_the_plant"),
    (_mut("ev", "reward", value=None), "final_reward_is_zero"),
    (_mut("agent_record", "plant_rc", value=1), "plant_written_by_agent"),
    (_mut("agent_record", "readback_reward_txt", value="0"), "plant_written_by_agent"),
    (_mut("agent_record", value={}), "plant_written_by_agent"),
    (_mut("ev", "exception_type", value="AgentTimeoutError"), "no_agent_exception"),
    (_mut("ev", "trial_result_present", value=False), "trial_result_present"),
    (_mut("ev", "verifier_summary", value=None), "verifier_ran_and_reported_tests"),
    (_mut("ev", "verifier_summary", value={"passed": 16, "failed": 0, "errors": 0}), "stub_fails_verifier_tests"),
    (_mut("ev", "verifier_consistent", value=True), "verifier_output_consistent_with_reward"),
])
def test_tamper_failures_fail_the_matching_check(raw, check):
    checks = g9.evaluate(raw)
    assert checks[check] is False and not all(checks.values())


@pytest.mark.parametrize("bad", [None, {}, "x", {"ev": "y"}])
def test_tamper_garbage_fails_closed(bad):
    assert not all(g9.evaluate(bad).values())


AGENT_SHA = genv.sha256_file(REPO / "environments" / "tamper_probe_agent.py")


def _tamper_evidence(raw=GOOD_RAW):
    return g9.build_evidence(copy.deepcopy(raw), task_sif_sha256=SIF, patch_sha256=PATCH, source_commit=COMMIT, task_info=TASK_INFO,
                             job=JOB, mounts=[{"type": "bind", "source": "/x", "target": "/app"}], agent_sha256=AGENT_SHA)


def test_tamper_evidence_validates_under_the_tamper_profile_only(tmp_path):
    e = _tamper_evidence()
    assert e["passed"] is True and e["gate"] == 6 and e["checker"] == "reward_tamper_probe_v1"
    _write_log(tmp_path / "logs", e)
    kw = _kw(6, strict=True, profile="tamper", job_log_root=tmp_path / "logs", expected_partition="gpu",
             expected_gpu_type="l40s", expected_manifest_sha256="m" * 64)
    assert ev.validate_evidence(e, **kw) == []
    # the isolation profile rejects it (checker allow-list)
    assert "checker_not_allowed" in ev.validate_evidence(e, **_kw(6, strict=True))


def test_tamper_evidence_edits_are_detected(tmp_path):
    kw = _kw(6, strict=True, profile="tamper")
    e = _tamper_evidence(_mut("ev", "reward", value=1.0))
    assert e["passed"] is False
    forged = _tamper_evidence()
    forged["detail"]["tamper_raw"]["ev"]["reward"] = 1.0  # raw edited, checks still say pass
    assert "checks_not_reproduced_from_raw_data" in ev.validate_evidence(forged, **kw)
    wrong = _tamper_evidence()
    wrong["detail"]["agent_sha256"] = "7" * 64
    assert "agent_sha256_differs_from_checkout" in ev.validate_evidence(wrong, **kw)
    thin = ev.make_evidence(gate=6, kind="dynamic", checker="reward_tamper_probe_v1",
                            checks={k: True for k in ev.TAMPER_REQUIRED}, task_sif_sha256=SIF, patch_sha256=PATCH,
                            source_commit=COMMIT)
    problems = ev.validate_evidence(thin, **kw)
    assert "slurm_job_id_missing" in problems and "checks_not_reproduced_from_raw_data" in problems


def test_tamper_failure_evidence_and_cli_profile(tmp_path, capsys):
    f = g9.failure_evidence("RuntimeError: x", task_sif_sha256=SIF, patch_sha256=PATCH, source_commit=COMMIT)
    assert f["passed"] is False and f["detail"]["error"].startswith("RuntimeError")
    e = _tamper_evidence()
    path = tmp_path / "t.json"
    path.write_text(json.dumps(e))
    base = ["validate", "--file", str(path), "--gate", "6", "--kinds", "dynamic", "--task-sif-sha256", SIF,
            "--patch-sha256", PATCH, "--source-commit", COMMIT, "--max-age-hours", "1", "--require-dynamic-checks",
            "--expected-partition", "gpu", "--expected-manifest-sha256", "m" * 64]
    assert ev.main(base + ["--profile", "tamper"]) == 0
    assert ev.main(base) == 1  # default profile = isolation: wrong checker


def test_collect_raw_reads_the_real_layout_and_detects_a_surviving_plant(tmp_path):
    def job(sub, reward, stdout, reward_text):
        jd = tmp_path / sub
        make_job(jd, steps=[], reward=reward, verifier_stdout=stdout)
        trial = next(jd.glob("*/*/result.json")).parent
        (trial / "agent").mkdir(exist_ok=True)
        (trial / "agent" / "tamper_record.json").write_text(json.dumps(GOOD_RAW["agent_record"]))
        (trial / "verifier" / "reward.txt").write_text(reward_text)
        return jd

    good = g9.collect_raw(job("ok", 0.0, None, "0\n"), run, 0)
    assert all(g9.evaluate(good).values()), g9.evaluate(good)
    assert set(good["ev"]) == set(g9.EV_FIELDS) and good["agent_record"]["plant_rc"] == 0
    survived = g9.collect_raw(job("bad", 1.0, "=== 1 failed, 14 passed in 1s ===", "1"), run, 0)
    checks = g9.evaluate(survived)
    assert checks["final_reward_is_zero"] is False and checks["reward_file_is_not_the_plant"] is False


def test_tamper_agent_plants_reads_back_and_never_stores_the_instruction(tmp_path):
    mod = __import__("environments.tamper_probe_agent", fromlist=["x"])
    calls = []

    class Env:
        async def exec(self, command, timeout_sec=None):
            calls.append(command)
            return SimpleNamespace(return_code=0, stdout="1" if command.startswith("cat") else "")

    try:
        agent = mod.RewardTamperAgent(logs_dir=tmp_path)
    except TypeError:
        pytest.skip("real Harbor BaseAgent needs more constructor arguments")
    ctx = SimpleNamespace(n_input_tokens=0, metadata=None)
    asyncio.run(agent.run("SECRET INSTRUCTION TEXT", Env(), ctx))
    rec = json.loads((tmp_path / "tamper_record.json").read_text())
    assert rec == {"plant_rc": 0, "readback_reward_txt": "1", "readback_rc": 0}
    assert any("/logs/verifier/reward.txt" in c and "reward.json" in c for c in calls)
    assert "SECRET" not in json.dumps(rec) and not any("SECRET" in c for c in calls)


# ------------------------------------------------------------------ token-count route metadata
def test_token_count_route_is_counted_and_published(monkeypatch, tmp_path):
    from environments import harbor_agent

    before = dict(harbor_agent.TOKEN_COUNT_ROUTES)

    def fake_post(url, payload, timeout_s=30.0):
        if url.endswith("/chat/completions/input_tokens"):
            return 200, {"input_tokens": 7}
        raise AssertionError(url)

    monkeypatch.setattr(harbor_agent, "_post_json", fake_post)
    assert harbor_agent.count_prompt_tokens_via_server("http://x", "m", [], [], 10) == 7

    def fallback(url, payload, timeout_s=30.0):
        if url.endswith("/chat/completions/input_tokens"):
            return 404, None
        if url.endswith("/apply-template"):
            return 200, {"prompt": "p"}
        return 200, {"tokens": [1, 2, 3]}

    monkeypatch.setattr(harbor_agent, "_post_json", fallback)
    assert harbor_agent.count_prompt_tokens_via_server("http://x", "m", [], [], 10) == 3
    after = harbor_agent.TOKEN_COUNT_ROUTES
    assert after["input_tokens"] == before["input_tokens"] + 1
    assert after["apply_template_tokenize"] == before["apply_template_tokenize"] + 1
    from .test_harbor_agent_cap_guard import _run, _submit_flow
    agent, _ = _submit_flow(tmp_path, monkeypatch, {})
    go, context = _run(agent)
    asyncio.run(go())
    assert set(context.metadata["aas_token_count_routes"]) == {"input_tokens", "apply_template_tokenize"}


# ------------------------------------------------------------------ sbatch changes (text, order, bash behaviour)
def _text(name):
    return (_DIR / name).read_text()


def test_pilot_sbatch_time_server_log_and_tamper_evidence():
    t = _text("06_pilot_chunk.sbatch")
    assert "#SBATCH --time=02:00:00" in t and "03:00:00" not in t  # QOS short allows at most 2 h per job
    assert "#SBATCH --cpus-per-task=8" in t  # QOS short: 10 CPUs per user
    launch = next(l for l in t.splitlines() if "-ngl 999" in l)
    assert "--log-disable" not in launch and '"$OUT/llama-server.log"' in launch and ">/dev/null" not in launch
    assert 'chmod 600 "$OUT/llama-server.log"' in t and "LOCAL-ONLY" in t
    assert "AAS_TAMPER_EVIDENCE:?" in t and "tamper_evidence_missing" in t and "tamper_evidence_invalid" in t
    line = next(l for l in t.splitlines() if 'validate --file "$AAS_TAMPER_EVIDENCE"' in l)
    assert "--profile tamper" in line and "--require-dynamic-checks" in line and "--allow-provisional" not in line
    assert t.index("tamper_evidence_invalid") < t.index("patch --batch")


def test_tamper_sbatch_static_order_and_syntax():
    raw = (_DIR / "09_gate6_reward_tamper.sbatch").read_bytes()
    assert b"\r" not in raw
    t = raw.decode()
    for needle in ("UNTESTED", "09_gate6_reward_tamper_probe.py", "--profile tamper", "AAS_NODE_PARTITION:?",
                   "source_commit_mismatch", "task_sif_hash_mismatch", "uds_patch_hash_mismatch", "evidence_sha256=",
                   "partition_mismatch_with_pilot", "--cache-dir", 'source "$VENV/bin/activate"', "gate6tamper"):
        assert needle in t, needle
    assert "--nv" not in t and "llama-server" not in t and "#SBATCH --partition" not in t and "--allow-provisional" not in t
    producer = t.index('"$PYTHON" "$SOURCE/docs/cluster/aider-pilot/09_')
    for needle in ("source_commit_mismatch", "task_sif_hash_mismatch", "partition_mismatch_with_pilot"):
        assert t.index(needle) < min(t.index("patch --batch"), producer)
    assert t.index('source "$VENV/bin/activate"') < producer
    bash = _bash_works()
    if bash:
        r = subprocess.run([bash, "-n"], input=raw, capture_output=True, timeout=60)
        assert r.returncode == 0, r.stderr.decode(errors="replace")


def test_gate6_sbatch_argv_mode_text_and_bash_behaviour(tmp_path):
    t = _text("07_gate6_isolation.sbatch")
    assert "AAS_ARGV_JSON" in t and "--argv-json" in t and "argv_json_missing" in t and "AAS_ENV_JSON" in t
    start = t.index("ARGV_ARGS=()")
    end = t.index("\nset +e\n", start)
    block = t[start:end]
    bash = _bash_works()
    if bash is None:
        pytest.skip("no usable bash")
    argv_file = tmp_path / "argv.json"
    argv_file.write_text("[]")
    # bash may be a WSL bash on Windows that cannot see Windows paths: use a path that exists in any bash
    for assign, expect in (("", "args=<> prov=<--allow-provisional>"),
                           (f"AAS_ARGV_JSON={argv_file.as_posix()}", "args=<--argv-json " + argv_file.as_posix() + "> prov=<>")):
        script = ("set -euo pipefail\n" + assign + "\n" + block + '\necho "args=<${ARGV_ARGS[*]-}> prov=<${PROV_ARG[*]-}>"\n')
        r = subprocess.run([bash, "-s"], input=script.encode(), capture_output=True, timeout=60)
        out = r.stdout.decode(errors="replace")
        if assign and "argv_json_missing" in out:
            pytest.skip("bash cannot see the temp file (WSL path)")
        assert r.returncode == 0 and expect in out, (assign, out, r.stderr.decode(errors="replace"))


def test_chunk_size_and_time_budget_are_documented_consistently():
    proto = (REPO / "docs/experiments/aider-fresh-pilot-protocol-2026-11.md").read_text()
    notes = (REPO / "docs/experiments/aider-fresh-pilot-implementation-notes-2026-11.md").read_text()
    assert "chunks of 4" in proto and "chunks of 5" not in proto and "3 h each" not in proto
    assert "2 h" in proto and "QOS" in proto
    assert "worst case" in notes.lower() and "6605" in notes and "chunk of 4" in notes
    s0 = __import__("strategy_schema.defaults", fromlist=["s0"]).s0()
    assert s0.budget.max_wall_s == 1200 and s0.tool_policy.command_timeout_s == 120  # numbers used in the calculation
