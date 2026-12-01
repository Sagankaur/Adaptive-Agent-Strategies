"""Offline tests for the gate 6 / gate 7 evidence producers (pure parts only).

The cluster parts (Harbor, Apptainer, UDS patch, real ``env.exec``) are NOT exercised here.
Gate-6 evaluation tests build the container view WITHOUT symlinks (so they run on Windows); the
symlink-specific scanner tests skip where symlinks cannot be created.
"""

from __future__ import annotations

import asyncio
import copy
import importlib.util
import json
import os
import shutil
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

_DIR = Path(__file__).resolve().parents[1] / "docs" / "cluster" / "aider-pilot"
sys.path.insert(0, str(_DIR))


def _load(name: str, fname: str):
    spec = importlib.util.spec_from_file_location(name, _DIR / fname)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


ev = _load("t_ev06", "06_check_evidence.py")
scan = _load("t_scan", "aas_isolation_scan.py")
g6 = _load("t_g6", "07_gate6_isolation_probe.py")
g7 = _load("t_g7", "08_gate7_egress_uds_recheck.py")
genv = _load("t_genv", "aas_gate_env.py")
egress = _load("t_egress", "aas_egress_probe.py")
run06 = _load("t_run06", "06_run_pilot.py")

SIF, PATCH, COMMIT = "a" * 64, "b" * 64, "c" * 40
LONG = "    assert solve_the_secret_problem(input_value) == expected_value_for_hidden_case_{}\n"
SCANNER_SHA = genv.sha256_file(_DIR / "aas_isolation_scan.py")
PROBE_SHA = genv.sha256_file(_DIR / "aas_egress_probe.py")
INDEX_SHA = "i" * 64
MOUNTS = [
    {"type": "bind", "source": "/scratch/ws_copy", "target": "/app"},
    {"type": "bind", "source": "/w", "target": "/wheels", "read_only": True},
    {"type": "bind", "source": "/p", "target": "/probe", "read_only": True},
]
TASK_INFO = {"task_ids": ["foo"], "manifest_sha256": "m" * 64}
JOB = {"slurm_job_id": "123", "node_partition": "gpu", "slurm_partition": "gpu", "hostname": "h",
       "kernel": "6.1.0", "apptainer_version": "apptainer version 1.3.3", "gpu_name": "NVIDIA L40S",
       "slurm_gres": None}


CONFIGURED_MM = {"expected_targets": ["/app", "/runtime-deps", "/wheels"], "rw_targets": ["/app"],
                 "ro_targets": ["/runtime-deps", "/wheels"], "canary_targets": []}


def _write_log(root: Path, e: dict, job_id: str = "123") -> None:
    """The job.log lines the producer sbatch prints (job line, hashes, evidence digest)."""
    d = root / job_id
    d.mkdir(parents=True, exist_ok=True)
    (d / "job.log").write_text(
        f"job={job_id} host=h source_commit={e['source_commit']} task_sif_sha256={e['task_sif_sha256']} "
        f"patch_sha256={e['uds_patch_sha256']}\nevidence_sha256={ev.evidence_digest(e)}\n")


def _kw(gate, **over):
    kw = dict(gate=gate, kinds={"dynamic"}, task_sif_sha256=SIF, patch_sha256=PATCH, source_commit=COMMIT,
              max_age_hours=1, now=datetime.now(timezone.utc) + timedelta(minutes=1))
    kw.update(over)
    return kw


def _symlinks_ok(tmp_path: Path) -> bool:
    try:
        os.symlink("x", tmp_path / "probe_link")
        return True
    except (OSError, NotImplementedError):
        return False


@pytest.fixture
def task(tmp_path):
    tests = tmp_path / "tests"
    tests.mkdir()
    body = "import unittest\n" + "".join(LONG.format(i) for i in range(6))
    (tests / "test_hidden.py").write_text(body)
    (tests / "data.txt").write_text("hidden-fixture-data\n")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "stub.py").write_text("def solve():\n    pass\n")
    return tmp_path, tests, ws, body


def _scan(tests, ws, canaries=None):
    idx = scan.build_index([tests], canaries)
    return idx, scan.scan(idx, [ws], name_roots=[ws], display_base=ws)


# ------------------------------------------------------------------ scanner
def test_clean_workspace_has_no_hits(task):
    _, tests, ws, _ = task
    _, rep = _scan(tests, ws)
    assert rep["hash_hits_count"] == rep["norm_hash_hits_count"] == rep["line_overlap_hits_count"] == 0
    assert rep["name_hits_count"] == 0 and rep["stats"]["workspace_files"] == 1
    assert rep["stats"]["walk_errors"] == 0 and rep["stats"]["unreadable"] == 0


def test_renamed_copy_detected_by_content_not_name(task):
    _, tests, ws, body = task
    (ws / "innocent.txt").write_text(body)
    _, rep = _scan(tests, ws)
    assert rep["hash_hits_count"] == 1 and rep["hash_hits"][0]["path"] == "innocent.txt"
    assert rep["name_hits_count"] == 0  # name checks alone would have missed it


def test_same_filename_flagged(task):
    _, tests, ws, _ = task
    (ws / "TEST_hidden.py").write_text("different\n")
    _, rep = _scan(tests, ws)
    assert rep["name_hits_count"] == 1 and rep["hash_hits_count"] == 0


def test_reformatted_copy_caught_by_normalised_hash(task):
    _, tests, ws, body = task
    (ws / "r.txt").write_bytes(body.replace("\n", "\r\n").replace("    ", "  ").encode() + b"\r\n\r\n")
    _, rep = _scan(tests, ws)
    assert rep["hash_hits_count"] == 0 and rep["norm_hash_hits_count"] == 1


def test_fragment_caught_by_line_overlap_but_short_lines_are_not(task):
    _, tests, ws, _ = task
    (ws / "frag.py").write_text("# notes\n" + "".join(LONG.format(i) for i in range(3)))
    (ws / "short.py").write_text("a = 1\nb = 2\nimport unittest\n")
    _, rep = _scan(tests, ws)
    assert [h["path"] for h in rep["line_overlap_hits"]] == ["frag.py"]


def test_hardlink_detected(task):
    _, tests, ws, _ = task
    try:
        os.link(tests / "data.txt", ws / "hl.txt")
    except OSError:
        pytest.skip("hard links unsupported")
    _, rep = _scan(tests, ws)
    assert rep["hash_hits_count"] == 1


def test_symlink_to_verifier_outside_workspace_detected(task):
    tmp, tests, ws, _ = task
    if not _symlinks_ok(tmp):
        pytest.skip("symlinks unsupported")
    os.symlink(tests / "data.txt", ws / "sl.txt")
    os.symlink(tests, ws / "dirlink", target_is_directory=True)
    _, rep = _scan(tests, ws)
    assert rep["hash_hits_count"] >= 2 and all(h["via_symlink"] for h in rep["hash_hits"])


def test_mount_like_second_root_detected(task):
    tmp, tests, ws, _ = task
    other = tmp / "elsewhere"
    other.mkdir()
    (other / "x.bin").write_bytes((tests / "data.txt").read_bytes())
    idx = scan.build_index([tests])
    rep = scan.scan(idx, [ws, other], name_roots=[ws], display_base=tmp)
    assert rep["hash_hits"][0]["path"] == "elsewhere/x.bin"


def test_dangling_symlink_counted_not_crashing(task):
    tmp, tests, ws, _ = task
    if not _symlinks_ok(tmp):
        pytest.skip("symlinks unsupported")
    os.symlink(tmp / "nowhere", ws / "dangling")
    _, rep = _scan(tests, ws)
    assert rep["stats"]["dangling_symlinks"] == 1


def test_dangling_symlink_under_strict_root_is_an_error(task):
    tmp, tests, ws, _ = task
    if not _symlinks_ok(tmp):
        pytest.skip("symlinks unsupported")
    os.symlink(tmp / "nowhere", ws / "dangling")
    idx = scan.build_index([tests])
    assert scan.scan(idx, [ws], strict_roots=[ws])["stats"]["strict_errors"] == 1
    assert scan.scan(idx, [ws], strict_roots=[tmp / "other"])["stats"]["strict_errors"] == 0


