"""Host-side ``run_tests`` tool for pilot 2's hand-written S1 (the agent may ask for test feedback).

Why this exists: S0 gives the agent no test feedback because the verifier's tests must never sit in the agent's
workspace (gate 6). The original Aider benchmark does show failing test output to the model. S1 restores that
single feedback channel without relaxing isolation, by running the tests OUTSIDE the agent's persistent workspace.

Design (every step is a counted, recorded event; the tool itself writes only inside the scratch directory):

1. HOST: stage the verifier's python test files (names ``test_*.py`` / ``*_test.py``) from the generated task root
   (``AAS_RUN_TESTS_SOURCE`` = ``<task>/tests``, an explicit setting) into a fresh host temp dir. NOT staged: ``.meta``
   (generator metadata), every ``*.sh`` (``test.sh`` holds the reward logic), caches. Anything else in ``tests/`` that
   is not a test-named python file is counted as ``unstaged_unexpected`` (for the 15 pilot tasks it is 0: each has one
   ``*_test.py``, paasio also ``test_utils.py``, plus ``.meta/*`` and ``test.sh``; names listed read-only on the cluster).
2. CONTAINER: create a fresh scratch dir ``/tmp/.aas_rt_<random>`` (mode 700) OUTSIDE ``/app``, upload the staged files
   into ``<scratch>/tests`` through the Harbor environment's ``upload_dir``.
3. CONTAINER: copy the CURRENT ``/app`` to ``<scratch>/work`` (refused if it holds any symlink); delete from the copy
   the agent's ``conftest.py``, ``sitecustomize.py``, ``usercustomize.py``, ``*.pth``, ``pytest.ini``, ``tox.ini``,
   ``setup.cfg``, ``pyproject.toml`` and any top-level ``pytest``/``_pytest``/``pluggy``/``iniconfig``/``packaging``/
   ``exceptiongroup``/``tomli``/``py.py`` entry (counted as ``shadowing_removed``); remove each test file's path, overlay
   the tests; run pytest from the scratch dir with ``PYTHONSAFEPATH=1`` (no cwd on ``sys.path``), the work dir
   APPENDED to ``sys.path`` and ``--import-mode=append`` (so stdlib and installed packages win over agent files such as
   ``json.py``), ``--noconftest``, ``-p no:cacheprovider``, ``PYTHONDONTWRITEBYTECODE=1``, ``--basetemp`` and ``TMPDIR``
   inside the scratch dir, under ``timeout``. ``/app`` is never the working directory; nothing is written to ``/logs/*``.
4. HOST: keep ONLY the last ``tail_chars`` characters of the output for the model; the step log gets counts only.
5. CONTAINER: delete the scratch dir (always), verify it is gone, then scan ``/app``, ``/tmp``, ``/var/tmp``,
   ``/dev/shm``, ``/logs/agent``, ``/logs/artifacts``, ``/staging``, ``$HOME`` for a regular file whose size equals a
   staged file's size AND whose SHA-256 equals its hash (so the claim is exactly "no byte-identical copy of a staged
   file in these places"; renamed copies are found, reformatted/encoded/partial ones are not). The scan is bounded
   (entry budget and 20 s); hitting a budget or being unable to read a candidate-sized file is ``scan_incomplete``,
   which fails closed with its own label. A remaining scratch dir, a hit or an incomplete scan makes ``cleanup_ok``
   false; the agent then raises ``HarborRunTestsCleanupError`` (kill and purge still run).

Time bound (computed from the timeouts below, enforced by exec timeouts, assuming Harbor honours ``timeout_sec``):
one call needs at most ``CALL_OVERHEAD_S`` (setup 30 + upload 30 + prep 90 + kill grace/slack 10 + remove 30 + scan 40
= 230 s) plus the pytest timeout. A call is refused unless ``remaining_wall >= MIN_REMAINING_WALL_S`` and the pytest
timeout is clamped to ``remaining_wall - CALL_OVERHEAD_S``, so a call that starts finishes inside the episode wall
budget by construction (a 60 s test limit gives at most 290 s per call).

Charged to the episode by the caller: one step per call (also a refused call), the wall-clock the call takes, and the
returned text goes into the message history and so into the context.

What the model DOES see: the end of the pytest output, which for failures contains test source lines, assertion
values and expected values (as in the original Aider benchmark): a deliberate leak; the model may overfit to it.
What it does not get: the test files at any path after the call, the full output, ``test.sh``, other tasks' tests.

Residual risks (stated, not solved): agent solution modules are imported next to the tests and run with them present
(an import-time copy of the test text that is not byte-identical would not be found); a detached process of the agent
that survives from earlier steps could read the scratch files while they exist (same uid; the pre-verifier kill only
runs at the end); an agent solution that writes to absolute paths while the tests run (it can do the same with any
command); the scratch dir can be filled up to the container tmpfs limit (the workspace copy is refused above 20 MiB).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import secrets
import shlex
import shutil
import tempfile
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

TOOL_NAME = "run_tests"
SCRATCH_PREFIX = "/tmp/.aas_rt_"
MAX_STAGE_FILES = 50
MAX_STAGE_BYTES = 2 * 1024 * 1024
MAX_WORKSPACE_KB = 20 * 1024
SETUP_TIMEOUT_S = 30
UPLOAD_TIMEOUT_S = 30
PREP_TIMEOUT_S = 90  # du 10 + copy 30 + overlay 30 + find/rm 10 (each under `timeout`) with slack
KILL_GRACE_S = 10  # timeout -k 5 plus slack
RM_TIMEOUT_S = 30
SCAN_BUDGET_S = 20  # inside the scan script
SCAN_EXEC_TIMEOUT_S = 40
SCAN_MAX_ENTRIES = 300_000
CALL_OVERHEAD_S = SETUP_TIMEOUT_S + UPLOAD_TIMEOUT_S + PREP_TIMEOUT_S + KILL_GRACE_S + RM_TIMEOUT_S + SCAN_EXEC_TIMEOUT_S
MIN_TEST_S = 10
MIN_REMAINING_WALL_S = CALL_OVERHEAD_S + MIN_TEST_S
SHADOW_NAMES = ("pytest.py", "pytest", "_pytest", "pluggy", "iniconfig", "packaging", "exceptiongroup", "tomli", "py.py")
_TEST_NAME = re.compile(r"^(?:test_.*\.py|.*_test\.py)$")
_SKIP_DIRS = frozenset({".meta", "__pycache__", ".pytest_cache"})
_SUMMARY = re.compile(r"^=+ (?P<body>.+?) in [0-9.]+s(?: \([0-9:]+\))? =+$", re.MULTILINE)
_COUNT = re.compile(r"(\d+) (passed|failed|errors?|skipped)")
_STATUS = re.compile(r"^aas_rt_status=(\w+)\s*$", re.MULTILINE)
_RC = re.compile(r"^aas_rt_rc=(\d+)\s*$", re.MULTILINE)
_SHADOW = re.compile(r"^aas_rt_shadow=(\d+)\s*$", re.MULTILINE)
_CLEAN = re.compile(r"^aas_rt_clean=(gone|remains)\s*$", re.MULTILINE)
_RESIDUE = re.compile(r"^aas_rt_residue=(\{.*\})\s*$", re.MULTILINE)
_MARKER_LINE = re.compile(r"^aas_rt_(?:status|rc|shadow)=.*\n?", re.MULTILINE)
TIMEOUT_RCS = frozenset({124, 137})


class RunTestsUnavailable(RuntimeError):
    """The tests could not be staged (no source dir, no test files, symlink, too large)."""


# In-container residue scan (python3, stdlib only). argv[1] = comma-separated sha256 list, argv[2] = comma-separated
# sizes of the staged files. Only files whose size is in the set are hashed. AAS_RT_ROOTS (colon-separated) overrides
# the default roots and AAS_RT_BUDGET_S / AAS_RT_MAX_ENTRIES the budgets; used only by the offline tests.
RESIDUE_SCAN_PY = r"""
import hashlib, json, os, stat, sys, time
hashes = set(h for h in (sys.argv[1] if len(sys.argv) > 1 else "").split(",") if h)
sizes = set(int(s) for s in (sys.argv[2] if len(sys.argv) > 2 else "").split(",") if s)
env_roots = os.environ.get("AAS_RT_ROOTS")
roots = env_roots.split(":") if env_roots else ["/app", "/tmp", "/var/tmp", "/dev/shm", "/logs/agent",
                                                "/logs/artifacts", "/staging", os.environ.get("HOME", "")]
