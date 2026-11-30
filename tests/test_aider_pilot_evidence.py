"""Offline tests for 06_check_evidence.py (gate 6/7 evidence validator, static isolation checker)."""

from __future__ import annotations

import importlib.util
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

_PATH = Path(__file__).resolve().parents[1] / "docs" / "cluster" / "aider-pilot" / "06_check_evidence.py"
_spec = importlib.util.spec_from_file_location("aas_check_evidence_06", _PATH)
ev = importlib.util.module_from_spec(_spec)
sys.modules["aas_check_evidence_06"] = ev
_spec.loader.exec_module(ev)

SIF, PATCH, COMMIT = "a" * 64, "b" * 64, "c" * 40
NOW = datetime(2026, 11, 29, 12, 0, tzinfo=UTC)


def _good(**over):
    e = ev.make_evidence(gate=7, kind="dynamic", checker="egress_recheck", checks={"no_route": True},
                         task_sif_sha256=SIF, patch_sha256=PATCH, source_commit=COMMIT, now=NOW)
    e.update(over)
    return e


def _validate(e, **over):
    kw = dict(gate=7, kinds={"dynamic"}, task_sif_sha256=SIF, patch_sha256=PATCH, source_commit=COMMIT,
              max_age_hours=24, now=NOW + timedelta(hours=1))
    kw.update(over)
    return ev.validate_evidence(e, **kw)


def test_good_evidence_validates():
    assert _validate(_good()) == []


@pytest.mark.parametrize("over,problem", [
    ({"passed": "true"}, "passed_not_true"),
    ({"passed": False}, "passed_not_true"),
    ({"schema": "other"}, "schema_mismatch"),
    ({"gate": 6}, "gate_mismatch"),
    ({"kind": "static"}, "kind_not_allowed"),
    ({"task_sif_sha256": "d" * 64}, "task_sif_sha256_mismatch"),
    ({"uds_patch_sha256": "d" * 64}, "uds_patch_sha256_mismatch"),
    ({"source_commit": "d" * 40}, "source_commit_mismatch"),
    ({"task_sif_sha256": "xyz"}, "task_sif_sha256_malformed"),
    ({"timestamp_utc": "yesterday"}, "timestamp_invalid"),
    ({"timestamp_utc": "2026-11-29T12:00:00"}, "timestamp_invalid"),  # no timezone
    ({"timestamp_utc": "2026-11-01T00:00:00Z"}, "evidence_too_old"),
    ({"timestamp_utc": "2027-01-01T00:00:00Z"}, "timestamp_in_future"),
    ({"detail": {}}, "detail_checks_missing_or_not_all_true"),
    ({"detail": {"checks": {"a": True, "b": False}}}, "detail_checks_missing_or_not_all_true"),
    ({"checker": ""}, "checker_missing"),
])
def test_bad_evidence_is_rejected(over, problem):
    assert problem in _validate(_good(**over))


def test_non_object_and_garbage_rejected():
    assert _validate("x") == ["not_a_json_object"]
    assert _validate(["passed"]) == ["not_a_json_object"]


def test_make_evidence_cannot_claim_pass_with_failed_or_empty_checks():
    assert ev.make_evidence(gate=6, kind="static", checker="c", checks={"a": False}, task_sif_sha256=SIF,
                            patch_sha256=PATCH, source_commit=COMMIT)["passed"] is False
    assert ev.make_evidence(gate=6, kind="static", checker="c", checks={}, task_sif_sha256=SIF,
                            patch_sha256=PATCH, source_commit=COMMIT)["passed"] is False


def _cli(tmp_path, content, capsys, kinds="dynamic"):
    f = tmp_path / "e.json"
    f.write_text(content)
    rc = ev.main(["validate", "--file", str(f), "--gate", "7", "--kinds", kinds, "--task-sif-sha256", SIF,
                  "--patch-sha256", PATCH, "--source-commit", COMMIT, "--max-age-hours", "100000"])
    return rc, capsys.readouterr().out


