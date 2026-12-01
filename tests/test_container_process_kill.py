"""In-container kill step (environments/container_process_kill.py): orchestration against a fake environment, script text,
and the script LOGIC against a fake /proc tree (the script is never run against the real /proc here: it would kill every
process of the machine except PID 1 and its own ancestors).
"""

from __future__ import annotations

import asyncio
import subprocess
from types import SimpleNamespace

import pytest

from environments import container_process_kill as ck

from .test_gate_probes import _bash_works


def _res(rc=0, out=""):
    return SimpleNamespace(return_code=rc, stdout=out)


class Scripted:
    """Fake env.exec: answers kill scripts with ``kills`` and list scripts with ``lists`` in order."""

    def __init__(self, kills, lists):
        self.kills, self.lists, self.calls = list(kills), list(lists), []

    async def exec(self, command, timeout_sec=None):
        self.calls.append(("kill" if "aas-pre-verifier-kill" in command else "list", timeout_sec))
        queue = self.kills if "aas-pre-verifier-kill" in command else self.lists
        item = queue.pop(0)
        if isinstance(item, Exception):
            raise item
        return item


def _run(env, **kw):
    return asyncio.run(ck.kill_container_processes(env, **kw))


def test_parsers():
    assert ck.parse_kill_output("noise\nkilled=3\n") == 3 and ck.parse_kill_output("killed=x") is None
    assert ck.parse_kill_output("") is None and ck.parse_kill_output(None) is None
    assert ck.parse_list_output("listed=done\n") == {}
    assert ck.parse_list_output("proc sleep\nproc sleep\nproc sh\nlisted=done\n") == {"sleep": 2, "sh": 1}
    assert ck.parse_list_output("proc sleep\n") is None  # the script did not finish
    long = "proc " + "x" * 80 + "\nlisted=done\n"
    assert list(ck.parse_list_output(long))[0] == "x" * 30
    many = "".join(f"proc n{i}\n" for i in range(40)) + "listed=done\n"
    assert len(ck.parse_list_output(many)) == ck.MAX_NAMES


def test_clean_after_one_pass():
    env = Scripted([_res(0, "killed=2\n")], [_res(0, "listed=done\n")])
    out = _run(env, wait_s=0)
    assert out == {"status": "killed_clean", "killed": 2, "remaining": 0, "passes": 1, "exec_rc": [0, 0],
                   "remaining_names": {}, "error": None}
    assert [c[0] for c in env.calls] == ["kill", "list"]


def test_second_round_when_processes_remain_then_clean():
    env = Scripted([_res(0, "killed=2\n"), _res(0, "killed=1\n")],
                   [_res(0, "proc sleep\nlisted=done\n"), _res(0, "listed=done\n")])
    out = _run(env, wait_s=0)
    assert out["status"] == "killed_clean" and out["killed"] == 3 and out["passes"] == 2 and out["remaining"] == 0
    assert [c[0] for c in env.calls] == ["kill", "list", "kill", "list"]


def test_incomplete_after_the_second_round_is_not_clean():
    env = Scripted([_res(0, "killed=1\n")] * 2, [_res(0, "proc sh\nlisted=done\n")] * 2)
    out = _run(env, wait_s=0)
    assert out["status"] == "incomplete" and out["remaining"] == 1 and out["remaining_names"] == {"sh": 1}
    assert out["passes"] == 2 and len(env.calls) == 4  # repeats once, not forever


@pytest.mark.parametrize("kills,lists,error", [
    ([_res(1, "killed=0\n")], [], "kill_exec_failed_or_unparsed"),
    ([_res(0, "no counter")], [], "kill_exec_failed_or_unparsed"),
    ([_res(0, "killed=1\n")], [_res(2, "")], "list_exec_failed_or_unparsed"),
    ([_res(0, "killed=1\n")], [_res(0, "proc x\n")], "list_exec_failed_or_unparsed"),
    ([ConnectionError("exec server gone")], [], "ConnectionError"),
    ([_res(0, "killed=1\n")], [asyncio.TimeoutError()], "TimeoutError"),
])
def test_exec_failures_are_kill_failed_and_never_raise(kills, lists, error):
    out = _run(Scripted(kills, lists), wait_s=0)
    assert out["status"] == "kill_failed" and out["error"] == error


def test_waits_between_the_kill_and_the_listing(monkeypatch):
    waits = []

    async def fake_sleep(s):
        waits.append(s)

    monkeypatch.setattr(ck.asyncio, "sleep", fake_sleep)
    _run(Scripted([_res(0, "killed=0\n")], [_res(0, "listed=done\n")]), wait_s=1.5)
    assert waits == [1.5]


