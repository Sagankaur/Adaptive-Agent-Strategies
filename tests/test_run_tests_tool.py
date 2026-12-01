"""Offline tests for the pilot-2 run_tests tool (environments/run_tests_tool.py).

The container side is simulated by a scripted fake environment (cluster behaviour is UNTESTED); the shell and
python snippets are additionally run locally where a POSIX shell, ``timeout`` and python3 exist.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from environments import run_tests_tool as rt

SECRET_TEST_TEXT = "SECRET-EXPECTED-VALUE-31415"


def _make_source(tmp_path: Path) -> Path:
    src = tmp_path / "tests"
    (src / ".meta").mkdir(parents=True, exist_ok=True)
    (src / ".meta" / "config.json").write_text("{}", encoding="utf-8")
    (src / ".meta" / "tests.toml").write_text("x=1", encoding="utf-8")
    (src / "test.sh").write_text("#!/bin/bash\necho 1 > /logs/verifier/reward.txt\n", encoding="utf-8")
    (src / "book_store_test.py").write_text(f"def test_a():\n    assert 1 == '{SECRET_TEST_TEXT}'\n", encoding="utf-8")
    (src / "test_utils.py").write_text("HELPER = 1\n", encoding="utf-8")
    (src / "book_store.py").write_text("# stub solution copy: must NOT be staged\n", encoding="utf-8")
    (src / "notes.txt").write_text("not a test", encoding="utf-8")
    return src


def test_stage_has_only_python_test_files(tmp_path):
    src = _make_source(tmp_path)
    stage = rt.build_stage(src, tmp_path / "stage")
    assert sorted(stage.test_files) == ["book_store_test.py", "test_utils.py"]
    assert sorted(p.name for p in (tmp_path / "stage").rglob("*") if p.is_file()) == sorted(stage.test_files)
    assert not (tmp_path / "stage" / "test.sh").exists() and not (tmp_path / "stage" / ".meta").exists()
    assert not (tmp_path / "stage" / "book_store.py").exists()  # a stub/solution file would overwrite the agent's work
    assert set(stage.sha256) == {
        hashlib.sha256((tmp_path / "stage" / f).read_bytes()).hexdigest() for f in stage.test_files
    }


def test_stage_refusals(tmp_path):
    with pytest.raises(rt.RunTestsUnavailable):
        rt.build_stage(tmp_path / "missing", tmp_path / "s1")
    empty = tmp_path / "empty"
    empty.mkdir()
    (empty / "readme.md").write_text("x", encoding="utf-8")
    with pytest.raises(rt.RunTestsUnavailable, match="no_test_files"):
        rt.build_stage(empty, tmp_path / "s2")
    big = tmp_path / "big"
    big.mkdir()
    (big / "a_test.py").write_bytes(b"#" * (rt.MAX_STAGE_BYTES + 1))
    with pytest.raises(rt.RunTestsUnavailable, match="stage_too_large"):
        rt.build_stage(big, tmp_path / "s3")


def test_stage_refuses_symlink(tmp_path):
    src = _make_source(tmp_path)
    try:
        os.symlink(src / "notes.txt", src / "link_test.py")
    except (OSError, NotImplementedError):
        pytest.skip("symlinks unavailable")
    with pytest.raises(rt.RunTestsUnavailable):
        rt.build_stage(src, tmp_path / "stage")


def test_parse_and_tail():
    out = ("collected\n=== short test summary info ===\nFAILED x - assert 1 == 2\n"
           "=== 2 failed, 22 passed, 1 skipped in 0.50s ===\n\naas_rt_status=ran\naas_rt_rc=1\n")
    parsed = rt.parse_run_output(out)
    assert parsed == {"status": "ran", "rc": 1, "summary_found": True, "passed": 22, "failed": 2, "errors": 0,
                      "skipped": 1, "shadowing_removed": 0}
    assert rt.parse_run_output("=== 3 passed, 1 error in 1s ===\naas_rt_status=ran\naas_rt_rc=0")["errors"] == 1
    assert rt.parse_run_output("nothing")["status"] is None
    text, truncated = rt.tail_for_model(out, 10_000)
    assert not truncated and "aas_rt_" not in text and text.endswith("===")
    text, truncated = rt.tail_for_model("x" * 100 + "END", 10)
    assert truncated and text.endswith("xxxxxxxEND") and text.startswith("[... earlier output omitted ...]")
    assert len(text) - len("[... earlier output omitted ...]\n") == 10


class FakeEnv:
    """Scripted container: records commands; behaviour is selected by the snippet marker in the command."""

    def __init__(self, *, run_stdout=None, run_exc=None, upload=True, clean="gone", residue=(40, 0, 0),
                 mkdir_rc=0, upload_exc=None, incomplete=0):
        self.incomplete = incomplete
        self.commands: list[str] = []
        self.uploads: list[tuple[str, str, list[str]]] = []
        self.run_stdout, self.run_exc, self.clean = run_stdout, run_exc, clean
        self.residue, self.mkdir_rc, self.upload_exc = residue, mkdir_rc, upload_exc
        if upload:
            self.upload_dir = self._upload_dir

    async def _upload_dir(self, source, target):
        if self.upload_exc:
            raise self.upload_exc
        self.uploads.append((str(source), target, sorted(p.name for p in Path(source).rglob("*") if p.is_file())))

    async def exec(self, command, *, timeout_sec):
        self.commands.append(command)
        if command.startswith("mkdir -m 700"):
            return SimpleNamespace(stdout="", stderr="", return_code=self.mkdir_rc)
        if "# aas-run-tests-cleanup" in command:
            return SimpleNamespace(stdout=f"aas_rt_clean={self.clean}\n", stderr="", return_code=0)
        if "# aas-run-tests-residue" in command:
            if self.residue is None:
                return SimpleNamespace(stdout="garbage", stderr="", return_code=0)
            s, h, e = self.residue
            payload = json.dumps({"hashed": s, "hits": h, "candidate_errors": e, "walk_errors": 0, "entries": 100,
                                  "incomplete": self.incomplete})
            return SimpleNamespace(stdout="aas_rt_residue=" + payload + "\n", stderr="", return_code=0)
        if "# aas-run-tests\n" in command:
            if self.run_exc:
                raise self.run_exc
            return SimpleNamespace(stdout=self.run_stdout, stderr="", return_code=0)
        raise AssertionError(f"unexpected command {command!r}")


PYTEST_OUT = (f"E   assert 1 == '{SECRET_TEST_TEXT}'\n=== 1 failed, 5 passed in 0.10s ===\n\n"
              "aas_rt_status=ran\naas_rt_rc=1\n")


def _tool(tmp_path, **kw):
    cfg = rt.RunTestsConfig(source_dir=_make_source(tmp_path), max_calls=kw.pop("max_calls", 2),
                            tail_chars=kw.pop("tail_chars", 3000), timeout_s=kw.pop("timeout_s", 60))
    return rt.RunTestsTool(cfg, scratch_factory=lambda: "/tmp/.aas_rt_fixed")


def _go(tool, env, remaining=1000.0):
    return asyncio.run(tool.run(env, remaining))


def test_successful_call_returns_tail_records_counts_only_and_cleans_up(tmp_path):
    tool = _tool(tmp_path, tail_chars=40)
    env = FakeEnv(run_stdout=PYTEST_OUT)
    result = _go(tool, env)
    assert result.cleanup_ok and result.return_code == 1
    assert len(result.model_text) <= 40 + len("[... earlier output omitted ...]\n")
    assert result.record["outcome"] == "ran" and result.record["passed"] == 5 and result.record["failed"] == 1
    assert result.record["truncated"] and result.record["output_chars"] == len(PYTEST_OUT)
    assert result.record["scratch_gone"] is True and result.record["residue_hits"] == 0
    assert result.record["residue_hashed"] == 40 and result.record["files_staged"] == 2
    assert SECRET_TEST_TEXT not in json.dumps(result.record)  # counts only: never output text
    # order: mkdir, (upload), run, cleanup, residue; scratch outside /app; only test files uploaded
    kinds = [c.split("\n")[0] for c in env.commands]
    assert kinds == ["mkdir -m 700 /tmp/.aas_rt_fixed", "# aas-run-tests", "# aas-run-tests-cleanup",
                     "# aas-run-tests-residue"]
    assert env.uploads[0][1] == "/tmp/.aas_rt_fixed/tests" and env.uploads[0][2] == ["book_store_test.py", "test_utils.py"]
    run_cmd = env.commands[1]
    assert "-p no:cacheprovider" in run_cmd and "PYTHONDONTWRITEBYTECODE=1" in run_cmd and "timeout -k 5 60" in run_cmd
    assert "--basetemp=" in run_cmd and 'cd "$S/work"' in run_cmd and "/logs" not in run_cmd
    assert not Path(env.uploads[0][0]).exists()  # host staging dir removed
    assert tool.summary()["calls"] == 1 and tool.summary()["last"]["failed"] == 1


def test_full_tail_when_short_and_secret_reaches_model_not_record(tmp_path):
    tool = _tool(tmp_path)
    result = _go(tool, FakeEnv(run_stdout=PYTEST_OUT))
    assert SECRET_TEST_TEXT in result.model_text  # the documented leak: failing output shows test content
    assert "aas_rt_" not in result.model_text and not result.record["truncated"]


def test_call_cap_refuses_without_touching_the_environment(tmp_path):
    tool = _tool(tmp_path, max_calls=1)
    env = FakeEnv(run_stdout=PYTEST_OUT)
    _go(tool, env)
    n = len(env.commands)
    second = _go(tool, env)
    assert second.record["outcome"] == "refused_cap" and second.return_code == 126 and len(env.commands) == n
    assert tool.summary()["refused_cap"] == 1 and tool.summary()["calls"] == 2


def test_no_time_left_refuses(tmp_path):
    env = FakeEnv(run_stdout=PYTEST_OUT)
    result = _go(_tool(tmp_path), env, remaining=3)
    assert result.record["outcome"] == "refused_time" and env.commands == []


def test_timeout_is_clamped_to_remaining_wall(tmp_path):
    env = FakeEnv(run_stdout=PYTEST_OUT)
    _go(_tool(tmp_path, timeout_s=200), env, remaining=300)
    assert f"timeout -k 5 {300 - rt.CALL_OVERHEAD_S} python3" in env.commands[1]
    assert "--noconftest" in env.commands[1] and "-type l" in env.commands[1] and "conftest.py" in env.commands[1]


def test_cleanup_failure_and_residue_hit_are_not_ok(tmp_path):
    assert not _go(_tool(tmp_path), FakeEnv(run_stdout=PYTEST_OUT, clean="remains")).cleanup_ok
    hit = _go(_tool(tmp_path), FakeEnv(run_stdout=PYTEST_OUT, residue=(10, 1, 0)))
    assert not hit.cleanup_ok and hit.record["residue_hits"] == 1
    unparsed = _go(_tool(tmp_path), FakeEnv(run_stdout=PYTEST_OUT, residue=None))
    assert not unparsed.cleanup_ok and unparsed.record["scan_incomplete"]  # a scan that did not run is not a pass
    budget = _go(_tool(tmp_path), FakeEnv(run_stdout=PYTEST_OUT, incomplete=1))
    assert not budget.cleanup_ok and budget.record["scan_incomplete"] and budget.record["residue_hits"] == 0
    unreadable = _go(_tool(tmp_path), FakeEnv(run_stdout=PYTEST_OUT, residue=(3, 0, 2)))
    assert not unreadable.cleanup_ok and unreadable.record["scan_incomplete"]  # candidate-sized file unreadable


def test_exec_timeout_records_timeout_and_still_cleans_up(tmp_path):
    env = FakeEnv(run_exc=asyncio.TimeoutError())
    result = _go(_tool(tmp_path), env)
    assert result.record["outcome"] == "exec_error" and result.record["timed_out"] and result.cleanup_ok
    assert any("# aas-run-tests-cleanup" in c for c in env.commands)


def test_pytest_timeout_return_code_flags_timeout(tmp_path):
    out = "partial\n\naas_rt_status=ran\naas_rt_rc=124\n"
    result = _go(_tool(tmp_path), FakeEnv(run_stdout=out))
    assert result.record["timed_out"] and result.record["rc"] == 124 and "time limit" in result.model_text


def test_no_upload_api_or_failed_upload_is_unavailable_and_cleans_when_touched(tmp_path):
    env = FakeEnv(run_stdout=PYTEST_OUT, upload=False)
    result = _go(_tool(tmp_path), env)
    assert result.record["outcome"] == "upload_failed" and env.commands == []  # nothing created, nothing to clean
    env2 = FakeEnv(run_stdout=PYTEST_OUT, upload_exc=RuntimeError("boom"))
    result2 = _go(_tool(tmp_path), env2)
    assert result2.record["outcome"] == "upload_failed"
    assert any("# aas-run-tests-cleanup" in c for c in env2.commands)  # the scratch dir existed: cleaned and scanned
    env3 = FakeEnv(run_stdout=PYTEST_OUT, mkdir_rc=1)
    assert _go(_tool(tmp_path), env3).record["outcome"] == "upload_failed"


def test_setup_status_from_script_is_an_outcome_not_a_crash(tmp_path):
    out = "aas_rt_status=workspace_too_large\n"
    result = _go(_tool(tmp_path), FakeEnv(run_stdout=out))
    assert result.record["outcome"] == "setup_workspace_too_large" and result.cleanup_ok


def test_missing_source_is_unavailable(tmp_path):
    cfg = rt.RunTestsConfig(source_dir=tmp_path / "nope", max_calls=2, tail_chars=100, timeout_s=10)
    env = FakeEnv(run_stdout=PYTEST_OUT)
    result = _go(rt.RunTestsTool(cfg), env)
    assert result.record["outcome"] == "unavailable" and env.commands == [] and result.cleanup_ok


# ----------------------------------------------------------------- the real snippets, run locally when possible
def _have(*names):
    return all(shutil.which(n) for n in names)


def test_residue_scan_script_counts_hash_hits(tmp_path):
    root = tmp_path / "r"
    root.mkdir()
    (root / "copy.py").write_bytes(b"secret test body")
    (root / "other.py").write_bytes(b"something else")
    digest = hashlib.sha256(b"secret test body").hexdigest()
    env = {**os.environ, "AAS_RT_ROOTS": str(root)}
    size = str(len(b"secret test body"))

    def scan(*args, **extra):
        out = subprocess.run([sys.executable, "-c", rt.RESIDUE_SCAN_PY, *args], env={**env, **extra},
                             capture_output=True, text=True, check=True).stdout
        return json.loads(out.split("aas_rt_residue=")[1])

    found = scan(digest, size)
    assert found["hits"] == 1 and found["hashed"] == 1 and found["incomplete"] == 0  # other.py: other size, not hashed
    assert scan("0" * 64, size)["hits"] == 0
    assert scan(digest, "999")["hashed"] == 0  # size filter
    assert scan(digest, size, AAS_RT_MAX_ENTRIES="1")["incomplete"] == 1  # global budget, reported distinctly
    assert scan(digest, size, AAS_RT_BUDGET_S="-1")["incomplete"] == 1  # time budget


def test_scripts_pass_bash_syntax_check():
    bash = shutil.which("bash")
    if not bash:
        pytest.skip("no bash")
    for script in (rt.run_script("/tmp/.aas_rt_x", ("a_test.py",), 60), rt.cleanup_script("/tmp/.aas_rt_x"),
                   rt.residue_command(("a" * 64,), (10,))):
        assert subprocess.run([bash, "-n"], input=script, text=True, capture_output=True).returncode == 0


@pytest.mark.skipif(sys.platform == "win32", reason="runs the real sh snippets against a POSIX temp dir")
@pytest.mark.skipif(not _have("sh", "timeout", "python3"), reason="needs sh, timeout, python3")
def test_real_scripts_leave_app_untouched_and_delete_scratch(tmp_path):
    pytest.importorskip("pytest")
    app = tmp_path / "app"
    app.mkdir()
    (app / "book_store.py").write_text("def total(x):\n    return 0\n", encoding="utf-8")
    # shadowing / hook files an agent could create: none of them may break or steer the run
    (app / "json.py").write_text("raise RuntimeError('shadowed json')\n", encoding="utf-8")
    (app / "pytest.py").write_text("raise RuntimeError('shadowed pytest')\n", encoding="utf-8")
    (app / "conftest.py").write_text("raise RuntimeError('agent conftest')\n", encoding="utf-8")
    src = tmp_path / "tests"
    src.mkdir()
    (src / "book_store_test.py").write_text(
        "from book_store import total\n\ndef test_total():\n    assert total([1]) == 8\n", encoding="utf-8")
    stage = rt.build_stage(src, tmp_path / "stage")
    scratch = str(tmp_path / "scratch")
    os.makedirs(scratch + "/tests")
    for f in stage.test_files:
        shutil.copy(tmp_path / "stage" / f, scratch + "/tests/" + f)
    before = sorted(p.name for p in app.rglob("*"))
    run = subprocess.run(["sh", "-c", rt.run_script(scratch, stage.test_files, 60, app_dir=str(app))],
                         capture_output=True, text=True)
    parsed = rt.parse_run_output(run.stdout + run.stderr)
    assert parsed["status"] == "ran" and parsed["failed"] == 1 and parsed["rc"] == 1
    assert parsed["shadowing_removed"] == 1 and "shadowed" not in run.stdout  # pytest.py removed; json.py ignored
    assert sorted(p.name for p in app.rglob("*")) == before  # no cache, no bytecode, no test file in /app
    clean = subprocess.run(["sh", "-c", rt.cleanup_script(scratch)], capture_output=True, text=True).stdout
    assert "aas_rt_clean=gone" in clean and not os.path.exists(scratch)


def test_cancelled_cleanup_leaves_cleanup_not_ok(tmp_path):
    class Hang(FakeEnv):
        async def exec(self, command, *, timeout_sec):
            if "# aas-run-tests-cleanup" in command:
                raise asyncio.CancelledError()
            return await super().exec(command, timeout_sec=timeout_sec)

    tool = _tool(tmp_path)
    with pytest.raises(asyncio.CancelledError):
        _go(tool, Hang(run_stdout=PYTEST_OUT))
    assert tool.records[-1]["cleanup_ok"] is False and tool.summary()["cleanup_failed"] == 1


def test_refused_and_unavailable_records_are_not_cleanup_failures(tmp_path):
    tool = _tool(tmp_path, max_calls=1)
    env = FakeEnv(run_stdout=PYTEST_OUT)
    _go(tool, env)  # ran
    cap = _go(tool, env)  # 2nd call: over the cap
    near_wall = _go(_tool(tmp_path), env, remaining=rt.MIN_REMAINING_WALL_S - 1)
    for r in (cap, near_wall):
        assert r.cleanup_ok and r.record["cleanup_ok"] is True and r.record["scratch_gone"] is True
    s = tool.summary()
    assert s["cleanup_failed"] == 0 and s["scan_incomplete"] == 0 and s["refused_cap"] == 1 and s["unavailable"] == 0
    assert tool.records[1]["cleanup_ok"] is True
    # a staging failure (no tests) never touched the container: not a cleanup failure either
    empty = rt.RunTestsTool(rt.RunTestsConfig(tmp_path / "nope", 3, 100, 10))
    _go(empty, FakeEnv(run_stdout=PYTEST_OUT))
    assert empty.summary()["cleanup_failed"] == 0 and empty.summary()["unavailable"] == 1


def test_worst_case_call_duration_fits_the_wall_budget_by_construction():
    assert rt.CALL_OVERHEAD_S == 230 and rt.MIN_REMAINING_WALL_S == 240
    # every exec of one call runs under a timeout whose sum is CALL_OVERHEAD_S plus the pytest timeout
    bound = (rt.SETUP_TIMEOUT_S + rt.UPLOAD_TIMEOUT_S + rt.PREP_TIMEOUT_S + rt.KILL_GRACE_S + rt.RM_TIMEOUT_S
             + rt.SCAN_EXEC_TIMEOUT_S)
    assert bound == rt.CALL_OVERHEAD_S


def test_unstaged_unexpected_files_are_counted(tmp_path):
    src = _make_source(tmp_path)
    (src / "data.json").write_text("{}", encoding="utf-8")  # a support file the real verifier might need
    stage = rt.build_stage(src, tmp_path / "stage")
    assert stage.unstaged_unexpected == 3  # book_store.py, notes.txt and data.json are not test-named python files