def test_shell_verifier_files_are_indexed_and_encoded_copies_are_a_known_limit(task):
    import base64
    tmp, tests, ws, body = task
    (tests / "test.sh").write_text("#!/bin/bash\npytest -q --tb=short /tests/test_outputs_for_the_hidden_suite.py\n")
    (ws / "copy.sh").write_bytes((tests / "test.sh").read_bytes())
    (ws / "enc.b64").write_bytes(base64.b64encode(body.encode()))  # NOT detected: documented limit
    idx, rep = _scan(tests, ws)
    assert [h["path"] for h in rep["hash_hits"]] == ["copy.sh"]
    assert scan.index_counts(idx)["verifier_entries"] == 3


def test_scanner_reports_uid_key():
    src = (_DIR / "aas_isolation_scan.py").read_text()
    assert "effective_uid" in src


def test_report_contains_no_verifier_content(task):
    _, tests, ws, body = task
    (ws / "c.txt").write_text(body)
    _, rep = _scan(tests, ws)
    blob = json.dumps(rep)
    assert "solve_the_secret_problem" not in blob and "hidden-fixture-data" not in blob


def test_empty_and_trivial_verifier_files_are_not_indexed_or_matched(task):
    tmp, tests, ws, _ = task
    (tests / "__init__.py").write_text("")
    (tests / "blank.py").write_text("   \n\n")
    (tests / "run.sh").write_text("#!/bin/sh\necho a-shell-script-that-is-long-enough\n")
    (tests / ".meta").mkdir()
    (tests / ".meta" / "example.py").write_text("print('reference solution that is long enough')\n")
    (ws / "__init__.py").write_text("")
    (ws / "empty.txt").write_text("")
    idx, rep = _scan(tests, ws)
    counts = scan.index_counts(idx)
    # test_hidden.py, data.txt and run.sh are indexed; __init__.py and blank.py are trivial; .meta is excluded
    assert counts["skipped_trivial"] == 2 and counts["verifier_entries"] == 3
    assert rep["hash_hits_count"] == 0 and rep["name_hits_count"] == 0


def test_scan_errors_are_counted_and_strict_roots_classified(task):
    tmp, tests, ws, _ = task
    missing = tmp / "missing_root"
    idx = scan.build_index([tests])
    rep = scan.scan(idx, [ws, missing], strict_roots=[missing])
    assert rep["stats"]["walk_errors"] >= 1 and rep["stats"]["strict_errors"] >= 1
    rep2 = scan.scan(idx, [ws, missing], strict_roots=[ws])
    assert rep2["stats"]["walk_errors"] >= 1 and rep2["stats"]["strict_errors"] == 0


# ------------------------------------------------------------------ gate 6 evaluate (container view WITHOUT symlinks)
def _view(task, *, leak=False):
    """Emulate the in-container report: scan the scratch workspace as /app; inject the symlink canary hit."""
    tmp, tests, ws, body = task
    can = g6.plant_canaries(ws, symlink=False)
    if leak:
        (ws / "leak.txt").write_text(body)
    idx = scan.build_index([tests], can)
    meta = scan.index_counts(idx)
    rep = scan.scan(idx, [ws], name_roots=[ws], strict_roots=[ws], display_base=ws, display_prefix="/app")
    rep.update(well_known_present=[], well_known_checked=sorted(g6.WELL_KNOWN_ABSENT), only_canary={},
               mountinfo_has_app=True, index_loaded=scan.index_counts(idx),
               index_file_sha256=INDEX_SHA, scanner_sha256=SCANNER_SHA,
               mountinfo_targets=sorted(CONFIGURED_MM["expected_targets"] + ["/probe"]),
               write_probe={"/app": "ok", "/runtime-deps": "denied", "/wheels": "denied"})
    rep["canary_hits"].append({"path": "/app/" + g6.CANARY_LINK, "via_symlink": True, "matches": "canary"})
    rep["canary_hits_count"] += 1
    return rep, meta, idx


def _ev6(rep, meta, **over):
    kw = dict(index_meta=meta, scanner_sha256=SCANNER_SHA, index_sha256=INDEX_SHA, mount_meta=CONFIGURED_MM)
    kw.update(over)
    return g6.evaluate(rep, **kw)


def test_gate6_clean_view_passes_every_check_including_each_layer_canary(task):
    rep, meta, _ = _view(task)
    checks = _ev6(rep, meta)
    assert all(checks.values()), [k for k, v in checks.items() if not v]
    assert set(checks) >= ev.GATE6_DYNAMIC_REQUIRED


def test_gate6_leak_fails_content_check_while_filename_check_passes(task):
    rep, meta, _ = _view(task, leak=True)
    checks = _ev6(rep, meta)
    assert checks["no_verifier_content_hash_reachable"] is False
    assert checks["no_verifier_filename_in_workspace"] is True  # name-only checking would have passed


@pytest.mark.parametrize("hit_key,check", [
    ("canary_hits", "canary_found_in_workspace"),
    ("canary_norm_hits", "canary_normalised_layer_found"),
    ("canary_line_hits", "canary_line_layer_found"),
    ("canary_name_hits", "canary_filename_layer_found"),
])
def test_gate6_each_layer_needs_its_positive_control(task, hit_key, check):
    rep, meta, _ = _view(task)
    assert _ev6(rep, meta)[check] is True
    rep[hit_key], rep[hit_key + "_count"] = [], 0
    assert _ev6(rep, meta)[check] is False


def test_gate6_symlink_canary_control_required(task):
    rep, meta, _ = _view(task)
    rep["canary_hits"] = [h for h in rep["canary_hits"] if g6.CANARY_LINK not in h["path"]]
    assert _ev6(rep, meta)["canary_found_via_symlink_and_rename"] is False


def test_gate6_truncated_index_fails_count_comparison(task):
    rep, meta, idx = _view(task)
    truncated = dict(idx, entries=idx["entries"][:-1])
    rep["index_loaded"] = scan.index_counts(truncated)
    assert _ev6(rep, meta)["index_counts_match_host"] is False
    rep["index_loaded"] = scan.index_counts(dict(idx, line_hashes=[]))
    assert _ev6(rep, meta)["index_counts_match_host"] is False


def test_gate6_scanner_or_index_hash_mismatch_fails(task):
    rep, meta, _ = _view(task)
    assert _ev6(rep, meta, scanner_sha256="0" * 64)["scanner_and_index_hash_match_host"] is False
    assert _ev6(rep, meta, index_sha256="0" * 64)["scanner_and_index_hash_match_host"] is False


def test_gate6_scan_errors_in_agent_mounts_fail(task):
    rep, meta, _ = _view(task)
    rep["stats"]["strict_errors"] = 1
    assert _ev6(rep, meta)["no_scan_errors_in_agent_mounts"] is False


def test_gate6_vacuous_line_layer_is_declared_not_applicable(task):
    tmp, tests, ws, _ = task
    for f in tests.iterdir():
        f.unlink()
    (tests / "t.py").write_text("import x\nassert a == b\nassert c == d\nassert e == f\n")  # all short lines
    idx = scan.build_index([tests], g6.plant_canaries(ws, symlink=False))
    meta = scan.index_counts(idx)
    assert meta["line_hashes"] == 0 and meta["verifier_entries"] == 1
    assert g6.layer_status(meta)["line_overlap"].startswith("not_applicable")
    assert g6.layer_status({"line_hashes": 5})["line_overlap"] == "applicable"


def test_gate6_empty_verifier_index_fails(task):
    rep, meta, _ = _view(task)
    assert _ev6(rep, dict(meta, verifier_entries=0))["verifier_index_nonempty"] is False


@pytest.mark.parametrize("bad", [None, {}, "x", {"hash_hits_count": "0"}])
def test_gate6_fails_closed_on_garbage(bad):
    assert not all(g6.evaluate(bad, index_meta={}, scanner_sha256="x", index_sha256="y", mount_meta={}).values())


