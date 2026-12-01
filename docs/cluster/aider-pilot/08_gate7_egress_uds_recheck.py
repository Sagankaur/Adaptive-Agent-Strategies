"""Gate 7, model-free egress + UDS control-channel recheck -> evidence ``aas-gate-evidence-v1`` (gate 7, dynamic).

Reuses the approach of ``harbor-egress-safety/02_harbor_uds_smoke.py`` and ``04_aider_python_preflight.py``
(scripted ``SingularityEnvironment`` with the UDS patch, ``--network none`` by the patch) but on the
PILOT'S task SIF and the pilot's mounts, and records the job's commit hash and SIF hash in the evidence.
No model server is started, no model client is imported, no task or verifier runs. The in-container
probe (``aas_egress_probe.py``, stdlib sockets) replaces the smoke's host-curl bind mounts because the
task image ships python3. The evidence EMBEDS the raw probe and UDS measurements so that
``06_check_evidence.py`` can re-run ``evaluate`` on them. Any failure writes failure evidence.

Pure and unit-tested: ``evaluate``, ``build_evidence``. UNTESTED (needs Harbor + patch + Apptainer):
``run_probe``, ``main``. Which errno an isolated task actually reports is an ASSUMPTION (see notes).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import shlex
import socket
import sys
from pathlib import Path
from typing import Any

_HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(_HERE))
import aas_gate_env as genv  # noqa: E402

_EV = genv.load_by_path("aas_check_evidence_06_g7", _HERE / "06_check_evidence.py")
CHECKER = "model_free_egress_uds_recheck_v2"
# ASSUMPTION (untested): with no interface the kernel reports one of these errno names. ECONNREFUSED or a
# successful connect to an external address would mean something is reachable and is NOT accepted. A timeout
# is accepted only when the task has no non-loopback interface and no non-loopback route (IPv4 and IPv6).
UNREACHABLE_ERRNOS = frozenset({"ENETUNREACH", "EHOSTUNREACH", "ENETDOWN"})
TIMEOUT_EXC = frozenset({"TimeoutError", "timeout"})
MODEL_ENV_NAMES = ("AAS_MODEL_BASE_URL", "OPENAI_BASE_URL", "OPENAI_API_BASE", "ANTHROPIC_BASE_URL")
NO_MODEL_BASIS = ("asserted by construction: this harness imports no model client and the sbatch starts no "
                  "server; only the endpoint env var names are measured")


def model_env_names_set(environ: dict[str, str]) -> list[str]:
    return sorted(n for n in MODEL_ENV_NAMES if environ.get(n))


def _connect_failed(res: Any, isolated: bool) -> bool:
    if not isinstance(res, dict) or res.get("connected") is not False:
        return False
    if res.get("errno_name") in UNREACHABLE_ERRNOS:
        return True
    return isolated and res.get("exc") in TIMEOUT_EXC


def evaluate(probe: dict[str, Any] | None, uds: dict[str, Any] | None,
             model_env_set: list[str] | None) -> dict[str, bool]:
    """Fail closed: any missing or odd field gives False."""
    p = probe if isinstance(probe, dict) else {}
    u = uds if isinstance(uds, dict) else {}
    ifaces, routes, routes6 = p.get("interfaces"), p.get("routes"), p.get("routes6")
    no_iface = isinstance(ifaces, list) and "lo" in ifaces and all(i == "lo" for i in ifaces)
    no_route = isinstance(routes, list) and len(routes) == 0 and isinstance(routes6, list) and len(routes6) == 0
    isolated = no_iface and no_route
    conn = p.get("connect") if isinstance(p.get("connect"), dict) else {}
    dns = p.get("dns") if isinstance(p.get("dns"), dict) else {}
    nonce = u.get("nonce")
    hl = conn.get("host_listener")
    checks = {
        "uds_control_socket_present": u.get("socket_is_socket") is True,
        "uds_control_dir_mode_700": u.get("control_dir_mode") == 0o700,
        "no_tcp_control_port": u.get("server_port") is None and "server_port" in u,
        "uds_exec_nonce_round_trip": u.get("exec_return_code") == 0 and isinstance(nonce, str) and len(nonce) > 8
        and nonce in str(u.get("exec_stdout", "")),
        "no_non_loopback_interface": no_iface,
        "no_non_loopback_route": no_route,
        "outbound_fixed_ip_failed": _connect_failed(conn.get("fixed_ip"), isolated),
        "outbound_dns_failed": dns.get("resolved") is False,
        "outbound_metadata_failed": _connect_failed(conn.get("metadata"), isolated),
        # Host-side measurement: a listener the host opened was never reached from the container.
        "host_listener_unreachable_from_container": isinstance(hl, dict) and hl.get("connected") is False
        and u.get("host_listener_accepted") is False,
        "uds_shutdown_and_cleanup": u.get("shutdown_cleanup") is True,
        "no_model_endpoint_configured": isinstance(model_env_set, list) and model_env_set == [],
    }
    missing = _EV.GATE7_DYNAMIC_REQUIRED - set(checks)
    assert not missing, missing
    return checks


def build_evidence(probe, uds, model_env_set, *, task_sif_sha256: str, patch_sha256: str, source_commit: str,
                   task_info: dict[str, Any], job: dict[str, Any], probe_script_sha256: str,
                   mounts: list[dict[str, Any]]) -> dict[str, Any]:
    checks = evaluate(probe, uds, model_env_set)
    extra = {
        "probe": probe,                   # RAW: the validator re-runs evaluate() on these
        "uds": uds,
        "model_env_names_set": model_env_set,
        "probe_script_sha256": probe_script_sha256,
        "mounts": genv.mounts_for_record(mounts),
        **task_info,
        **job,
        "model_calls": 0,
        "no_model_basis": NO_MODEL_BASIS,
        "assumption": "errno names ENETUNREACH/EHOSTUNREACH/ENETDOWN (or timeout when isolated) mean blocked",
        "workspace_note": "EMPTY scratch workspace by design: this recheck never exposes task files",
        "limits": "one host listener port and three external targets probed; UDP and other ports not probed",
    }
    return _EV.make_evidence(gate=7, kind="dynamic", checker=CHECKER, checks=checks,
                             task_sif_sha256=task_sif_sha256, patch_sha256=patch_sha256,
                             source_commit=source_commit, extra=extra)


def failure_evidence(error: str, *, task_sif_sha256: str, patch_sha256: str, source_commit: str) -> dict[str, Any]:
    return _EV.make_evidence(gate=7, kind="dynamic", checker=CHECKER, checks={"producer_completed": False},
                             task_sif_sha256=task_sif_sha256, patch_sha256=patch_sha256,
                             source_commit=source_commit, extra={"error": error})


# ----------------------------------------------------------------------------------------------
# UNTESTED cluster part
# ----------------------------------------------------------------------------------------------
def open_host_listener() -> socket.socket:
    srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    srv.bind(("127.0.0.1", 0))
    srv.listen(4)
    srv.setblocking(False)
    return srv


def listener_was_reached(srv: socket.socket) -> bool:
    try:
        conn, _ = srv.accept()
    except BlockingIOError:
        return False
    conn.close()
    return True


async def run_probe(env, nonce: str, listener: socket.socket) -> tuple[dict | None, dict]:
    uds: dict[str, Any] = {"nonce": nonce}
    probe = None
    await env._start_server()
    try:
        uds["server_port"] = env._server_port
        uds["socket_is_socket"] = bool(env._server_socket_path and env._server_socket_path.is_socket())
        uds["control_dir_mode"] = (env._control_dir.stat().st_mode & 0o777) if env._control_dir else None
        r = await env.exec(f"printf '%s' {shlex.quote(nonce)} > /app/.uds-recheck && cat /app/.uds-recheck",
                           timeout_sec=15)
        uds["exec_return_code"] = r.return_code
        uds["exec_stdout"] = (r.stdout or "")[:200]
        port = listener.getsockname()[1]
        # Probe duration is bounded (3 s x 3 connects + DNS); the exec timeout and httpx limit are UNVERIFIED.
        p = await env.exec(f"python3 {genv.PROBE_TARGET}/aas_egress_probe.py {port}", timeout_sec=60)
        if p.return_code != 0:
            raise RuntimeError(f"probe_exit_{p.return_code}")
        probe = genv.last_json_line(p.stdout)
        uds["host_listener_accepted"] = listener_was_reached(listener)
    finally:
        sock, cdir = env._server_socket_path, env._control_dir
        try:
            await env._http_client.post("/shutdown")
            await asyncio.wait_for(env._server_process.wait(), timeout=10)
        except Exception:  # noqa: BLE001
            if env._server_process is not None and env._server_process.returncode is None:
                env._server_process.terminate()
        await env._cleanup_server_resources()
        uds["shutdown_cleanup"] = bool(sock is not None and not sock.exists() and cdir is not None
                                       and not cdir.exists())
    return probe, uds


def _build(args) -> dict[str, Any]:
    if os.environ.get("HARBOR_TELEMETRY") != "off":
        raise RuntimeError("HARBOR_TELEMETRY=off must be set")
    task_info = genv.check_task_in_manifest(args.task_dir, args.taskroot, args.manifest)
    if args.work.exists() and any(args.work.iterdir()):
        raise RuntimeError("work_dir_not_empty")
    args.work.mkdir(parents=True, exist_ok=True)
    run06 = genv.load_by_path("aas_run_pilot_06_g7", args.run06)
    cfg = {"strategy_path": "/unused", "port": 1, "run_id": "gate7", "provenance_tag": "gate7", "seed_root": 0,
           "max_output_tokens": 1, "context_limit": 1, "cache_dir": str(args.work / "cache"),
           "wheelhouse": str(args.wheelhouse), "runtime_deps": str(args.runtime_deps), "model_name": "none"}
    text = run06.build_harbor_config(task_id=args.task_dir.name, attempt_index=0, task_path=args.task_dir,
                                     jobs_dir=args.work / "jobs", cfg=cfg)
    pilot_mounts = genv.parse_mounts(text)
    # The workspace is a scratch EMPTY dir: this recheck never exposes task files.
    scratch_ws = args.work / "empty_workspace"
    scratch_ws.mkdir()
    ws_src = str(args.task_dir / "environment" / "workspace")
    probe_dir = args.work / "probe"
    probe_dir.mkdir()
    (probe_dir / "aas_egress_probe.py").write_bytes((_HERE / "aas_egress_probe.py").read_bytes())
    mounts = genv.to_harbor_mounts(
        pilot_mounts, replace_source={ws_src: str(scratch_ws)},
        extra=[{"type": "bind", "source": str(probe_dir), "target": genv.PROBE_TARGET, "read_only": True}])
    env = genv.make_environment(args.image, args.work / "env", mounts, "gate7-egress-uds-recheck")
    nonce = f"aas-uds-recheck-{os.environ.get('SLURM_JOB_ID', 'local')}-{os.getpid()}"
    listener = open_host_listener()
    try:
        probe, uds = asyncio.run(run_probe(env, nonce, listener))
    finally:
        listener.close()
    job = {"slurm_job_id": os.environ.get("SLURM_JOB_ID"), "node_partition": args.node_partition,
           "slurm_partition": args.slurm_partition, **genv.node_info()}
    return build_evidence(probe, uds, model_env_names_set(dict(os.environ)), task_sif_sha256=args.task_sif_sha256,
                          patch_sha256=args.patch_sha256, source_commit=args.source_commit, task_info=task_info,
                          job=job, probe_script_sha256=genv.sha256_file(probe_dir / "aas_egress_probe.py"),
                          mounts=mounts)


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--task-dir", type=Path, required=True, help="one generated task dir (mounts only; never read)")
    ap.add_argument("--taskroot", type=Path, required=True)
    ap.add_argument("--manifest", type=Path, required=True)
    ap.add_argument("--image", type=Path, required=True)
    ap.add_argument("--wheelhouse", type=Path, required=True)
    ap.add_argument("--runtime-deps", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--work", type=Path, required=True)
    ap.add_argument("--node-partition", required=True, help="partition the pilot will run on")
    ap.add_argument("--slurm-partition", required=True, help="partition this job actually runs on")
    ap.add_argument("--task-sif-sha256", required=True)
    ap.add_argument("--patch-sha256", required=True)
    ap.add_argument("--source-commit", required=True)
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
