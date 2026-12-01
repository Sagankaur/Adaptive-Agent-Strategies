from __future__ import annotations

import pytest

from environments import Task, make_toy_tasks
from strategy_schema import Strategy, s0


@pytest.fixture
def strategy() -> Strategy:
    return s0()


@pytest.fixture
def tasks() -> list[Task]:
    return make_toy_tasks(12, seed=0)


@pytest.fixture(autouse=True)
def _no_kill_wait(monkeypatch):
    """The pre-verifier kill step waits ~1.5 s between rounds; tests do not."""
    from environments import container_process_kill

    monkeypatch.setattr(container_process_kill, "WAIT_S", 0.0)