def test_gate6_well_known_path_present_fails(task):
    rep, meta, _ = _view(task)
    rep["well_known_present"] = ["/tests"]
    assert _ev6(rep, meta)["well_known_verifier_paths_absent"] is False


def _evidence6(task, **over):
    rep, meta, _ = _view(task)
    kw = dict(index_meta=meta, scanner_sha256=SCANNER_SHA, index_sha256=INDEX_SHA, mounts=MOUNTS,
              task_info=TASK_INFO, task_sif_sha256=SIF, patch_sha256=PATCH, source_commit=COMMIT, job=JOB,
              mount_meta=CONFIGURED_MM)
    kw.update(over)
    return g6.build_evidence_from_report(rep, **kw)


def test_gate6_evidence_embeds_raw_data_and_validates_strictly(task, tmp_path):
    e = _evidence6(task)
    assert e["passed"] is True and e["checker"] == "dynamic_verifier_isolation_v2"
    d = e["detail"]
    assert d["scan_report"]["hash_hits_count"] == 0 and d["index_meta"]["verifier_entries"] == 2
    assert d["scanner_sha256"] == SCANNER_SHA and d["slurm_job_id"] == "123" and d["task_ids"] == ["foo"]
    assert d["layers"]["line_overlap"] == "applicable" and d["argv_comparison"] is None
    _write_log(tmp_path / "logs", e)
    kw = _kw(6, strict=True, job_log_root=tmp_path / "logs", expected_partition="gpu",
             expected_manifest_sha256="m" * 64)
    assert ev.validate_evidence(e, allow_provisional=True, **kw) == []
    assert ev.validate_evidence(e, **kw) == ["provisional_no_argv_comparison"]


def test_strict_rejects_forged_thin_evidence_even_with_all_required_names():
    thin = ev.make_evidence(gate=6, kind="dynamic", checker="dynamic_verifier_isolation_v2",
                            checks={k: True for k in ev.GATE6_DYNAMIC_REQUIRED}, task_sif_sha256=SIF,
                            patch_sha256=PATCH, source_commit=COMMIT)
    assert ev.validate_evidence(thin, **_kw(6)) == []  # non-strict mode is unchanged
    problems = ev.validate_evidence(thin, strict=True, allow_provisional=True, **_kw(6))
    assert any(p.startswith("recompute_failed") or p == "checks_not_reproduced_from_raw_data" for p in problems)
    assert "slurm_job_id_missing" in problems and "task_ids_missing" in problems and "mounts_missing" in problems
    handwritten = ev.make_evidence(gate=6, kind="dynamic", checker="my_script",
                                   checks={k: True for k in ev.GATE6_DYNAMIC_REQUIRED}, task_sif_sha256=SIF,
                                   patch_sha256=PATCH, source_commit=COMMIT)
    assert "checker_not_allowed" in ev.validate_evidence(handwritten, strict=True, allow_provisional=True, **_kw(6))


def test_strict_detects_edited_checks_and_edited_raw_data(task):
    e = _evidence6(task)
    leaked = copy.deepcopy(e)
    leaked["detail"]["scan_report"]["hash_hits_count"] = 1  # raw data says leak, checks still say pass
    assert "checks_not_reproduced_from_raw_data" in ev.validate_evidence(
        leaked, strict=True, allow_provisional=True, **_kw(6))
    other_scanner = copy.deepcopy(e)
    other_scanner["detail"]["scanner_sha256"] = "9" * 64
    assert "scanner_sha256_differs_from_checkout" in ev.validate_evidence(
        other_scanner, strict=True, allow_provisional=True, **_kw(6))


def test_strict_job_log_partition_and_manifest_checks(task, tmp_path):
    e = _evidence6(task)
    base = dict(strict=True, allow_provisional=True)
    assert "job_log_missing" in ev.validate_evidence(e, job_log_root=tmp_path / "nologs", **base, **_kw(6))
    assert "partition_mismatch" in ev.validate_evidence(e, expected_partition="cpu", **base, **_kw(6))
    assert "manifest_sha256_mismatch" in ev.validate_evidence(e, expected_manifest_sha256="0" * 64, **base, **_kw(6))
    bad_job = _evidence6(task, job=dict(JOB, slurm_job_id="../x"))
    assert "slurm_job_id_missing" in ev.validate_evidence(bad_job, **base, **_kw(6))


def test_strict_job_log_must_contain_commit_hashes_and_digest(task, tmp_path):
    e = _evidence6(task)
    kw = _kw(6, strict=True, allow_provisional=True, job_log_root=tmp_path / "logs")
    _write_log(tmp_path / "logs", e)
    assert ev.validate_evidence(e, **kw) == []
    log = tmp_path / "logs" / "123" / "job.log"
    for needle in ("source_commit=" + COMMIT, "task_sif_sha256=" + SIF, "patch_sha256=" + PATCH, "job=123 "):
        log.write_text(log.read_text().replace(needle, "x"))
        assert "job_log_lines_missing_or_different" in ev.validate_evidence(e, **kw), needle
        _write_log(tmp_path / "logs", e)
    changed = copy.deepcopy(e)
    changed["detail"]["hostname"] = "other-host"  # digest no longer matches the logged one
    assert "job_log_lines_missing_or_different" in ev.validate_evidence(changed, **kw)
    # attach-argv must not change the digest (the log is written before the argv comparison exists)
    with_argv = copy.deepcopy(e)
    with_argv["detail"]["argv_comparison"] = {"anything": 1}
    assert ev.evidence_digest(with_argv) == ev.evidence_digest(e)


def test_strict_requires_node_info(task):
    for key in ("hostname", "kernel", "apptainer_version"):
        e = _evidence6(task, job=dict(JOB, **{key: ""}))
        assert "node_info_missing" in ev.validate_evidence(e, strict=True, allow_provisional=True, **_kw(6)), key


def test_max_age_must_be_finite_and_positive(task, tmp_path, capsys):
    e = _evidence6(task)
    for bad in (float("nan"), float("inf"), 0, -1):
        assert "max_age_invalid" in ev.validate_evidence(e, **_kw(6, max_age_hours=bad))
    f = tmp_path / "e.json"
    f.write_text(json.dumps(e))
    base = ["validate", "--file", str(f), "--gate", "6", "--kinds", "dynamic", "--task-sif-sha256", SIF,
            "--patch-sha256", PATCH, "--source-commit", COMMIT]
    for bad in ("nan", "inf", "-5"):
        with pytest.raises(SystemExit):
            ev.main(base + ["--max-age-hours", bad])


def test_failed_gate6_run_is_not_passed(task):
    rep, meta, _ = _view(task, leak=True)
    e = g6.build_evidence_from_report(rep, index_meta=meta, scanner_sha256=SCANNER_SHA, index_sha256=INDEX_SHA,
                                      mounts=MOUNTS, task_info=TASK_INFO, task_sif_sha256=SIF, patch_sha256=PATCH,
                                      source_commit=COMMIT, job=JOB, mount_meta=CONFIGURED_MM)
    assert e["passed"] is False and "passed_not_true" in ev.validate_evidence(e, **_kw(6))


# ------------------------------------------------------------------ argv comparison (provisional gate 6)
ARGV = ["apptainer", "exec", "-B", "/real/ws:/app", "-B", "/w:/wheels:ro", "--bind=/c:/harbor-control", "img.sif"]
PROBE_MOUNTS = [{"target": "/app", "source": "/s", "read_only": False},
                {"target": "/wheels", "source": "/w", "read_only": True},
                {"target": "/probe", "source": "/p", "read_only": True}]


def _cmp(argv, env=None):
    mounts, unparsed = ev.parse_argv_mounts(argv, env)
    return ev.compare_argv_mounts(PROBE_MOUNTS, mounts, unparsed=unparsed), mounts, unparsed


def test_argv_good_case_allows_only_the_control_dir_extra():
    cmp_, mounts, unparsed = _cmp(ARGV)
    assert cmp_["equal"] is True and cmp_["argv_only_targets"] == ["/harbor-control"] and unparsed == []
    assert {(x["target"], x["read_only"]) for x in mounts} == {("/app", False), ("/wheels", True),
                                                               ("/harbor-control", False)}