budget = float(os.environ.get("AAS_RT_BUDGET_S", %(budget)d))
max_entries = int(os.environ.get("AAS_RT_MAX_ENTRIES", %(entries)d))
t0 = time.monotonic()
entries = hashed = hits = cand_err = walk_err = 0
incomplete = 0
def on_err(e):
    global walk_err
    walk_err += 1
for root in roots:
    if incomplete or not root or not os.path.isdir(root):
        continue
    for d, dirs, files in os.walk(root, followlinks=False, onerror=on_err):
        for f in files:
            entries += 1
            if entries > max_entries or time.monotonic() - t0 > budget:
                incomplete = 1
                break
            p = os.path.join(d, f)
            try:
                st = os.lstat(p)
            except OSError:
                walk_err += 1
                continue
            if not stat.S_ISREG(st.st_mode) or st.st_size not in sizes:
                continue
            try:
                with open(p, "rb") as fh:
                    digest = hashlib.sha256(fh.read()).hexdigest()
            except OSError:
                cand_err += 1
                continue
            hashed += 1
            if digest in hashes:
                hits += 1
        if incomplete:
            break
print("aas_rt_residue=" + json.dumps({"hashed": hashed, "hits": hits, "candidate_errors": cand_err,
                                      "walk_errors": walk_err, "entries": entries, "incomplete": incomplete}))
