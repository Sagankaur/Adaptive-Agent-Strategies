"""/logs/* mount dirs in argv mode: the probe mounts them itself, so they must hold ONLY the probe's canary file
(instead of being must-be-absent); the base must-be-absent paths stay in both modes; configured mode is unchanged.
Offline only (no Harbor, Apptainer or cluster).
"""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from .test_gate_probes import _ev6, _view, ev, g6, scan, task  # noqa: F401  (task is a fixture)
from .test_gate_probes_tamper import _argv_view, _eval6


def test_argv_view_with_logs_verifier_as_mount_target_passes(task):
    rep, im, meta = _argv_view(task)
    assert "/logs/verifier" in meta["canary_targets"]
    assert "/logs/verifier" not in rep["well_known_checked"]  # not must-be-absent: the probe mounts it
    checks = _eval6(rep, im, meta)
    assert checks["well_known_verifier_paths_absent"] is True and checks["logs_mount_dirs_hold_only_canary"] is True
    assert all(checks.values()), [k for k, v in checks.items() if not v]


@pytest.mark.parametrize("extra", [["reward.json"], ["test-stdout.txt"], ["sub", "sub/test_hidden.py"], ["<error>"]])
def test_extra_non_canary_file_in_logs_verifier_fails(task, extra):
    rep, im, meta = _argv_view(task)
    rep["only_canary"]["/logs/verifier"] = extra
    checks = _eval6(rep, im, meta)
    assert checks["logs_mount_dirs_hold_only_canary"] is False and not all(checks.values())
    assert checks["well_known_verifier_paths_absent"] is True  # a different failure, reported separately


def test_only_canary_report_must_cover_exactly_the_canary_targets(task):
    rep, im, meta = _argv_view(task)
    del rep["only_canary"]["/logs/agent"]
    assert _eval6(rep, im, meta)["logs_mount_dirs_hold_only_canary"] is False
    rep, im, meta = _argv_view(task)
    rep["only_canary"] = None
    assert _eval6(rep, im, meta)["logs_mount_dirs_hold_only_canary"] is False


@pytest.mark.parametrize("dropped", sorted(g6.ALWAYS_ABSENT))
def test_base_paths_stay_must_be_absent_in_argv_mode(task, dropped):
    rep, im, meta = _argv_view(task)
    rep["well_known_checked"] = [p for p in rep["well_known_checked"] if p != dropped]
    assert _eval6(rep, im, meta)["well_known_verifier_paths_absent"] is False
    rep, im, meta = _argv_view(task)
    rep["well_known_present"] = [dropped]
    assert _eval6(rep, im, meta)["well_known_verifier_paths_absent"] is False


def test_configured_mode_is_unchanged(task):
    rep, im, _ = _view(task)
    assert "/logs/verifier" in rep["well_known_checked"]       # still must be absent in configured mode
    checks = _ev6(rep, im)
    assert checks["well_known_verifier_paths_absent"] is True and checks["logs_mount_dirs_hold_only_canary"] is True
    rep["well_known_present"] = ["/logs/verifier"]
    assert _ev6(rep, im)["well_known_verifier_paths_absent"] is False
    rep["well_known_present"] = []
    rep["well_known_checked"] = sorted(g6.ALWAYS_ABSENT)       # configured mode that forgot /logs/verifier
    assert _ev6(rep, im)["well_known_verifier_paths_absent"] is False


def test_required_names_include_the_new_check():
    assert "logs_mount_dirs_hold_only_canary" in ev.GATE6_DYNAMIC_REQUIRED
    assert set(g6.ALWAYS_ABSENT) == {"/tests", "/solution", "/oracle", "/app/tests", "/app/solution"}


