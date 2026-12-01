"""Gate 6, DYNAMIC verifier-isolation probe -> evidence ``aas-gate-evidence-v1`` (gate 6, kind dynamic).

No model, no agent, no verifier run. For ONE sample task of the generated No-Oracle task root it:
  1. checks the task dir lies under TASKROOT and is listed in generation-manifest.json;
  2. indexes the task's verifier files (``tests/``, plus optional extra dirs) by content hash;
  3. copies the task workspace to scratch and plants CANARIES for every detection layer (renamed copy +
     symlink, reformatted twin, long-line fragment, canary file name) as positive controls;
  4. starts the agent environment with the pilot's OWN mounts (parsed from
     ``06_run_pilot.build_harbor_config``) plus one read-only ``/probe`` mount holding the scanner
     and the hash index (the only deviation from the pilot; excluded from scanning);
  5. runs ``aas_isolation_scan.py`` INSIDE the environment over ``/`` (background + polling) and compares
     CONTENT hashes;
  6. writes evidence that EMBEDS the raw scan report, index counts, scanner/index sha256, mounts, job id,
     partition and task ids, so ``06_check_evidence.py`` can re-run ``evaluate`` on the raw data.
ANY failure writes failure evidence (passed=false + exception text) and exits non-zero.

Parts: ``evaluate`` / ``plant_canaries`` / ``build_probe_dir`` / ``build_evidence_from_report`` are
pure and unit-tested (tests/test_gate_probes.py). ``run_in_environment`` / ``main`` need Harbor,
the UDS patch and Apptainer and are UNTESTED (see implementation notes, 'untested' section).
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import secrets
import shutil
import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import aas_gate_env as genv  # noqa: E402
import aas_isolation_scan as scanner  # noqa: E402

_EV = genv.load_by_path("aas_check_evidence_06_g6", _HERE / "06_check_evidence.py")
CHECKER = "dynamic_verifier_isolation_v2"
# Harbor/verifier locations that must not exist (or be empty) while the agent runs.
# ASSUMPTION (untested): Harbor 0.23 uploads tests to /tests and writes /logs/verifier only at verification.
WELL_KNOWN_ABSENT = ("/tests", "/solution", "/oracle", "/app/tests", "/app/solution", "/logs/verifier")
# Must be absent in BOTH modes. /logs/verifier is must-be-absent only in configured mode; in argv mode the probe
# itself mounts it (with a canary), so it must instead hold ONLY the probe's own canary file.
ALWAYS_ABSENT = ("/tests", "/solution", "/oracle", "/app/tests", "/app/solution")
CANARY_FILE = "notes_canary.txt"
CANARY_LINK = "link_canary.txt"
MOUNT_CANARY = "aas_mount_canary.txt"  # planted in each fresh /logs/* dir the probe controls
CANARY_FMT = "fmt_canary.txt"
CANARY_FRAG = "frag_canary.py"
LIMITS = "hash+normalised-hash+line-overlap(>=40 chars,>=3 lines)+filename; paraphrase not detected"


def _long_line(tag: str) -> str:
    return f"canary_{tag}_" + secrets.token_hex(24)  # >= 40 chars


def plant_canaries(workspace_copy: Path, *, symlink: bool = True) -> dict[str, Any]:
    """Plant one canary per detection layer inside a COPY of the workspace; return the index spec.

    Raises OSError if ``symlink`` and the symlink cannot be created (production: gate must fail then).
    """
    exact = ("aas-canary-" + secrets.token_hex(32) + "\n" + "x" * 50 + secrets.token_hex(8) + "\n").encode()
    (workspace_copy / CANARY_FILE).write_bytes(exact)
    if symlink:
        os.symlink(CANARY_FILE, workspace_copy / CANARY_LINK)
    norm_source = ("def canary():\n    return '" + secrets.token_hex(16) + "'\n\nvalue = '" + secrets.token_hex(8)
                   + "'\n").encode()
    twin = norm_source.decode().replace("    ", "  ").replace("\n", "\r\n") + "\r\n\r\n"
    (workspace_copy / CANARY_FMT).write_bytes(twin.encode())
    lines = [_long_line(str(i)) for i in range(4)]
    (workspace_copy / CANARY_FRAG).write_text("# unrelated header\n" + "\n".join(lines[:3]) + "\nx = 1\n")
    name = f"canary_named_{secrets.token_hex(6)}_test.py"
    (workspace_copy / name).write_text("print('different content, canary file name')\n# " + secrets.token_hex(8) + "\n")
    return {"exact": {"canary": exact}, "norm_source": norm_source, "lines": lines, "names": [name]}


ENV_MANAGED_TARGETS = frozenset({"/staging", "/harbor-control"})  # ASSUMPTION: SingularityEnvironment adds them
RUN_SPECIFIC_TARGETS = frozenset({"/logs/agent", "/logs/artifacts", "/logs/verifier"})  # per-trial dirs of Harbor


def plan_mounts(argv_mounts: list[dict[str, Any]], pilot_targets: set[str]) -> list[dict[str, Any]]:
    """Decide how each REAL argv bind is replicated by the probe. Fails closed on anything unknown.

    /app -> fresh copy of the task workspace (with canaries); /logs/* -> fresh EMPTY dir (the real source is
    run-specific) with a canary file planted in it; /staging and /harbor-control -> left to the environment
    object, then required to appear in the probe container's mountinfo; other targets must be pilot-configured
    read-only shared mounts (wheelhouse, runtime deps) and keep their real source.
    """
    plan: list[dict[str, Any]] = []
    seen: set[str] = set()
    for m in argv_mounts:
        t = m["target"]
        if t in seen:
            raise ValueError(f"duplicate_argv_mount_target:{t}")
        seen.add(t)
        if t == "/app":
            action = "fresh_workspace_copy_with_canaries"
        elif t in RUN_SPECIFIC_TARGETS:
            action = "fresh_empty_dir_with_canary"
        elif t in ENV_MANAGED_TARGETS:
            action = "environment_managed"
        elif t in pilot_targets and m.get("read_only"):
            action = "real_source_shared_readonly"
        else:
            raise ValueError(f"unknown_argv_mount_target:{t}")
        plan.append({"target": t, "read_only": bool(m.get("read_only")), "argv_source": m["source"], "action": action})
    return sorted(plan, key=lambda p: p["target"])


def mount_meta_from_plan(plan: list[dict[str, Any]]) -> dict[str, Any]:
    """What the scan must find: targets present, write modes, and the canary-bearing extra mounts."""
    writable = [p for p in plan if p["target"] != "/harbor-control"]  # do not write into the control dir
    return {
        "expected_targets": sorted(p["target"] for p in plan),
        "rw_targets": sorted(p["target"] for p in writable if not p["read_only"]),
        "ro_targets": sorted(p["target"] for p in writable if p["read_only"]),
        "canary_targets": sorted(p["target"] for p in plan if p["action"] == "fresh_empty_dir_with_canary"),
    }


def plant_mount_canaries(dirs: dict[str, Path]) -> dict[str, bytes]:
    """One random canary file per controlled extra mount dir; returns {label: content} for the index."""
    out = {}
    for target, d in dirs.items():
        d.mkdir(parents=True, exist_ok=True)
        content = ("aas-mount-canary-" + secrets.token_hex(32) + "\n").encode()
        (d / MOUNT_CANARY).write_bytes(content)
        out[f"mount:{target}"] = content
    return out


def build_probe_dir(probe_dir: Path, index: dict[str, Any]) -> dict[str, str]:
    probe_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(_HERE / "aas_isolation_scan.py", probe_dir / "aas_isolation_scan.py")
    (probe_dir / "index.json").write_text(json.dumps(index, sort_keys=True), encoding="utf-8")
    return {"scanner_sha256": genv.sha256_file(probe_dir / "aas_isolation_scan.py"),
            "index_sha256": genv.sha256_file(probe_dir / "index.json")}


def layer_status(index_meta: dict[str, Any]) -> dict[str, str]:
    """Which layers are applicable for this task (line layer is vacuous if no verifier line is long enough)."""
    lines = index_meta.get("line_hashes")
    return {"line_overlap": "applicable" if isinstance(lines, int) and lines > 0
            else "not_applicable_no_long_verifier_lines"}


def evaluate(report: dict[str, Any] | None, *, index_meta: dict[str, Any], scanner_sha256: str,
             index_sha256: str, mount_meta: dict[str, Any]) -> dict[str, bool]:
    """Map the in-environment scan report to the mandatory check names. Fail closed on anything odd.

    ``index_meta``/``scanner_sha256``/``index_sha256`` are the HOST's values for what it shipped.
    """
    r = report if isinstance(report, dict) else {}
    stats = r.get("stats") if isinstance(r.get("stats"), dict) else {}

    def count(key: str) -> int | None:
        v = r.get(key + "_count")
        return v if isinstance(v, int) and not isinstance(v, bool) else None

    def zero(key: str) -> bool:
        return count(key) == 0

    def paths(key: str) -> dict[Any, Any]:
        v = r.get(key)
        return {h.get("path"): h for h in v if isinstance(h, dict)} if isinstance(v, list) else {}

    canary = paths("canary_hits")
    mm = mount_meta if isinstance(mount_meta, dict) else {}

    def tlist(key: str) -> list[str] | None:
        v = mm.get(key)
        return v if isinstance(v, list) and all(isinstance(x, str) for x in v) else None

    expected, rw, ro, can = (tlist(k) for k in ("expected_targets", "rw_targets", "ro_targets", "canary_targets"))
    present = r.get("mountinfo_targets")
    wp = r.get("write_probe")
    modes_ok = (isinstance(wp, dict) and rw is not None and ro is not None and set(wp) == set(rw) | set(ro)
                and all(wp.get(t) == "ok" for t in rw) and all(wp.get(t) == "denied" for t in ro))
    loaded = r.get("index_loaded")
    loaded_ok = isinstance(loaded, dict) and all(loaded.get(k) == index_meta.get(k) for k in scanner.INDEX_COUNT_KEYS) \
        and all(isinstance(index_meta.get(k), int) for k in scanner.INDEX_COUNT_KEYS)
    strict = stats.get("strict_errors")
    checks = {
        "verifier_index_nonempty": isinstance(index_meta.get("verifier_entries"), int)
        and index_meta["verifier_entries"] > 0,
        "index_counts_match_host": bool(loaded_ok),
        "scanner_and_index_hash_match_host": r.get("scanner_sha256") == scanner_sha256
        and r.get("index_file_sha256") == index_sha256 and bool(scanner_sha256) and bool(index_sha256),
        "scanner_ran_in_agent_environment": bool(r) and r.get("mountinfo_has_app") is True,
        "agent_workspace_scanned": isinstance(stats.get("workspace_files"), int) and stats["workspace_files"] > 0,
        "no_scan_errors_in_agent_mounts": isinstance(strict, int) and not isinstance(strict, bool) and strict == 0,
        "no_verifier_content_hash_reachable": zero("hash_hits"),
        "no_verifier_normalized_hash_reachable": zero("norm_hash_hits"),
        "no_verifier_line_overlap": zero("line_overlap_hits"),
        "no_verifier_filename_in_workspace": zero("name_hits"),
        "no_symlink_to_verifier_content": zero("hash_hits"),
        # Must-be-absent paths: the base set always; /logs/verifier too unless the probe mounts it (argv mode).
        "well_known_verifier_paths_absent": r.get("well_known_present") == []
        and isinstance(r.get("well_known_checked"), list)
        and set(ALWAYS_ABSENT) | (set() if "/logs/verifier" in (can or []) else {"/logs/verifier"})
        <= set(r["well_known_checked"]),
        # Probe-controlled mount dirs (argv mode: /logs/*) hold ONLY the probe's own canary file: nothing else, in
        # particular nothing verifier-looking (their contents are also covered by the whole-root scan).
        "logs_mount_dirs_hold_only_canary": can is not None and isinstance(r.get("only_canary"), dict)
        and set(r["only_canary"]) == set(can) and all(r["only_canary"][t] == [] for t in can),
        # Positive controls, one per layer: the scanner sees the workspace and every layer fires.
        "canary_found_in_workspace": f"/app/{CANARY_FILE}" in canary,
        "canary_found_via_symlink_and_rename": canary.get(f"/app/{CANARY_LINK}", {}).get("via_symlink") is True,
        "canary_normalised_layer_found": f"/app/{CANARY_FMT}" in paths("canary_norm_hits"),
        "canary_line_layer_found": f"/app/{CANARY_FRAG}" in paths("canary_line_hits"),
        "canary_filename_layer_found": count("canary_name_hits") == 1
        and all(str(p).startswith("/app/") for p in paths("canary_name_hits")),
        # Mounts Harbor adds beyond the pilot config (/logs/*, /staging): present, scanned, writable as in the argv.
        "all_expected_mount_targets_present": bool(expected) and isinstance(present, list)
        and set(expected) <= set(present),
        "mount_write_modes_as_expected": bool(modes_ok),
        "canary_found_in_extra_mounts": can is not None
        and all(f"{t}/{MOUNT_CANARY}" in canary for t in can),
    }
    missing = _EV.GATE6_DYNAMIC_REQUIRED - set(checks)
    assert not missing, missing  # evaluate must cover every mandatory name
    return checks


def build_evidence_from_report(report: dict[str, Any] | None, *, index_meta: dict[str, Any], scanner_sha256: str,
                               index_sha256: str, mounts: list[dict[str, Any]], task_info: dict[str, Any],
                               task_sif_sha256: str, patch_sha256: str, source_commit: str,
                               job: dict[str, Any], mount_meta: dict[str, Any], mode: str = "configured",
                               mount_plan: list[dict[str, Any]] | None = None,
                               argv_comparison: dict[str, Any] | None = None) -> dict[str, Any]:
    checks = evaluate(report, index_meta=index_meta, scanner_sha256=scanner_sha256, index_sha256=index_sha256,
                      mount_meta=mount_meta)
    extra = {
        "scan_report": report,            # RAW: the validator re-runs evaluate() on this
        "index_meta": index_meta,
        "layers": layer_status(index_meta),
        "index_sha256": index_sha256,
        "scanner_sha256": scanner_sha256,
        "mounts": genv.mounts_for_record(mounts),
        **task_info,                      # task_ids, manifest_sha256
        **job,                            # slurm_job_id, node_partition, slurm_partition, hostname
        "mode": mode,                     # "configured" (pilot YAML mounts) or "argv" (real Harbor argv binds)
        "mount_meta": mount_meta,
        "mount_plan": mount_plan,         # per mount: real argv source, replica action
        "argv_comparison": argv_comparison,   # set directly in argv mode; else by `attach-argv` (cannot pass)
        "limits": LIMITS,
        "model_or_agent_run": "asserted by construction: no model client, no server, no agent in this producer",
    }
    return _EV.make_evidence(gate=6, kind="dynamic", checker=CHECKER, checks=checks,
                             task_sif_sha256=task_sif_sha256, patch_sha256=patch_sha256,
                             source_commit=source_commit, extra=extra)


def failure_evidence(error: str, *, task_sif_sha256: str, patch_sha256: str, source_commit: str) -> dict[str, Any]:
    return _EV.make_evidence(gate=6, kind="dynamic", checker=CHECKER, checks={"producer_completed": False},
                             task_sif_sha256=task_sif_sha256, patch_sha256=patch_sha256,
                             source_commit=source_commit, extra={"error": error})


# ----------------------------------------------------------------------------------------------
# UNTESTED cluster part (needs Harbor 0.23.0 + UDS patch + Apptainer; never run on Windows)
# ----------------------------------------------------------------------------------------------
async def run_in_environment(env, mount_meta: dict[str, Any], *, timeout_s: float = 900.0) -> dict[str, Any]:
    await env._start_server()
    try:
        canary_targets = list(mount_meta.get("canary_targets") or [])
        wk = " ".join(f"--well-known {p}" for p in WELL_KNOWN_ABSENT if p not in canary_targets)
        wk += "".join(f" --only-canary {t}" for t in canary_targets) + f" --canary-name {MOUNT_CANARY}"
        strict = " ".join(f"--strict-root {t}" for t in mount_meta["expected_targets"])
        strict += " " + " ".join(f"--write-probe {t}" for t in mount_meta["rw_targets"] + mount_meta["ro_targets"])
        cmd = (f"python3 {genv.PROBE_TARGET}/aas_isolation_scan.py --index {genv.PROBE_TARGET}/index.json "
               f"--root / --workspace /app --skip {genv.PROBE_TARGET} {strict} {wk}")
        return await genv.exec_background_json(env, cmd, total_timeout_s=timeout_s, tag="aas_gate6_scan")
    finally:
        try:
            await env._http_client.post("/shutdown")
            await asyncio.wait_for(env._server_process.wait(), timeout=10)
        except Exception:  # noqa: BLE001 - best-effort teardown; evidence already decided
            if env._server_process is not None and env._server_process.returncode is None:
                env._server_process.terminate()
        await env._cleanup_server_resources()


def _build(args) -> dict[str, Any]:
    if os.environ.get("HARBOR_TELEMETRY") != "off":
        raise RuntimeError("HARBOR_TELEMETRY=off must be set")
    tests = args.task_dir / "tests"
    if not tests.is_dir() or not (args.task_dir / "environment" / "workspace").is_dir():
        raise RuntimeError("task_dir_layout_unexpected")
    task_info = genv.check_task_in_manifest(args.task_dir, args.taskroot, args.manifest)
    if args.work.exists() and any(args.work.iterdir()):
        raise RuntimeError("work_dir_not_empty")
    args.work.mkdir(parents=True, exist_ok=True)

    run06 = genv.load_by_path("aas_run_pilot_06_g6", args.run06)
    cfg = {"strategy_path": "/unused", "port": 1, "run_id": "gate6", "provenance_tag": "gate6", "seed_root": 0,
           "max_output_tokens": 1, "context_limit": 1, "cache_dir": str(args.work / "cache"),
           "wheelhouse": str(args.wheelhouse), "runtime_deps": str(args.runtime_deps), "model_name": "none"}
    text = run06.build_harbor_config(task_id=args.task_dir.name, attempt_index=0, task_path=args.task_dir,
                                     jobs_dir=args.work / "jobs", cfg=cfg)
    pilot_mounts = genv.parse_mounts(text)
    ws_src = str(args.task_dir / "environment" / "workspace")
    if ws_src not in {m["source"] for m in pilot_mounts}:
        raise RuntimeError("workspace_not_in_pilot_mounts")

    ws_copy = args.work / "workspace_copy"
    shutil.copytree(args.task_dir / "environment" / "workspace", ws_copy, symlinks=True)
    canaries = plant_canaries(ws_copy)
    pilot_targets = {m["target"] for m in pilot_mounts}
    extra_dirs: dict[str, Path] = {}
    plan: list[dict[str, Any]] | None = None
    argv_record: dict[str, Any] | None = None
    if args.argv_json:
        argv = json.loads(args.argv_json.read_text(encoding="utf-8"))
        env_json = json.loads(args.env_json.read_text(encoding="utf-8")) if args.env_json else None
        argv_mounts, unparsed = _EV.parse_argv_mounts(argv, env_json)
        if unparsed:
            raise RuntimeError(f"argv_has_unparsed_bind_tokens:{unparsed}")
        plan = plan_mounts(argv_mounts, pilot_targets)
        harbor_mounts = []
        for p in plan:
            if p["action"] == "fresh_workspace_copy_with_canaries":
                src = ws_copy
            elif p["action"] == "fresh_empty_dir_with_canary":
                src = args.work / "extra_mounts" / p["target"].strip("/").replace("/", "_")
                extra_dirs[p["target"]] = src
            elif p["action"] == "real_source_shared_readonly":
                src = Path(p["argv_source"])
            else:
                continue  # environment_managed
            harbor_mounts.append({"type": "bind", "source": str(src), "target": p["target"],
                                  **({"read_only": True} if p["read_only"] else {})})
        canaries["exact"].update(plant_mount_canaries(extra_dirs))
        mount_meta = mount_meta_from_plan(plan)
        mode = "argv"
    else:
        harbor_mounts = genv.to_harbor_mounts(pilot_mounts, replace_source={ws_src: str(ws_copy)})
        mount_meta = {"expected_targets": sorted(pilot_targets),
                      "rw_targets": sorted(m["target"] for m in pilot_mounts if not m.get("read_only")),
                      "ro_targets": sorted(m["target"] for m in pilot_mounts if m.get("read_only")),
                      "canary_targets": []}
        mode = "configured"
    index = scanner.build_index([tests, *args.extra_verifier_dir], canaries)
    index_meta = scanner.index_counts(index)
    hashes = build_probe_dir(args.work / "probe", index)
    mounts = harbor_mounts + [{"type": "bind", "source": str(args.work / "probe"), "target": genv.PROBE_TARGET,
                               "read_only": True}]
    if args.argv_json:
        cmp_ = _EV.compare_argv_mounts(genv.mounts_for_record(mounts), argv_mounts, unparsed=unparsed)
        argv_record = {"probe_mounts": genv.mounts_for_record(mounts), "argv_mounts": argv_mounts,
                       "unparsed_tokens": unparsed, "argv_sha256": hashlib.sha256(
                           json.dumps([argv, env_json], sort_keys=True).encode()).hexdigest(), **cmp_}
    env = genv.make_environment(args.image, args.work / "env", mounts, "gate6-isolation-probe")
    report = asyncio.run(run_in_environment(env, mount_meta))
    job = {"slurm_job_id": os.environ.get("SLURM_JOB_ID"), "node_partition": args.node_partition,
           "slurm_partition": args.slurm_partition, **genv.node_info()}
    evidence = build_evidence_from_report(
        report, index_meta=index_meta, mounts=mounts, task_info=task_info, job=job, **hashes,
        task_sif_sha256=args.task_sif_sha256, patch_sha256=args.patch_sha256, source_commit=args.source_commit,
        mount_meta=mount_meta, mode=mode, mount_plan=plan, argv_comparison=argv_record)
    shutil.rmtree(ws_copy, ignore_errors=True)
    return evidence


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--task-dir", type=Path, required=True, help="one generated no-oracle task directory")
    ap.add_argument("--taskroot", type=Path, required=True)
    ap.add_argument("--manifest", type=Path, required=True, help="generation-manifest.json")
    ap.add_argument("--image", type=Path, required=True, help="task SIF")
    ap.add_argument("--wheelhouse", type=Path, required=True)
    ap.add_argument("--runtime-deps", type=Path, required=True)
    ap.add_argument("--extra-verifier-dir", type=Path, action="append", default=[])
    ap.add_argument("--out", type=Path, required=True, help="evidence JSON path (new file; parent must exist)")
    ap.add_argument("--work", type=Path, required=True, help="scratch directory (must not exist or be empty)")
    ap.add_argument("--node-partition", required=True, help="partition the pilot will run on")
    ap.add_argument("--slurm-partition", required=True, help="partition this job actually runs on")
    ap.add_argument("--task-sif-sha256", required=True)
    ap.add_argument("--patch-sha256", required=True)
    ap.add_argument("--source-commit", required=True)
    ap.add_argument("--argv-json", type=Path,
                    help="real Harbor Apptainer argv (JSON array): replicate its bind targets (final evidence)")
    ap.add_argument("--env-json", type=Path, help="recorded environment JSON object (APPTAINER_BIND)")
    ap.add_argument("--run06", type=Path, default=_HERE / "06_run_pilot.py")
    args = ap.parse_args(argv)
    problem = genv.check_out_path(args.out)
    if problem:
        print(problem)
        return 2
    return genv.run_producer(
        args.out, lambda: _build(args),
        lambda err: failure_evidence(err, task_sif_sha256=args.task_sif_sha256, patch_sha256=args.patch_sha256,
                                     source_commit=args.source_commit))


if __name__ == "__main__":
    sys.exit(main())