""" % {"budget": SCAN_BUDGET_S, "entries": SCAN_MAX_ENTRIES}


def new_scratch_path() -> str:
    return SCRATCH_PREFIX + secrets.token_hex(8)


@dataclass(frozen=True)
class RunTestsConfig:
    source_dir: Path
    max_calls: int
    tail_chars: int
    timeout_s: int


@dataclass(frozen=True)
class Stage:
    """Host-side staged test files (names and hashes only are ever recorded)."""

    root: Path
    test_files: tuple[str, ...]
    sha256: tuple[str, ...]
    sizes: tuple[int, ...]
    total_bytes: int
    unstaged_unexpected: int  # files in tests/ that are neither test-named python files nor .meta/*.sh/cache


def build_stage(source_dir: Path, stage_root: Path) -> Stage:
    """Copy the verifier's python test files (only) from ``source_dir`` into ``stage_root``.

    Skips ``.meta``, caches and every ``*.sh``; refuses symlinks and oversize sets; at least one test file is required.
    Counts the files that were not staged although they are not metadata or shell scripts.
    """
    if not source_dir.is_dir():
        raise RunTestsUnavailable("source_dir_missing")
    files: list[str] = []
    hashes: list[str] = []
    sizes: list[int] = []
    total = 0
    unexpected = 0
    for dirpath, dirnames, filenames in os.walk(source_dir, followlinks=False):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        for name in sorted(filenames):
            full = Path(dirpath) / name
            if full.is_symlink():
                raise RunTestsUnavailable("symlink_in_source")
            if not _TEST_NAME.match(name):
                if not name.endswith(".sh") and not name.endswith(".pyc"):
                    unexpected += 1
                continue
            if not full.is_file():
                raise RunTestsUnavailable("not_a_regular_file")
            data = full.read_bytes()
            total += len(data)
            rel = full.relative_to(source_dir).as_posix()
            if len(files) + 1 > MAX_STAGE_FILES or total > MAX_STAGE_BYTES:
                raise RunTestsUnavailable("stage_too_large")
            target = stage_root / rel
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(data)
            files.append(rel)
            hashes.append(hashlib.sha256(data).hexdigest())
            sizes.append(len(data))
    if not files:
        raise RunTestsUnavailable("no_test_files")
    return Stage(stage_root, tuple(files), tuple(hashes), tuple(sizes), total, unexpected)


def run_script(scratch: str, files: tuple[str, ...], timeout_s: int, app_dir: str = "/app") -> str:
    """POSIX sh run step (single exec). Prints ``aas_rt_shadow=``, ``aas_rt_status=`` and ``aas_rt_rc=`` markers."""
    s = shlex.quote(scratch)
    app = shlex.quote(app_dir)
    args = " ".join(shlex.quote(f) for f in files)
    shadow = " ".join(shlex.quote(n) for n in SHADOW_NAMES)
    return f"""# aas-run-tests