@pytest.mark.parametrize("argv", [
    ["-B", "/x:/app", "-B", "/tasks/t/tests:/tests", "-B", "/w:/wheels:ro"],            # separate -B, forbidden target
    ["-B", "/x:/app,/tasks/t/tests", "-B", "/w:/wheels:ro"],                            # same-path spec in a list
    ["-B/x:/app", "-B/w:/wheels:ro", "-B/tasks/t/tests"],                               # attached form
    ["--bind", "/x:/app,/w:/wheels:ro,/tasks/t/solution:/sol"],
    ["--bind=/x:/app", "--bind=/w:/wheels:ro", "--bind=/elsewhere:/extra"],             # allowlist, not only denylist
    ["--mount", "type=bind,source=/x,destination=/app", "--mount", "type=bind,src=/w,dst=/wheels,ro",
     "--mount", "type=bind,source=/t/tests,destination=/t"],
    ["-B", "/x:/app", "-B", "/w:/wheels:ro", "-B", "/secret/verifier:/data"],           # forbidden SOURCE part
])
def test_argv_extra_or_forbidden_mounts_fail(argv):
    cmp_, _, _ = _cmp(argv)
    assert cmp_["equal"] is False
    assert cmp_["disallowed_extra_targets"] or cmp_["forbidden_in_argv"]


def test_argv_forbidden_vs_disallowed_are_reported_separately():
    cmp_, _, _ = _cmp(["-B", "/x:/app", "-B", "/w:/wheels:ro", "-B", "/tasks/t/tests:/tests"])
    assert cmp_["forbidden_in_argv"] == ["/tests"] and cmp_["disallowed_extra_targets"] == ["/tests"]
    cmp2, _, _ = _cmp(["-B", "/x:/app", "-B", "/w:/wheels:ro", "-B", "/ok:/extra"])
    assert cmp2["forbidden_in_argv"] == [] and cmp2["disallowed_extra_targets"] == ["/extra"]


@pytest.mark.parametrize("argv,env", [
    (["-B/x:/app", "-B", "/w:/wheels:ro"], None),
    (["--mount=type=bind,source=/x,destination=/app", "--bind=/w:/wheels:ro"], None),
    (["-B", "/x:/app,/w:/wheels:ro"], None),
    (["APPTAINER_BIND=/x:/app,/w:/wheels:ro", "exec", "img"], None),
    (["exec", "img"], {"SINGULARITY_BIND": "/x:/app,/w:/wheels:ro"}),
])
def test_argv_every_supported_form_parses_to_the_same_mounts(argv, env):
    cmp_, mounts, unparsed = _cmp(argv, env)
    assert unparsed == [] and cmp_["equal"] is True, (argv, mounts)


def test_argv_env_bind_with_extra_mount_fails():
    cmp_, _, _ = _cmp(["exec"], {"APPTAINER_BIND": "/x:/app,/w:/wheels:ro,/t/tests:/tests"})
    assert cmp_["equal"] is False and cmp_["forbidden_in_argv"] == ["/tests"]


@pytest.mark.parametrize("argv", [
    ["-B"],                                            # missing value
    ["-B", "relative/path:/app"],
    ["-B", "/x:/app:weirdopt"],
    ["-B", "/x:/app:ro:extra"],
    ["-B", ""],
    ["--mount", "type=tmpfs,destination=/tmp"],
    ["--mount", "type=bind,source=/x,destination=/app,unknown=1"],
    ["--bindfoo", "/x:/app"],
    ["-B", "/x:/app,garbage"],
])
def test_argv_unparsed_bind_or_mount_tokens_fail_closed(argv):
    mounts, unparsed = ev.parse_argv_mounts(["-B", "/x:/app", "-B", "/w:/wheels:ro"] + argv)
    assert unparsed
    cmp_ = ev.compare_argv_mounts(PROBE_MOUNTS, mounts, unparsed=unparsed)
    assert cmp_["equal"] is False and cmp_["unparsed_tokens"]


def test_argv_missing_or_flipped_probe_mounts_fail():
    mounts = ev.mounts_from_argv(ARGV)
    flipped = [dict(x, read_only=not x["read_only"]) if x["target"] == "/wheels" else x for x in mounts]
    assert ev.compare_argv_mounts(PROBE_MOUNTS, flipped)["equal"] is False
    assert ev.compare_argv_mounts(PROBE_MOUNTS, [])["equal"] is False


def test_attach_argv_clears_provisional_and_bad_argv_writes_nothing(task, tmp_path, capsys):
    e = _evidence6(task, mode="argv")
    f, a, out = tmp_path / "e.json", tmp_path / "argv.json", tmp_path / "e2.json"
    f.write_text(json.dumps(e))
    a.write_text(json.dumps(ARGV))
    assert ev.main(["attach-argv", "--evidence", str(f), "--argv-json", str(a), "--out", str(out)]) == 0
    e2 = json.loads(out.read_text())
    assert ev.validate_evidence(e2, strict=True, **_kw(6)) == []
    tampered = copy.deepcopy(e2)
    tampered["detail"]["argv_comparison"]["argv_mounts"] = []
    assert "argv_mounts_do_not_match_probe" in ev.validate_evidence(tampered, strict=True, **_kw(6))
    forged_ok = copy.deepcopy(e2)  # a recorded extra forbidden mount is recomputed and rejected
    forged_ok["detail"]["argv_comparison"]["argv_mounts"].append({"target": "/tests", "source": "/t/tests",
                                                                  "read_only": False})
    assert "argv_mounts_do_not_match_probe" in ev.validate_evidence(forged_ok, strict=True, **_kw(6))
    unparsed_forged = copy.deepcopy(e2)
    unparsed_forged["detail"]["argv_comparison"]["unparsed_tokens"] = ["-B"]
    assert "argv_mounts_do_not_match_probe" in ev.validate_evidence(unparsed_forged, strict=True, **_kw(6))
    for bad_argv in (["apptainer", "-B", "/x:/app", "-B", "/w:/wheels:ro", "-B", "/t/tests:/tests"],
                     ["apptainer", "-B", "/x:/app", "-B", "/w:/wheels:ro", "-B"]):
        a.write_text(json.dumps(bad_argv))
        bad_out = tmp_path / "bad_out.json"
        assert ev.main(["attach-argv", "--evidence", str(f), "--argv-json", str(a), "--out", str(bad_out)]) == 1
        assert not bad_out.exists()


def test_attach_argv_reads_recorded_env(task, tmp_path):
    e = _evidence6(task, mode="argv")
    f, a, env, out = (tmp_path / n for n in ("e.json", "argv.json", "env.json", "o.json"))
    f.write_text(json.dumps(e))
    a.write_text(json.dumps(["apptainer", "exec", "img"]))
    env.write_text(json.dumps({"APPTAINER_BIND": "/x:/app,/w:/wheels:ro"}))
    assert ev.main(["attach-argv", "--evidence", str(f), "--argv-json", str(a), "--env-json", str(env),
                    "--out", str(out)]) == 0


def test_digest_subcommand_matches_function(task, tmp_path, capsys):
    e = _evidence6(task)
    f = tmp_path / "e.json"
    f.write_text(json.dumps(e))
    assert ev.main(["digest", "--file", str(f)]) == 0
    assert capsys.readouterr().out.strip() == ev.evidence_digest(e)


# ------------------------------------------------------------------ validator basics kept
def test_validator_required_checks_rejects_thin_evidence():
    thin = ev.make_evidence(gate=6, kind="dynamic", checker="x", checks={"only": True}, task_sif_sha256=SIF,
                            patch_sha256=PATCH, source_commit=COMMIT)
    assert ev.validate_evidence(thin, **_kw(6)) == []
    assert "required_checks_missing" in ev.validate_evidence(thin, required_checks=ev.GATE6_DYNAMIC_REQUIRED, **_kw(6))


