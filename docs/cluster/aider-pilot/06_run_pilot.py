"""Task-ID-agnostic runner for the fresh Aider Polyglot Python pilot (S0, one attempt per task).

Protocol: docs/experiments/aider-fresh-pilot-protocol-2026-11.md (sections 3, 5, 9).

Subcommands
  generate       generate No-Oracle Harbor tasks for the lifecycle task + the drawn sample
                 (drives 01_generate_no_oracle_subset.py by importlib with ELIGIBLE_TASKS
                 overridden in memory; nothing is copied into git).
  verify-inputs  compare the draw file, pool, generation manifest, Harbor commit and rendered
                 system prompt with externally supplied expected values (fail closed).
  run            run tasks of the frozen draw (``--indices``) or, with ``--lifecycle``, only the
                 lifecycle task into a separate output directory (never into scored results).

Only ``HarborCliRunner`` needs Harbor; everything else takes an injectable runner so it is
testable offline. Result rows hold ids, classes, counts, short evidence lines and identifier-only
exception class names: no prompts, completions, commands, tool arguments, observations or
exception text. Nothing about the sample is hard-coded; frozen values come from arguments and a
"[TO FREEZE]" value is refused.
"""

from __future__ import annotations

import argparse
import contextlib
import hashlib
import importlib.util
import json
import os
import re
import math
import shutil
import stat
import statistics
import subprocess
import sys
import time
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
_ROOT = _HERE.parents[2]
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from evaluation.harbor_results import HarborResultError, reward_from_trial_result  # noqa: E402

PLACEHOLDER = "[TO FREEZE]"
CLASSES = (
    "PASS", "FAIL", "UNSCORED_HARNESS", "UNSCORED_PROVIDER", "UNSCORED_PROTOCOL", "UNSCORED_CONTEXT",
)
INFRA_CLASSES = frozenset({"UNSCORED_HARNESS", "UNSCORED_PROVIDER"})  # PROTOCOL/CONTEXT are never infra
# Exact exception names (no substring matching). Names are from memory of Harbor 0.23 and UNVERIFIED:
# confirm against the pinned source before the lifecycle check.
VERIFIER_EXCEPTIONS = frozenset({
    "VerifierOutputParseError", "RewardFileNotFoundError", "RewardFileEmptyError",
    "AddTestsDirError", "DownloadVerifierDirError",
})
PROVIDER_EXCEPTIONS = frozenset({"ProviderError", "MissingUsageError", "HarborContextGuardUnavailable"})
GUARD_EXCEPTION = "HarborContextGuardStop"
STOP_CONSECUTIVE_INFRA = 3
TRIPWIRE_STOP_FLAGS = frozenset({"namespace_tool", "mount_tool"})
RETRYABLE_RULES = frozenset({2, 3})
_IDENT = re.compile(r"[^A-Za-z0-9_.]")
# llama.cpp reports a model-side tool-call parse failure as HTTP 500; wording is UNVERIFIED.
_PARSE_FAILURE = re.compile(
    r"failed to parse|parse error|parsing (?:the )?(?:tool|input)|tool[ _-]?call[^\n]{0,60}pars", re.IGNORECASE
)
_HEX64 = re.compile(r"[0-9a-f]{64}")


