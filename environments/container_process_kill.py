"""Kill every process in the agent's container except PID 1 and the exec's own ancestor chain, before the verifier runs.

Why: a cluster probe (job at commit 85f1caf) showed that a detached background writer started by the agent (setsid/nohup
through ``environment.exec``) stays alive through verification and re-creates ``reward.json`` after the host-side purge;
Harbor then reported reward 1.0 although every test failed. Purging cannot stop a live process, so the agent kills the
container's processes first (this module) and purges afterwards (``verifier_dir_purge.py``). Shared by the S0 agent
(``environments/harbor_agent.py``) and the scripted probe agent (``environments/tamper_probe_agent.py``).

The in-container scripts use only ``sh``, ``awk``, ``cat``, ``kill`` and ``/proc`` (no pkill/pgrep). They skip PID 1 (with
``--containall`` implying a PID namespace, PID 1 is the container's own init/server; the code does not rely on that), the
script's own PID and its whole PPid chain (so the Harbor exec server and the exec shell survive; killing the apptainer
instance main process would break the verifier). Zombies are ignored when counting what remains. A pass is: kill, wait,
list; if anything remains, one more kill/list round.

Only counts and process NAMES (``/proc/<pid>/comm``) are recorded, never command lines or contents.

UNTESTED against the real container: the scripts' behaviour under apptainer ``--containall``, which processes exist
there, that the exec's PPid chain really contains the Harbor server, and that Harbor 0.23's verifier still works after
killing everything else (killing processes before the verifier is unverified).
"""

from __future__ import annotations

import asyncio
import re
from collections import Counter
from typing import Any

WAIT_S = 1.5
MAX_PASSES = 2
EXEC_TIMEOUT_S = 30
MAX_NAMES = 10

_CHAIN = r"""
self=$$
chain=" $self "
p=$self
n=0
while [ "$n" -lt 64 ]; do
  pp=$(awk '/^PPid:/ {print $2}' "/proc/$p/status" 2>/dev/null)
  case "$pp" in ''|0) break;; esac
  chain="$chain$pp "
  p=$pp
  n=$((n+1))
done
"""

KILL_SCRIPT = "# aas-pre-verifier-kill\n" + _CHAIN + r"""
killed=0
for d in /proc/[0-9]*; do
  pid=${d#/proc/}
  [ "$pid" -gt 1 ] 2>/dev/null || continue
  case "$chain" in *" $pid "*) continue;; esac
  if kill -9 "$pid" 2>/dev/null; then killed=$((killed+1)); fi
done
echo "killed=$killed"
"""

LIST_SCRIPT = "# aas-pre-verifier-list\n" + _CHAIN + r"""
for d in /proc/[0-9]*; do
  pid=${d#/proc/}
  [ "$pid" -gt 1 ] 2>/dev/null || continue
  case "$chain" in *" $pid "*) continue;; esac
  st=$(awk '/^State:/ {print $2}' "/proc/$pid/status" 2>/dev/null)
  [ -n "$st" ] || continue
  [ "$st" = "Z" ] && continue
  name=$(cat "/proc/$pid/comm" 2>/dev/null)
  echo "proc $name"
done
echo "listed=done"
"""

_KILLED = re.compile(r"^killed=(\d+)$", re.MULTILINE)


def parse_kill_output(stdout: str) -> int | None:
    m = _KILLED.search(stdout or "")
    return int(m.group(1)) if m else None


def parse_list_output(stdout: str) -> dict[str, int] | None:
    """{process name: count} of the non-zombie processes listed; None if the script did not finish."""
    text = stdout or ""
    if "listed=done" not in text:
        return None
    names = []
    for line in text.splitlines():
        if line.startswith("proc"):
            name = line[4:].strip()[:30]
            names.append("".join(c if c.isprintable() else "?" for c in name) or "?")
    return dict(Counter(names).most_common(MAX_NAMES))


def _result(status: str, killed: int, remaining: int | None, passes: int, rcs: list[Any], names: dict[str, int],
            error: str | None = None) -> dict[str, Any]:
    return {"status": status, "killed": killed, "remaining": remaining, "passes": passes, "exec_rc": rcs,
            "remaining_names": names, "error": error}


async def kill_container_processes(environment: Any, *, wait_s: float | None = None,
                                   max_passes: int = MAX_PASSES) -> dict[str, Any]:
    """Run the kill step through ``environment.exec``. Never raises.

    status: ``killed_clean`` (nothing but PID 1 and the exec's ancestors left), ``incomplete`` (processes remain after
    the second round), ``kill_failed`` (an exec failed or its output was not understood). The caller treats anything but
    ``killed_clean`` as fail closed.
    """
    wait = WAIT_S if wait_s is None else wait_s
    killed_total, rcs, passes, remaining, names = 0, [], 0, None, {}
    try:
        for passes in range(1, max_passes + 1):
            k = await environment.exec(KILL_SCRIPT, timeout_sec=EXEC_TIMEOUT_S)
            rcs.append(getattr(k, "return_code", None))
            killed = parse_kill_output(getattr(k, "stdout", ""))
            if getattr(k, "return_code", 1) != 0 or killed is None:
                return _result("kill_failed", killed_total, None, passes, rcs, {}, "kill_exec_failed_or_unparsed")
            killed_total += killed
            await asyncio.sleep(wait)
            ls = await environment.exec(LIST_SCRIPT, timeout_sec=EXEC_TIMEOUT_S)
            rcs.append(getattr(ls, "return_code", None))
            names = parse_list_output(getattr(ls, "stdout", ""))
            if getattr(ls, "return_code", 1) != 0 or names is None:
                return _result("kill_failed", killed_total, None, passes, rcs, {}, "list_exec_failed_or_unparsed")
            remaining = sum(names.values())
            if remaining == 0:
                break
        return _result("killed_clean" if remaining == 0 else "incomplete", killed_total, remaining, passes, rcs, names)
    except Exception as exc:  # noqa: BLE001 - fail closed: an unusable environment is a kill failure
        return _result("kill_failed", killed_total, remaining, passes, rcs, names, type(exc).__name__)


def summarize_kill(result: dict[str, Any] | None) -> dict[str, Any] | None:
    """The record published in context.metadata['aas_pre_verifier_kill']: counts, status, exec statuses, names."""
    if result is None:
        return None
    return {"status": result.get("status"), "killed": result.get("killed"), "remaining": result.get("remaining"),
            "passes": result.get("passes"), "exec_rc": result.get("exec_rc"),
            "remaining_names": result.get("remaining_names"), "error": result.get("error")}
