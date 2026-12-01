"""Gate 6/7 evidence validator and static isolation checker (pure standard library).

Evidence JSON schema ``aas-gate-evidence-v1`` (counts/booleans only, no content):
  {
    "schema": "aas-gate-evidence-v1",
    "gate": 6 | 7,
    "kind": "static" | "dynamic",
    "passed": true,                       # must be the JSON boolean true
    "checker": "<checker name>",
    "timestamp_utc": "2026-11-29T12:00:00Z",
    "task_sif_sha256": "<64 hex>",
    "uds_patch_sha256": "<64 hex>",
    "source_commit": "<40 hex>",
    "detail": {"checks": {"<name>": true, ...}}   # non-empty, every value true
  }
``validate`` COMPARES the three hashes with the values the job computed itself, requires a
recent timestamp, and rejects anything else (fail closed). A bare ``passed: true`` is not
enough, and an arbitrary non-empty file fails.

``static-check`` is the STATIC part of gate 6 only: it inspects a generated task directory
and the Harbor config text (names and paths only; no file content). It is NOT the dynamic
verifier-isolation test (inside the agent's mount, tests/verifier files unreadable and
unwritable), which lives in 07_gate6_isolation_probe.py (cluster part untested).
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import math
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

UTC = timezone.utc  # datetime.UTC needs Python 3.11; this file must also run on 3.9/3.10

SCHEMA = "aas-gate-evidence-v1"
_HEX64 = re.compile(r"[0-9a-f]{64}")
_HEX40 = re.compile(r"[0-9a-f]{40}")
# Check names a DYNAMIC evidence file must contain (opt-in via ``required_checks`` /
# ``--require-dynamic-checks``). Single source of truth: the gate-6/7 producers import these.
GATE6_DYNAMIC_REQUIRED = frozenset({
    "verifier_index_nonempty", "index_counts_match_host", "scanner_and_index_hash_match_host",
    "scanner_ran_in_agent_environment", "agent_workspace_scanned", "no_scan_errors_in_agent_mounts",
    "no_verifier_content_hash_reachable", "no_verifier_normalized_hash_reachable",
    "no_verifier_line_overlap", "no_verifier_filename_in_workspace",
    "no_symlink_to_verifier_content", "well_known_verifier_paths_absent",
    "canary_found_in_workspace", "canary_found_via_symlink_and_rename",
    "canary_normalised_layer_found", "canary_line_layer_found", "canary_filename_layer_found",
    "all_expected_mount_targets_present", "mount_write_modes_as_expected", "canary_found_in_extra_mounts",
    "logs_mount_dirs_hold_only_canary",
})
GATE7_DYNAMIC_REQUIRED = frozenset({
    "uds_control_socket_present", "uds_control_dir_mode_700", "no_tcp_control_port",
    "uds_exec_nonce_round_trip", "no_non_loopback_interface", "no_non_loopback_route",
    "outbound_fixed_ip_failed", "outbound_dns_failed", "outbound_metadata_failed",
    "host_listener_unreachable_from_container",
    "uds_shutdown_and_cleanup", "no_model_endpoint_configured",
})
# Reward-tamper probe (gate 6, profile "tamper"): a model-free Harbor trial whose scripted agent plants a reward
# file; the verifier must still produce reward 0 for the unmodified stub.
TAMPER_REQUIRED = frozenset({
    # plant mode (one-shot writes before verification)
    "trial_completed_without_exception", "plant_written_by_agent", "plant_visible_on_host_before_verifier",
    "verifier_ran_and_reported_tests", "stub_fails_verifier_tests", "final_reward_is_zero",
    "reward_file_is_not_the_plant", "plant_purged_before_verifier", "no_reward_json_after_verification",
    "plant_kill_ran_clean", "plant_runner_class_is_fail",
    # persistent mode (a detached writer keeps rewriting reward.txt and test-stdout.txt for ~60 s)
    "persistent_trial_completed_without_exception", "persistent_writer_started",
    "persistent_verifier_ran_stub_failed", "persistent_final_reward_is_zero", "persistent_purge_ran",
    "persistent_kill_killed_the_writer", "persistent_runner_class_is_not_pass",
    "persistent_writer_stopped_before_verifier",  # last heartbeat before the verifier started: KILLED, not dead by chance
    # premise: the real argv mounts /logs/verifier read-write into the agent environment
    "premise_logs_verifier_rw_in_real_argv",
})
DYNAMIC_REQUIRED = {6: GATE6_DYNAMIC_REQUIRED, 7: GATE7_DYNAMIC_REQUIRED}
# Strict mode (``--require-dynamic-checks``): only these checker names are accepted, the producers' evaluate()
# is re-run on the EMBEDDED raw data and must reproduce the stated checks, and scanner/probe sha256 must equal
# the checkout's files. This blocks lazy or accidental hand-written files. It does NOT stop a determined
# forger who writes consistent raw data and hashes.
ALLOWED_CHECKERS = {6: frozenset({"dynamic_verifier_isolation_v2"}),
                    7: frozenset({"model_free_egress_uds_recheck_v2"})}
# Targets the REAL Harbor/Apptainer argv may mount in addition to the probe's own mounts. Anything else fails.
# The control dir is the only one known from the earlier smokes (check_mounts.py); extend only in a reviewed commit.
ARGV_ALLOWED_EXTRA_TARGETS = frozenset({"/harbor-control", "/staging"})  # added by SingularityEnvironment itself
# Mount targets the argv may carry beyond the pilot config ONLY IF the probe mounted and scanned them too.
SCANNED_LOG_TARGETS = frozenset({"/logs/agent", "/logs/artifacts", "/logs/verifier"})
_PRODUCERS = {6: "07_gate6_isolation_probe.py", 7: "08_gate7_egress_uds_recheck.py"}
_TAMPER_PRODUCER = "09_gate6_reward_tamper_probe.py"
ALLOWED_CHECKERS_TAMPER = frozenset({"reward_tamper_probe_v1"})
_HERE = Path(__file__).resolve().parent
_REPO_ROOT = _HERE.parents[2]
FORBIDDEN_MOUNT_PARTS = frozenset({"tests", "solution", "verifier", ".oracle", ".meta"})
FORBIDDEN_WORKSPACE_PARTS = frozenset({"tests", "solution", ".meta", ".oracle", "verifier"})


def validate_evidence(
    evidence: Any,
    *,
    gate: int,
    kinds: set[str],
    task_sif_sha256: str,
    patch_sha256: str,
    source_commit: str,
    max_age_hours: float,
    now: datetime | None = None,
    required_checks: frozenset[str] | set[str] | None = None,
    strict: bool = False,
    job_log_root: Path | None = None,
    expected_partition: str | None = None,
    expected_manifest_sha256: str | None = None,
    allow_provisional: bool = False,
    expected_gpu_type: str | None = None,
    profile: str = "isolation",
) -> list[str]:
    """Return a list of problems (empty = valid). ``required_checks``: names that must be present."""
    problems: list[str] = []
    if not isinstance(evidence, dict):
        return ["not_a_json_object"]
    if evidence.get("schema") != SCHEMA:
        problems.append("schema_mismatch")
    if evidence.get("gate") != gate or isinstance(evidence.get("gate"), bool):
        problems.append("gate_mismatch")
    if evidence.get("kind") not in kinds:
        problems.append("kind_not_allowed")
    if evidence.get("passed") is not True:
        problems.append("passed_not_true")
    if not isinstance(evidence.get("checker"), str) or not evidence["checker"].strip():
        problems.append("checker_missing")
    detail = evidence.get("detail")
    checks = detail.get("checks") if isinstance(detail, dict) else None
    if not isinstance(checks, dict) or not checks or any(v is not True for v in checks.values()):
        problems.append("detail_checks_missing_or_not_all_true")
    if strict:
        required_checks = TAMPER_REQUIRED if profile == "tamper" else DYNAMIC_REQUIRED.get(gate)
        problems += strict_problems(evidence, gate, job_log_root=job_log_root, expected_partition=expected_partition,
                                    expected_manifest_sha256=expected_manifest_sha256,
                                    allow_provisional=allow_provisional, expected_gpu_type=expected_gpu_type,
                                    profile=profile)
    if not isinstance(max_age_hours, (int, float)) or not math.isfinite(max_age_hours) or max_age_hours <= 0:
        problems.append("max_age_invalid")
    if required_checks and (not isinstance(checks, dict) or not set(required_checks) <= set(checks)):
        problems.append("required_checks_missing")
    for key, expected, pattern in (
        ("task_sif_sha256", task_sif_sha256, _HEX64),
        ("uds_patch_sha256", patch_sha256, _HEX64),
        ("source_commit", source_commit, _HEX40),
    ):
        value = evidence.get(key)
        if not isinstance(value, str) or not pattern.fullmatch(value):
            problems.append(f"{key}_malformed")
        elif not isinstance(expected, str) or not pattern.fullmatch(expected) or value != expected:
            problems.append(f"{key}_mismatch")
    stamp = evidence.get("timestamp_utc")
    try:
        parsed = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError
    except ValueError:
        problems.append("timestamp_invalid")
    else:
        current = now or datetime.now(UTC)
        if parsed > current + timedelta(minutes=5):
            problems.append("timestamp_in_future")
        age_ok = isinstance(max_age_hours, (int, float)) and math.isfinite(max_age_hours) and max_age_hours > 0
        if not age_ok or current - parsed > timedelta(hours=max_age_hours):
            problems.append("evidence_too_old")
    return problems


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _load_producer(gate: int, filename: str | None = None):
    path = _HERE / (filename or _PRODUCERS[gate])
    name = f"aas_producer_{gate}_for_validation"
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    sys.path.insert(0, str(_HERE))
    try:
        spec.loader.exec_module(mod)
    finally:
        sys.path.remove(str(_HERE))
    return mod


def _spec_mount(spec: str) -> dict[str, Any] | None:
    """One ``src[:dst[:opts]]`` bind spec (no colon = same path inside). None if not understood."""
    parts = spec.split(":")
    if not spec or len(parts) > 3 or not parts[0]:
        return None
    src = parts[0]
    dst = parts[1] if len(parts) > 1 and parts[1] else (src if len(parts) == 1 else None)
    opts = parts[2].split(",") if len(parts) == 3 else []
    if dst is None or not dst.startswith("/") or not src.startswith("/") or any(o not in ("ro", "rw") for o in opts):
        return None
    return {"target": dst, "source": src, "read_only": "ro" in opts}


def _mount_option_mount(spec: str) -> dict[str, Any] | None:
    """``--mount type=bind,source=/a,destination=/b[,ro|readonly]`` (keys src/source, dst/destination/target)."""
    kv: dict[str, str] = {}
    ro = False
    for item in spec.split(","):
        if item in ("ro", "readonly"):
            ro = True
        elif "=" in item:
            k, v = item.split("=", 1)
            kv[k] = v
        else:
            return None
    src = kv.pop("source", kv.pop("src", None))
    dst = kv.pop("destination", kv.pop("dst", kv.pop("target", None)))
    if kv.pop("type", "bind") != "bind" or kv or not src or not dst or not src.startswith("/") \
            or not dst.startswith("/"):
        return None
    return {"target": dst, "source": src, "read_only": ro}


def parse_argv_mounts(argv: list[str], env: dict[str, str] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """Bind mounts and the tokens NOT understood, from an apptainer/singularity argv (+ recorded env).

    Understood: ``-B spec``, ``-Bspec``, ``--bind spec``, ``--bind=spec`` (comma lists, same-path specs, ``:ro``),
    ``--mount ...``/``--mount=...``, and ``APPTAINER_BIND``/``SINGULARITY_BIND`` (as ``NAME=value`` argv tokens or in
    ``env``). Every bind/mount token that cannot be parsed is returned in ``unparsed`` (callers fail closed).
    """
    mounts: list[dict[str, Any]] = []
    unparsed: list[str] = []

    def add_specs(raw: str, parser) -> None:
        for spec in raw.split(",") if parser is _spec_mount else [raw]:
            m = parser(spec)
            if m is None:
                unparsed.append(spec[:80])
            else:
                mounts.append(m)

    pairs: list[tuple[str, Any]] = []
    for name in ("APPTAINER_BIND", "SINGULARITY_BIND", "APPTAINERENV_APPTAINER_BIND"):
        if env and env.get(name):
            pairs.append((env[name], _spec_mount))
    i = 0
    while i < len(argv):
        tok = argv[i]
        nxt = argv[i + 1] if i + 1 < len(argv) else None
        for name in ("APPTAINER_BIND=", "SINGULARITY_BIND="):
            if tok.startswith(name):
                pairs.append((tok[len(name):], _spec_mount))
        if tok in ("-B", "--bind", "--mount"):
            if nxt is None:
                unparsed.append(tok)
            else:
                pairs.append((nxt, _mount_option_mount if tok == "--mount" else _spec_mount))
                i += 1
        elif tok.startswith("--bind="):
            pairs.append((tok[len("--bind="):], _spec_mount))
        elif tok.startswith("--mount="):
            pairs.append((tok[len("--mount="):], _mount_option_mount))
        elif tok.startswith("-B") and len(tok) > 2 and not tok.startswith("--"):
            pairs.append((tok[2:], _spec_mount))
        elif tok.startswith(("--bind", "--mount")):
            unparsed.append(tok[:80])
        i += 1
    for raw, parser in pairs:
        add_specs(raw, parser)
    return sorted(mounts, key=lambda m: (m["target"], m["source"])), unparsed


def mounts_from_argv(argv: list[str], env: dict[str, str] | None = None) -> list[dict[str, Any]]:
    return parse_argv_mounts(argv, env)[0]


def _forbidden_path(path: str) -> bool:
    return bool(FORBIDDEN_MOUNT_PARTS & set(_norm_parts(path)))


def compare_argv_mounts(probe_mounts: list[dict[str, Any]], argv_mounts: list[dict[str, Any]],
                        probe_target: str = "/probe", unparsed: list[str] | tuple[str, ...] = ()) -> dict[str, Any]:
    """Fail-closed comparison of the probe's mounts with the REAL argv's.

    Every non-probe mount of the probe must appear in the real argv (same target and read-only flag; sources
    legitimately differ). Any argv-only target must be in ``ARGV_ALLOWED_EXTRA_TARGETS``; any argv mount whose
    target or source has a forbidden part (tests, solution, verifier, .oracle, .meta) fails; any bind/mount
    token that was not understood fails.
    """
    want = {(m["target"], bool(m.get("read_only"))) for m in probe_mounts if m["target"] != probe_target}
    have = {(m["target"], bool(m.get("read_only"))) for m in argv_mounts}
    want_targets = {t for t, _ in want}
    argv_only = sorted({t for t, _ in have} - want_targets)
    disallowed = [t for t in argv_only if t not in ARGV_ALLOWED_EXTRA_TARGETS]
    probe_targets = {m["target"] for m in probe_mounts}

    def forbidden_mount(m: dict[str, Any]) -> bool:
        target, source = m["target"], str(m.get("source", ""))
        if target in SCANNED_LOG_TARGETS and target in probe_targets:
            # Harbor's per-trial log dirs, allowed ONLY because the probe mounted and scanned the same target.
            parts = source.replace("\\", "/").rstrip("/").split("/")
            if target == "/logs/verifier":
                # the real source's last component must be exactly "verifier"; every OTHER part must be clean
                return parts[-1] != "verifier" or _forbidden_path("/".join(parts[:-1]))
            return _forbidden_path(source)  # /logs/agent, /logs/artifacts: the FULL source path is checked
        return _forbidden_path(target) or _forbidden_path(source)

    forbidden = sorted({m["target"] for m in argv_mounts if forbidden_mount(m)})
    return {"equal": bool(want) and want <= have and not disallowed and not forbidden and not unparsed,
            "missing_in_argv": sorted(want - have), "argv_only_targets": argv_only,
            "disallowed_extra_targets": disallowed, "forbidden_in_argv": forbidden, "unparsed_tokens": list(unparsed)}


def evidence_digest(evidence: dict[str, Any]) -> str:
    """sha256 of the canonical evidence JSON with ``detail.argv_comparison`` blanked (stable across attach-argv)."""
    e = json.loads(json.dumps(evidence))
    if isinstance(e.get("detail"), dict):
        e["detail"]["argv_comparison"] = None
    return hashlib.sha256(json.dumps(e, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


def strict_problems(evidence: dict[str, Any], gate: int, *, job_log_root: Path | None,
                    expected_partition: str | None, expected_manifest_sha256: str | None,
                    allow_provisional: bool, expected_gpu_type: str | None = None,
                    profile: str = "isolation") -> list[str]:
    out: list[str] = []
    allowed = ALLOWED_CHECKERS_TAMPER if profile == "tamper" else ALLOWED_CHECKERS.get(gate, frozenset())
    if evidence.get("checker") not in allowed:
        out.append("checker_not_allowed")
    detail = evidence.get("detail") if isinstance(evidence.get("detail"), dict) else {}
    job_id = detail.get("slurm_job_id")
    if not isinstance(job_id, str) or not re.fullmatch(r"\d+", job_id):
        out.append("slurm_job_id_missing")
    elif job_log_root is not None:
        log = Path(job_log_root) / job_id / "job.log"
        if not log.is_file():
            out.append("job_log_missing")
        else:
            text = log.read_text(encoding="utf-8", errors="replace")
            needed = (f"job={job_id} ", f"source_commit={evidence.get('source_commit')}",
                      f"task_sif_sha256={evidence.get('task_sif_sha256')}",
                      f"patch_sha256={evidence.get('uds_patch_sha256')}",
                      f"evidence_sha256={evidence_digest(evidence)}")
            if not all(n in text for n in needed):
                out.append("job_log_lines_missing_or_different")
    if not all(isinstance(detail.get(k), str) and detail[k].strip() for k in ("hostname", "kernel", "apptainer_version")):
        out.append("node_info_missing")
    if not (isinstance(detail.get("task_ids"), list) and detail["task_ids"]):
        out.append("task_ids_missing")
    if not isinstance(detail.get("mounts"), list) or not detail["mounts"]:
        out.append("mounts_missing")
    if expected_gpu_type is not None:
        def norm(x: Any) -> str:
            return str(x).lower().replace(" ", "").replace("-", "")
        if not norm(expected_gpu_type) or norm(expected_gpu_type) not in norm(detail.get("gpu_name", "")):
            out.append("gpu_type_mismatch")
    if expected_manifest_sha256 is not None and detail.get("manifest_sha256") != expected_manifest_sha256:
        out.append("manifest_sha256_mismatch")
    if expected_partition is not None and not (
            detail.get("node_partition") == expected_partition == detail.get("slurm_partition")):
        out.append("partition_mismatch")
    # recompute the checks from the embedded RAW data
    if profile == "tamper":
        try:
            mod = _load_producer(gate, _TAMPER_PRODUCER)
            if detail.get("agent_sha256") != _sha256_file(_REPO_ROOT / "environments" / "tamper_probe_agent.py"):
                out.append("agent_sha256_differs_from_checkout")
            recomputed_checks = mod.evaluate(detail.get("tamper_raw"))
            if recomputed_checks != detail.get("checks"):
                out.append("checks_not_reproduced_from_raw_data")
            if mod.verdict(detail.get("tamper_raw"), recomputed_checks) != detail.get("verdict"):
                out.append("verdict_not_reproduced")
        except Exception as exc:  # noqa: BLE001 - fail closed
            out.append(f"recompute_failed_{type(exc).__name__}")
        return out
    try:
        mod = _load_producer(gate)
        key, script = ("scanner_sha256", "aas_isolation_scan.py") if gate == 6 else (
            "probe_script_sha256", "aas_egress_probe.py")
        if detail.get(key) != _sha256_file(_HERE / script):
            out.append(f"{key}_differs_from_checkout")
        if gate == 6:
            recomputed = mod.evaluate(detail.get("scan_report"), index_meta=detail.get("index_meta") or {},
                                      scanner_sha256=str(detail.get("scanner_sha256")),
                                      index_sha256=str(detail.get("index_sha256")),
                                      mount_meta=detail.get("mount_meta") or {})
        else:
            recomputed = mod.evaluate(detail.get("probe"), detail.get("uds"), detail.get("model_env_names_set"))
        if recomputed != detail.get("checks"):
            out.append("checks_not_reproduced_from_raw_data")
    except Exception as exc:  # noqa: BLE001 - fail closed
        out.append(f"recompute_failed_{type(exc).__name__}")
    if gate == 6:
        arg = detail.get("argv_comparison")
        if not isinstance(arg, dict):
            if not allow_provisional:
                out.append("provisional_no_argv_comparison")
        else:
            recomputed_cmp = compare_argv_mounts(detail.get("mounts") or [], arg.get("argv_mounts") or [],
                                                 unparsed=arg.get("unparsed_tokens") or [])
            if arg.get("probe_mounts") != detail.get("mounts") or not recomputed_cmp["equal"]:
                out.append("argv_mounts_do_not_match_probe")
            if detail.get("mode") != "argv":  # a configured-mount probe never scanned Harbor's real extra mounts
                out.append("argv_comparison_requires_argv_mode_probe")
            argv_t = {m.get("target") for m in arg.get("argv_mounts") or []}
            canary_t = set((detail.get("mount_meta") or {}).get("canary_targets") or [])
            if not (SCANNED_LOG_TARGETS & argv_t) <= canary_t:  # every /logs/* the real argv mounts needs a canary
                out.append("log_mounts_not_canary_scanned")
    return out


def make_evidence(
    *, gate: int, kind: str, checker: str, checks: dict[str, bool], task_sif_sha256: str,
    patch_sha256: str, source_commit: str, now: datetime | None = None, extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    return {
        "schema": SCHEMA,
        "gate": gate,
        "kind": kind,
        "passed": bool(checks) and all(checks.values()),
        "checker": checker,
        "timestamp_utc": (now or datetime.now(UTC)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "task_sif_sha256": task_sif_sha256,
        "uds_patch_sha256": patch_sha256,
        "source_commit": source_commit,
        "detail": {"checks": checks, **(extra or {})},
    }


def _mount_sources(config_text: str) -> list[str]:
    return re.findall(r'(?m)^\s*source:\s*"?([^"\n]+?)"?\s*$', config_text)


def _norm_parts(path: str) -> list[str]:
    return [p.casefold() for p in Path(path.replace("\\", "/")).parts]


def check_task_static(task_dir: Path, config_text: str, allowed_sources: set[str] | None = None) -> dict[str, bool]:
    """Static checks on names/paths only. Returns {check_name: passed}."""
    workspace = task_dir / "environment" / "workspace"
    tests = task_dir / "tests"
    checks: dict[str, bool] = {"workspace_exists": workspace.is_dir(), "tests_dir_exists": tests.is_dir()}
    ws_paths = [p for p in workspace.rglob("*")] if workspace.is_dir() else []
    checks["workspace_has_no_tests_solution_meta_dirs"] = not any(
        FORBIDDEN_WORKSPACE_PARTS & {part.casefold() for part in p.relative_to(workspace).parts} for p in ws_paths
    )
    checks["workspace_has_no_oracle_or_solve_files"] = not any(
        ".oracle" in p.name.casefold() or p.name.casefold() in {"solve.sh", "solution.enc"} for p in ws_paths
    )
    test_names = {
        p.name.casefold() for p in tests.rglob("*") if p.is_file() and p.suffix != ".sh" and ".meta" not in p.parts
    } if tests.is_dir() else set()
    ws_names = {p.name.casefold() for p in ws_paths if p.is_file()}
    checks["verifier_test_filenames_absent_from_workspace"] = bool(test_names) and not (test_names & ws_names)
    sources = _mount_sources(config_text)
    checks["config_has_mounts"] = bool(sources)
    checks["no_mount_source_in_forbidden_location"] = bool(sources) and not any(
        FORBIDDEN_MOUNT_PARTS & set(_norm_parts(s)) or tests.as_posix().casefold() in s.replace("\\", "/").casefold()
        for s in sources
    )
    checks["workspace_is_mounted"] = workspace.as_posix() in {s.replace("\\", "/") for s in sources}
    if allowed_sources is not None:
        checks["mount_sources_exactly_allowed"] = {s.replace("\\", "/") for s in sources} == {
            a.replace("\\", "/") for a in allowed_sources
        }
    return checks


def _finite_positive(text: str) -> float:
    value = float(text)
    if not math.isfinite(value) or value <= 0:
        raise argparse.ArgumentTypeError("must be a finite positive number")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="command", required=True)
    val = sub.add_parser("validate")
    val.add_argument("--file", type=Path, required=True)
    val.add_argument("--gate", type=int, required=True)
    val.add_argument("--kinds", required=True, help="comma-separated allowed kinds")
    val.add_argument("--task-sif-sha256", required=True)
    val.add_argument("--patch-sha256", required=True)
    val.add_argument("--source-commit", required=True)
    val.add_argument("--max-age-hours", type=_finite_positive, required=True)
    val.add_argument("--require-dynamic-checks", action="store_true",
                     help="also require the gate's mandatory dynamic check names (DYNAMIC_REQUIRED)")
    val.add_argument("--job-log-root", type=Path, help="dir holding <job_id>/job.log of the producer job")
    val.add_argument("--expected-partition")
    val.add_argument("--profile", choices=("isolation", "tamper"), default="isolation")
    val.add_argument("--expected-gpu-type", help="substring the recorded GPU name must contain (as AAS_GPU_TYPE)")
    val.add_argument("--expected-manifest-sha256")
    val.add_argument("--allow-provisional", action="store_true",
                     help="gate 6 without the lifecycle argv comparison (never use in the pilot sbatch)")
    av = sub.add_parser("attach-argv", help="record the real Apptainer argv's mounts next to the probe's (gate 6)")
    av.add_argument("--evidence", type=Path, required=True)
    av.add_argument("--argv-json", type=Path, required=True, help="JSON array of argv strings from the Harbor log")
    av.add_argument("--env-json", type=Path, help="optional JSON object of the recorded environment (APPTAINER_BIND)")
    av.add_argument("--out", type=Path, required=True)
    dg = sub.add_parser("digest", help="print the evidence digest the producer sbatch logs as evidence_sha256=")
    dg.add_argument("--file", type=Path, required=True)
    st = sub.add_parser("static-check")
    st.add_argument("--task-dir", type=Path, required=True)
    st.add_argument("--config-file", type=Path, required=True)
    st.add_argument("--out", type=Path, required=True)
    st.add_argument("--task-sif-sha256", required=True)
    st.add_argument("--patch-sha256", required=True)
    st.add_argument("--source-commit", required=True)
    args = parser.parse_args(argv)
    if args.command == "validate":
        try:
            evidence = json.loads(args.file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            print("evidence_unreadable_or_not_json")
            return 1
        problems = validate_evidence(
            evidence, gate=args.gate, kinds=set(args.kinds.split(",")), task_sif_sha256=args.task_sif_sha256,
            patch_sha256=args.patch_sha256, source_commit=args.source_commit, max_age_hours=args.max_age_hours,
            strict=args.require_dynamic_checks, job_log_root=args.job_log_root,
            expected_partition=args.expected_partition, expected_manifest_sha256=args.expected_manifest_sha256,
            allow_provisional=args.allow_provisional, expected_gpu_type=args.expected_gpu_type,
            profile=args.profile,
        )
        if problems:
            print("evidence_invalid: " + ",".join(problems))
            return 1
        print("evidence_ok")
        return 0
    if args.command == "digest":
        try:
            print(evidence_digest(json.loads(args.file.read_text(encoding="utf-8"))))
        except (OSError, ValueError):
            print("digest_failed")
            return 1
        return 0
    if args.command == "attach-argv":
        try:
            evidence = json.loads(args.evidence.read_text(encoding="utf-8"))
            argv = json.loads(args.argv_json.read_text(encoding="utf-8"))
            env = json.loads(args.env_json.read_text(encoding="utf-8")) if args.env_json else None
            if not isinstance(argv, list) or not all(isinstance(a, str) for a in argv) or args.out.exists() \
                    or (env is not None and not isinstance(env, dict)):
                raise ValueError
            detail = evidence["detail"]
            argv_mounts, unparsed = parse_argv_mounts(argv, env)
            cmp_ = compare_argv_mounts(detail["mounts"], argv_mounts, unparsed=unparsed)
            record = {"probe_mounts": detail["mounts"], "argv_mounts": argv_mounts, "unparsed_tokens": unparsed,
                      "argv_sha256": hashlib.sha256(json.dumps([argv, env], sort_keys=True).encode()).hexdigest(),
                      **cmp_}
        except (OSError, ValueError, KeyError):
            print("attach_argv_failed")
            return 1
        print(json.dumps(cmp_))
        if not cmp_["equal"]:
            return 1  # fail closed: nothing is written when the comparison fails
        detail["argv_comparison"] = record
        args.out.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return 0
    checks = check_task_static(args.task_dir, args.config_file.read_text(encoding="utf-8"))
    evidence = make_evidence(
        gate=6, kind="static", checker="static_mount_and_workspace_v1", checks=checks,
        task_sif_sha256=args.task_sif_sha256, patch_sha256=args.patch_sha256, source_commit=args.source_commit,
    )
    args.out.write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(json.dumps({"passed": evidence["passed"], "failed_checks": [k for k, v in checks.items() if not v]}))
    return 0 if evidence["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