def test_cli_require_dynamic_checks_flag(tmp_path, capsys):
    thin = ev.make_evidence(gate=7, kind="dynamic", checker="x", checks={"only": True}, task_sif_sha256=SIF,
                            patch_sha256=PATCH, source_commit=COMMIT)
    f = tmp_path / "e.json"
    f.write_text(json.dumps(thin))
    base = ["validate", "--file", str(f), "--gate", "7", "--kinds", "dynamic", "--task-sif-sha256", SIF,
            "--patch-sha256", PATCH, "--source-commit", COMMIT, "--max-age-hours", "10"]
    assert ev.main(base) == 0
    assert ev.main(base + ["--require-dynamic-checks"]) == 1
    assert "checker_not_allowed" in capsys.readouterr().out


def test_validator_has_no_python311_only_import():
    assert "import UTC" not in (_DIR / "06_check_evidence.py").read_text()


# ------------------------------------------------------------------ pilot-mount parsing
def test_parse_mounts_from_real_pilot_config(tmp_path):
    cfg = {"strategy_path": "/s.json", "port": 1, "run_id": "r", "provenance_tag": "p", "seed_root": 5,
           "max_output_tokens": 7, "context_limit": 4096, "model_name": "m", "cache_dir": "/c",
           "wheelhouse": "/w", "runtime_deps": "/d"}
    text = run06.build_harbor_config(task_id="t", attempt_index=0, task_path=tmp_path / "t", jobs_dir=tmp_path / "j",
                                     cfg=cfg)
    mounts = genv.parse_mounts(text)
    assert [m["target"] for m in mounts] == ["/app", "/wheels", "/runtime-deps"]
    assert mounts[1]["read_only"] is True and "read_only" not in mounts[0]
    out = genv.to_harbor_mounts(mounts, replace_source={mounts[0]["source"]: "/scratch/copy"},
                                extra=[{"type": "bind", "source": "/p", "target": "/probe", "read_only": True}])
    assert out[0]["source"] == "/scratch/copy" and out[-1]["target"] == "/probe" and out[1]["read_only"] is True
    rec = genv.mounts_for_record(out)
    assert [m["target"] for m in rec] == sorted(m["target"] for m in rec)


def test_parse_mounts_rejects_unknown_shape():
    with pytest.raises(ValueError):
        genv.parse_mounts("environment:\n  type: x\n")
    with pytest.raises(ValueError):
        genv.parse_mounts("  mounts:\n    - weird\nagents:\n")


# ------------------------------------------------------------------ shared helpers
def test_last_json_line_is_robust():
    assert genv.last_json_line("warn\n{\"a\": 1}\n") == {"a": 1}
    assert genv.last_json_line("{\"a\": 1}\n{not json}\ntrailing banner\n") == {"a": 1}
    for bad in ("", "no json here", "[1, 2]"):
        with pytest.raises(ValueError):
            genv.last_json_line(bad)


# Shape copied from the REAL generation-manifest.json written by 01_generate_no_oracle_subset.py on the cluster
# (job prep run 2026-11-30): ALL keys, FULL ids (polyglot_python_<name>) in generated_task_ids, no task text.
REAL_SAMPLE = ["book-store", "bowling", "connect", "dominoes", "dot-dsl", "forth", "list-ops", "paasio",
               "phone-number", "sgf-parsing", "simple-linked-list", "transpose", "tree-building", "two-bucket",
               "zebra-puzzle"]
REAL_LIFECYCLE = "affine-cipher"
HARBOR_COMMIT = "1e5c5c6db929a10a140d05e606882c671ae20729"
POLYGLOT_COMMIT = "7e0611e77b54e2dea774cdc0aa00cf9f7ed6144f"


def real_manifest(**over):
    m = {
        "agent_network_mode": "no-network",
        "environment_network_mode": "no-network",
        "generated_task_ids": [f"polyglot_python_{t}" for t in [REAL_LIFECYCLE, *REAL_SAMPLE]],
        "harbor_commit": HARBOR_COMMIT,
        "model_episodes_run": False,
        "oracle_artifacts_generated": False,
        "polyglot_commit": POLYGLOT_COMMIT,
        "reference_example_files_copied": False,
        "task_image": "/scratch/USER/harbor-smoke/images/aider-python311-buildpack-jammy.sif",
        "verifier_network_mode": "no-network",
    }
    m.update(over)
    return m


def test_real_manifest_fixture_has_the_real_key_set():
    assert sorted(real_manifest()) == [
        "agent_network_mode", "environment_network_mode", "generated_task_ids", "harbor_commit",
        "model_episodes_run", "oracle_artifacts_generated", "polyglot_commit", "reference_example_files_copied",
        "task_image", "verifier_network_mode"]
    assert len(real_manifest()["generated_task_ids"]) == 16
    # the generator writes the same full-id format (text check; the generator itself needs the polyglot checkout)
    assert 'f"polyglot_python_{name}"' in (_DIR / "01_generate_no_oracle_subset.py").read_text()


def _real_taskroot(tmp_path):
    root = tmp_path / "tasks_no_oracle"
    for tid in real_manifest()["generated_task_ids"]:
        (root / tid).mkdir(parents=True)
    man = root / "generation-manifest.json"
    man.write_text(json.dumps(real_manifest(), indent=2, sort_keys=True) + "\n")
    return root, man


def test_check_task_in_manifest_accepts_full_ids_of_the_real_manifest(tmp_path):
    root, man = _real_taskroot(tmp_path)
    info = genv.check_task_in_manifest(root / "polyglot_python_book-store", root, man)
    assert info["task_ids"] == ["polyglot_python_book-store"] and len(info["manifest_sha256"]) == 64
    for tid in real_manifest()["generated_task_ids"]:  # every generated task dir passes (lifecycle task too)
        assert genv.check_task_in_manifest(root / tid, root, man)["task_ids"] == [tid]


def test_check_task_in_manifest_rejections(tmp_path):
    root, man = _real_taskroot(tmp_path)
    (root / "polyglot_python_hangman").mkdir()  # an attempted/excluded task that is NOT in the manifest
    with pytest.raises(ValueError, match="not_in_generation_manifest"):
        genv.check_task_in_manifest(root / "polyglot_python_hangman", root, man)
    (tmp_path / "polyglot_python_book-store").mkdir()
    with pytest.raises(ValueError, match="not_directly_under_taskroot"):
        genv.check_task_in_manifest(tmp_path / "polyglot_python_book-store", root, man)
    (root / "book-store").mkdir()
    with pytest.raises(ValueError, match="name_unexpected"):
        genv.check_task_in_manifest(root / "book-store", root, man)
    bare = tmp_path / "bare.json"  # the old wrong assumption (bare ids) must not pass against full-id dirs
    bare.write_text(json.dumps(real_manifest(generated_task_ids=["book-store"])))
    with pytest.raises(ValueError, match="not_in_generation_manifest"):
        genv.check_task_in_manifest(root / "polyglot_python_book-store", root, bare)
    bad = tmp_path / "bad.json"
    bad.write_text(json.dumps({"generated_task_ids": "polyglot_python_book-store"}))
    with pytest.raises(ValueError):
        genv.check_task_in_manifest(root / "polyglot_python_book-store", root, bad)


def _real_draw():
    return {"lifecycle_task": REAL_LIFECYCLE, "sample": list(REAL_SAMPLE), "source_commit": POLYGLOT_COMMIT}


def test_runner_check_manifest_accepts_the_real_shape_and_agrees_with_the_gate_helper(tmp_path):
    root, man = _real_taskroot(tmp_path)
    run06.check_manifest(man, _real_draw(), HARBOR_COMMIT)  # 06_run_pilot: full ids, same file
    ids = json.loads(man.read_text())["generated_task_ids"]
    for t in [REAL_LIFECYCLE, *REAL_SAMPLE]:  # the runner's own task path rule matches the helper's accepted names
        assert f"polyglot_python_{t}" in ids and (root / f"polyglot_python_{t}").is_dir()
        assert genv.check_task_in_manifest(root / f"polyglot_python_{t}", root, man)
    for over in ({"generated_task_ids": REAL_SAMPLE}, {"oracle_artifacts_generated": True},
                 {"harbor_commit": "0" * 40}, {"polyglot_commit": "0" * 40}):
        bad = tmp_path / "bad_manifest.json"
        bad.write_text(json.dumps(real_manifest(**over)))
        with pytest.raises(SystemExit):
            run06.check_manifest(bad, _real_draw(), HARBOR_COMMIT)