def test_cli_echo_x_fails_and_good_file_passes(tmp_path, capsys):
    assert _cli(tmp_path, "x\n", capsys)[0] == 1  # the former bypass: any non-empty file
    assert _cli(tmp_path, "", capsys)[0] == 1
    assert _cli(tmp_path, '{"passed": true}', capsys)[0] == 1  # bare passed flag is not enough
    assert _cli(tmp_path, json.dumps(_good()), capsys)[0] == 0
    assert ev.main(["validate", "--file", str(tmp_path / "missing.json"), "--gate", "7", "--kinds", "dynamic",
                    "--task-sif-sha256", SIF, "--patch-sha256", PATCH, "--source-commit", COMMIT,
                    "--max-age-hours", "1"]) == 1


# -------------------------------------------------------------------- static checker
def _task(tmp_path, *, leak_tests=False, leak_names=False):
    task = tmp_path / "polyglot_python_x"
    ws = task / "environment" / "workspace"
    ws.mkdir(parents=True)
    (ws / "x.py").write_text("starter")
    (task / "tests").mkdir()
    (task / "tests" / "x_test.py").write_text("verifier")
    (task / "tests" / "test.sh").write_text("#!/bin/sh")
    if leak_tests:
        (ws / "tests").mkdir()
    if leak_names:
        (ws / "x_test.py").write_text("copy")
    return task


def _config(task, extra=()):
    ws = (task / "environment" / "workspace").as_posix()
    lines = ["environment:", "  mounts:", "    - type: bind", f'      source: "{ws}"', "      target: /app",
             "    - type: bind", '      source: "/scratch/wheels"', "      target: /wheels"]
    for e in extra:
        lines += ["    - type: bind", f'      source: "{e}"', "      target: /x"]
    return "\n".join(lines)


def test_static_check_passes_on_clean_task(tmp_path):
    task = _task(tmp_path)
    checks = ev.check_task_static(task, _config(task), {(task / "environment" / "workspace").as_posix(), "/scratch/wheels"})
    assert all(checks.values()), checks


@pytest.mark.parametrize("kw,name", [
    ({"leak_tests": True}, "workspace_has_no_tests_solution_meta_dirs"),
    ({"leak_names": True}, "verifier_test_filenames_absent_from_workspace"),
])
def test_static_check_detects_workspace_leaks(tmp_path, kw, name):
    task = _task(tmp_path, **kw)
    assert ev.check_task_static(task, _config(task))[name] is False


def test_static_check_detects_forbidden_and_unexpected_mounts(tmp_path):
    task = _task(tmp_path)
    bad = _config(task, extra=[(task / "tests").as_posix()])
    assert ev.check_task_static(task, bad)["no_mount_source_in_forbidden_location"] is False
    bad2 = _config(task, extra=["/scratch/solution"])
    assert ev.check_task_static(task, bad2)["no_mount_source_in_forbidden_location"] is False
    extra = _config(task, extra=["/scratch/other"])
    allowed = {(task / "environment" / "workspace").as_posix(), "/scratch/wheels"}
    assert ev.check_task_static(task, extra, allowed)["mount_sources_exactly_allowed"] is False
    assert ev.check_task_static(task, "no mounts here")["config_has_mounts"] is False
    assert ev.check_task_static(task, _config(task).replace("/environment/workspace", "/elsewhere"))["workspace_is_mounted"] is False


def test_static_cli_writes_evidence_with_correct_kind_and_never_dynamic(tmp_path):
    task = _task(tmp_path)
    cfg = tmp_path / "c.yaml"
    cfg.write_text(_config(task))
    out = tmp_path / "ev.json"
    rc = ev.main(["static-check", "--task-dir", str(task), "--config-file", str(cfg), "--out", str(out),
                  "--task-sif-sha256", SIF, "--patch-sha256", PATCH, "--source-commit", COMMIT])
    assert rc == 0
    data = json.loads(out.read_text())
    assert data["kind"] == "static" and data["gate"] == 6
    # static evidence cannot satisfy the dynamic requirement the sbatch imposes on gate 6
    assert "kind_not_allowed" in ev.validate_evidence(
        data, gate=6, kinds={"dynamic"}, task_sif_sha256=SIF, patch_sha256=PATCH, source_commit=COMMIT,
        max_age_hours=10**6, now=datetime.now(UTC) + timedelta(minutes=1))
