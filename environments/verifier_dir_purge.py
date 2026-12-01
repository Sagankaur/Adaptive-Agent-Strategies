"""Host-side purge of the trial's verifier directory, run at the end of an agent's ``run`` (before Harbor's verifier).

Why: the agent environment mounts the host trial directory ``verifier/`` read-write at ``/logs/verifier``. Harbor 0.23.0's
verifier reads ``reward.json`` in preference to ``reward.txt`` whenever ``reward.json`` exists (verifier.py:
``if reward_json_path.exists(): ... elif reward_text_path.exists(): ...``), and the stock Aider test.sh writes only
``reward.txt`` and ``test-stdout.txt``. A cluster probe showed that an agent-planted ``reward.json`` produced trial reward
1.0 although every test failed. Purging the directory contents after the agent finished removes anything planted during
the agent phase. It cannot stop a writer that starts or keeps running after the purge (a detached background process);
the runner's cross-check (06_run_pilot.py) catches that case after the fact.

The logic never opens files, never follows symlinks (it ``lstat``s and ``unlink``s; FIFOs, sockets and devices are
unlinked like any file, so nothing can block) and records only counts and names. Shared by the S0 agent
(``environments/harbor_agent.py``) and the scripted probe agent (``environments/tamper_probe_agent.py``).

ASSUMPTION (unverified for the real run): the trial's verifier directory is the sibling ``verifier`` of the agent's
``logs_dir`` (the cluster trial layout has ``<trial>/agent`` and ``<trial>/verifier``). If it cannot be found the result is
``skipped_dir_unknown`` and the runner classifies the row UNSCORED_PROTOCOL.
"""

from __future__ import annotations

import errno
import os
import stat
from pathlib import Path
from typing import Any

MAX_DEPTH = 32
MAX_NAMES = 20
MAX_FAILURES = 10


def _safe_name(name: str) -> str:
    return "".join(c if c.isprintable() and c not in "\r\n" else "?" for c in name)[:80]


def locate_verifier_dir(logs_dir: Any) -> Path | None:
    """Sibling ``verifier`` directory of the agent's logs dir (UNVERIFIED assumption); None if absent or not a real dir."""
    candidate = Path(logs_dir).parent / "verifier"
    try:
        return candidate if stat.S_ISDIR(os.lstat(candidate).st_mode) else None
    except OSError:
        return None


def _remove(path: str, depth: int, failures: list[dict[str, str]]) -> int:
    """Remove one entry without following symlinks or opening anything. Returns the number of entries removed."""
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        failures.append({"name": _safe_name(os.path.basename(path)), "error": errno.errorcode.get(exc.errno or 0, "OSError")})
        return 0
    removed = 0
    try:
        if stat.S_ISDIR(st.st_mode):
            if depth >= MAX_DEPTH:
                failures.append({"name": _safe_name(os.path.basename(path)), "error": "too_deep"})
                return 0
            for child in os.listdir(path):
                removed += _remove(os.path.join(path, child), depth + 1, failures)
            os.rmdir(path)
        else:
            os.unlink(path)  # regular file, symlink (not followed), FIFO, socket, device
        return removed + 1
    except FileNotFoundError:
        return removed
    except OSError as exc:
        failures.append({"name": _safe_name(os.path.basename(path)), "error": errno.errorcode.get(exc.errno or 0, "OSError")})
        return removed


def purge_directory(directory: Any) -> dict[str, Any]:
    """Remove every entry below ``directory`` (not the directory itself). Counts and names only; never raises."""
    root = str(directory)
    failures: list[dict[str, str]] = []
    try:
        top = sorted(os.listdir(root))
    except OSError as exc:
        return {"status": "failed", "count": 0, "names": [], "failures": [
            {"name": "<listdir>", "error": errno.errorcode.get(exc.errno or 0, "OSError")}], "remaining_after": None}
    count = sum(_remove(os.path.join(root, name), 0, failures) for name in top)
    try:
        remaining = len(os.listdir(root))
    except OSError:
        remaining = None
    return {"status": "failed" if failures else "purged", "count": count,
            "names": [_safe_name(n) for n in top[:MAX_NAMES]], "failures": failures[:MAX_FAILURES],
            "remaining_after": remaining}


def purge_for_logs_dir(logs_dir: Any) -> dict[str, Any]:
    """Locate the trial verifier dir from the agent's logs dir and purge it. Never raises.

    status: ``purged`` | ``failed`` (an entry could not be removed, or an unexpected error) |
    ``skipped_dir_unknown`` (directory not found: the runner flags UNSCORED_PROTOCOL).
    ``remaining_after`` > 0 means something wrote into the directory again during the purge (a live writer).
    """
    try:
        vdir = locate_verifier_dir(logs_dir)
        if vdir is None:
            return {"status": "skipped_dir_unknown", "count": 0, "names": [], "failures": [], "remaining_after": None}
        return purge_directory(vdir)
    except Exception as exc:  # noqa: BLE001 - fail closed, never crash the agent's own finally block
        return {"status": "failed", "count": 0, "names": [], "failures": [{"name": "<purge>", "error": type(exc).__name__}],
                "remaining_after": None}