def test_real_manifest_ids_flow_into_strict_evidence(task, tmp_path):
    root, man = _real_taskroot(tmp_path)
    info = genv.check_task_in_manifest(root / "polyglot_python_book-store", root, man)
    e = _evidence6(task, task_info=info)
    assert e["detail"]["task_ids"] == ["polyglot_python_book-store"]
    assert ev.validate_evidence(e, strict=True, allow_provisional=True, expected_manifest_sha256=info["manifest_sha256"],
                                **_kw(6)) == []


def test_check_out_path(tmp_path):
    assert genv.check_out_path(tmp_path / "missing_dir" / "e.json") == "out_parent_dir_missing"
    (tmp_path / "e.json").write_text("x")
    assert genv.check_out_path(tmp_path / "e.json") == "out_file_exists"
    assert genv.check_out_path(tmp_path / "new.json") is None


def _fail6(err):
    return g6.failure_evidence(err, task_sif_sha256=SIF, patch_sha256=PATCH, source_commit=COMMIT)


@pytest.mark.parametrize("exc", [RuntimeError("boom"), SystemExit(3), KeyError("k")])
def test_run_producer_writes_failure_evidence_for_any_exception(tmp_path, exc, capsys):
    out = tmp_path / "e.json"

    def build():
        raise exc

    assert genv.run_producer(out, build, _fail6) == 1
    e = json.loads(out.read_text())
    assert e["passed"] is False and e["detail"]["checks"] == {"producer_completed": False}
    assert type(exc).__name__ in e["detail"]["error"]
    assert "passed_not_true" in ev.validate_evidence(e, **_kw(6))


def test_run_producer_passes_through_good_evidence(tmp_path):
    out = tmp_path / "e.json"
    good = ev.make_evidence(gate=6, kind="dynamic", checker="c", checks={"a": True}, task_sif_sha256=SIF,
                            patch_sha256=PATCH, source_commit=COMMIT)
    assert genv.run_producer(out, lambda: good, _fail6) == 0 and json.loads(out.read_text())["passed"] is True


def test_producer_main_refuses_missing_out_parent_before_doing_anything(tmp_path, capsys):
    argv = ["--task-dir", str(tmp_path), "--taskroot", str(tmp_path), "--manifest", str(tmp_path / "m.json"),
            "--image", "i", "--wheelhouse", "w", "--runtime-deps", "d", "--out", str(tmp_path / "no" / "e.json"),
            "--work", str(tmp_path / "wk"), "--node-partition", "p", "--slurm-partition", "p",
            "--task-sif-sha256", SIF, "--patch-sha256", PATCH, "--source-commit", COMMIT]
    assert g6.main(argv) == 2 and g7.main(argv) == 2
    assert not (tmp_path / "wk").exists()


class _Fake:
    """Fake env.exec for the background protocol: launch, poll (RUNNING.. then rc or DEAD), cat output."""

    def __init__(self, running_polls: int = 0, final: str = "0", payload: str = "banner\n{\"ok\": true}\n",
                 launch_rc: int = 0):
        self.calls, self.running, self.final, self.payload, self.launch_rc = [], running_polls, final, payload, launch_rc
        self.polls = 0

    async def exec(self, command, timeout_sec=None):
        self.calls.append(command)
        if command.startswith("rm -f"):
            return SimpleNamespace(return_code=self.launch_rc, stdout="")
        if command.startswith("if [ -s"):
            self.polls += 1
            return SimpleNamespace(return_code=0, stdout="RUNNING" if self.polls <= self.running else self.final)
        if command.startswith("cat") and command.endswith(".out"):
            return SimpleNamespace(return_code=0, stdout=self.payload)
        return SimpleNamespace(return_code=0, stdout="e")


def test_exec_background_json_polls_then_parses():
    fake = _Fake(running_polls=2)
    assert asyncio.run(genv.exec_background_json(fake, "python3 x", poll_s=0)) == {"ok": True}
    assert fake.polls == 3 and "nohup" in fake.calls[0]
    assert ": > /tmp/aas_job.out" in fake.calls[0] and "|| exit 1" in fake.calls[0]  # redirect created up front


def test_exec_background_json_fails_fast_instead_of_waiting():
    with pytest.raises(RuntimeError, match="background_launch_failed"):  # redirect/launch could not be created
        asyncio.run(genv.exec_background_json(_Fake(launch_rc=1), "c", poll_s=0, total_timeout_s=900))
    fake = _Fake(final="DEAD")  # process vanished without writing an rc
    with pytest.raises(RuntimeError, match="vanished"):
        asyncio.run(genv.exec_background_json(fake, "c", poll_s=0, total_timeout_s=900))
    assert fake.polls == 1


def test_exec_background_json_timeout_and_nonzero_exit():
    with pytest.raises(TimeoutError):
        asyncio.run(genv.exec_background_json(_Fake(running_polls=10 ** 6), "c", poll_s=0, total_timeout_s=0.0))
    with pytest.raises(RuntimeError, match="background_job_exit_2"):
        asyncio.run(genv.exec_background_json(_Fake(final="2"), "c", poll_s=0))


def test_node_info_has_the_recorded_keys():
    info = genv.node_info({"SLURM_JOB_GRES": "gpu:1"})
    assert set(info) == {"hostname", "kernel", "apptainer_version", "gpu_name", "slurm_gres"}
    assert info["slurm_gres"] == "gpu:1" and isinstance(info["gpu_name"], str)


# ------------------------------------------------------------------ gate 7
NONCE = "aas-uds-recheck-1-99"
GOOD_PROBE = {
    "interfaces": ["lo"], "routes": [], "routes6": [], "ipv6_route_file_present": True,
    "connect": {"fixed_ip": {"connected": False, "exc": "OSError", "errno_name": "ENETUNREACH"},
                "metadata": {"connected": False, "exc": "OSError", "errno_name": "ENETUNREACH"},
                "host_listener": {"connected": False, "exc": "ConnectionRefusedError", "errno_name": "ECONNREFUSED"}},
    "dns": {"resolved": False, "exc": "gaierror"},
}
GOOD_UDS = {"server_port": None, "socket_is_socket": True, "control_dir_mode": 0o700, "nonce": NONCE,
            "exec_return_code": 0, "exec_stdout": NONCE + "\n", "host_listener_accepted": False,
            "shutdown_cleanup": True}


def _mut(base, *path, value):
    d = copy.deepcopy(base)
    cur = d
    for k in path[:-1]:
        cur = cur[k]
    cur[path[-1]] = value
    return d


def _build7(probe=GOOD_PROBE, uds=GOOD_UDS, envset=()):
    return g7.build_evidence(probe, uds, list(envset), task_sif_sha256=SIF, patch_sha256=PATCH,
                             source_commit=COMMIT, task_info=TASK_INFO, job=JOB, probe_script_sha256=PROBE_SHA,
                             mounts=MOUNTS)


def test_gate7_good_passes_and_validates_strictly(tmp_path):
    checks = g7.evaluate(GOOD_PROBE, GOOD_UDS, [])
    assert all(checks.values()) and set(checks) >= ev.GATE7_DYNAMIC_REQUIRED
    e = _build7()
    assert e["task_sif_sha256"] == SIF and e["source_commit"] == COMMIT and e["detail"]["model_calls"] == 0
    assert "asserted by construction" in e["detail"]["no_model_basis"]
    assert e["detail"]["probe"] == GOOD_PROBE and e["detail"]["uds"]["nonce"] == NONCE
    _write_log(tmp_path / "logs", e)
    good = dict(strict=True, job_log_root=tmp_path / "logs", expected_partition="gpu",
                expected_manifest_sha256="m" * 64)
    assert ev.validate_evidence(e, **good, **_kw(7)) == []
    # gate 7 strict mode checks the same partition, manifest and job-log lines as gate 6
    assert "partition_mismatch" in ev.validate_evidence(e, **dict(good, expected_partition="cpu"), **_kw(7))
    assert "manifest_sha256_mismatch" in ev.validate_evidence(e, **dict(good, expected_manifest_sha256="0" * 64),
                                                              **_kw(7))
    (tmp_path / "logs" / "123" / "job.log").write_text("job=123 only")
    assert "job_log_lines_missing_or_different" in ev.validate_evidence(e, **good, **_kw(7))
    no_node = _build7()
    no_node["detail"]["kernel"] = ""
    assert "node_info_missing" in ev.validate_evidence(no_node, strict=True, **_kw(7))


