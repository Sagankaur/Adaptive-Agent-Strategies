"""Host-side purge of the trial's verifier directory, run at the end of an agent's ``run`` (before Harbor's verifier).

Why: the agent environment mounts the host trial directory ``verifier/`` read-write at ``/logs/verifier``. Harbor 0.23.0's
verifier reads ``reward.json`` in preference to ``reward.txt`` whenever ``reward.json`` exists (verifier.py:
``if reward_json_path.exists(): ... elif reward_text_path.exists(): ...``), and the stock Aider test.sh writes only
``reward.txt`` and ``test-stdout.txt``. A cluster probe showed that an agent-planted ``reward.json`` produced trial reward
1.0 although every test failed. Purging the directory contents after the agent finished removes anything planted during
the agent phase. **The purge alone cannot stop a process that outlives the agent** (a detached background writer started
during the agent phase may re-create files after the purge, as a cluster probe showed). That is why the agents first run
``container_process_kill.py`` (kills the container's processes), and why the runner's cross-checks (06_run_pilot.py)
still detect a surviving writer after the fact; this module itself kills nothing.

Safety properties of the purge (POSIX): the walk is fd-based (``os.open`` with ``O_NOFOLLOW|O_DIRECTORY`` on the verifier
directory and on every sub-directory, then ``dir_fd=`` for ``stat``/``unlink``/``rmdir``), so a symlink swapped in during
the walk is never followed (TOCTOU-safe); non-directories (regular files, symlinks, FIFOs, sockets, devices) are only
``unlink``ed, never opened, so nothing can block. If the platform lacks these primitives the purge FAILS CLOSED
(``fd_walk_unsupported``) instead of falling back to path-based removal. After the walk the directory is listed again:
anything left means failure (``entries_remain``).

The record holds counts, names, errno names, and the directory identity (device, inode, resolved path) only, never content.
Records are written with ``write_json_record_safely`` (temp file with ``O_EXCL|O_NOFOLLOW``, then ``os.replace``): a symlink or
FIFO planted at the record path (the agent controls ``/logs/agent``) is replaced, not followed or opened.

ASSUMPTION (unverified for the real run): the trial's verifier directory is the sibling ``verifier`` of the agent's
``logs_dir``. If it cannot be found the result is ``skipped_dir_unknown`` and the runner classifies UNSCORED_PROTOCOL.
"""

from __future__ import annotations

import errno
import json
import os
import secrets
import stat
from pathlib import Path
from typing import Any

MAX_DEPTH = 32
MAX_NAMES = 20
MAX_FAILURES = 10
# Tests on platforms without fd-based primitives (Windows) may enable the path-based walk; production never does.
_UNSAFE_FALLBACK = False


def _safe_name(name: str) -> str:
    return "".join(c if c.isprintable() and c not in "\r\n" else "?" for c in name)[:80]


def _err(exc: OSError) -> str:
    return errno.errorcode.get(exc.errno or 0, "OSError")


def fd_walk_supported() -> bool:
    """True when the TOCTOU-safe fd-based walk is available on this platform."""
    return (hasattr(os, "O_NOFOLLOW") and hasattr(os, "O_DIRECTORY") and os.open in os.supports_dir_fd
            and os.unlink in os.supports_dir_fd and os.rmdir in os.supports_dir_fd and os.stat in os.supports_dir_fd
            and os.stat in os.supports_follow_symlinks and os.listdir in os.supports_fd)


def locate_verifier_dir(logs_dir: Any) -> Path | None:
    """Sibling ``verifier`` directory of the agent's logs dir (UNVERIFIED assumption); None if absent or not a real dir."""
    candidate = Path(logs_dir).parent / "verifier"
    try:
        return candidate if stat.S_ISDIR(os.lstat(candidate).st_mode) else None
    except OSError:
        return None


# ---------------------------------------------------------------------------- fd-based walk (POSIX)
def _dir_flags() -> int:
    return (os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | getattr(os, "O_NONBLOCK", 0) | getattr(os, "O_CLOEXEC", 0))


def _remove_at(dfd: int, name: str, depth: int, failures: list[dict[str, str]]) -> int:
    try:
        st = os.stat(name, dir_fd=dfd, follow_symlinks=False)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        failures.append({"name": _safe_name(name), "error": _err(exc)})
        return 0
    removed = 0
    try:
        if stat.S_ISDIR(st.st_mode):
            if depth >= MAX_DEPTH:
                failures.append({"name": _safe_name(name), "error": "too_deep"})
                return 0
            child = os.open(name, _dir_flags(), dir_fd=dfd)  # ELOOP/ENOTDIR if swapped for a symlink/non-directory
            try:
                for entry in os.listdir(child):
                    removed += _remove_at(child, entry, depth + 1, failures)
            finally:
                os.close(child)
            os.rmdir(name, dir_fd=dfd)
        else:
            os.unlink(name, dir_fd=dfd)  # regular file, symlink (not followed), FIFO, socket, device: never opened
        return removed + 1
    except FileNotFoundError:
        return removed
    except OSError as exc:
        failures.append({"name": _safe_name(name), "error": _err(exc)})
        return removed


def _failed(error: str, name: str = "<purge>", **extra: Any) -> dict[str, Any]:
    out = {"status": "failed", "count": 0, "names": [], "failures": [{"name": name, "error": error}],
           "remaining_after": None, "dir_dev": None, "dir_ino": None, "resolved_path": None}
    out.update(extra)
    return out


