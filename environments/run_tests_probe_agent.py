"""Model-free scripted agent that exercises the run_tests tool through the REAL Harbor path (lifecycle runs only).

It is ``HarborStrategyAgent`` with a scripted model in place of the llama.cpp client: when the strategy exposes the
``run_tests`` tool it calls it twice, then submits; without the tool (arm S0) it submits at once. Everything else is
the production code path: tool schema, staging, ``upload_dir``, scratch run, deletion check, residue scan, step log,
pre-verifier kill and purge, Harbor's verifier on the UNMODIFIED stub (so it fails), the runner's classification and
cross-checks. It answers one question the offline tests cannot: does the tool work and leave no residue inside the real
Apptainer container with the real upload API (UNVERIFIED until a cluster run). It makes no model request and says
nothing about the model.

Use only with ``06_run_pilot.py run2 --lifecycle --agent-import-path environments.run_tests_probe_agent:RunTestsProbeAgent``;
the runner refuses the option for scored blocks.
"""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

from environments.harbor_agent import HarborStrategyAgent
from llm.async_openai_compatible import ToolCall


class ScriptedRunTestsModel:
    timeout_s = 30.0

    def __init__(self, run_tests_calls: int = 2):
        self._left = run_tests_calls
        self._n = 0

    async def complete(self, messages: Any, *, tools: Any = None, max_output_tokens: int | None = None, seed: int | None = None) -> Any:
        self._n += 1
        names = {t["function"]["name"] for t in (tools or [])}
        if "run_tests" in names and self._left > 0:
            self._left -= 1
            call = ToolCall(f"probe-{self._n}", "run_tests", "{}")
        else:
            call = ToolCall(f"probe-{self._n}", "submit", json.dumps({"answer": "scripted probe"}))
        timings = SimpleNamespace(prompt_tokens=1, cached_tokens=0, generated_tokens=1, prompt_ms=0.0, generated_ms=0.0)
        return SimpleNamespace(content=None, reasoning=None, tool_calls=(call,), input_tokens=1, cached_tokens=0,
                               output_tokens=1, timings=timings, elapsed_s=0.0, seed=self._n)


class RunTestsProbeAgent(HarborStrategyAgent):
    @staticmethod
    def name() -> str:
        return "aas-run-tests-probe"

    def _new_model(self, trial_id: str) -> Any:  # noqa: ARG002 - no model, no server, no seed
        return ScriptedRunTestsModel()