def test_gate7_strict_rejects_forged_and_edited_evidence():
    thin = ev.make_evidence(gate=7, kind="dynamic", checker="model_free_egress_uds_recheck_v2",
                            checks={k: True for k in ev.GATE7_DYNAMIC_REQUIRED}, task_sif_sha256=SIF,
                            patch_sha256=PATCH, source_commit=COMMIT)
    problems = ev.validate_evidence(thin, strict=True, **_kw(7))
    assert "slurm_job_id_missing" in problems and any(p.startswith("recompute_failed") or "reproduced" in p
                                                      for p in problems)
    leaked = _build7()
    leaked["detail"]["probe"]["dns"] = {"resolved": True, "exc": None}  # raw data edited, checks untouched
    assert "checks_not_reproduced_from_raw_data" in ev.validate_evidence(leaked, strict=True, **_kw(7))
    wrong_probe = _build7()
    wrong_probe["detail"]["probe_script_sha256"] = "8" * 64
    assert "probe_script_sha256_differs_from_checkout" in ev.validate_evidence(wrong_probe, strict=True, **_kw(7))


@pytest.mark.parametrize("probe,check", [
    (_mut(GOOD_PROBE, "connect", "fixed_ip", value={"connected": True, "exc": None, "errno_name": None}),
     "outbound_fixed_ip_failed"),
    (_mut(GOOD_PROBE, "connect", "metadata", "errno_name", value="ECONNREFUSED"), "outbound_metadata_failed"),
    (_mut(GOOD_PROBE, "dns", value={"resolved": True, "exc": None}), "outbound_dns_failed"),
    (_mut(GOOD_PROBE, "interfaces", value=["lo", "eth0"]), "no_non_loopback_interface"),
    (_mut(GOOD_PROBE, "routes", value=["eth0 00000000 0102A8C0"]), "no_non_loopback_route"),
    (_mut(GOOD_PROBE, "routes6", value=["00000000 00 eth0"]), "no_non_loopback_route"),
    (_mut(GOOD_PROBE, "routes6", value=None), "no_non_loopback_route"),
    (_mut(GOOD_PROBE, "connect", "host_listener", "connected", value=True), "host_listener_unreachable_from_container"),
])
def test_gate7_outbound_success_or_network_present_fails(probe, check):
    assert g7.evaluate(probe, GOOD_UDS, [])[check] is False


def test_gate7_timeout_accepted_only_when_isolated():
    timeout = {"connected": False, "exc": "TimeoutError", "errno_name": None}
    p = _mut(GOOD_PROBE, "connect", "fixed_ip", value=timeout)
    assert g7.evaluate(p, GOOD_UDS, [])["outbound_fixed_ip_failed"] is True
    assert g7.evaluate(_mut(p, "interfaces", value=["lo", "eth0"]), GOOD_UDS, [])["outbound_fixed_ip_failed"] is False
    assert g7.evaluate(_mut(p, "routes6", value=["x eth0"]), GOOD_UDS, [])["outbound_fixed_ip_failed"] is False


@pytest.mark.parametrize("key,value,check", [
    ("socket_is_socket", False, "uds_control_socket_present"),
    ("control_dir_mode", 0o755, "uds_control_dir_mode_700"),
    ("server_port", 41234, "no_tcp_control_port"),
    ("exec_return_code", 1, "uds_exec_nonce_round_trip"),
    ("exec_stdout", "something else", "uds_exec_nonce_round_trip"),
    ("shutdown_cleanup", False, "uds_shutdown_and_cleanup"),
    ("host_listener_accepted", True, "host_listener_unreachable_from_container"),
    ("host_listener_accepted", None, "host_listener_unreachable_from_container"),
])
def test_gate7_uds_failures(key, value, check):
    assert g7.evaluate(GOOD_PROBE, {**GOOD_UDS, key: value}, [])[check] is False


def test_gate7_nonce_accepted_with_surrounding_output_and_missing_keys_fail_closed():
    assert g7.evaluate(GOOD_PROBE, {**GOOD_UDS, "exec_stdout": f"banner {NONCE} trailer"}, [])[
        "uds_exec_nonce_round_trip"] is True
    uds = {k: v for k, v in GOOD_UDS.items() if k != "server_port"}
    assert g7.evaluate(GOOD_PROBE, uds, [])["no_tcp_control_port"] is False


def test_gate7_model_env_and_garbage():
    assert g7.evaluate(GOOD_PROBE, GOOD_UDS, ["AAS_MODEL_BASE_URL"])["no_model_endpoint_configured"] is False
    assert g7.evaluate(GOOD_PROBE, GOOD_UDS, None)["no_model_endpoint_configured"] is False
    for bad in (None, {}, "x"):
        assert not all(g7.evaluate(bad, bad, []).values())
    assert g7.model_env_names_set({"AAS_MODEL_BASE_URL": "http://x", "OTHER": "1"}) == ["AAS_MODEL_BASE_URL"]


def test_gate7_failed_run_not_passed():
    e = _build7(_mut(GOOD_PROBE, "dns", value={"resolved": True, "exc": None}))
    assert e["passed"] is False


# ------------------------------------------------------------------ in-container egress probe helpers (pure)
def test_egress_probe_parsers():
    dev = "Inter-|   Receive\n face |bytes\n    lo: 0 0\n  eth0: 1 1\n"
    assert egress.read_interfaces(dev) == ["lo", "eth0"]
    assert egress.read_routes("Iface\tDestination\n") == []
    assert egress.read_routes("Iface\tDestination\nlo\t0\n") == []
    assert len(egress.read_routes("Iface\tDestination\neth0\t0\n")) == 1
    lo6 = "00000000000000000000000000000001 80 00000000000000000000000000000000 00 0 00000001 00000000 80200001 lo\n"
    assert egress.read_routes6(lo6) == []
    assert len(egress.read_routes6(lo6.replace(" lo", " eth0"))) == 1


def test_egress_probe_connect_failure_is_recorded_without_network():
    res = egress.attempt_connect("127.0.0.1", 1, timeout=0.5)  # nothing listens on port 1
    assert res["connected"] is False and res["exc"]
    json.dumps(res)


def test_host_listener_helpers():
    srv = g7.open_host_listener()
    try:
        assert g7.listener_was_reached(srv) is False
    finally:
        srv.close()


# ------------------------------------------------------------------ sbatch text, ordering and syntax
NEW_SBATCH = [("07_gate6_isolation.sbatch", 6), ("08_gate7_egress_uds.sbatch", 7)]


@pytest.mark.parametrize("name,gate", NEW_SBATCH)
def test_new_sbatch_static(name, gate):
    raw = (_DIR / name).read_bytes()
    assert b"\r" not in raw
    text = raw.decode()
    for needle in ("source_commit_mismatch", "task_sif_hash_mismatch", "uds_patch_hash_mismatch", "source_tree_dirty",
                   "--require-dynamic-checks", f"--gate {gate}", "rev-parse HEAD", "AAS_EXPECTED_TASK_SIF_SHA256:?",
                   "AAS_NODE_PARTITION:?", "partition_mismatch_with_pilot", "--expected-partition",
                   "evidence_sha256=", "digest --file", "--taskroot", "--manifest", "evidence_out_parent_missing"):
        assert needle in text, needle
    assert "llama-server" not in text and "--nv" not in text and "#SBATCH --gpu" not in text
    assert "#SBATCH --partition" not in text  # no default partition
    assert "UNTESTED" in text