# ------------------------------------------------------------------ scanner helper and CLI
def test_unexpected_entries(tmp_path):
    d = tmp_path / "v"
    d.mkdir()
    assert scan.unexpected_entries(str(d), "c.txt") == []
    (d / "c.txt").write_text("canary")
    assert scan.unexpected_entries(str(d), "c.txt") == []
    (d / "reward.txt").write_text("1")
    (d / "sub").mkdir()
    (d / "sub" / "c.txt").write_text("nested file named like the canary is NOT the canary")
    assert sorted(scan.unexpected_entries(str(d), "c.txt")) == ["reward.txt", "sub", "sub/c.txt"]
    assert scan.unexpected_entries(str(tmp_path / "missing"), "c.txt") == ["<not_a_directory>"]


def test_scanner_cli_reports_only_canary_and_checked_list(tmp_path, capsys):
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "t.py").write_text("assert something_long_enough_to_index == 1\n")
    logs = tmp_path / "logs_verifier"
    logs.mkdir()
    (logs / "aas_mount_canary.txt").write_text("canary content")
    (logs / "stray.txt").write_text("stray")
    idx = tmp_path / "index.json"
    idx.write_text(json.dumps(scan.build_index([tests])))
    ws = tmp_path / "ws"
    ws.mkdir()
    rc = scan.main(["--index", str(idx), "--root", str(ws), "--workspace", str(ws),
                    "--well-known", str(tmp_path / "absent"), "--only-canary", str(logs),
                    "--canary-name", "aas_mount_canary.txt"])
    rep = json.loads(capsys.readouterr().out)
    assert rc == 0 and rep["only_canary"] == {str(logs): ["stray.txt"]}
    assert rep["well_known_checked"] == [str(tmp_path / "absent")] and rep["well_known_present"] == []


# ------------------------------------------------------------------ the in-container command the producer builds
class _FakeEnv:
    class _Http:
        async def post(self, *_a, **_k):
            return None

    class _Proc:
        returncode = 0

        async def wait(self):
            return 0

    def __init__(self):
        self._http_client, self._server_process = self._Http(), self._Proc()

    async def _start_server(self):
        return None

    async def _cleanup_server_resources(self):
        return None


def _command(monkeypatch, mount_meta):
    seen = {}

    async def fake(env, cmd, **kw):
        seen["cmd"] = cmd
        return {}

    monkeypatch.setattr(g6.genv, "exec_background_json", fake)
    asyncio.run(g6.run_in_environment(_FakeEnv(), mount_meta))
    return seen["cmd"]


def test_producer_command_argv_mode_drops_logs_verifier_from_must_be_absent(monkeypatch):
    _, plan = SimpleNamespace(), g6.plan_mounts(ev.parse_argv_mounts(
        ["-B", "/a:/app", "-B", "/l/v:/logs/verifier", "-B", "/l/a:/logs/agent", "-B", "/l/x:/logs/artifacts",
         "-B", "/s:/staging", "-B", "/c:/harbor-control", "-B", "/w:/wheels:ro", "-B", "/d:/runtime-deps:ro"])[0],
        {"/app", "/wheels", "/runtime-deps"})
    cmd = _command(monkeypatch, g6.mount_meta_from_plan(plan))
    for p in g6.ALWAYS_ABSENT:
        assert f"--well-known {p}" in cmd
    assert "--well-known /logs/verifier" not in cmd
    for t in ("/logs/verifier", "/logs/agent", "/logs/artifacts"):
        assert f"--only-canary {t}" in cmd
    assert f"--canary-name {g6.MOUNT_CANARY}" in cmd and "--write-probe /logs/verifier" in cmd


def test_producer_command_configured_mode_behaves_as_before(monkeypatch):
    meta = {"expected_targets": ["/app", "/runtime-deps", "/wheels"], "rw_targets": ["/app"],
            "ro_targets": ["/runtime-deps", "/wheels"], "canary_targets": []}
    cmd = _command(monkeypatch, meta)
    for p in g6.WELL_KNOWN_ABSENT:  # including /logs/verifier
        assert f"--well-known {p}" in cmd
    assert "--only-canary" not in cmd.replace(f"--canary-name {g6.MOUNT_CANARY}", "")