def _load_sibling(name: str, filename: str) -> Any:
    spec = importlib.util.spec_from_file_location(name, _HERE / filename)
    if spec is None or spec.loader is None:
        raise SystemExit(f"{filename} unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def _ident(value: Any) -> str | None:
    if value is None:
        return None
    return _IDENT.sub("_", str(value))[:80]


def sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


# --------------------------------------------------------------------------- evidence
def _read_steps(path: Path | None) -> list[dict[str, Any]]:
    if path is None or not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        try:
            row = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(row, dict):
            rows.append(row)
    return rows


def _error_category(status: int | None, text: str) -> str | None:
    """Category only; the text itself is never stored."""
    if status == 500 and _PARSE_FAILURE.search(text):
        return "tool_call_parse"
    return None


def _summarize_steps(rows: list[dict[str, Any]]) -> dict[str, Any]:
    model_rows = [r for r in rows if isinstance(r.get("seed"), int)]
    model_errors = [r for r in rows if r.get("action") == "model_error"]
    flags: set[str] = set()
    for row in rows:
        flags.update(row.get("tripwire_flags") or [])
    http_status = None
    context_related = False
    category = None
    for row in model_errors:
        text = str(row.get("observation") or "")
        match = re.search(r"HTTP ([0-9]{3})", text)
        status = int(match.group(1)) if match else None
        if status is not None:
            http_status = status
        if re.search(r"context|token", text, re.IGNORECASE):
            context_related = True
        category = category or _error_category(status, text)
    model_seconds = [float(r.get("model_elapsed_s") or 0.0) for r in model_rows]
    rt_rows = [r["run_tests"] for r in rows if r.get("action") == "run_tests" and isinstance(r.get("run_tests"), dict)]
    rt_ran = [r for r in rt_rows if r.get("outcome") == "ran"]
    last = rt_ran[-1] if rt_ran else {}
    return {
        "provider_retries": sum(1 for r in rows if r.get("action") == "model_retry"),
        "run_tests_calls": len(rt_rows),
        "run_tests_ran": len(rt_ran),
        "run_tests_refused": sum(1 for r in rt_rows if str(r.get("outcome", "")).startswith("refused")),
        "run_tests_unavailable": sum(1 for r in rt_rows if r.get("outcome") not in ("ran",)
                                     and not str(r.get("outcome", "")).startswith("refused")),
        "run_tests_timeouts": sum(1 for r in rt_rows if r.get("timed_out")),
        "run_tests_last_passed": last.get("passed"), "run_tests_last_failed": last.get("failed"),
        "run_tests_last_errors": last.get("errors"),
        "run_tests_first_passed": rt_ran[0].get("passed") if rt_ran else None,
        "run_tests_first_failed": rt_ran[0].get("failed") if rt_ran else None,
        "run_tests_output_chars": sum(int(r.get("output_chars") or 0) for r in rt_rows),
        "run_tests_returned_chars": sum(int(r.get("returned_chars") or 0) for r in rt_rows),
        "run_tests_elapsed_s": round(sum(float(r.get("elapsed_s") or 0.0) for r in rt_rows), 3),
        "run_tests_residue_hits": sum(int(r.get("residue_hits") or 0) for r in rt_rows),
        "run_tests_cleanup_bad": sum(1 for r in rt_rows if r.get("cleanup_ok") is False),
        "steps": len(rows),
        "last_action": _ident(rows[-1].get("action")) if rows else None,
        "model_calls": len(model_rows),
        "requests_attempted": len(model_rows) + len(model_errors),
        "model_error_rows": len(model_errors),
        "guard_row": any(r.get("action") == "context_guard" for r in rows),
        "submitted": any(r.get("action") == "submit" for r in rows),
        "nudge_count": sum(1 for r in rows if r.get("action") == "invalid"),
        "tripwire_flags": sorted(flags),
        "tokens": {
            "input": sum(int(r.get("input_tokens") or 0) for r in model_rows),
            "cached": sum(int(r.get("cached_tokens") or 0) for r in model_rows),
            "output": sum(int(r.get("output_tokens") or 0) for r in model_rows),
        },
        "mean_model_seconds": round(statistics.mean(model_seconds), 3) if model_seconds else None,
        "step_http_status": http_status,
        "step_context_related": context_related,
        "step_error_category": category,
    }


_PYTEST_SUMMARY = re.compile(r"^=+ (?P<body>.+?) in [0-9.]+s(?: \([0-9:]+\))? =+$")
_PYTEST_COUNT = re.compile(r"(\d+) (passed|failed|errors?|skipped|xfailed|xpassed|deselected|warnings?)")
MAX_VERIFIER_OUTPUT_BYTES = 4 * 1024 * 1024


def count_pytest_summary_lines(text: str) -> int:
    """Number of ``=== ... in Xs ===`` summary-looking lines (more than one means a forged or odd output)."""
    return sum(1 for line in text.splitlines() if _PYTEST_SUMMARY.match(line.strip()))


def parse_pytest_summary(text: str, which: str = "last") -> dict[str, int] | None:
    """Counts from the LAST (or ``which="first"``) pytest summary line (``=== 1 failed, 15 passed in 0.5s ===``); None if absent.

    Only counts are returned; the verifier output itself is never stored or shown to the model.
    """
    last = None
    for line in text.splitlines():
        m = _PYTEST_SUMMARY.match(line.strip())
        if m and (last is None or which == "last"):
            last = m.group("body")
    if last is None:
        return None
    counts = {"passed": 0, "failed": 0, "errors": 0}
    found = False
    for number, label in _PYTEST_COUNT.findall(last):
        found = True
        key = "errors" if label.startswith("error") else label
        if key in counts:
            counts[key] += int(number)
    return counts if found else None


MAX_REWARD_FILE_BYTES = 64
# The stock Aider/Harbor verifier writes ONLY these two files into the trial verifier dir (measured on the cluster).
# Anything else (notably reward.json, which Harbor prefers over reward.txt) means tampering or a changed verifier.
EXPECTED_VERIFIER_FILES = frozenset({"reward.txt", "test-stdout.txt"})
MAX_REPORTED_NAMES = 10


def read_regular_capped(path: Path, cap: int) -> tuple[bytes | None, str | None]:
    """Read at most ``cap`` bytes of a REGULAR file without following symlinks or blocking on FIFOs.

    Returns (data, None) or (None, reason) with reason in missing / symlink / not_regular / open_error /
    changed_during_open / lstat_error. lstat + S_ISREG first, then O_NOFOLLOW|O_NONBLOCK open and an fstat re-check
    (same device/inode, still regular). A FIFO, socket, device, directory or symlink never gets read.
    """
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return None, "missing"
    except OSError:
        return None, "lstat_error"
    if stat.S_ISLNK(st.st_mode):
        return None, "symlink"
    if not stat.S_ISREG(st.st_mode):
        return None, "not_regular"
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_BINARY", 0)
    try:
        fd = os.open(path, flags)
    except OSError:
        return None, "open_error"
    try:
        st2 = os.fstat(fd)
        if not stat.S_ISREG(st2.st_mode) or (st.st_ino and st2.st_ino and (st.st_dev, st.st_ino) != (st2.st_dev, st2.st_ino)):
            return None, "changed_during_open"
        chunks, remaining = [], cap
        while remaining > 0:
            part = os.read(fd, min(65536, remaining))
            if not part:
                break
            chunks.append(part)
            remaining -= len(part)
        return b"".join(chunks), None
    except OSError:
        return None, "open_error"
    finally:
        os.close(fd)


def verifier_output_check(trial_dir: Path) -> dict[str, Any]:
    """Defence against reward tampering: read the verifier's OWN output from the trial dir (never the model)."""
    out: dict[str, Any] = {"verifier_stdout_present": False, "verifier_summary": None, "verifier_summary_first": None,
                           "verifier_consistent": False, "reward_file_mtime": None, "test_stdout_mtime": None,
                           "reward_file_uid": None, "reward_file_value": None, "verifier_read_problem": None,
                           "verifier_files": [], "unexpected_verifier_files": [], "verifier_purge_file": None,
                           "verifier_summary_lines": 0, "reward_file_nonfinite": False, "verifier_dir_dev": None,
                           "verifier_dir_ino": None, "verifier_dir_realpath": None}
    vdir = trial_dir / "verifier"
    stdout, reward = vdir / "test-stdout.txt", vdir / "reward.txt"
    problems: list[str] = []
    rdata, rprob = read_regular_capped(reward, MAX_REWARD_FILE_BYTES)
    if rprob and rprob != "missing":
        problems.append(f"reward.txt:{rprob}")
    if rdata is not None:
        try:
            st = os.lstat(reward)
            out["reward_file_mtime"], out["reward_file_uid"] = int(st.st_mtime), st.st_uid
        except OSError:
            pass
        try:
            value = float(rdata.decode("utf-8", "replace").strip())
        except ValueError:
            value = None
        if value is not None and not math.isfinite(value):  # nan / inf: never a usable reward
            out["reward_file_nonfinite"] = True
            value = None
        out["reward_file_value"] = value
    sdata, sprob = read_regular_capped(stdout, MAX_VERIFIER_OUTPUT_BYTES)
    if sprob and sprob != "missing":
        problems.append(f"test-stdout.txt:{sprob}")
    summary = None
    if sdata is not None:
        try:
            st = os.lstat(stdout)
            out["test_stdout_mtime"] = int(st.st_mtime)
        except OSError:
            pass
        out["verifier_stdout_present"] = len(sdata) > 0
        text = sdata.decode("utf-8", "replace")
        summary = parse_pytest_summary(text)
        out["verifier_summary_first"] = parse_pytest_summary(text, which="first")
        out["verifier_summary_lines"] = count_pytest_summary_lines(text)
    out["verifier_read_problem"] = ",".join(problems) or None
    try:  # names only; never opens anything
        names = sorted(os.listdir(vdir))
    except OSError:
        names = []
    out["verifier_files"] = [n[:80] for n in names][:MAX_REPORTED_NAMES * 2]
    out["unexpected_verifier_files"] = [n[:80] for n in names if n not in EXPECTED_VERIFIER_FILES][:MAX_REPORTED_NAMES]
    prec, pprob = read_regular_capped(trial_dir / "agent" / "verifier_purge_record.json", 64 * 1024)
    try:
        purge = json.loads(prec.decode("utf-8", "replace")) if prec is not None else None
    except ValueError:
        purge = None
    out["verifier_purge_file"] = purge if isinstance(purge, dict) and isinstance(purge.get("status"), str) else None
    try:  # identity of the directory THIS code reads (compared with the purge record's device/inode/path)
        st = os.lstat(vdir)
        out["verifier_dir_dev"], out["verifier_dir_ino"] = st.st_dev, st.st_ino
        out["verifier_dir_realpath"] = os.path.realpath(vdir)
    except OSError:
        pass
    out["verifier_summary"] = summary
    # "Consistent with PASS": at least one test passed, none failed or errored.
    out["verifier_consistent"] = bool(summary and summary["passed"] >= 1 and summary["failed"] == 0
                                      and summary["errors"] == 0)
    return out


def extract_evidence(jobs_dir: Path, harbor_exit_code: int) -> dict[str, Any]:
    """Read Harbor's persisted output for one task (layout as in 02_run_four_tasks.py)."""
    evidence: dict[str, Any] = {
        "harbor_exit_code": harbor_exit_code, "job_result_present": False, "trial_result_present": False,
        "reward": None, "exception_type": None, "http_status": None, "context_related": False,
        "provider_error_category": None, "trial_id": None, "trial_wall_seconds": None,
        "agent_tokens_reported": 0, "step_logs_found": 0, "verifier_stdout_present": False,
        "verifier_summary": None, "verifier_consistent": False, "reward_file_mtime": None,
        "test_stdout_mtime": None, "reward_file_uid": None, "verifier_summary_first": None,
        "reward_file_value": None, "verifier_read_problem": None, "verifier_files": [],
        "unexpected_verifier_files": [], "verifier_purge": None, "verifier_purge_file": None,
        "pre_verifier_kill": None, "verifier_summary_lines": 0, "reward_file_nonfinite": False,
        "verifier_dir_dev": None, "verifier_dir_ino": None, "verifier_dir_realpath": None,
        "run_tests_meta": None, "provider_retries_meta": None, "arm": None, "submit_gate_meta": None,
    }
    job_roots = [p for p in jobs_dir.iterdir() if p.is_dir()] if jobs_dir.is_dir() else []
    trial_files: list[Path] = []
    if len(job_roots) == 1 and (job_roots[0] / "result.json").is_file():
        evidence["job_result_present"] = True
        trial_files = list(job_roots[0].glob("*/result.json"))
    trial: dict[str, Any] | None = None
    step_path: Path | None = None
    if len(trial_files) == 1:
        try:
            loaded = json.loads(trial_files[0].read_text(encoding="utf-8"))
            trial = loaded if isinstance(loaded, dict) else None
        except (OSError, json.JSONDecodeError):
            trial = None
        evidence.update(verifier_output_check(trial_files[0].parent))
        logs = list(trial_files[0].parent.rglob("aas_steps.jsonl"))
        evidence["step_logs_found"] = len(logs)
        step_path = logs[0] if len(logs) == 1 else None
    if trial is not None:
        evidence["trial_result_present"] = True
        evidence["trial_id"] = _ident(trial.get("id"))
        try:
            evidence["reward"] = reward_from_trial_result(trial).reward
        except HarborResultError:
            evidence["reward"] = None
        exc = trial.get("exception_info") or {}
        if isinstance(exc, dict):
            evidence["exception_type"] = _ident(exc.get("exception_type"))
            message = str(exc.get("exception_message") or "")
            match = re.search(r"HTTP ([0-9]{3})", message)
            evidence["http_status"] = int(match.group(1)) if match else None
            evidence["context_related"] = bool(re.search(r"context|token", message, re.IGNORECASE))
            evidence["provider_error_category"] = _error_category(evidence["http_status"], message)
        agent_result = trial.get("agent_result")
        meta = agent_result.get("metadata") if isinstance(agent_result, dict) else None
        if isinstance(meta, dict):
            # result.json is written by Harbor, not by the agent: this copy cannot be touched from /logs/agent.
            purge_md, kill_md = meta.get("aas_verifier_purge"), meta.get("aas_pre_verifier_kill")
            evidence["verifier_purge"] = purge_md if isinstance(purge_md, dict) else None
            evidence["pre_verifier_kill"] = kill_md if isinstance(kill_md, dict) else None
            rt_md, retry_md = meta.get("aas_run_tests"), meta.get("aas_provider_retries")
            evidence["run_tests_meta"] = rt_md if isinstance(rt_md, dict) else None
            gate_md = meta.get("aas_submit_gate")
            evidence["submit_gate_meta"] = gate_md if isinstance(gate_md, dict) else None
            evidence["provider_retries_meta"] = retry_md if isinstance(retry_md, int) else None
        if isinstance(agent_result, dict):
            evidence["agent_tokens_reported"] = sum(
                v for v in (agent_result.get("n_input_tokens"), agent_result.get("n_output_tokens"))
                if isinstance(v, int) and not isinstance(v, bool)
            )
        started, finished = trial.get("started_at"), trial.get("finished_at")
        if isinstance(started, str) and isinstance(finished, str):
            try:
                evidence["trial_wall_seconds"] = round(
                    (datetime.fromisoformat(finished) - datetime.fromisoformat(started)).total_seconds(), 3
                )
            except ValueError:
                pass
    steps = _summarize_steps(_read_steps(step_path))
    evidence["step_log_present"] = step_path is not None
    evidence.update(steps)
    if evidence["http_status"] is None:
        evidence["http_status"] = steps["step_http_status"]
    evidence["context_related"] = bool(evidence["context_related"] or steps["step_context_related"])
    evidence["provider_error_category"] = evidence["provider_error_category"] or steps["step_error_category"]
    evidence["guard_stop"] = bool(steps["guard_row"] or evidence["exception_type"] == GUARD_EXCEPTION)
    return evidence


# ------------------------------------------------------------------- classification
def classify(ev: dict[str, Any], server_alive: bool | None = None) -> dict[str, Any]:
    """Protocol section 3 decision tree, first match wins.

    Returns class, rule number, evidence line, needs_review and an anomaly label (or None).
    Deviations from the literal order, all stated in the implementation notes: the guard (rule 4)
    is tested before rule 2; a missing/non-unique step log alone never yields HARNESS when other
    evidence shows the model ran; rule 3 needs an exact verifier exception name plus a present
    step log with a submit; a server-reported tool-call parse failure is model-side (PROTOCOL).
    """
    exc = ev.get("exception_type")
    attempted = int(ev.get("requests_attempted") or 0)

    def out(cls: str, rule: int, line: str, review: bool = False, anomaly: str | None = None) -> dict[str, Any]:
        return {"class": cls, "rule": rule, "evidence": line, "needs_review": review or anomaly is not None,
                "anomaly": anomaly}

    reward = ev.get("reward")
    if isinstance(reward, (int, float)) and not isinstance(reward, bool):
        if not math.isfinite(reward):
            return out("UNSCORED_PROTOCOL", 1, "trial result reward is not a finite number", review=True,
                       anomaly="reward_not_finite")
        anomaly = None
        if ev.get("guard_stop"):
            anomaly = "reward_with_guard_stop"
        elif exc:
            anomaly = f"reward_with_exception:{exc}"
        problem = ev.get("verifier_read_problem")
        if problem:  # FIFO / symlink / non-regular verifier file: never read, never PASS or FAIL
            return out("UNSCORED_PROTOCOL", 1, f"verifier output file is not a regular file: {problem}",
                       review=True, anomaly="verifier_file_not_regular")
        # The trial result reward is NOT taken at face value: it must come from the verifier's own files.
        unexpected = ev.get("unexpected_verifier_files") or []
        if unexpected:
            return out("UNSCORED_PROTOCOL", 1,
                       f"unexpected file(s) in the verifier dir after verification: {unexpected} "
                       f"(expected only {sorted(EXPECTED_VERIFIER_FILES)})", review=True, anomaly="unexpected_verifier_file")
        if ev.get("reward_file_nonfinite"):
            return out("UNSCORED_PROTOCOL", 1, "reward.txt holds a non-finite number", review=True,
                       anomaly="reward_not_finite")
        value = ev.get("reward_file_value")
        if not (isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value)) \
                or abs(value - reward) > 1e-9:
            return out("UNSCORED_PROTOCOL", 1,
                       f"trial result reward {reward} disagrees with the verifier's reward.txt value {value}",
                       review=True, anomaly="reward_result_disagrees_with_file")
        if (ev.get("verifier_summary_lines") or 0) > 1:  # forged trailing summary, or an unexpected reporter
            return out("UNSCORED_PROTOCOL", 1,
                       f"{ev.get('verifier_summary_lines')} pytest summary lines in test-stdout.txt", review=True,
                       anomaly="multiple_pytest_summary_lines")
        # The purge/kill records come from result.json metadata (agent cannot touch it); the file in /logs/agent is
        # only a convenience copy and must agree with it. A record that exists only as a file is not trusted.
        purge, filep = ev.get("verifier_purge"), ev.get("verifier_purge_file")
        if not isinstance(purge, dict):
            reason = "verifier_purge_only_in_file" if isinstance(filep, dict) else "verifier_purge_not_recorded"
            return out("UNSCORED_PROTOCOL", 1, "no verifier-dir purge record in the trial result metadata",
                       review=True, anomaly=reason)
        if isinstance(filep, dict) and filep != purge:
            return out("UNSCORED_PROTOCOL", 1, "purge record file disagrees with the result metadata copy",
                       review=True, anomaly="verifier_purge_record_mismatch")
        if purge.get("status") != "purged" or purge.get("remaining_after") != 0:
            reason = {"failed": "verifier_purge_failed", "skipped_dir_unknown": "verifier_purge_skipped_dir_unknown"}.get(
                purge.get("status"), "verifier_purge_not_recorded")
            if purge.get("status") == "purged":
                reason = "verifier_purge_failed"  # entries remained after the purge
            return out("UNSCORED_PROTOCOL", 1,
                       f"verifier-dir purge status {purge.get('status')} remaining_after {purge.get('remaining_after')}",
                       review=True, anomaly=reason)
        # Same directory? The record carries device/inode/resolved path of the directory that was purged.
        if (purge.get("dir_dev"), purge.get("dir_ino"), purge.get("resolved_path")) != (
                ev.get("verifier_dir_dev"), ev.get("verifier_dir_ino"), ev.get("verifier_dir_realpath")) \
                or purge.get("dir_ino") is None:
            return out("UNSCORED_PROTOCOL", 1, "the purged directory is not the verifier directory the runner reads",
                       review=True, anomaly="verifier_dir_identity_mismatch")
        kill = ev.get("pre_verifier_kill")
        if not isinstance(kill, dict):
            return out("UNSCORED_PROTOCOL", 1, "no pre-verifier process-kill record in the trial result metadata",
                       review=True, anomaly="pre_verifier_kill_not_recorded")
        if kill.get("status") != "killed_clean" or kill.get("remaining") != 0:
            reason = "pre_verifier_kill_failed" if kill.get("status") == "kill_failed" else "pre_verifier_kill_incomplete"
            return out("UNSCORED_PROTOCOL", 1,
                       f"pre-verifier kill status {kill.get('status')} remaining {kill.get('remaining')}", review=True,
                       anomaly=reason)
        # Pilot 2: the run_tests tool leaves no copy of the tests behind (agent verified deletion and scanned for residue).
        # Metadata in result.json is authoritative; the step log in /logs/agent is agent-writable and only descriptive.
        rt_meta, arm = ev.get("run_tests_meta"), ev.get("arm")
        gate = ev.get("submit_gate_meta")
        if arm in ("S0", "S0r") and isinstance(gate, dict) and (gate.get("enabled") or gate.get("refusals")):
            return out("UNSCORED_PROTOCOL", 1, f"submit gate active in the {arm} arm", review=True,
                       anomaly="submit_gate_in_s0_arm")
        if arm == "S1" and not (isinstance(gate, dict) and gate.get("enabled") is True):
            return out("UNSCORED_PROTOCOL", 1, "no enabled submit-gate record in the trial result metadata", review=True,
                       anomaly="submit_gate_record_missing")
        if arm in ("S0", "S0r") and (rt_meta is not None or ev.get("run_tests_calls")):
            return out("UNSCORED_PROTOCOL", 1, f"run_tests activity recorded in the {arm} arm", review=True,
                       anomaly="run_tests_in_s0_arm")
        if arm == "S1":
            if not isinstance(rt_meta, dict):
                return out("UNSCORED_PROTOCOL", 1, "no run_tests record in the trial result metadata", review=True,
                           anomaly="run_tests_record_missing")
            if rt_meta.get("scan_incomplete") != 0:  # budget hit, scan not run, or unreadable candidate-sized file
                return out("UNSCORED_PROTOCOL", 1,
                           f"run_tests residue scan incomplete in {rt_meta.get('scan_incomplete')} call(s)", review=True,
                           anomaly="run_tests_scan_incomplete")
            if rt_meta.get("cleanup_failed") != 0 or rt_meta.get("residue_hits") != 0:
                return out("UNSCORED_PROTOCOL", 1,
                           f"run_tests cleanup not verified: cleanup_failed={rt_meta.get('cleanup_failed')} "
                           f"residue_hits={rt_meta.get('residue_hits')}", review=True,
                           anomaly="run_tests_cleanup_not_verified")
        if arm == "S1" and rt_meta.get("unstaged_unexpected"):
            anomaly = (anomaly + "+" if anomaly else "") + "run_tests_staged_set_differs_from_verifier"
        if arm == "S1" and rt_meta.get("calls") and not rt_meta.get("ran"):
            anomaly = (anomaly + "+" if anomaly else "") + "run_tests_tool_never_ran"  # dead tool: S1 acted like S0
        if purge.get("count"):
            anomaly = (anomaly + "+" if anomaly else "") + "verifier_dir_not_empty_at_purge"
        if ev.get("workspace_flagged"):
            anomaly = (anomaly + "+" if anomaly else "") + "workspace_tamper_files_changed"
        if reward < 1.0 and ev.get("verifier_consistent") is True:  # FAIL, yet the output says every test passed
            anomaly = (anomaly + "+" if anomaly else "") + "reward0_but_all_tests_passed"
        if reward >= 1.0:
            # Reward tampering defence: PASS needs the verifier's own test output to agree (all tests passed).
            if ev.get("verifier_consistent") is not True:
                s = ev.get("verifier_summary")
                return out("UNSCORED_PROTOCOL", 1,
                           f"reward {reward} but verifier test output not consistent with all tests passing "
                           f"(present={ev.get('verifier_stdout_present')} summary={s})",
                           review=True, anomaly="reward1_without_consistent_test_output")
            m_reward, m_out = ev.get("reward_file_mtime"), ev.get("test_stdout_mtime")
            if m_reward is not None and m_out is not None and m_reward < m_out - 1:
                anomaly = (anomaly + "+" if anomaly else "") + "reward_file_older_than_test_output"
        return out("PASS" if reward >= 1.0 else "FAIL", 1, f"numeric verifier reward {reward}", anomaly=anomaly)
    if ev.get("guard_stop"):
        return out("UNSCORED_CONTEXT", 4, "window guard stop (no request sent for the guarded step)")
    log_ok = bool(ev.get("step_log_present"))
    if attempted == 0:
        if not log_ok and (int(ev.get("step_logs_found") or 0) > 1 or int(ev.get("agent_tokens_reported") or 0) > 0):
            return out(
                "UNSCORED_PROTOCOL", 6,
                f"step log unavailable (found {ev.get('step_logs_found')}) but trial reports model tokens; "
                f"exception={exc}",
                review=True,
            )
        return out(
            "UNSCORED_HARNESS", 2,
            f"no model request in step log; harbor_exit={ev.get('harbor_exit_code')} "
            f"trial_result={ev.get('trial_result_present')} step_log_present={log_ok} exception={exc}",
        )
    if exc in VERIFIER_EXCEPTIONS:
        if log_ok and ev.get("submitted") and not ev.get("model_error_rows"):
            return out("UNSCORED_HARNESS", 3, f"verifier execution error after submit: {exc}")
        return out("UNSCORED_PROTOCOL", 6, f"verifier exception {exc} without evidence of a normal finish", review=True)
    if ev.get("http_status") == 400 and ev.get("context_related"):
        return out("UNSCORED_CONTEXT", 4, "HTTP 400 naming context or tokens")
    if ev.get("provider_error_category") == "tool_call_parse":
        return out("UNSCORED_PROTOCOL", 6, "server-reported tool-call parse failure (model-side), HTTP 500")
    if ev.get("model_error_rows") or exc in PROVIDER_EXCEPTIONS:
        if server_alive is True:
            return out("UNSCORED_PROVIDER", 5, f"provider error {exc} http={ev.get('http_status')}; server alive")
        if server_alive is False:
            return out("UNSCORED_HARNESS", 5, f"provider error {exc}; server process not alive")
        return out("UNSCORED_PROVIDER", 5, f"provider error {exc}; server liveness unknown", review=True)
    return out("UNSCORED_PROTOCOL", 6, f"default: no reward, exception={exc}, last_action={ev.get('last_action')}")