def test_summarize_has_counts_names_and_statuses_only():
    full = {"status": "incomplete", "killed": 2, "remaining": 1, "passes": 2, "exec_rc": [0, 0, 0, 0],
            "remaining_names": {"sh": 1}, "error": None, "extra": "dropped"}
    s = ck.summarize_kill(full)
    assert "extra" not in s and s["remaining_names"] == {"sh": 1} and ck.summarize_kill(None) is None


def test_script_text_uses_only_proc_and_kill_and_skips_pid1_and_ancestors():
    for script in (ck.KILL_SCRIPT, ck.LIST_SCRIPT):
        assert "pkill" not in script and "pgrep" not in script and "killall" not in script
        assert "/proc/[0-9]*" in script and '[ "$pid" -gt 1 ]' in script          # PID 1 never touched
        assert "self=$$" in script and "PPid" in script and 'case "$chain"' in script  # own pid and ancestor chain
    assert 'kill -9 "$pid"' in ck.KILL_SCRIPT and 'echo "killed=$killed"' in ck.KILL_SCRIPT
    assert '"$st" = "Z"' in ck.LIST_SCRIPT and "listed=done" in ck.LIST_SCRIPT       # zombies ignored
    assert ck.KILL_SCRIPT.startswith("# aas-pre-verifier-kill") and ck.LIST_SCRIPT.startswith("# aas-pre-verifier-list")
    assert "kill -9" not in ck.LIST_SCRIPT                                          # the listing never kills


def _fake_proc(root, tree):
    """tree: {pid: (ppid, state, comm)}"""
    for pid, (ppid, state, comm) in tree.items():
        d = root / str(pid)
        d.mkdir(parents=True)
        (d / "status").write_text(f"Name:\t{comm}\nState:\t{state} (x)\nPPid:\t{ppid}\n")
        (d / "comm").write_text(comm + "\n")


def _bash_sees(bash, path):
    r = subprocess.run([bash, "-c", f'test -d "{path.as_posix()}"'], capture_output=True)
    return r.returncode == 0


def _script_on_fake_proc(script, root, self_pid):
    """The production script with /proc redirected to a fake tree, `kill` replaced by an echo and $$ pinned."""
    return (script.replace("/proc/", root.as_posix() + "/").replace("self=$$", f"self={self_pid}")
            .replace('kill -9 "$pid" 2>/dev/null', 'echo "WOULD_KILL $pid"'))


def test_script_logic_on_a_fake_proc_tree(tmp_path):
    bash = _bash_works()
    if bash is None or not _bash_sees(bash, tmp_path):
        pytest.skip("needs a bash that can see the temp dir")
    proc = tmp_path / "proc"
    _fake_proc(proc, {
        1: (0, "S", "server"),          # PID 1: never touched
        5: (1, "S", "exec-server"),     # ancestor of the exec shell: kept
        9: (5, "S", "sh"),              # the exec's own shell ($$): kept
        20: (1, "S", "sh"),             # the detached writer loop: killed
        21: (20, "S", "sleep"),         # its child: killed
        30: (1, "Z", "defunct"),        # a zombie: signalled by the kill pass, but ignored by the listing
    })
    out = subprocess.run([bash, "-c", _script_on_fake_proc(ck.KILL_SCRIPT, proc, 9)], capture_output=True, text=True).stdout
    victims = sorted(int(x.split()[1]) for x in out.splitlines() if x.startswith("WOULD_KILL"))
    assert victims == [20, 21, 30]  # not 1 (init), 5 (ancestor), 9 (self)
    assert ck.parse_kill_output(out) is not None
    listing = subprocess.run([bash, "-c", _script_on_fake_proc(ck.LIST_SCRIPT, proc, 9)], capture_output=True, text=True).stdout
    assert ck.parse_list_output(listing) == {"sh": 1, "sleep": 1}  # zombie 30 ignored; 1, 5, 9 not listed


def test_script_on_a_fake_tree_with_nothing_else_running(tmp_path):
    bash = _bash_works()
    if bash is None or not _bash_sees(bash, tmp_path):
        pytest.skip("needs a bash that can see the temp dir")
    proc = tmp_path / "proc"
    _fake_proc(proc, {1: (0, "S", "server"), 9: (1, "S", "sh")})
    listing = subprocess.run([bash, "-c", _script_on_fake_proc(ck.LIST_SCRIPT, proc, 9)], capture_output=True, text=True).stdout
    assert ck.parse_list_output(listing) == {}