S={s}
[ -d "$S/tests" ] || {{ echo "aas_rt_status=missing_tests"; exit 0; }}
KB=$(timeout 10 du -sk {app} 2>/dev/null | cut -f1)
if [ -z "$KB" ] || [ "$KB" -gt {MAX_WORKSPACE_KB} ]; then echo "aas_rt_status=workspace_too_large"; exit 0; fi
mkdir -p "$S/work" "$S/bt" "$S/tmp" || {{ echo "aas_rt_status=mkdir_failed"; exit 0; }}
timeout 30 cp -a {app}/. "$S/work/" || {{ echo "aas_rt_status=copy_failed"; exit 0; }}
if [ -n "$(timeout 10 find "$S/work" -type l 2>/dev/null | head -1)" ]; then echo "aas_rt_status=symlink_in_workspace"; exit 0; fi
timeout 10 find "$S/work" \\( -name conftest.py -o -name sitecustomize.py -o -name usercustomize.py -o -name '*.pth' -o -name pytest.ini -o -name tox.ini -o -name setup.cfg -o -name pyproject.toml \\) -type f -delete 2>/dev/null
n=0
for name in {shadow}; do
  if [ -e "$S/work/$name" ]; then rm -rf -- "$S/work/$name"; n=$((n+1)); fi
done
echo "aas_rt_shadow=$n"
(cd "$S/tests" && timeout 10 find . -type f) | while read -r f; do rm -f -- "$S/work/$f"; done
timeout 30 cp -a "$S/tests/." "$S/work/" || {{ echo "aas_rt_status=overlay_failed"; exit 0; }}
cd "$S/work" || {{ echo "aas_rt_status=cd_failed"; exit 0; }}
export PYTHONDONTWRITEBYTECODE=1 PYTHONSAFEPATH=1 TMPDIR="$S/tmp"
timeout -k 5 {int(timeout_s)} python3 -c 'import os, sys; sys.path.append(os.getcwd()); import pytest; sys.exit(pytest.main(sys.argv[1:]))' -p no:cacheprovider --noconftest --import-mode=append --basetemp="$S/bt" --tb=short -rfE --color=no {args} 2>&1
rc=$?
echo
echo "aas_rt_status=ran"
echo "aas_rt_rc=$rc"
"""


def cleanup_script(scratch: str) -> str:
    s = shlex.quote(scratch)
    return f"""# aas-run-tests-cleanup
