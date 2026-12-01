"""Shared helpers for the gate 6 / gate 7 dynamic producers (pure standard library at import time).

Pure part (unit-tested offline): ``parse_mounts`` reads the mounts out of the pilot's own Harbor
job YAML (``06_run_pilot.build_harbor_config``), so the probe environment uses exactly the
pilot's mounts. Cluster part (UNTESTED, needs Harbor 0.23.0 + UDS patch + Apptainer):
``make_environment`` builds a ``SingularityEnvironment`` the way
``harbor-egress-safety/04_aider_python_preflight.py`` does. Harbor is imported lazily.
"""

from __future__ import annotations

import importlib.util
import logging
import re
import sys
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
PROBE_TARGET = "/probe"


def load_by_path(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def parse_mounts(config_text: str) -> list[dict[str, Any]]:
    """Mounts (``source``, ``target``, ``read_only``) from the ``mounts:`` block of the job YAML text.

    Only the line shape produced by ``build_harbor_config`` is understood; anything else raises.
    """
    block = re.search(r"(?ms)^  mounts:\n(.*?)^\S", config_text + "\nx")
    if not block:
        raise ValueError("no_mounts_block")
    mounts: list[dict[str, Any]] = []
    for line in block.group(1).splitlines():
        m_item = re.match(r"^    - type: (\w+)$", line)
        m_kv = re.match(r'^      (source|target|read_only): "?([^"\n]+?)"?$', line)
        if m_item:
            mounts.append({"type": m_item.group(1)})
        elif m_kv and mounts:
            key, value = m_kv.groups()
            mounts[-1][key] = (value == "true") if key == "read_only" else value
        else:
            raise ValueError(f"unrecognised_mount_line: {line!r}")
    if not mounts or any("source" not in m or "target" not in m for m in mounts):
        raise ValueError("incomplete_mounts")
    return mounts


def to_harbor_mounts(mounts: list[dict[str, Any]], *, replace_source: dict[str, str] | None = None,
                     extra: list[dict[str, Any]] | None = None) -> list[dict[str, Any]]:
    """Harbor-style mount dicts as the patched provider expects (``read_only`` key, as in the patch)."""
    out = []
    for m in mounts:
        src = (replace_source or {}).get(m["source"], m["source"])
        d = {"type": m["type"], "source": src, "target": m["target"]}
        if m.get("read_only"):
            d["read_only"] = True
        out.append(d)
    return out + list(extra or [])


def make_environment(image: Path, work_root: Path, mounts: list[dict[str, Any]], name: str):
    """UNTESTED cluster-side: SingularityEnvironment as in 04_aider_python_preflight.make_environment."""
    from harbor.environments.singularity.singularity import SingularityEnvironment  # lazy

    env = SingularityEnvironment.__new__(SingularityEnvironment)
    env.environment_dir = work_root / "environment"
    env.environment_dir.mkdir(parents=True, exist_ok=True)
    env.environment_name = name
    env.session_id = name
    env.logger = logging.getLogger(name)
    env._singularity_no_mount = "home,tmp,bind-paths"  # same as the pilot YAML
    env._mounts = mounts
    env._workdir = "/app"
    env._sif_path = image
    env._server_process = None
    env._server_port = None
    env._control_dir = None
    env._server_socket_path = None
    env._staging_dir = None
    env._stream_task = None
    env._memory_watchdog_task = None
    env._http_client = None
    env._memory_limit_bytes = None
    env._memory_limit_exceeded = None
    env._merge_env = lambda values: values or {}
    env._resolve_user = lambda user: None
    return env


# ----------------------------------------------------------------------------------------------
# Pure helpers shared by both producers (unit-tested)
# ----------------------------------------------------------------------------------------------
def sha256_file(path: Path) -> str:
    import hashlib

    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def last_json_line(stdout: str) -> dict[str, Any]:
    """Last stdout line that parses as a JSON object (tolerates banners/warnings around it)."""
    import json

    for line in reversed((stdout or "").splitlines()):
        line = line.strip()
        if line.startswith("{") and line.endswith("}"):
            try:
                value = json.loads(line)
            except ValueError:
                continue
            if isinstance(value, dict):
                return value
    raise ValueError("no_json_object_in_stdout")


def check_task_in_manifest(task_dir: Path, taskroot: Path, manifest_path: Path) -> dict[str, Any]:
    """The sample task must be a direct child of TASKROOT named polyglot_python_<id>, whose FULL name must be in the manifest."""
    import json

    task_dir, taskroot = Path(task_dir).resolve(), Path(taskroot).resolve()
    if task_dir.parent != taskroot:
        raise ValueError("task_dir_not_directly_under_taskroot")
    prefix = "polyglot_python_"
    if not task_dir.name.startswith(prefix):
        raise ValueError("task_dir_name_unexpected")
    manifest = json.loads(Path(manifest_path).read_text(encoding="utf-8"))
    ids = manifest.get("generated_task_ids")
    # The real manifest (01_generate_no_oracle_subset.py) holds FULL ids such as polyglot_python_book-store,
    # the same as the task directory names; 06_run_pilot.check_manifest compares full ids too.
    if not isinstance(ids, list) or task_dir.name not in ids:
        raise ValueError("task_not_in_generation_manifest")
    return {"task_ids": [task_dir.name], "manifest_sha256": sha256_file(manifest_path)}


def mounts_for_record(mounts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Mount list in a stable, comparable form (target, source, read_only)."""
    return sorted(({"target": m["target"], "source": m["source"], "read_only": bool(m.get("read_only"))}
                   for m in mounts), key=lambda m: m["target"])


def run_producer(out: Path, build, fail_evidence) -> int:
    """Run ``build()`` -> evidence dict and write it. ANY exception writes failure evidence and returns 1.

    ``fail_evidence(error_text)`` must return a passed=False evidence dict.
    """
    import json

    try:
        evidence = build()
    except BaseException as exc:  # noqa: BLE001 - deliberate: failure evidence for every failure incl. SystemExit
        evidence = fail_evidence(f"{type(exc).__name__}: {str(exc)[:500]}")
    Path(out).write_text(json.dumps(evidence, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    failed = [k for k, v in evidence["detail"]["checks"].items() if not v]
    print(json.dumps({"passed": evidence["passed"], "failed_checks": failed}))
    return 0 if evidence["passed"] else 1


def check_out_path(out: Path) -> str | None:
    """Up-front --out validation: parent must exist and the file must not."""
    out = Path(out)
    if not out.parent.is_dir():
        return "out_parent_dir_missing"
    if out.exists():
        return "out_file_exists"
    return None


def node_info(environ: dict[str, str] | None = None) -> dict[str, Any]:
    """Hostname, kernel, apptainer version, GPU name and Slurm gres of THIS job (recorded for review; the GPU
    name can be compared with the pilot's GPU type by the validator via ``expected_gpu_type``)."""
    import os
    import subprocess

    environ = dict(os.environ if environ is None else environ)
    try:
        ver = subprocess.run(["apptainer", "--version"], capture_output=True, text=True, timeout=30).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        ver = ""
    uname = os.uname() if hasattr(os, "uname") else None
    gpu = ""
    try:  # same query as 06_pilot_chunk.sbatch; empty when no GPU is allocated (UNTESTED on the cluster)
        gid = (environ.get("CUDA_VISIBLE_DEVICES") or "").split(",")[0]
        cmd = ["nvidia-smi"] + ([f"--id={gid}"] if gid else []) + ["--query-gpu=name", "--format=csv,noheader"]
        gpu = (subprocess.run(cmd, capture_output=True, text=True, timeout=30).stdout.strip().splitlines() or [""])[0]
    except (OSError, subprocess.SubprocessError):
        pass
    return {"hostname": uname.nodename if uname else "", "kernel": uname.release if uname else "",
            "apptainer_version": ver, "gpu_name": gpu,
            "slurm_gres": environ.get("SLURM_JOB_GRES") or environ.get("SLURM_GPUS") or None}


async def exec_background_json(env, command: str, *, poll_s: float = 5.0, total_timeout_s: float = 900.0,
                               tag: str = "aas_job") -> dict[str, Any]:
    """Run ``command`` in the background inside the environment and poll, so no single ``env.exec`` call
    runs long (Harbor's httpx client limit of ~30 s is UNVERIFIED). Output (one JSON line) is read back.

    Fails fast: the output files are created in the foreground (a non-writable /tmp makes the launch exec
    fail at once) and every poll checks that the background process is still alive. ``command`` must not
    contain single quotes. Exec timeouts used here are unverified against Harbor 0.23.0; the polling loop is
    tested with a fake environment only.
    """
    import asyncio

    base = f"/tmp/{tag}"
    launch = (f"rm -f {base}.out {base}.err {base}.rc {base}.pid; "
              f": > {base}.out && : > {base}.err && : > {base}.pid || exit 1; "
              f"nohup sh -c '{command} > {base}.out 2> {base}.err; echo $? > {base}.rc' "
              f"< /dev/null > /dev/null 2>&1 & echo $! > {base}.pid")
    r = await env.exec(launch, timeout_sec=20)
    if r.return_code != 0:
        raise RuntimeError("background_launch_failed")
    poll = (f"if [ -s {base}.rc ]; then cat {base}.rc; "
            f"elif kill -0 $(cat {base}.pid 2>/dev/null) 2>/dev/null; then echo RUNNING; else echo DEAD; fi")
    waited = 0.0
    while True:
        r = await env.exec(poll, timeout_sec=20)
        state = (r.stdout or "").strip()
        if r.return_code == 0 and state.isdigit():
            rc = state
            break
        if r.return_code != 0 or state == "DEAD":
            raise RuntimeError("background_job_vanished_or_poll_failed")
        if waited >= total_timeout_s:
            raise TimeoutError("background_job_timeout")
        await asyncio.sleep(poll_s)
        waited += max(poll_s, 0.001)
    out = await env.exec(f"cat {base}.out", timeout_sec=20)
    if rc != "0":
        err = await env.exec(f"head -c 400 {base}.err", timeout_sec=20)
        raise RuntimeError(f"background_job_exit_{rc}: {(err.stdout or '')[:400]}")
    return last_json_line(out.stdout)