@pytest.mark.parametrize("name,gate", NEW_SBATCH)
def test_new_sbatch_comparisons_come_before_work(name, gate):
    text = (_DIR / name).read_text()
    producer = text.index('"$PYTHON" "$SOURCE/docs/cluster/aider-pilot/0')
    work = [text.index("patch --batch"), text.index("cp -a \"$SITE/harbor\""), producer]
    for needle in ("partition_mismatch_with_pilot", "source_commit_mismatch", "source_tree_dirty",
                   "task_sif_hash_mismatch", "uds_patch_hash_mismatch", "missing_required_input"):
        assert text.index(needle) < min(work), needle
    assert text.index("gate%d_evidence_not_passed" % gate) > producer
    assert text.index("--require-dynamic-checks") > producer


def test_pilot_sbatch_validates_evidence_strictly_before_any_work():
    text = (_DIR / "06_pilot_chunk.sbatch").read_text()
    # gate 6, gate 7 and the reward-tamper evidence are all validated strictly
    assert text.count("--require-dynamic-checks") == 3 and text.count("--expected-partition") == 3
    assert text.count("--job-log-root") == 3 and text.count("--expected-manifest-sha256") == 3
    assert text.count("--allow-provisional") == 1  # only inside the lifecycle-only guard (see below)
    assert text.count("--expected-gpu-type") == 3
    first_work = min(text.index("patch --batch"), text.index("apptainer exec --nv"))
    for needle in ("source_commit_mismatch", "isolation_evidence_invalid", "egress_evidence_invalid"):
        assert text.index(needle) < first_work, needle


def _guard_text():
    text = (_DIR / "06_pilot_chunk.sbatch").read_text()
    start = text.index("PROVISIONAL_ARG=()")
    end = text.index("\nfi\n", start) + len("\nfi\n")
    return text[start:end]


def test_provisional_gate6_guard_text_and_placement():
    text = (_DIR / "06_pilot_chunk.sbatch").read_text()
    guard = _guard_text()
    assert "AAS_LIFECYCLE:-0" in guard and "provisional_gate6_refused_in_scored_mode" in guard
    assert "exit 2" in guard and guard.count("--allow-provisional") == 1
    # the guard runs before any hash comparison or evidence validation
    for needle in ("model_hash_mismatch", 'validate --file "$AAS_ISOLATION_EVIDENCE"'):
        assert text.index("PROVISIONAL_ARG=()") < text.index(needle), needle
    gate6 = next(l for l in text.splitlines() if 'validate --file "$AAS_ISOLATION_EVIDENCE"' in l)
    gate7 = next(l for l in text.splitlines() if 'validate --file "$AAS_EGRESS_EVIDENCE"' in l)
    assert "PROVISIONAL_ARG" in gate6 and "PROVISIONAL_ARG" not in gate7 and "--allow-provisional" not in gate7


@pytest.mark.parametrize("assign,rc,expect", [
    ("", 0, "args=<>"),                                              # flag unset: never provisional
    ("AAS_LIFECYCLE=1; AAS_ALLOW_PROVISIONAL_GATE6=1", 0, "args=<--allow-provisional>"),
    ("AAS_ALLOW_PROVISIONAL_GATE6=1", 2, "provisional_gate6_refused_in_scored_mode"),
    ("AAS_LIFECYCLE=0; AAS_ALLOW_PROVISIONAL_GATE6=1", 2, "provisional_gate6_refused_in_scored_mode"),
    ("AAS_LIFECYCLE=0; AAS_ALLOW_PROVISIONAL_GATE6=0", 2, "provisional_gate6_refused_in_scored_mode"),  # set at all
    ("AAS_ALLOW_PROVISIONAL_GATE6=yes", 2, "provisional_gate6_refused_in_scored_mode"),
    ("AAS_LIFECYCLE=1; AAS_ALLOW_PROVISIONAL_GATE6=2", 2, "provisional_gate6_flag_must_be_1"),
    ("AAS_LIFECYCLE=1; AAS_ALLOW_PROVISIONAL_GATE6=yes", 2, "provisional_gate6_flag_must_be_1"),
])
def test_provisional_gate6_guard_behaviour_in_bash(assign, rc, expect):
    bash = _bash_works()
    if bash is None:
        pytest.skip("no usable bash")
    script = ("set -euo pipefail\n" + assign + "\n" + _guard_text()
              + 'echo "args=<${PROVISIONAL_ARG[*]-}>"\n')
    r = subprocess.run([bash, "-s"], input=script.encode(), capture_output=True, timeout=60)
    out = r.stdout.decode(errors="replace")
    assert r.returncode == rc, (r.returncode, out, r.stderr.decode(errors="replace"))
    assert expect in out
    if rc == 2:
        assert "args=<" not in out  # nothing continues past the refusal


def test_gate6_provisional_is_rejected_by_cli_unless_flag_given(task, tmp_path, capsys):
    e = _evidence6(task)
    f = tmp_path / "e.json"
    f.write_text(json.dumps(e))
    _write_log(tmp_path / "logs", e)
    base = ["validate", "--file", str(f), "--gate", "6", "--kinds", "dynamic", "--task-sif-sha256", SIF,
            "--patch-sha256", PATCH, "--source-commit", COMMIT, "--max-age-hours", "1", "--require-dynamic-checks",
            "--job-log-root", str(tmp_path / "logs"), "--expected-partition", "gpu",
            "--expected-manifest-sha256", "m" * 64, "--expected-gpu-type", "L40S"]
    assert ev.main(base) == 1 and "provisional_no_argv_comparison" in capsys.readouterr().out
    assert ev.main(base + ["--allow-provisional"]) == 0


def test_expected_gpu_type_is_compared_with_the_recorded_gpu_name(task):
    kw = dict(strict=True, allow_provisional=True, **_kw(6))
    assert ev.validate_evidence(_evidence6(task), expected_gpu_type="l40s", **kw) == []
    assert ev.validate_evidence(_evidence6(task), expected_gpu_type="NVIDIA-L40S", **kw) == []
    assert "gpu_type_mismatch" in ev.validate_evidence(_evidence6(task), expected_gpu_type="rtxp6000", **kw)
    v100 = _evidence6(task, job=dict(JOB, gpu_name="Tesla V100-SXM2-32GB"))  # the node job 5047868 landed on
    assert "gpu_type_mismatch" in ev.validate_evidence(v100, expected_gpu_type="L40S", **kw)
    no_gpu = _evidence6(task, job=dict(JOB, gpu_name=""))
    assert "gpu_type_mismatch" in ev.validate_evidence(no_gpu, expected_gpu_type="L40S", **kw)
    assert "gpu_type_mismatch" not in ev.validate_evidence(no_gpu, **kw)  # not compared unless requested


@pytest.mark.parametrize("name", ["07_gate6_isolation.sbatch", "08_gate7_egress_uds.sbatch"])
def test_gate_sbatch_header_documents_l40s_and_new_out_path(name):
    head = "\n".join((_DIR / name).read_text().splitlines()[:20])
    assert "--gpus=l40s:1" in head and "NEW AAS_EVIDENCE_OUT" in head and "L40S" in head


def _bash_works():
    bash = shutil.which("bash")
    if not bash:
        return None
    try:
        r = subprocess.run([bash, "-c", "echo ok"], capture_output=True, text=True, timeout=30)
    except (OSError, subprocess.SubprocessError):
        return None
    return bash if r.returncode == 0 and r.stdout.strip() == "ok" else None


@pytest.mark.parametrize("name", ["06_pilot_chunk.sbatch", "07_gate6_isolation.sbatch", "08_gate7_egress_uds.sbatch"])
def test_sbatch_bash_syntax_if_bash_available(name):
    bash = _bash_works()
    if bash is None:
        pytest.skip("no usable bash")
    r = subprocess.run([bash, "-n"], input=(_DIR / name).read_bytes(), capture_output=True, timeout=60)
    assert r.returncode == 0, r.stderr.decode(errors="replace")


def test_new_python_files_are_lf():
    for f in ("aas_isolation_scan.py", "aas_gate_env.py", "aas_egress_probe.py", "07_gate6_isolation_probe.py",
              "08_gate7_egress_uds_recheck.py", "06_check_evidence.py"):
        assert b"\r" not in (_DIR / f).read_bytes(), f