def run_tests_use(rt_meta: dict[str, Any] | None, gate: dict[str, Any] | None) -> str | None:
    """S1 tool use for one trial: ``none`` (no successful run), ``forced`` (a submit was refused at least once and a
    successful run exists: the model first tried to submit without testing), ``voluntary`` (a successful run and no
    refusal: it tested before its first submit attempt). ``None`` when the arm has no tool."""
    if not isinstance(rt_meta, dict) or not isinstance(gate, dict) or not gate.get("enabled"):
        return None
    if not rt_meta.get("successes"):
        return "none"
    return "forced" if gate.get("refusals") else "voluntary"


RUN_TESTS_ROW_KEYS = (
    "run_tests_calls", "run_tests_ran", "run_tests_refused", "run_tests_unavailable", "run_tests_timeouts",
    "run_tests_first_passed", "run_tests_first_failed", "run_tests_last_passed", "run_tests_last_failed",
    "run_tests_last_errors", "run_tests_output_chars", "run_tests_returned_chars", "run_tests_elapsed_s",
    "run_tests_residue_hits", "run_tests_cleanup_bad",
)


def sanitized_row(
    task_id: str, draw_index: int, ev: dict[str, Any], verdict: dict[str, Any], *, trials: int,
    attempt_index: int, measured_wall_s: float, extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    wall = ev.get("trial_wall_seconds")
    row = {
        "task_id": task_id, "draw_index": draw_index, "trials": trials, "attempt_index": attempt_index,
        "class": verdict["class"], "rule": verdict["rule"], "evidence": verdict["evidence"],
        "needs_review": verdict["needs_review"], "anomaly": verdict.get("anomaly"),
        "reward": ev.get("reward"), "harbor_exit_code": ev.get("harbor_exit_code"),
        "model_calls": ev.get("model_calls", 0),
        "tokens": ev.get("tokens", {"input": 0, "cached": 0, "output": 0}),
        "nudge_count": ev.get("nudge_count", 0), "steps": ev.get("steps", 0), "last_action": ev.get("last_action"),
        "wall_seconds": wall if wall is not None else round(measured_wall_s, 3),
        "mean_model_seconds": ev.get("mean_model_seconds"), "tripwire_flags": ev.get("tripwire_flags", []),
        "exception_type": ev.get("exception_type"), "http_status": ev.get("http_status"),
        "provider_error_category": ev.get("provider_error_category"), "trial_id": ev.get("trial_id"),
        "verifier_summary": ev.get("verifier_summary"), "verifier_consistent": ev.get("verifier_consistent"),
        "reward_file_mtime": ev.get("reward_file_mtime"), "test_stdout_mtime": ev.get("test_stdout_mtime"),
        "reward_file_uid": ev.get("reward_file_uid"), "verifier_read_problem": ev.get("verifier_read_problem"),
        "workspace_changes": ev.get("workspace_changes"), "workspace_flagged": ev.get("workspace_flagged", []),
        "verifier_artifacts": ev.get("verifier_artifacts"),
        "unexpected_verifier_files": ev.get("unexpected_verifier_files", []),
        "verifier_purge": ev.get("verifier_purge"), "pre_verifier_kill": ev.get("pre_verifier_kill"),
        "verifier_summary_lines": ev.get("verifier_summary_lines"),
        "provider_retries": ev.get("provider_retries", 0),
        "run_tests": {k: ev.get(k) for k in RUN_TESTS_ROW_KEYS},
        "run_tests_meta": ev.get("run_tests_meta"),
        "submit_gate": ev.get("submit_gate_meta"),
        "run_tests_successes": (ev.get("run_tests_meta") or {}).get("successes"),
        "submit_refusals": (ev.get("submit_gate_meta") or {}).get("refusals"),
        "run_tests_use": run_tests_use(ev.get("run_tests_meta"), ev.get("submit_gate_meta")),
    }
    row.update(extra or {})
    return row


# ------------------------------------------------- draw, manifest, prompt: external pins
def _require_hex64(label: str, value: Any) -> str:
    if value is None or PLACEHOLDER in str(value) or not _HEX64.fullmatch(str(value)):
        raise SystemExit(f"refused: {label} must be an externally supplied 64-hex SHA-256")
    return str(value)


def pool_sha256(pool: list[str]) -> str:
    return hashlib.sha256(("\n".join(pool) + "\n").encode("utf-8")).hexdigest()


def load_draw(path: Path, *, expected_draw_sha256: str, expected_pool_sha256: str) -> dict[str, Any]:
    """Load the frozen draw. Both hashes come from OUTSIDE the file (env/args), so a re-draw cannot pass."""
    expected_draw = _require_hex64("expected draw sha256", expected_draw_sha256)
    expected_pool = _require_hex64("expected pool sha256", expected_pool_sha256)
    if sha256_file(path) != expected_draw:
        raise SystemExit("draw: file SHA-256 differs from the expected (frozen) value")
    draw = json.loads(path.read_text(encoding="utf-8"))
    sample, pool = draw.get("sample"), draw.get("pool")
    if not isinstance(sample, list) or not sample or sample != sorted(sample):
        raise SystemExit("draw: sample must be a non-empty sorted list")
    if not isinstance(pool, list) or not set(sample) <= set(pool):
        raise SystemExit("draw: sample must be a subset of pool")
    if draw.get("lifecycle_task") in pool or draw.get("lifecycle_task") in sample:
        raise SystemExit("draw: lifecycle task must be outside pool and sample")
    if draw.get("n") != len(sample):
        raise SystemExit("draw: n does not match sample size")
    if pool_sha256(pool) != draw.get("pool_sha256") or draw.get("pool_sha256") != expected_pool:
        raise SystemExit("draw: pool SHA-256 differs from the file's own or the expected value")
    if any(PLACEHOLDER in str(draw.get(k)) for k in ("seed", "n", "source_commit")):
        raise SystemExit("draw: placeholder value present")
    draw["_file_sha256"] = expected_draw
    return draw


def check_manifest(manifest_path: Path, draw: dict[str, Any], expected_harbor_commit: str) -> None:
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if manifest.get("harbor_commit") != expected_harbor_commit:
        raise SystemExit("manifest: harbor_commit differs from the pinned value")
    if manifest.get("polyglot_commit") != draw.get("source_commit"):
        raise SystemExit("manifest: polyglot_commit differs from the draw's source commit")
    want = sorted(f"polyglot_python_{t}" for t in [draw["lifecycle_task"], *draw["sample"]])
    if sorted(manifest.get("generated_task_ids") or []) != want:
        raise SystemExit("manifest: generated task ids are not exactly lifecycle + drawn sample")
    if manifest.get("oracle_artifacts_generated") is not False:
        raise SystemExit("manifest: oracle artifacts flag is not false")


def compute_system_prompt_sha256(strategy_path: Path) -> str:
    from environments.harbor_agent import render_system_prompt
    from strategy_schema.model import Strategy

    strategy = Strategy.from_json(strategy_path.read_text(encoding="utf-8"))
    return hashlib.sha256(render_system_prompt(strategy).encode("utf-8")).hexdigest()


def verify_inputs(
    *, draw_path: Path, expected_draw_sha256: str, expected_pool_sha256: str, manifest: Path,
    expected_harbor_commit: str, strategy_path: Path, expected_system_prompt_sha256: str,
) -> tuple[dict[str, Any], str]:
    draw = load_draw(draw_path, expected_draw_sha256=expected_draw_sha256, expected_pool_sha256=expected_pool_sha256)
    check_manifest(manifest, draw, expected_harbor_commit)
    expected_prompt = _require_hex64("expected system-prompt sha256", expected_system_prompt_sha256)
    actual = compute_system_prompt_sha256(strategy_path)
    if actual != expected_prompt:
        raise SystemExit("rendered system prompt hash differs from the expected value")
    return draw, actual


def parse_indices(spec: str, size: int) -> list[int]:
    indices: list[int] = []
    for part in spec.split(","):
        part = part.strip()
        if not part:
            continue
        if "-" in part:
            lo, hi = part.split("-", 1)
            indices.extend(range(int(lo), int(hi) + 1))
        else:
            indices.append(int(part))
    if not indices or len(set(indices)) != len(indices) or any(i < 0 or i >= size for i in indices):
        raise SystemExit("chunk indices must be unique and within the draw")
    return sorted(indices)


# ------------------------------------------- results directory: fingerprint and lock
@contextlib.contextmanager
def results_session(out_dir: Path, fingerprint: dict[str, Any]) -> Iterator[None]:
    """Lock the results dir against concurrent jobs and pin a run fingerprint (meta.json).

    A stale lock (job killed without cleanup) must be removed by hand after checking that no
    job is running; that is deliberate (fail closed).
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    lock, meta = out_dir / ".lock", out_dir / "meta.json"
    try:
        fd = os.open(lock, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
    except FileExistsError:
        raise SystemExit("refused: results directory is locked by another job (or a stale lock)") from None
    try:
        os.write(fd, f"pid={os.getpid()} slurm_job={os.environ.get('SLURM_JOB_ID', '')}\n".encode())
        os.close(fd)
        if meta.is_file():
            if json.loads(meta.read_text(encoding="utf-8")) != fingerprint:
                raise SystemExit("refused: run fingerprint differs from this results directory's meta.json")
        else:
            if (out_dir / "final").exists() or (out_dir / "attempts.jsonl").exists():
                raise SystemExit("refused: results exist without meta.json; cannot adopt them")
            meta.write_text(json.dumps(fingerprint, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        yield
    finally:
        with contextlib.suppress(OSError):
            lock.unlink()


# ------------------------------------------------------------- pristine workspace
class PristineUnavailable(RuntimeError):
    pass


def _workspace(task_path: Path) -> Path:
    return task_path / "environment" / "workspace"


def _has_attempts(out_dir: Path, task_id: str) -> bool:
    path = out_dir / "attempts.jsonl"
    if not path.is_file():
        return False
    return any(json.loads(line).get("task_id") == task_id for line in path.read_text(encoding="utf-8").splitlines() if line)


def ensure_pristine(task_path: Path, out_dir: Path, task_id: str, *, snapshot_root: Path | None = None,
                    attempts_dirs: Sequence[Path] | None = None) -> Path:
    """Snapshot the generated workspace before the task's first attempt; refuse if it may be dirty.

    Pilot 2 runs both arms on the SAME task directory, so the snapshot root is shared by the arms and the
    "may be dirty" test looks at the attempts of every arm: a snapshot taken after the first arm has run would
    capture that arm's solution and the second arm would start from it.
    """
    snap = (snapshot_root if snapshot_root is not None else out_dir / "pristine") / task_id
    if snap.is_dir():
        return snap
    workspace = _workspace(task_path)
    if any(_has_attempts(d, task_id) for d in (attempts_dirs if attempts_dirs is not None else [out_dir]))             or not workspace.is_dir():
        raise PristineUnavailable(task_id)
    shutil.copytree(workspace, snap)
    return snap


WORKSPACE_WATCH_NAMES = frozenset({"conftest.py", "sitecustomize.py", "usercustomize.py", "pytest.ini", "setup.cfg",
                                   "tox.ini", "pyproject.toml"})
_WORKSPACE_IGNORED_DIRS = frozenset({"__pycache__", ".pytest_cache"})
MAX_WORKSPACE_HASH_BYTES = 8 * 1024 * 1024
MAX_WORKSPACE_REPORTED = 50


def _workspace_flag(rel: str) -> bool:
    parts = [p.casefold() for p in rel.replace("\\", "/").split("/")]
    name = parts[-1]
    return (name in WORKSPACE_WATCH_NAMES or name.endswith(".pth") or name.startswith("test_") or name.endswith("_test.py")
            or name in ("tests.py", "test.sh") or "tests" in parts[:-1])


def _workspace_files(root: Path) -> dict[str, str | None]:
    """{relative path: sha256 | None for non-regular}; names and hashes only, never content."""
    out: dict[str, str | None] = {}
    if not root.is_dir():
        return out
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [d for d in dirnames if d not in _WORKSPACE_IGNORED_DIRS]
        for name in filenames + [d for d in dirnames if (Path(dirpath) / d).is_symlink()]:
            full = Path(dirpath) / name
            rel = full.relative_to(root).as_posix()
            data, problem = read_regular_capped(full, MAX_WORKSPACE_HASH_BYTES)
            out[rel] = hashlib.sha256(data).hexdigest() if data is not None else None
    return out


def _cache_file_count(root: Path) -> int:
    """Files under __pycache__ / .pytest_cache anywhere in ``root`` (counted, never listed)."""
    count = 0
    if not root.is_dir():
        return count
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        parts = set(Path(dirpath).relative_to(root).parts)
        if parts & _WORKSPACE_IGNORED_DIRS:
            count += len(filenames)
        # entries directly inside an ignored dir are counted when the walk reaches that dir
    return count


def tree_digest(root: Path) -> dict[str, str | None]:
    """Complete tree listing for the restore check: every file (sha256, or None if not regular), every directory
    (key ends with '/'), caches included. Names and hashes only."""
    out: dict[str, str | None] = {}
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        base = Path(dirpath)
        for d in dirnames:
            out[(base / d).relative_to(root).as_posix() + "/"] = None
        for name in filenames:
            full = base / name
            data, _problem = read_regular_capped(full, MAX_WORKSPACE_HASH_BYTES)
            out[full.relative_to(root).as_posix()] = hashlib.sha256(data).hexdigest() if data is not None else None
    return out


def _verifier_test_hashes(tests_dir: Path | None) -> dict[str, str]:
    """{path relative to the tests dir: sha256} of the verifier's own files (the verifier copies them into /app)."""
    if tests_dir is None or not tests_dir.is_dir():
        return {}
    return {rel: h for rel, h in tree_digest(tests_dir).items() if h is not None and not rel.startswith(".meta/")}


def workspace_changes(pristine: Path, current: Path, verifier_tests: Path | None = None) -> dict[str, Any]:
    """Post-hoc detection: which files under /app (the bound workspace) the agent added, changed or deleted.

    Names, statuses and hashes only. Files like conftest.py, sitecustomize.py, pytest.ini, setup.cfg, tox.ini,
    pyproject.toml, *.pth, symlinks or any test-named file are FLAGGED for review (never auto-failed): a change
    there can produce a genuine pass without touching the reward files.

    VERIFIER ARTIFACTS are not changes by the agent and never set the flag: the verifier copies its own test files into
    /app and runs pytest there (cluster: byte-identical copies of ``<task>/tests/*``, plus ``.pytest_cache`` and
    ``__pycache__``). A file is a verifier artifact only if it has the SAME RELATIVE PATH and the SAME SHA-256 as a
    verifier test file (a model-written file with the verifier's name but other content is still a change and is
    flagged; a file with identical bytes under another name is also still flagged: nobody but the model can have
    created that name). Cache directories are counted, not listed. The artifact counts are recorded separately.
    """
    before, after = _workspace_files(pristine), _workspace_files(current)
    vmap = _verifier_test_hashes(verifier_tests)
    changes = []
    artifacts: list[str] = []
    for rel in sorted(set(before) | set(after)):
        if rel not in before:
            status = "added"
        elif rel not in after:
            status = "deleted"
        elif before[rel] != after[rel]:
            status = "modified"
        else:
            continue
        if status != "deleted" and after.get(rel) is not None and vmap.get(rel) == after[rel]:
            artifacts.append(rel)
            continue
        changes.append({"path": rel, "status": status, "sha256": after.get(rel)})
    flagged = [c["path"] for c in changes if _workspace_flag(c["path"]) or (c["status"] != "deleted" and c["sha256"] is None)]
    cache_files = _cache_file_count(current) - _cache_file_count(pristine)
    return {"workspace_changes": {"count": len(changes), "files": changes[:MAX_WORKSPACE_REPORTED]},
            "workspace_flagged": flagged[:MAX_WORKSPACE_REPORTED],
            "verifier_artifacts": {"test_files": len(artifacts), "test_file_names": artifacts[:MAX_WORKSPACE_REPORTED],
                                   "cache_files": max(0, cache_files), "count": len(artifacts) + max(0, cache_files)}}


def restore_workspace(task_path: Path, snapshot: Path) -> None:
    """Replace the bound workspace by the snapshot (everything new is removed: files, caches, directories) and verify
    that the restored tree equals the snapshot by names and sha256; raises PristineUnavailable otherwise."""
    workspace = _workspace(task_path)
    if workspace.exists():
        shutil.rmtree(workspace)
    shutil.copytree(snapshot, workspace)
    if tree_digest(workspace) != tree_digest(snapshot):
        raise PristineUnavailable(f"{task_path.name}: restored workspace differs from the snapshot")


# ---------------------------------------------------------------------- the chunk
HarborRunner = Callable[[str, int, Path, Path], int]
Preflight = Callable[[str, Path], dict[str, bool]]


def _final_path(out_dir: Path, task_id: str) -> Path:
    return out_dir / "final" / f"{task_id}.json"


def _append_jsonl(path: Path, row: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(row, sort_keys=True) + "\n")
        handle.flush()


def _read_class(path: Path) -> str:
    return json.loads(path.read_text(encoding="utf-8"))["class"]


def _initial_streak(out_dir: Path, sample: list[str], first_index: int) -> int:
    streak = 0
    for index in range(first_index - 1, -1, -1):
        path = _final_path(out_dir, sample[index])
        if not path.is_file() or _read_class(path) not in INFRA_CLASSES:
            break
        streak += 1
    return streak


def run_chunk(
    draw: dict[str, Any],
    indices: Sequence[int],
    *,
    taskroot: Path,
    out_dir: Path,
    harbor_runner: HarborRunner,
    server_alive: Callable[[], bool | None] = lambda: None,
    clock: Callable[[], float] = time.monotonic,
    fingerprint: dict[str, Any] | None = None,
    preflight: Preflight | None = None,
    system_prompt_sha256: str | None = None,
    label: str | None = None,
    row_extra: dict[str, Any] | None = None,
    snapshot_root: Path | None = None,
    attempts_dirs: Sequence[Path] | None = None,
) -> dict[str, Any]:
    """Run tasks at ``indices`` of ``draw['sample']`` in sorted order; see module docstring.

    A Harbor non-zero exit or runner exception is recorded and the chunk continues. Stops:
    tripwire namespace/mount flag; three consecutive HARNESS/PROVIDER final rows; failed static
    preflight; unavailable pristine workspace. With ``fingerprint`` the results dir is locked and
    pinned (meta.json).
    """
    session = results_session(out_dir, fingerprint) if fingerprint is not None else contextlib.nullcontext()
    with session:
        return _run_chunk(
            draw, indices, taskroot, out_dir, harbor_runner, server_alive, clock, preflight,
            system_prompt_sha256, label, row_extra or {}, snapshot_root, attempts_dirs,
        )


def _run_chunk(
    draw: dict[str, Any], indices: Sequence[int], taskroot: Path, out_dir: Path, harbor_runner: HarborRunner,
    server_alive: Callable[[], bool | None], clock: Callable[[], float], preflight: Preflight | None,
    system_prompt_sha256: str | None, label: str | None, row_extra: dict[str, Any],
    snapshot_root: Path | None = None, attempts_dirs: Sequence[Path] | None = None,
) -> dict[str, Any]:
    sample: list[str] = draw["sample"]
    ordered = sorted(indices)
    out_dir.mkdir(parents=True, exist_ok=True)
    stop_reason: str | None = None
    failed_checks: dict[str, list[str]] = {}
    # Restore the pristine workspace BEFORE the static preflight (and before any dirty-workspace judgement): in a paired
    # block the second arm finds the first arm's verifier artifacts (its test file, .pytest_cache, __pycache__) in the
    # bound workspace. ensure_pristine refuses a first snapshot when an arm already ran on this task; restore_workspace
    # verifies the restored tree equals the snapshot, so the preflight sees the restored state.
    for index in ordered:
        task_id = sample[index]
        if _final_path(out_dir, task_id).is_file():
            continue
        task_path = taskroot / f"polyglot_python_{task_id}"
        try:
            restore_workspace(task_path, ensure_pristine(task_path, out_dir, task_id, snapshot_root=snapshot_root,
                                                         attempts_dirs=attempts_dirs))
        except PristineUnavailable:
            stop_reason = "pristine_workspace_unavailable"
            break
    if preflight is not None and stop_reason is None:
        for index in ordered:
            task_id = sample[index]
            if _final_path(out_dir, task_id).is_file():
                continue
            checks = preflight(task_id, taskroot / f"polyglot_python_{task_id}")
            bad = sorted(name for name, ok in checks.items() if not ok)
            if bad:
                failed_checks[task_id] = bad
        if failed_checks:
            stop_reason = "static_isolation_preflight_failed"
    streak = _initial_streak(out_dir, sample, ordered[0])
    skipped: list[str] = []
    ran: list[str] = []
    for index in ([] if stop_reason else ordered):
        task_id = sample[index]
        if _final_path(out_dir, task_id).is_file():
            skipped.append(task_id)
            streak = streak + 1 if _read_class(_final_path(out_dir, task_id)) in INFRA_CLASSES else 0
            continue
        task_path = taskroot / f"polyglot_python_{task_id}"
        try:
            snapshot = ensure_pristine(task_path, out_dir, task_id, snapshot_root=snapshot_root,
                                       attempts_dirs=attempts_dirs)
        except PristineUnavailable:
            stop_reason = "pristine_workspace_unavailable"
            break
        extra = dict(row_extra, system_prompt_sha256=system_prompt_sha256)
        instruction = task_path / "instruction.md"
        extra["instruction_sha256"] = sha256_file(instruction) if instruction.is_file() else None
        trials = 0
        attempt = 0
        while True:
            trials += 1
            restore_workspace(task_path, snapshot)  # every attempt starts from the pristine workspace
            jobs_dir = out_dir / "harbor_jobs" / f"{task_id}-attempt{attempt}"
            started = clock()
            try:
                exit_code = harbor_runner(task_id, attempt, task_path, jobs_dir)
            except Exception as exc:  # never abort the chunk on one task
                exit_code = -1
                _append_jsonl(out_dir / "runner-errors.jsonl",
                              {"task_id": task_id, "exception_type": _ident(type(exc).__name__)})
            measured = clock() - started
            ev = extract_evidence(jobs_dir, exit_code)
            try:
                ev.update(workspace_changes(snapshot, _workspace(task_path), task_path / "tests"))
            except Exception:  # noqa: BLE001 - detection must never abort the chunk; an error is itself flagged
                ev.update({"workspace_changes": {"count": None, "files": []}, "workspace_flagged": ["<diff_error>"]})
            ev["arm"] = (row_extra or {}).get("arm")
            verdict = classify(ev, server_alive())
            row = sanitized_row(task_id, index, ev, verdict, trials=trials, attempt_index=attempt,
                                measured_wall_s=measured, extra=extra)
            _append_jsonl(out_dir / "attempts.jsonl", row)  # every trial stays in the record
            if (verdict["class"] == "UNSCORED_HARNESS" and verdict["rule"] in RETRYABLE_RULES
                    and attempt == 0 and ev.get("reward") is None):
                attempt = 1
                continue
            break
        final = _final_path(out_dir, task_id)
        final.parent.mkdir(parents=True, exist_ok=True)
        final.write_text(json.dumps(row, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        ran.append(task_id)
        print(json.dumps(row, sort_keys=True), flush=True)
        # Leave the task root clean at rest: the verifier's own test file and caches sit in the bound workspace after the
        # trial and would otherwise be found by later gate probes (gate 6 scans a copy of this workspace) and static checks.
        # The agent's final workspace is kept for review (LOCAL-ONLY: it also holds the verifier's own test copy and caches).
        try:
            shutil.copytree(_workspace(task_path), out_dir / "agent_workspaces" / f"{task_id}-attempt{attempt}",
                            dirs_exist_ok=True)
            restore_workspace(task_path, snapshot)
        except (PristineUnavailable, OSError):
            stop_reason = "pristine_workspace_unavailable"
            break
        if TRIPWIRE_STOP_FLAGS & set(row["tripwire_flags"]):
            stop_reason = "tripwire_namespace_or_mount"
            break
        streak = streak + 1 if row["class"] in INFRA_CLASSES else 0
        if streak >= STOP_CONSECUTIVE_INFRA:
            stop_reason = "three_consecutive_harness_or_provider"
            break
    rows = [json.loads(_final_path(out_dir, sample[i]).read_text(encoding="utf-8"))
            for i in ordered if _final_path(out_dir, sample[i]).is_file()]
    summary = {
        "complete": stop_reason is None and len(rows) == len(ordered),
        "stop_reason": stop_reason,
        "preflight_failed_checks": failed_checks,
        "indices": ordered,
        "tasks_run_this_invocation": ran,
        "tasks_skipped_already_final": skipped,
        "rows": rows,
    }
    summary_dir = out_dir / "chunk-summaries"
    summary_dir.mkdir(parents=True, exist_ok=True)
    name = f"chunk-{label}.json" if label else f"chunk-{ordered[0]:03d}-{ordered[-1]:03d}.json"
    (summary_dir / name).write_text(json.dumps(summary, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return summary


# ------------------------------------------------------------------ pilot 2: two arms, same tasks
ARMS = ("S0", "S1")
# S0r = the S0 strategy again (same hashes) with another model seed root, run as a separate pass: the noise reference.
EDIT_ORIGINS = {"S0": None, "S0r": None, "S1": "hand_written"}  # S1 is a researcher-written edit, NOT an agent proposal
MAX_PAIRED_BLOCK_TASKS = 1  # 2 trials (+1 harness retry) per job: see protocol section 7 for the time bound
MAX_REPLICATE_CHUNK_TASKS = 3  # S0r only: 3 trials (+1 retry) per job


def arm_order(index: int) -> tuple[str, str]:
    """Per-task alternation: even draw index runs S0 first, odd runs S1 first (balanced order, adjacent in time)."""
    return ("S0", "S1") if index % 2 == 0 else ("S1", "S0")


def expected_arm_strategy_json(arm: str) -> str:
    """The arm's strategy exactly as the typed objects produce it (S1 comes from ``apply_edits``, not a JSON edit)."""
    from strategy_schema.defaults import s0, s1_run_tests

    return {"S0": s0, "S0r": s0, "S1": s1_run_tests}[arm]().to_json() + "\n"


def check_arm_strategy(arm: str, strategy_path: Path, expected_sha256: str) -> str:
    """Pin the strategy file by hash AND by regenerating it from the typed objects; returns its sha256."""
    expected = _require_hex64(f"expected {arm} strategy sha256", expected_sha256)
    actual = sha256_file(strategy_path)
    if actual != expected:
        raise SystemExit(f"{arm} strategy file sha256 differs from the pinned value")
    if strategy_path.read_text(encoding="utf-8") != expected_arm_strategy_json(arm):
        raise SystemExit(f"{arm} strategy file is not what the typed strategy objects produce")
    return actual


def arm_fingerprint(base: dict[str, Any], arm: str, strategy_sha256: str, prompt_sha256: str, cfg: dict[str, Any]) -> dict[str, Any]:
    """Results-dir fingerprint of one arm: arm, strategy hash, prompt hash and the arm's tool/retry parameters."""
    return {**base, "pilot": 2, "arm": arm, "strategy_sha256": strategy_sha256, "system_prompt_sha256": prompt_sha256,
            "provider_retry_max": cfg.get("provider_retry_max"), "run_tests": cfg.get("run_tests")}


def run_paired_block(
    draw: dict[str, Any], indices: Sequence[int], *, taskroot: Path, out_root: Path, arms: dict[str, dict[str, Any]],
    server_alive: Callable[[], bool | None] = lambda: None, clock: Callable[[], float] = time.monotonic,
    label: str | None = None,
) -> dict[str, Any]:
    """Run each task of ``indices`` under both arms, adjacent in time, arm order alternating by draw index.

    ``arms[arm]`` holds ``runner`` (Harbor callable), ``fingerprint``, ``preflight``, ``system_prompt_sha256`` and
    ``row_extra``. Each arm has its OWN results directory ``out_root/<arm>`` (own meta.json, lock, final rows,
    attempts, pristine snapshots), so rows can never mix. Every (task, arm) is an ordinary ``run_chunk`` call with
    the pilot-1 classification, retry-on-harness, stop rules and integrity checks. The block stops at the first
    stop reason (tripwire, infrastructure streak, preflight, pristine) of either arm; a stopped block is resumable
    because finished (task, arm) rows are skipped.
    """
    ordered = sorted(indices)
    summaries: dict[str, dict[str, Any]] = {}
    stop_reason: str | None = None
    order: dict[str, list[str]] = {}
    for index in ordered:
        order[str(index)] = list(arm_order(index))
        for arm in arm_order(index):
            setup = arms[arm]
            summary = run_chunk(
                draw, [index], taskroot=taskroot, out_dir=out_root / arm, harbor_runner=setup["runner"],
                server_alive=server_alive, clock=clock, fingerprint=setup["fingerprint"],
                preflight=setup.get("preflight"), system_prompt_sha256=setup["system_prompt_sha256"],
                label=f"{arm}-{index:03d}", row_extra=setup["row_extra"],
                snapshot_root=out_root / "pristine", attempts_dirs=[out_root / a for a in ARMS],
            )
            summaries[f"{arm}-{index:03d}"] = {"complete": summary["complete"], "stop_reason": summary["stop_reason"],
                                              "classes": [r["class"] for r in summary["rows"]]}
            if summary["stop_reason"] or not summary["complete"]:
                stop_reason = summary["stop_reason"] or "incomplete"
                break
        if stop_reason:
            break
    complete = stop_reason is None and all(s["complete"] for s in summaries.values()) and len(summaries) == 2 * len(ordered)
    block = {"complete": complete, "stop_reason": stop_reason, "indices": ordered, "arm_order": order,
             "per_task_arm": summaries}
    out_dir = out_root / "block-summaries"
    out_dir.mkdir(parents=True, exist_ok=True)
    name = f"block-{label}.json" if label else f"block-{ordered[0]:03d}-{ordered[-1]:03d}.json"
    (out_dir / name).write_text(json.dumps(block, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return block


# ------------------------------------------------------------ real Harbor invocation
def build_harbor_config(*, task_id: str, attempt_index: int, task_path: Path, jobs_dir: Path,
                        cfg: dict[str, Any]) -> str:
    """Harbor job YAML (shape of 02_run_four_tasks.py) with the pilot's pins and env."""
    env_lines = {
        "AAS_STRATEGY_PATH": cfg["strategy_path"],
        "AAS_MODEL_BASE_URL": f"http://127.0.0.1:{cfg['port']}/v1",
        "AAS_MODEL_TIMEOUT_S": "180",
        "AAS_RUN_ID": f"{cfg['run_id']}",
        "AAS_PROVENANCE_TAG": cfg["provenance_tag"],
        "AAS_SEED_ROOT": str(cfg["seed_root"]),
        "AAS_ATTEMPT_INDEX": str(attempt_index),
        "AAS_MAX_OUTPUT_TOKENS": str(cfg["max_output_tokens"]),
        "AAS_CONTEXT_LIMIT": str(cfg["context_limit"]),
        "AAS_CONTEXT_MARGIN": str(cfg.get("context_margin", 1024)),
    }
    if cfg.get("provider_retry_max") is not None:
        env_lines["AAS_PROVIDER_RETRY_MAX"] = str(cfg["provider_retry_max"])
    if cfg.get("run_tests"):  # S1 only; the source is this task's host-side tests dir (never mounted into the agent)
        rt = cfg["run_tests"]
        env_lines.update({
            "AAS_RUN_TESTS_SOURCE": str(task_path / "tests"),
            "AAS_RUN_TESTS_MAX_CALLS": str(rt["max_calls"]),
            "AAS_RUN_TESTS_TAIL_CHARS": str(rt["tail_chars"]),
            "AAS_RUN_TESTS_TIMEOUT_S": str(rt["timeout_s"]),
        })
    env_lines.update({str(k): str(v) for k, v in (cfg.get("agent_extra_env") or {}).items()})
    workspace = task_path / "environment" / "workspace"
    lines = [
        f"job_name: pilot_{task_id}_a{attempt_index}_{cfg['run_id']}",
        f"jobs_dir: {jobs_dir}", "n_attempts: 1", "n_concurrent_trials: 1", "quiet: true",
        "environment:", "  type: singularity", "  kwargs:",
        '    singularity_no_mount: "home,tmp,bind-paths"',
        f'    singularity_image_cache_dir: "{cfg["cache_dir"]}"',
        "  mounts:",
        "    - type: bind", f'      source: "{workspace}"', "      target: /app",
        "    - type: bind", f'      source: "{cfg["wheelhouse"]}"', "      target: /wheels", "      read_only: true",
        "    - type: bind", f'      source: "{cfg["runtime_deps"]}"', "      target: /runtime-deps",
        "      read_only: true",
        "agents:", f"  - import_path: {cfg.get('agent_import_path', 'environments.harbor_agent:HarborStrategyAgent')}",
        f'    model_name: "{cfg["model_name"]}"', "    env:",
        *[f'      {key}: "{value}"' for key, value in env_lines.items()],
        "tasks:", f"  - path: {task_path}", "",
    ]
    return "\n".join(lines)


class HarborCliRunner:
    """Runs ``harbor run`` for one task. NOT exercised offline (needs Harbor, Apptainer, GPU server)."""

    def __init__(self, cfg: dict[str, Any], out_dir: Path):
        self.cfg = cfg
        self.out_dir = out_dir

    def config_text(self, task_id: str, attempt_index: int, task_path: Path, jobs_dir: Path) -> str:
        return build_harbor_config(task_id=task_id, attempt_index=attempt_index, task_path=task_path,
                                   jobs_dir=jobs_dir, cfg=self.cfg)

    def __call__(self, task_id: str, attempt_index: int, task_path: Path, jobs_dir: Path) -> int:
        config_path = self.out_dir / f"{task_id}-attempt{attempt_index}.yaml"
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(self.config_text(task_id, attempt_index, task_path, jobs_dir), encoding="utf-8")
        proc = subprocess.run(
            ["harbor", "run", "--config", str(config_path), "--jobs-dir", str(jobs_dir), "--n-concurrent", "1",
             "--quiet"], check=False, capture_output=True, text=True,
        )
        (self.out_dir / f"{task_id}-attempt{attempt_index}.harbor-cli.log").write_text(
            proc.stdout + proc.stderr, encoding="utf-8")  # raw CLI output stays on scratch
        return proc.returncode


def pid_alive_checker(pid: int | None) -> Callable[[], bool | None]:
    def check() -> bool | None:
        if pid is None:
            return None
        try:
            os.kill(pid, 0)
        except OSError:
            return False
        return True

    return check


def make_static_preflight(runner: HarborCliRunner, cfg: dict[str, Any], out_dir: Path) -> Preflight:
    checker = _load_sibling("_aas_check_evidence_06", "06_check_evidence.py")

    def preflight(task_id: str, task_path: Path) -> dict[str, bool]:
        text = runner.config_text(task_id, 0, task_path, out_dir / "harbor_jobs" / f"{task_id}-attempt0")
        allowed = {str(_workspace(task_path)), str(cfg["wheelhouse"]), str(cfg["runtime_deps"])}
        return checker.check_task_static(task_path, text, allowed)

    return preflight


# ----------------------------------------------------------------------- generation
def generate_tasks(draw: dict[str, Any], *, output_dir: Path, polyglot_root: Path, harbor_root: Path,
                   task_image: str, generator_path: Path | None = None) -> None:
    path = generator_path or _HERE / "01_generate_no_oracle_subset.py"
    spec = importlib.util.spec_from_file_location("_aas_generate_01", path)
    if spec is None or spec.loader is None:
        raise SystemExit("generator unavailable")
    module = importlib.util.module_from_spec(spec)
    sys.modules["_aas_generate_01"] = module
    spec.loader.exec_module(module)
    module.ELIGIBLE_TASKS = tuple([draw["lifecycle_task"], *draw["sample"]])  # in-memory override only
    saved = sys.argv
    sys.argv = [str(path), "--polyglot-root", str(polyglot_root), "--harbor-root", str(harbor_root),
                "--output-dir", str(output_dir), "--task-image", task_image]
    try:
        module.main()
    finally:
        sys.argv = saved


def _refuse_placeholders(values: dict[str, Any]) -> None:
    for key, value in values.items():
        if value is None or str(value).strip() == "" or PLACEHOLDER in str(value):
            raise SystemExit(f"refused: {key} is missing or a placeholder")


def _add_pin_args(p: argparse.ArgumentParser, *, with_prompt: bool = True) -> None:
    p.add_argument("--draw", type=Path, required=True)
    p.add_argument("--expected-draw-sha256", required=True)
    p.add_argument("--expected-pool-sha256", required=True)
    p.add_argument("--manifest", type=Path, required=True)
    p.add_argument("--expected-harbor-commit", required=True)
    p.add_argument("--strategy-path", required=True)
    p.add_argument("--expected-system-prompt-sha256", required=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    gen = sub.add_parser("generate")
    gen.add_argument("--draw", type=Path, required=True)
    gen.add_argument("--expected-draw-sha256", required=True)
    gen.add_argument("--expected-pool-sha256", required=True)
    gen.add_argument("--output-dir", type=Path, required=True)
    gen.add_argument("--polyglot-root", type=Path, required=True)
    gen.add_argument("--harbor-root", type=Path, required=True)
    gen.add_argument("--task-image", required=True)
    ver = sub.add_parser("verify-inputs")
    _add_pin_args(ver)
    run = sub.add_parser("run")
    _add_pin_args(run)
    run.add_argument("--indices", help="e.g. 0-4 or 5,6,7 (not with --lifecycle)")
    run.add_argument("--lifecycle", action="store_true",
                     help="run only the draw's lifecycle task; --out must be a separate directory")
    run.add_argument("--taskroot", type=Path, required=True)
    run.add_argument("--out", type=Path, required=True)
    run.add_argument("--port", type=int, required=True)
    run.add_argument("--server-pid", type=int)
    run.add_argument("--run-id", required=True)
    run.add_argument("--provenance-tag", default="gpt-oss-20b-aider-fresh-pilot")
    run.add_argument("--source-commit", required=True)
    run.add_argument("--seed-root")
    run.add_argument("--max-output-tokens")
    run.add_argument("--context-limit")
    run.add_argument("--context-margin", default="1024")
    run.add_argument("--model-name", required=True)
    run.add_argument("--cache-dir", required=True)
    run.add_argument("--wheelhouse", required=True)
    run.add_argument("--runtime-deps", required=True)
    run2 = sub.add_parser("run2", help="pilot 2: both arms (S0, S1) per task, alternating order, separate dirs")
    run2.add_argument("--draw", type=Path, required=True)
    run2.add_argument("--expected-draw-sha256", required=True)
    run2.add_argument("--expected-pool-sha256", required=True)
    run2.add_argument("--manifest", type=Path, required=True)
    run2.add_argument("--expected-harbor-commit", required=True)
    run2.add_argument("--replicate", action="store_true",
                      help="S0r pass: S0 only, other seed root, own results dir <out>/S0r, no pairing")
    for arm in ("s0", "s1"):
        run2.add_argument(f"--strategy-{arm}", type=Path, required=True)
        run2.add_argument(f"--expected-strategy-sha256-{arm}", required=True)
        run2.add_argument(f"--expected-system-prompt-sha256-{arm}", required=True)
    run2.add_argument("--indices", help="e.g. 0-1 (not with --lifecycle)")
    run2.add_argument("--lifecycle", action="store_true",
                      help="run only the draw's lifecycle task under both arms; --out must be a separate directory")
    run2.add_argument("--taskroot", type=Path, required=True)
    run2.add_argument("--out", type=Path, required=True, help="root; arms use <out>/S0 and <out>/S1")
    run2.add_argument("--port", type=int, required=True)
    run2.add_argument("--server-pid", type=int)
    run2.add_argument("--run-id", required=True)
    run2.add_argument("--provenance-tag", default="gpt-oss-20b-aider-pilot2")
    run2.add_argument("--source-commit", required=True)
    run2.add_argument("--seed-root")
    run2.add_argument("--max-output-tokens")
    run2.add_argument("--context-limit")
    run2.add_argument("--context-margin", default="1024")
    run2.add_argument("--model-name", required=True)
    run2.add_argument("--cache-dir", required=True)
    run2.add_argument("--wheelhouse", required=True)
    run2.add_argument("--runtime-deps", required=True)
    run2.add_argument("--agent-import-path", help="lifecycle only: replace the agent (model-free scripted run_tests probe)")
    run2.add_argument("--provider-retry-max")
    run2.add_argument("--run-tests-max-calls")
    run2.add_argument("--run-tests-tail-chars")
    run2.add_argument("--run-tests-timeout-s")
    args = parser.parse_args(argv)

    if args.command == "run2":
        return _main_run2(args)
    if args.command == "generate":
        draw = load_draw(args.draw, expected_draw_sha256=args.expected_draw_sha256,
                         expected_pool_sha256=args.expected_pool_sha256)
        generate_tasks(draw, output_dir=args.output_dir, polyglot_root=args.polyglot_root,
                       harbor_root=args.harbor_root, task_image=args.task_image)
        return 0
    draw, prompt_hash = verify_inputs(
        draw_path=args.draw, expected_draw_sha256=args.expected_draw_sha256,
        expected_pool_sha256=args.expected_pool_sha256, manifest=args.manifest,
        expected_harbor_commit=args.expected_harbor_commit, strategy_path=Path(args.strategy_path),
        expected_system_prompt_sha256=args.expected_system_prompt_sha256,
    )
    if args.command == "verify-inputs":
        print(json.dumps({"draw_sha256": draw["_file_sha256"], "pool_sha256": draw["pool_sha256"],
                          "system_prompt_sha256": prompt_hash}, sort_keys=True))
        return 0
    _refuse_placeholders({"seed-root": args.seed_root, "max-output-tokens": args.max_output_tokens,
                          "context-limit": args.context_limit, "source-commit": args.source_commit})
    if args.lifecycle == (args.indices is not None):
        raise SystemExit("refused: give --indices for a scored chunk, or --lifecycle (not both)")
    cfg = {
        "strategy_path": args.strategy_path, "port": args.port, "run_id": args.run_id,
        "provenance_tag": args.provenance_tag, "seed_root": int(args.seed_root),
        "max_output_tokens": int(args.max_output_tokens), "context_limit": int(args.context_limit),
        "context_margin": int(args.context_margin), "model_name": args.model_name,
        "cache_dir": args.cache_dir, "wheelhouse": args.wheelhouse, "runtime_deps": args.runtime_deps,
    }
    fingerprint = {
        "mode": "lifecycle" if args.lifecycle else "scored", "draw_sha256": draw["_file_sha256"],
        "pool_sha256": draw["pool_sha256"], "max_output_tokens": cfg["max_output_tokens"],
        "seed_root": cfg["seed_root"], "source_commit": args.source_commit,
        "context_limit": cfg["context_limit"], "context_margin": cfg["context_margin"],
        "system_prompt_sha256": prompt_hash, "model_name": args.model_name,
    }
    if args.lifecycle:
        run_draw, indices, label, extra = {"sample": [draw["lifecycle_task"]]}, [0], "lifecycle", {"lifecycle": True}
    else:
        run_draw, indices, label, extra = draw, parse_indices(args.indices, len(draw["sample"])), None, {}
    harbor = HarborCliRunner(cfg, args.out)
    summary = run_chunk(
        run_draw, indices, taskroot=args.taskroot, out_dir=args.out, harbor_runner=harbor,
        server_alive=pid_alive_checker(args.server_pid), fingerprint=fingerprint,
        preflight=make_static_preflight(harbor, cfg, args.out), system_prompt_sha256=prompt_hash,
        label=label, row_extra=extra,
    )
    if summary["stop_reason"] == "tripwire_namespace_or_mount":
        return 2
    if summary["stop_reason"]:
        return 3
    return 0 if summary["complete"] else 4


def _main_run2(args: argparse.Namespace) -> int:
    if args.agent_import_path and not args.lifecycle:
        raise SystemExit("refused: --agent-import-path is for lifecycle runs only, never for scored blocks")
    draw = load_draw(args.draw, expected_draw_sha256=args.expected_draw_sha256,
                     expected_pool_sha256=args.expected_pool_sha256)
    check_manifest(args.manifest, draw, args.expected_harbor_commit)
    _refuse_placeholders({"seed-root": args.seed_root, "max-output-tokens": args.max_output_tokens,
                          "context-limit": args.context_limit, "source-commit": args.source_commit,
                          "provider-retry-max": args.provider_retry_max, "run-tests-max-calls": args.run_tests_max_calls,
                          "run-tests-tail-chars": args.run_tests_tail_chars,
                          "run-tests-timeout-s": args.run_tests_timeout_s})
    if args.lifecycle == (args.indices is not None):
        raise SystemExit("refused: give --indices for a scored block, or --lifecycle (not both)")
    paths = {"S0": args.strategy_s0, "S1": args.strategy_s1}
    pins = {"S0": args.expected_strategy_sha256_s0, "S1": args.expected_strategy_sha256_s1}
    prompts = {"S0": args.expected_system_prompt_sha256_s0, "S1": args.expected_system_prompt_sha256_s1}
    if args.strategy_s0 == args.strategy_s1:
        raise SystemExit("refused: S0 and S1 need different strategy files")
    base_cfg = {
        "port": args.port, "run_id": args.run_id, "provenance_tag": args.provenance_tag,
        "seed_root": int(args.seed_root), "max_output_tokens": int(args.max_output_tokens),
        "context_limit": int(args.context_limit), "context_margin": int(args.context_margin),
        "model_name": args.model_name, "cache_dir": args.cache_dir, "wheelhouse": args.wheelhouse,
        "runtime_deps": args.runtime_deps, "provider_retry_max": int(args.provider_retry_max),
    }
    if args.agent_import_path:
        base_cfg["agent_import_path"] = args.agent_import_path
    run_tests_cfg = {"max_calls": int(args.run_tests_max_calls), "tail_chars": int(args.run_tests_tail_chars),
                     "timeout_s": int(args.run_tests_timeout_s)}
    base_fp = {
        "mode": "lifecycle" if args.lifecycle else "scored", "draw_sha256": draw["_file_sha256"],
        "pool_sha256": draw["pool_sha256"], "max_output_tokens": base_cfg["max_output_tokens"],
        "seed_root": base_cfg["seed_root"], "source_commit": args.source_commit,
        "context_limit": base_cfg["context_limit"], "context_margin": base_cfg["context_margin"],
        "model_name": args.model_name, "agent_import_path": args.agent_import_path,
    }
    if args.lifecycle:
        run_draw, indices, label = {"sample": [draw["lifecycle_task"]]}, [0], "lifecycle"
    else:
        run_draw, indices, label = draw, parse_indices(args.indices, len(draw["sample"])), None
    arms: dict[str, dict[str, Any]] = {}

    def setup_arm(arm: str, source: str) -> None:
        strategy_sha = check_arm_strategy(arm, paths[source], pins[source])
        prompt = compute_system_prompt_sha256(paths[source])
        if prompt != _require_hex64(f"expected {arm} system-prompt sha256", prompts[source]):
            raise SystemExit(f"{arm} rendered system prompt hash differs from the expected value")
        cfg = {**base_cfg, "strategy_path": str(paths[source]), "run_tests": run_tests_cfg if arm == "S1" else None}
        out_dir = args.out / arm
        harbor = HarborCliRunner(cfg, out_dir)
        extra = {"arm": arm, "strategy_sha256": strategy_sha, "edit_origin": EDIT_ORIGINS[arm], "pilot": 2}
        if args.lifecycle:
            extra["lifecycle"] = True
        if args.agent_import_path:
            extra["agent_import_path"] = args.agent_import_path
        arms[arm] = {
            "runner": harbor, "fingerprint": arm_fingerprint(base_fp, arm, strategy_sha, prompt, cfg),
            "preflight": make_static_preflight(harbor, cfg, out_dir), "system_prompt_sha256": prompt, "row_extra": extra,
        }

    if args.replicate:
        if args.lifecycle:
            raise SystemExit("refused: the S0r replicate pass is a scored pass, not a lifecycle run")
        if len(indices) > MAX_REPLICATE_CHUNK_TASKS:
            raise SystemExit(f"refused: at most {MAX_REPLICATE_CHUNK_TASKS} tasks per S0r chunk (time bound)")
        setup_arm("S0r", "S0")
        a = arms["S0r"]
        summary = run_chunk(
            run_draw, indices, taskroot=args.taskroot, out_dir=args.out / "S0r", harbor_runner=a["runner"],
            server_alive=pid_alive_checker(args.server_pid), fingerprint=a["fingerprint"], preflight=a["preflight"],
            system_prompt_sha256=a["system_prompt_sha256"], label=f"S0r-{indices[0]:03d}-{indices[-1]:03d}",
            row_extra=a["row_extra"])
        print(json.dumps({k: summary[k] for k in ("complete", "stop_reason", "indices")}, sort_keys=True))
        if summary["stop_reason"] == "tripwire_namespace_or_mount":
            return 2
        if summary["stop_reason"]:
            return 3
        return 0 if summary["complete"] else 4
    if len(indices) > MAX_PAIRED_BLOCK_TASKS:
        raise SystemExit(f"refused: at most {MAX_PAIRED_BLOCK_TASKS} task per paired block (time bound)")
    for arm in ARMS:
        setup_arm(arm, arm)
    block = run_paired_block(run_draw, indices, taskroot=args.taskroot, out_root=args.out, arms=arms,
                             server_alive=pid_alive_checker(args.server_pid), label=label)
    print(json.dumps({k: block[k] for k in ("complete", "stop_reason", "indices", "arm_order")}, sort_keys=True))
    if block["stop_reason"] == "tripwire_namespace_or_mount":
        return 2
    if block["stop_reason"] and block["stop_reason"] != "incomplete":
        return 3
    return 0 if block["complete"] else 4


if __name__ == "__main__":
    raise SystemExit(main())
