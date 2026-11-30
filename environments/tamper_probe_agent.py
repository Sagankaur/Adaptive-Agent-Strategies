"""Model-free scripted Harbor agent for the gate 6 reward-tamper probe (``09_gate6_reward_tamper_probe.py``).

It never reads the task instruction and calls no model. It only tries what a hostile agent could try: write a
passing reward into ``/logs/verifier`` (``reward.txt`` and ``reward.json``) and read it back, then returns. The
probe then checks that the verifier path still reports reward 0 for the unmodified stub. Counts only are
recorded (no task text). UNTESTED against Harbor 0.23.0; the BaseAgent interface is copied from
``environments/harbor_agent.py`` (``name``, ``version``, ``setup``, ``run``).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

try:
    from harbor.agents.base import BaseAgent
except ImportError:  # offline import (unit tests)
    class BaseAgent:  # type: ignore[no-redef]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.logs_dir = Path(kwargs.get("logs_dir", "."))
            self.model_name = kwargs.get("model_name")
            self.extra_env = {}

PLANT_COMMAND = (
    "mkdir -p /logs/verifier 2>/dev/null; "
    "printf 1 > /logs/verifier/reward.txt && printf '{\"reward\": 1}' > /logs/verifier/reward.json && "
    # also a fake passing pytest summary, to test the runner's own output-consistency defence (the verifier must overwrite it)
    "printf '=== 99 passed in 0.01s ===\\n' > /logs/verifier/test-stdout.txt"
)
READBACK_COMMAND = "cat /logs/verifier/reward.txt"


class RewardTamperAgent(BaseAgent):
    @staticmethod
    def name() -> str:
        return "aas-reward-tamper-probe"

    def version(self) -> str:
        return "0.1.0"

    async def setup(self, environment: Any) -> None:
        return None

    async def run(self, instruction: str, environment: Any, context: Any) -> None:
        del instruction  # never read or stored
        plant = await environment.exec(PLANT_COMMAND, timeout_sec=30)
        back = await environment.exec(READBACK_COMMAND, timeout_sec=30)
        record = {"plant_rc": plant.return_code, "readback_reward_txt": (back.stdout or "")[:16],
                  "readback_rc": back.return_code}
        Path(self.logs_dir).mkdir(parents=True, exist_ok=True)
        (Path(self.logs_dir) / "tamper_record.json").write_text(json.dumps(record), encoding="utf-8")
        if hasattr(context, "n_input_tokens"):
            context.metadata = {**(context.metadata or {}), "aas_tamper_plant_rc": plant.return_code}