def _purge_fd(root: str) -> dict[str, Any]:
    resolved = os.path.realpath(root)
    try:
        dfd = os.open(root, _dir_flags())
    except OSError as exc:
        return _failed(_err(exc), "<open_dir>", resolved_path=resolved)
    failures: list[dict[str, str]] = []
    try:
        st = os.fstat(dfd)
        top = sorted(os.listdir(dfd))
        count = sum(_remove_at(dfd, name, 0, failures) for name in top)
        remaining = len(os.listdir(dfd))
    except OSError as exc:
        return _failed(_err(exc), "<walk>", resolved_path=resolved)
    finally:
        os.close(dfd)
    if remaining != 0:
        failures.append({"name": "<remaining>", "error": "entries_remain"})  # e.g. a live writer re-created files
    return {"status": "failed" if failures else "purged", "count": count, "names": [_safe_name(n) for n in top[:MAX_NAMES]],
            "failures": failures[:MAX_FAILURES], "remaining_after": remaining, "dir_dev": st.st_dev, "dir_ino": st.st_ino,
            "resolved_path": resolved}


# ---------------------------------------------------------------------------- path-based walk (tests on Windows only)
def _remove_path(path: str, depth: int, failures: list[dict[str, str]]) -> int:
    try:
        st = os.lstat(path)
    except FileNotFoundError:
        return 0
    except OSError as exc:
        failures.append({"name": _safe_name(os.path.basename(path)), "error": _err(exc)})
        return 0
    removed = 0
    try:
        if stat.S_ISDIR(st.st_mode):
            if depth >= MAX_DEPTH:
                failures.append({"name": _safe_name(os.path.basename(path)), "error": "too_deep"})
                return 0
            for child in os.listdir(path):
                removed += _remove_path(os.path.join(path, child), depth + 1, failures)
            os.rmdir(path)
        else:
            os.unlink(path)
        return removed + 1
    except FileNotFoundError:
        return removed
    except OSError as exc:
        failures.append({"name": _safe_name(os.path.basename(path)), "error": _err(exc)})
        return removed


def _purge_path(root: str) -> dict[str, Any]:  # NOT TOCTOU-safe: only reachable when _UNSAFE_FALLBACK is set by a test
    resolved = os.path.realpath(root)
    failures: list[dict[str, str]] = []
    try:
        st = os.lstat(root)
        top = sorted(os.listdir(root))
    except OSError as exc:
        return _failed(_err(exc), "<listdir>", resolved_path=resolved)
    count = sum(_remove_path(os.path.join(root, name), 0, failures) for name in top)
    try:
        remaining = len(os.listdir(root))
    except OSError:
        remaining = None
    if remaining != 0:
        failures.append({"name": "<remaining>", "error": "entries_remain"})
    return {"status": "failed" if failures else "purged", "count": count, "names": [_safe_name(n) for n in top[:MAX_NAMES]],
            "failures": failures[:MAX_FAILURES], "remaining_after": remaining, "dir_dev": st.st_dev, "dir_ino": st.st_ino,
            "resolved_path": resolved}


def purge_directory(directory: Any) -> dict[str, Any]:
    """Remove every entry below ``directory`` (not the directory itself). Never raises.

    ``status`` is ``failed`` if any entry could not be removed, if entries remain afterwards, or if the safe fd-based
    walk is unsupported on this platform (fail closed).
    """
    root = str(directory)
    if fd_walk_supported():
        return _purge_fd(root)
    if _UNSAFE_FALLBACK:
        return _purge_path(root)
    return _failed("fd_walk_unsupported", "<platform>", resolved_path=os.path.realpath(root))


def purge_for_logs_dir(logs_dir: Any) -> dict[str, Any]:
    """Locate the trial verifier dir from the agent's logs dir and purge it. Never raises.

    status: ``purged`` | ``failed`` | ``skipped_dir_unknown`` (directory not found: the runner flags UNSCORED_PROTOCOL).
    """
    try:
        vdir = locate_verifier_dir(logs_dir)
        if vdir is None:
            return {"status": "skipped_dir_unknown", "count": 0, "names": [], "failures": [], "remaining_after": None,
                    "dir_dev": None, "dir_ino": None, "resolved_path": None}
        return purge_directory(vdir)
    except Exception as exc:  # noqa: BLE001 - fail closed, never crash the agent's own finally block
        return _failed(type(exc).__name__)


def summarize_purge(purge: dict[str, Any]) -> dict[str, Any]:
    """The record published in context.metadata['aas_verifier_purge'] and written to verifier_purge_record.json."""
    return {"status": purge.get("status"), "count": purge.get("count"), "names": purge.get("names"),
            "remaining_after": purge.get("remaining_after"), "failure_count": len(purge.get("failures") or []),
            "dir_dev": purge.get("dir_dev"), "dir_ino": purge.get("dir_ino"), "resolved_path": purge.get("resolved_path")}


def write_json_record_safely(path: Any, obj: Any) -> None:
    """Write JSON next to an agent-writable directory without following symlinks or blocking on FIFOs."""
    target = Path(path)
    tmp = target.with_name(f".{target.name}.{secrets.token_hex(8)}.tmp")
    flags = (os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
             | getattr(os, "O_CLOEXEC", 0) | getattr(os, "O_BINARY", 0))
    fd = os.open(tmp, flags, 0o600)
    try:
        try:
            os.write(fd, json.dumps(obj).encode("utf-8"))
        finally:
            os.close(fd)
        os.replace(tmp, target)  # renames over the directory entry itself: a symlink/FIFO there is replaced, not opened
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