S={s}
rm -rf -- "$S" 2>/dev/null
if [ -e "$S" ] || [ -L "$S" ]; then echo "aas_rt_clean=remains"; else echo "aas_rt_clean=gone"; fi
"""


def residue_command(hashes: tuple[str, ...], sizes: tuple[int, ...]) -> str:
    return (f"# aas-run-tests-residue\ncd / && python3 -I -S -c {shlex.quote(RESIDUE_SCAN_PY)} "
            f"{shlex.quote(','.join(hashes))} {shlex.quote(','.join(str(s) for s in sorted(set(sizes))))}\n")


def parse_run_output(text: str) -> dict[str, Any]:
    """Counts and markers from the full output; the output itself is not kept."""
    status = _STATUS.findall(text or "")
    rcs = _RC.findall(text or "")
    shadow = _SHADOW.findall(text or "")
    summaries = list(_SUMMARY.finditer(text or ""))
    counts = {"passed": 0, "failed": 0, "errors": 0, "skipped": 0}
    if summaries:
        for number, word in _COUNT.findall(summaries[-1].group("body")):
            key = "errors" if word.startswith("error") else word
            counts[key] += int(number)
    return {"status": status[-1] if status else None, "rc": int(rcs[-1]) if rcs else None,
            "shadowing_removed": int(shadow[-1]) if shadow else 0, "summary_found": bool(summaries), **counts}


def tail_for_model(text: str, tail_chars: int) -> tuple[str, bool]:
    """Output without the marker lines, last ``tail_chars`` characters; a fixed prefix marks truncation (not counted)."""
    body = _MARKER_LINE.sub("", text or "").rstrip("\n")
    if len(body) <= tail_chars:
        return body, False
    return "[... earlier output omitted ...]\n" + body[-tail_chars:], True


@dataclass
class RunTestsResult:
    model_text: str
    return_code: int | None
    record: dict[str, Any]
    cleanup_ok: bool = True


def _new_record(call: int) -> dict[str, Any]:
    return {"call": call, "outcome": "unavailable", "rc": None, "timed_out": False, "passed": None, "failed": None,
            "errors": None, "skipped": None, "summary_found": False, "output_chars": 0, "returned_chars": 0,
            "truncated": False, "files_staged": 0, "unstaged_unexpected": None, "shadowing_removed": 0,
            "elapsed_s": 0.0, "cleanup_ok": None, "scratch_gone": None, "residue_hits": None,
            "residue_hashed": None, "residue_candidate_errors": None, "residue_walk_errors": None,
            "residue_entries": None, "scan_incomplete": False}


@dataclass
class RunTestsTool:
    config: RunTestsConfig
    calls: int = 0
    records: list[dict[str, Any]] = field(default_factory=list)
    scratch_factory: Callable[[], str] = new_scratch_path

    def successes(self) -> int:
        """Calls where the tests ran AND returned a pytest summary (pass or fail alike); refused, timed-out,
        unavailable and summary-less calls do not count."""
        return sum(1 for r in self.records
                   if r["outcome"] == "ran" and r.get("summary_found") and not r.get("timed_out"))

    def tool_failed(self) -> bool:
        """True if a call that was allowed to start failed to run the tests for a reason other than a refusal
        (staging, upload, setup such as workspace_too_large, exec error): the tool is then treated as unavailable."""
        return any(r["outcome"] not in ("ran", "refused_cap", "refused_time") for r in self.records)

    def summary(self) -> dict[str, Any]:
        """Counts only; published in context.metadata['aas_run_tests']."""
        ran = [r for r in self.records if r["outcome"] == "ran"]
        touched = [r for r in self.records if r.get("cleanup_ok") is not None]
        return {
            "calls": self.calls, "ran": len(ran), "successes": self.successes(),
            "refused_cap": sum(1 for r in self.records if r["outcome"] == "refused_cap"),
            "refused_time": sum(1 for r in self.records if r["outcome"] == "refused_time"),
            "unavailable": sum(1 for r in self.records if r["outcome"] not in ("ran", "refused_cap", "refused_time")),
            "timeouts": sum(1 for r in self.records if r.get("timed_out")),
            # a record whose cleanup never finished (cancelled) is False; refused/unstarted calls are True
            "cleanup_failed": sum(1 for r in self.records if r.get("cleanup_ok") is False),
            "calls_without_cleanup_record": len(self.records) - len(touched),
            "scan_incomplete": sum(1 for r in self.records if r.get("scan_incomplete")),
            "residue_hits": sum(int(r.get("residue_hits") or 0) for r in self.records),
            "shadowing_removed": sum(int(r.get("shadowing_removed") or 0) for r in self.records),
            "unstaged_unexpected": max([int(r.get("unstaged_unexpected") or 0) for r in self.records] or [0]),
            "max_calls": self.config.max_calls, "tail_chars": self.config.tail_chars,
            "timeout_s": self.config.timeout_s,
            "last": {k: ran[-1].get(k) for k in ("passed", "failed", "errors", "skipped", "rc")} if ran else None,
        }

    async def run(self, environment: Any, remaining_wall_s: float) -> RunTestsResult:
        """One call. An environment problem is recorded as an outcome, not raised; cleanup always runs."""
        self.calls += 1
        record = _new_record(self.calls)
        self.records.append(record)
        if self.calls > self.config.max_calls:
            record.update(outcome="refused_cap", cleanup_ok=True, scratch_gone=True)  # nothing touched
            return RunTestsResult(
                f"run_tests call limit reached ({self.config.max_calls}); no tests were run.", 126, record)
        if remaining_wall_s < MIN_REMAINING_WALL_S:
            record.update(outcome="refused_time", cleanup_ok=True, scratch_gone=True)
            return RunTestsResult("run_tests refused: not enough time left in the episode.", 126, record)
        started = time.monotonic()
        stage_root = Path(tempfile.mkdtemp(prefix="aas-rt-stage-"))
        scratch = self.scratch_factory()
        state: dict[str, Any] = {"hashes": (), "sizes": (), "touched": False}
        try:
            result = await self._attempt(environment, record, stage_root, scratch, remaining_wall_s, state)
        finally:
            shutil.rmtree(stage_root, ignore_errors=True)
            if state["touched"]:  # the scratch dir may hold test files: delete, verify, scan (always)
                record["cleanup_ok"] = False  # stays False if this await is cancelled (fail closed)
                record["cleanup_ok"] = await asyncio.shield(
                    _cleanup(environment, scratch, state["hashes"], state["sizes"], record))
            else:
                record.update(cleanup_ok=True, scratch_gone=True)  # nothing was ever created in the container
            record["elapsed_s"] = round(time.monotonic() - started, 3)
        result.cleanup_ok = bool(record["cleanup_ok"])
        return result

    async def _attempt(self, environment: Any, record: dict[str, Any], stage_root: Path, scratch: str,
                       remaining_wall_s: float, state: dict[str, Any]) -> RunTestsResult:
        unavailable = "run_tests is unavailable (tests could not be prepared); no tests were run."
        try:
            stage = build_stage(self.config.source_dir, stage_root)
        except (RunTestsUnavailable, OSError):
            return RunTestsResult(unavailable, 126, record)
        state["hashes"], state["sizes"] = stage.sha256, stage.sizes
        record["files_staged"] = len(stage.test_files)
        record["unstaged_unexpected"] = stage.unstaged_unexpected
        upload = getattr(environment, "upload_dir", None)
        if upload is None:
            record["outcome"] = "upload_failed"
            return RunTestsResult(unavailable, 126, record)
        state["touched"] = True  # from the mkdir on, cleanup and the residue scan are mandatory
        try:
            made = await environment.exec(f"mkdir -m 700 {shlex.quote(scratch)}", timeout_sec=SETUP_TIMEOUT_S)
            if getattr(made, "return_code", 1) != 0:
                raise RuntimeError("mkdir failed")
            await asyncio.wait_for(upload(stage_root, f"{scratch}/tests"), timeout=UPLOAD_TIMEOUT_S)
        except Exception:  # noqa: BLE001 - an outcome, not an error; cleanup still runs
            record["outcome"] = "upload_failed"
            return RunTestsResult(unavailable, 126, record)
        timeout = int(max(1, min(self.config.timeout_s, remaining_wall_s - CALL_OVERHEAD_S)))
        try:
            res = await environment.exec(run_script(scratch, stage.test_files, timeout),
                                         timeout_sec=PREP_TIMEOUT_S + timeout + KILL_GRACE_S)
            full = (getattr(res, "stdout", "") or "") + (getattr(res, "stderr", "") or "")
        except Exception as exc:  # noqa: BLE001
            timed_out = isinstance(exc, (TimeoutError, asyncio.TimeoutError))
            record.update(outcome="exec_error", timed_out=timed_out)
            return RunTestsResult("run_tests did not complete (timeout); no result." if timed_out
                                  else "run_tests failed to execute; no result.", 124 if timed_out else 126, record)
        parsed = parse_run_output(full)
        record["output_chars"] = len(full)
        record["shadowing_removed"] = parsed["shadowing_removed"]
        if parsed["status"] != "ran":
            record["outcome"] = f"setup_{parsed['status'] or 'unparsed'}"
            return RunTestsResult("run_tests could not prepare the test run; no tests were run.", 126, record)
        timed_out = parsed["rc"] in TIMEOUT_RCS
        text, truncated = tail_for_model(full, self.config.tail_chars)
        record.update(outcome="ran", rc=parsed["rc"], timed_out=timed_out, passed=parsed["passed"],
                      failed=parsed["failed"], errors=parsed["errors"], skipped=parsed["skipped"],
                      summary_found=parsed["summary_found"], returned_chars=len(text), truncated=truncated)
        if timed_out:
            note = f"[run_tests: killed after the {timeout} s time limit]"
            text = (text + chr(10) + note).lstrip(chr(10))
        return RunTestsResult(text, parsed["rc"], record)


async def _cleanup(environment: Any, scratch: str, hashes: tuple[str, ...], sizes: tuple[int, ...],
                   record: dict[str, Any]) -> bool:
    """Delete the scratch dir, verify deletion, scan for residue. Returns cleanup_ok; fills the record."""
    gone = False
    try:
        res = await environment.exec(cleanup_script(scratch), timeout_sec=RM_TIMEOUT_S)
        found = _CLEAN.findall(getattr(res, "stdout", "") or "")
        gone = bool(found) and found[-1] == "gone" and getattr(res, "return_code", 1) == 0
    except Exception:  # noqa: BLE001
        gone = False
    scan: dict[str, Any] | None = None
    try:
        res = await environment.exec(residue_command(hashes, sizes), timeout_sec=SCAN_EXEC_TIMEOUT_S)
        found = _RESIDUE.findall(getattr(res, "stdout", "") or "")
        if found and getattr(res, "return_code", 1) == 0:
            scan = json.loads(found[-1])
    except Exception:  # noqa: BLE001
        scan = None
    # A scan that did not run, hit its budget, or could not read a candidate-sized file is INCOMPLETE (own label).
    incomplete = scan is None or bool(scan.get("incomplete")) or int(scan.get("candidate_errors") or 0) > 0
    record.update(
        scratch_gone=gone, scan_incomplete=incomplete,
        residue_hits=None if scan is None else int(scan.get("hits") or 0),
        residue_hashed=None if scan is None else scan.get("hashed"),
        residue_candidate_errors=None if scan is None else scan.get("candidate_errors"),
        residue_walk_errors=None if scan is None else scan.get("walk_errors"),
        residue_entries=None if scan is None else scan.get("entries"),
    )
    return gone and not incomplete and record["residue_hits"] == 0
