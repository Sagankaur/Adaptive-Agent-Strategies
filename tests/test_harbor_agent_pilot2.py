"""Pilot 2 agent tests: the S1 run_tests tool inside HarborStrategyAgent, and the peg-native 500 request retry
(against a fake HTTP server using the real AsyncOpenAICompatibleModel)."""

from __future__ import annotations

import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from types import SimpleNamespace

import pytest

from environments import harbor_agent
from environments.harbor_agent import (
    PEG_NATIVE_FORMAT_MESSAGE,
    HarborAgentConfigurationError,
    HarborRunTestsCleanupError,
    HarborStrategyAgent,
    is_peg_native_format_500,
    render_system_prompt,
)
from llm.openai_compatible import ProviderError
from strategy_schema.defaults import s0, s1_run_tests
from strategy_schema.model import Check
from tests.test_harbor_adapter import _response, _ScriptedModel
from tests.test_run_tests_tool import PYTEST_OUT, SECRET_TEST_TEXT, FakeEnv, _make_source

PEG_BODY = '{"error":{"code":500,"message":"The model produced output that does not match the expected peg-native format","type":"server_error"}}'


class AgentEnv(FakeEnv):
    context_id = "harbor-trial-pilot2"
    environment_name = "pilot2-task"

    def __init__(self, **kw):
        super().__init__(**kw)
        self.terminal: list[str] = []

    async def exec(self, command, *, timeout_sec):
        if "aas-pre-verifier-kill" in command:
            return SimpleNamespace(stdout="killed=0\n", stderr="", return_code=0)
        if "aas-pre-verifier-list" in command:
            return SimpleNamespace(stdout="listed=done\n", stderr="", return_code=0)
        if "# aas-run-tests" in command or command.startswith("mkdir -m 700"):
            return await super().exec(command, timeout_sec=timeout_sec)
        self.terminal.append(command)
        return SimpleNamespace(stdout="ok\n", stderr="", return_code=0)


def _write_strategy(path: Path, strategy, *, max_steps=8, max_tokens=100_000, max_wall_s=900) -> Path:
    strategy = strategy.model_copy(update={
        "exploration": strategy.exploration.model_copy(update={"probes": [], "probe_budget_steps": 0}),
        "budget": strategy.budget.model_copy(update={"max_steps": max_steps, "max_tokens": max_tokens,
                                                     "max_wall_s": max_wall_s}),
    })
    path.write_text(strategy.to_json(), encoding="utf-8")
    return path


def _agent(tmp_path, strategy, model=None, env_extra=None, **strategy_kw):
    agent = HarborStrategyAgent(logs_dir=tmp_path / "agent-logs", model_name="scripted")
    agent.extra_env = {
        "AAS_STRATEGY_PATH": str(_write_strategy(tmp_path / "strategy.json", strategy, **strategy_kw)),
        "AAS_MODEL_BASE_URL": "http://127.0.0.1:8080/v1", "AAS_RUN_ID": "r", "AAS_PROVENANCE_TAG": "t",
        "AAS_SEED_ROOT": "1234", **(env_extra or {}),
    }
    if model is not None:
        harbor_agent.AsyncOpenAICompatibleModel = lambda **kwargs: model  # restored by the fixture below
    return agent


@pytest.fixture(autouse=True)
def _restore_model_class():
    original = harbor_agent.AsyncOpenAICompatibleModel
    yield
    harbor_agent.AsyncOpenAICompatibleModel = original


def _rt_env(tmp_path, **extra):
    src = _make_source(tmp_path)
    return {"AAS_RUN_TESTS_SOURCE": str(src), "AAS_RUN_TESTS_MAX_CALLS": "2", "AAS_RUN_TESTS_TAIL_CHARS": "3000",
            "AAS_RUN_TESTS_TIMEOUT_S": "60", **extra}


def _run(agent, env):
    context = SimpleNamespace(n_input_tokens=0, n_cache_tokens=0, n_output_tokens=0, metadata={})

    async def go():
        await agent.setup(env)
        await agent.run("Do the task.", env, context)

    return go, context


def _rows(tmp_path):
    return [json.loads(x) for x in (tmp_path / "agent-logs" / "aas_steps.jsonl").read_text().splitlines()]


# ------------------------------------------------------------------ the S1 object and its prompt
def test_s1_is_a_typed_edit_of_s0_with_provenance():
    a, b = s0(), s1_run_tests()
    assert b.parent_version == 0 and b.version == 1 and len(b.changelog) == 1
    edit = b.changelog[0]
    assert (edit.op, edit.path, edit.value) == ("add", "/verification/checks/-", "run_tests_tool")
    assert edit.diagnosis_ids == [] and "not agent-proposed" in edit.rationale  # hand-written, labelled as such
    assert "enforce" in edit.rationale
    diff = a.diff(b)
    assert list(diff) == ["verification"] and len(diff["verification"]) == 1
    assert b.verification.checks == [Check.RUN_VISIBLE_TESTS, Check.RUN_TESTS_TOOL]
    assert a.budget == b.budget and a.tool_policy == b.tool_policy
    # S0 is byte-identical to the frozen pilot-1 object and prompt
    import hashlib

    assert hashlib.sha256((a.to_json() + "\n").encode()).hexdigest() == \
        "0baa253b86c23baa50feb6269eae89227df6adea0299638ad9e704cf40d6ecac"
    assert hashlib.sha256(render_system_prompt(a).encode()).hexdigest() == \
        "d83c69932d1fb64eae533f10236997d5d8beb5a76a424764f81f816edc3e6652"


def test_s1_prompt_mentions_tool_and_keeps_s0_lines():
    p0, p1 = render_system_prompt(s0()), render_system_prompt(s1_run_tests())
    assert "run_tests" not in p0 and "Test feedback" in p1
    assert [ln for ln in p0.splitlines() if not ln.startswith("Strategy ")] == \
        [ln for ln in p1.splitlines() if not ln.startswith(("Strategy ", "Test feedback"))]


# ------------------------------------------------------------------ run_tests inside the agent loop
def test_s0_has_no_run_tests_tool_even_with_settings(tmp_path):
    model = _ScriptedModel([_response("c", "submit", {"answer": "x"}, 1)])
    agent = _agent(tmp_path, s0(), model, _rt_env(tmp_path))
    go, _ = _run(agent, AgentEnv(run_stdout=PYTEST_OUT))
    asyncio.run(go())
    assert [t["function"]["name"] for t in model.tools] == ["terminal", "submit"]
    assert harbor_agent._TOOLS == model.tools  # S0 tool list identical to pilot 1


def test_s0_call_to_run_tests_is_refused_as_not_allowed(tmp_path):
    model = _ScriptedModel([_response("c1", "run_tests", {}, 1), _response("c2", "submit", {"answer": "x"}, 2)])
    agent = _agent(tmp_path, s0(), model)
    env = AgentEnv(run_stdout=PYTEST_OUT)
    go, _ = _run(agent, env)
    asyncio.run(go())
    assert env.commands == [] and "not allowed" in model.requests[1][-1]["content"]


def test_s1_tool_flow_counts_only_in_log_tail_to_model_and_charges_a_step(tmp_path):
    model = _ScriptedModel([_response("c1", "run_tests", {}, 1), _response("c2", "submit", {"answer": "x"}, 2)])
    agent = _agent(tmp_path, s1_run_tests(), model, _rt_env(tmp_path))
    env = AgentEnv(run_stdout=PYTEST_OUT)
    go, context = _run(agent, env)
    asyncio.run(go())
    assert [t["function"]["name"] for t in model.tools] == ["terminal", "submit", "run_tests"]
    tool_msg = model.requests[1][-1]
    assert tool_msg["role"] == "tool" and tool_msg["content"].startswith("exit=1\n") and SECRET_TEST_TEXT in tool_msg["content"]
    log = (tmp_path / "agent-logs" / "aas_steps.jsonl").read_text()
    assert SECRET_TEST_TEXT not in log  # the output text never reaches the step log
    row = [r for r in _rows(tmp_path) if r["action"] == "run_tests"][0]
    assert row["run_tests"]["outcome"] == "ran" and row["run_tests"]["failed"] == 1 and row["step"] == 0
    assert "tests_secret" not in log and row["tool_call_id"] == "c1"
    steps = {r["action"]: r["step"] for r in _rows(tmp_path)}
    assert steps["run_tests"] == 0 and steps["check:run_visible_tests"] == 1 and steps["submit"] == 2  # one step per call
    meta = context.metadata
    assert meta["aas_run_tests"]["calls"] == 1 and meta["aas_run_tests"]["cleanup_failed"] == 0
    assert meta["aas_outcome"] == "submitted" and meta["aas_pre_verifier_kill"]["status"] == "killed_clean"
    assert meta["aas_tools_sha256"] and meta["aas_provider_retries"] == 0
    assert not any(c.startswith("# aas-run-tests") is False and "tests/" in c for c in env.terminal)  # nothing else ran


def test_s1_does_not_run_the_run_tests_check_at_submit_and_budget_ignores_it(tmp_path):
    model = _ScriptedModel([_response("c2", "submit", {"answer": "x"}, 2)])
    # max_steps=2: with the old budget rule (len(checks)=2) + 1 the submit would be refused; here only one check counts
    agent = _agent(tmp_path, s1_run_tests(), model, _rt_env(tmp_path), max_steps=2)
    go, _ = _run(agent, AgentEnv(run_stdout=PYTEST_OUT))
    asyncio.run(go())
    actions = [r["action"] for r in _rows(tmp_path)]
    assert "submit" in actions and "step_limit" not in actions
    assert "check:run_tests_tool" not in actions and "check:run_visible_tests" in actions


def test_s1_call_cap_refusal_is_a_step_and_counted(tmp_path):
    model = _ScriptedModel([_response(f"c{i}", "run_tests", {}, i) for i in (1, 2, 3)]
                           + [_response("s", "submit", {"answer": "x"}, 9)])
    agent = _agent(tmp_path, s1_run_tests(), model, _rt_env(tmp_path))
    env = AgentEnv(run_stdout=PYTEST_OUT)
    go, context = _run(agent, env)
    asyncio.run(go())
    assert "call limit reached" in model.requests[3][-1]["content"]
    summary = context.metadata["aas_run_tests"]
    assert summary["calls"] == 3 and summary["ran"] == 2 and summary["refused_cap"] == 1


def test_s1_cleanup_failure_fails_closed_after_kill_and_purge(tmp_path):
    model = _ScriptedModel([_response("c1", "run_tests", {}, 1), _response("c2", "submit", {"answer": "x"}, 2)])
    agent = _agent(tmp_path, s1_run_tests(), model, _rt_env(tmp_path))
    go, context = _run(agent, AgentEnv(run_stdout=PYTEST_OUT, residue=(5, 1, 0)))
    with pytest.raises(HarborRunTestsCleanupError):
        asyncio.run(go())
    assert len(model.requests) == 1  # no further model request after the failure
    assert context.metadata["aas_outcome"] == "error:HarborRunTestsCleanupError"
    assert context.metadata["aas_pre_verifier_kill"]["status"] == "killed_clean"  # kill still ran
    assert context.metadata["aas_run_tests"]["cleanup_failed"] == 1 and context.metadata["aas_run_tests"]["residue_hits"] == 1
    assert SECRET_TEST_TEXT not in (tmp_path / "agent-logs" / "aas_steps.jsonl").read_text()


@pytest.mark.parametrize("missing", ["AAS_RUN_TESTS_SOURCE", "AAS_RUN_TESTS_MAX_CALLS", "AAS_RUN_TESTS_TAIL_CHARS",
                                     "AAS_RUN_TESTS_TIMEOUT_S"])
def test_s1_requires_every_frozen_setting(tmp_path, missing):
    env_extra = _rt_env(tmp_path)
    env_extra.pop(missing)
    agent = _agent(tmp_path, s1_run_tests(), _ScriptedModel([]), env_extra)
    go, _ = _run(agent, AgentEnv(run_stdout=PYTEST_OUT))
    with pytest.raises(HarborAgentConfigurationError):
        asyncio.run(go())


def test_prompt_token_counter_sees_the_s1_tool_list(tmp_path):
    seen = []
    model = _ScriptedModel([_response("c0", "run_tests", {}, 1), _response("c", "submit", {"answer": "x"}, 2)])
    agent = _agent(tmp_path, s1_run_tests(), model,
                   {**_rt_env(tmp_path), "AAS_MAX_OUTPUT_TOKENS": "100", "AAS_CONTEXT_LIMIT": "5000"})
    agent.prompt_token_counter = lambda m, tools, cap: seen.append([t["function"]["name"] for t in tools]) or 10
    go, _ = _run(agent, AgentEnv(run_stdout=PYTEST_OUT))
    asyncio.run(go())
    assert seen == [["terminal", "submit", "run_tests"]] * 2


# ------------------------------------------------------------------ retry against a fake server
class _Server:
    def __init__(self, script):
        self.script = list(script)  # "peg" | "other500" | "400" | "ok"
        self.bodies: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length", "0"))
                outer.bodies.append(json.loads(self.rfile.read(length)))
                kind = outer.script.pop(0)
                if kind == "ok":
                    payload = json.dumps({
                        "choices": [{"message": {"role": "assistant", "content": None, "tool_calls": [{
                            "id": "call-1", "type": "function",
                            "function": {"name": "submit", "arguments": json.dumps({"answer": "done"})}}]}}],
                        "usage": {"prompt_tokens": 20, "completion_tokens": 7},
                    }).encode()
                    self.send_response(200)
                elif kind == "peg":
                    payload = PEG_BODY.encode()
                    self.send_response(500)
                elif kind == "other500":
                    payload = b'{"error":{"code":500,"message":"something else broke"}}'
                    self.send_response(500)
                else:
                    payload = b'{"error":{"code":400,"message":"does not match the expected peg-native format"}}'
                    self.send_response(400)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *args):
                pass

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()

    @property
    def url(self):
        return f"http://127.0.0.1:{self.httpd.server_address[1]}/v1"


def _server_agent(tmp_path, url, retry_max):
    agent = HarborStrategyAgent(logs_dir=tmp_path / "agent-logs", model_name="fake")
    agent.extra_env = {
        "AAS_STRATEGY_PATH": str(_write_strategy(tmp_path / "strategy.json", s0())), "AAS_MODEL_BASE_URL": url,
        "AAS_RUN_ID": "r", "AAS_PROVENANCE_TAG": "t", "AAS_SEED_ROOT": "7", "AAS_MAX_OUTPUT_TOKENS": "500",
        "AAS_PROVIDER_RETRY_MAX": str(retry_max), "AAS_MODEL_TIMEOUT_S": "20",
    }
    return agent


def test_wording_check_is_an_exact_substring_on_http_500_only():
    assert is_peg_native_format_500(ProviderError(f"http://x/chat/completions returned HTTP 500: {PEG_BODY}"))
    assert not is_peg_native_format_500(ProviderError("http://x returned HTTP 400: " + PEG_NATIVE_FORMAT_MESSAGE))
    assert not is_peg_native_format_500(ProviderError("http://x returned HTTP 500: peg-native format"))
    assert not is_peg_native_format_500(ProviderError("http://x returned HTTP 500: Does Not Match The Expected Peg-Native Format"))
    assert not is_peg_native_format_500(RuntimeError(f"HTTP 500 {PEG_NATIVE_FORMAT_MESSAGE}"))


def test_retry_resends_same_messages_with_new_seeds_and_succeeds(tmp_path):
    with _Server(["peg", "peg", "ok"]) as server:
        agent = _server_agent(tmp_path, server.url, 2)
        go, context = _run(agent, AgentEnv())
        asyncio.run(go())
    assert len(server.bodies) == 3
    assert server.bodies[0]["messages"] == server.bodies[1]["messages"] == server.bodies[2]["messages"]
    seeds = [b["seed"] for b in server.bodies]
    assert len(set(seeds)) == 3  # a retry is a new sample, not a replay
    assert [b["max_tokens"] for b in server.bodies] == [500, 500, 500]
    rows = _rows(tmp_path)
    assert [r["action"] for r in rows] == ["model_retry", "model_retry", "check:run_visible_tests", "submit"]
    assert [r["provider_retry"] for r in rows[:2]] == [{"attempt": 1, "max": 2}, {"attempt": 2, "max": 2}]
    assert rows[0]["observation"] == "provider_retry:peg_native_format_500"  # no error body in the row
    assert "peg-native" not in json.dumps(rows[0]["observation"]).replace("peg_native", "")
    # tokens: only the answered request is charged (failed attempts return no usage); step not consumed by retries
    assert context.n_output_tokens == 7 and agent._tokens == 7
    assert rows[-1]["step"] == 1 and rows[2]["step"] == 0  # the two retries consumed no step
    assert context.metadata["aas_provider_retries"] == 2 and context.metadata["aas_provider_retry_max"] == 2
    assert context.metadata["aas_outcome"] == "submitted"


def test_retries_exhausted_ends_as_provider_error_row(tmp_path):
    with _Server(["peg", "peg", "peg"]) as server:
        agent = _server_agent(tmp_path, server.url, 2)
        go, context = _run(agent, AgentEnv())
        with pytest.raises(ProviderError):
            asyncio.run(go())
    assert len(server.bodies) == 3
    rows = _rows(tmp_path)
    assert [r["action"] for r in rows] == ["model_retry", "model_retry", "model_error"]
    assert rows[-1]["provider_retries"] == 2 and "HTTP 500" in rows[-1]["observation"]
    assert context.metadata["aas_outcome"] == "error:ProviderError"


def test_other_errors_and_unset_k_are_not_retried(tmp_path):
    for script, k in ((["other500", "ok"], 2), (["400", "ok"], 2), (["peg", "ok"], 0)):
        sub = tmp_path / f"{script[0]}-{k}"
        sub.mkdir()
        with _Server(script) as server:
            agent = _server_agent(sub, server.url, k)
            go, _ = _run(agent, AgentEnv())
            with pytest.raises(ProviderError):
                asyncio.run(go())
        assert len(server.bodies) == 1


def test_exhausted_peg_error_is_still_unscored_provider_in_the_runner():
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[1] / "docs" / "cluster" / "aider-pilot" / "06_run_pilot.py"
    spec = importlib.util.spec_from_file_location("aas_run_pilot_06_pilot2", path)
    module = importlib.util.module_from_spec(spec)
    sys.modules["aas_run_pilot_06_pilot2"] = module
    spec.loader.exec_module(module)
    msg = f"http://x/v1/chat/completions returned HTTP 500: {PEG_BODY}"
    assert module._error_category(500, msg) is None  # not the model-side parse category: stays PROVIDER


def test_scripted_probe_agent_runs_the_real_tool_path_in_s1_only(tmp_path):
    from environments.run_tests_probe_agent import RunTestsProbeAgent

    for name, strategy, calls in (("s1", s1_run_tests(), 2), ("s0", s0(), 0)):
        sub = tmp_path / name
        sub.mkdir()
        agent = RunTestsProbeAgent(logs_dir=sub / "agent-logs", model_name="probe")
        agent.extra_env = {"AAS_STRATEGY_PATH": str(_write_strategy(sub / "strategy.json", strategy)),
                           "AAS_RUN_ID": "r", "AAS_PROVENANCE_TAG": "t", **(_rt_env(sub) if name == "s1" else {})}
        env = AgentEnv(run_stdout=PYTEST_OUT)
        go, context = _run(agent, env)
        asyncio.run(go())
        meta = context.metadata
        assert meta["aas_outcome"] == "submitted" and meta["aas_pre_verifier_kill"]["status"] == "killed_clean"
        assert (meta["aas_run_tests"] or {"calls": 0})["calls"] == calls
        assert agent.name() == "aas-run-tests-probe"


# ------------------------------------------------------------------ enforced submit gate (S1 only)
NO_SUMMARY_OUT = "collected 0 items\n\naas_rt_status=ran\naas_rt_rc=2\n"  # tests ran but no pytest summary line


def _gate_run(tmp_path, responses, env, *, strategy=None, env_extra=None, **strategy_kw):
    model = _ScriptedModel(responses)
    agent = _agent(tmp_path, strategy or s1_run_tests(), model, {**_rt_env(tmp_path), **(env_extra or {})},
                   **strategy_kw)
    go, context = _run(agent, env)
    asyncio.run(go())
    return model, context.metadata


def _sub(i):
    return _response(f"s{i}", "submit", {"answer": "x"}, i)


def _rt(i):
    return _response(f"r{i}", "run_tests", {}, i)


def test_gate_refuses_an_immediate_submit_then_accepts_after_a_successful_run(tmp_path):
    model, meta = _gate_run(tmp_path, [_sub(1), _rt(2), _sub(3)], AgentEnv(run_stdout=PYTEST_OUT), max_steps=20)
    refusal = model.requests[1][-1]
    assert refusal["role"] == "tool" and refusal["content"].startswith("exit=126\n") and "run_tests" in refusal["content"]
    assert SECRET_TEST_TEXT not in refusal["content"]  # tells the model what to do, reveals no test content
    rows = _rows(tmp_path)
    assert [r["action"] for r in rows] == ["submit_refused", "run_tests", "check:run_visible_tests", "submit"]
    assert [r["step"] for r in rows] == [0, 1, 2, 3]  # the refusal and the forced call each cost a step
    assert meta["aas_submit_refusals"] == 1
    assert meta["aas_submit_gate"] == {"enabled": True, "refusals": 1, "exit": "satisfied",
                                       "run_tests_successes_at_submit": 1, "max_refusals": 3}
    assert meta["aas_run_tests"]["successes"] == 1 and meta["aas_outcome"] == "submitted"


def test_gate_not_triggered_when_the_model_tests_voluntarily_first(tmp_path):
    _, meta = _gate_run(tmp_path, [_rt(1), _sub(2)], AgentEnv(run_stdout=PYTEST_OUT), max_steps=20)
    assert meta["aas_submit_refusals"] == 0 and meta["aas_submit_gate"]["exit"] == "satisfied"


def test_a_failing_test_result_counts_as_a_successful_run(tmp_path):
    # PYTEST_OUT is "1 failed, 5 passed": pass or fail alike satisfies the gate
    _, meta = _gate_run(tmp_path, [_rt(1), _sub(2)], AgentEnv(run_stdout=PYTEST_OUT), max_steps=20)
    assert meta["aas_run_tests"]["successes"] == 1 and meta["aas_run_tests"]["last"]["failed"] == 1


def test_gate_exit_cap_reached_without_a_successful_run(tmp_path):
    # two calls (the cap) return no pytest summary: no success, no calls left, so the submit is allowed
    model, meta = _gate_run(tmp_path, [_rt(1), _rt(2), _sub(3)], AgentEnv(run_stdout=NO_SUMMARY_OUT),
                            env_extra={"AAS_RUN_TESTS_MAX_CALLS": "2"}, max_steps=20)
    assert meta["aas_run_tests"]["successes"] == 0 and meta["aas_submit_refusals"] == 0
    assert meta["aas_submit_gate"]["exit"] == "cap_reached" and meta["aas_submit_gate"]["run_tests_successes_at_submit"] == 0


def test_gate_exit_wall_low(tmp_path):
    from environments.run_tests_tool import MIN_REMAINING_WALL_S

    _, meta = _gate_run(tmp_path, [_sub(1)], AgentEnv(run_stdout=PYTEST_OUT), max_steps=20,
                        max_wall_s=MIN_REMAINING_WALL_S - 1)
    assert meta["aas_submit_gate"]["exit"] == "wall_low" and meta["aas_submit_refusals"] == 0


def test_gate_exit_tool_unavailable(tmp_path):
    _, meta = _gate_run(tmp_path, [_rt(1), _sub(2)], AgentEnv(run_stdout=PYTEST_OUT, upload=False), max_steps=20)
    assert meta["aas_run_tests"]["unavailable"] == 1 and meta["aas_submit_gate"]["exit"] == "tool_unavailable"
    assert meta["aas_submit_refusals"] == 0


def test_gate_exit_refusal_limit_after_three_refusals(tmp_path):
    model, meta = _gate_run(tmp_path, [_sub(1), _sub(2), _sub(3), _sub(4)], AgentEnv(run_stdout=PYTEST_OUT),
                            max_steps=20)
    assert meta["aas_submit_refusals"] == 3 and meta["aas_submit_gate"]["exit"] == "refusal_limit"
    assert meta["aas_submit_gate"]["run_tests_successes_at_submit"] == 0 and meta["aas_outcome"] == "submitted"
    assert [r["action"] for r in _rows(tmp_path)].count("submit_refused") == 3


def test_gate_exit_steps_low_so_the_gate_cannot_waste_the_last_steps(tmp_path):
    _, meta = _gate_run(tmp_path, [_sub(1)], AgentEnv(run_stdout=PYTEST_OUT), max_steps=3)
    assert meta["aas_submit_gate"]["exit"] == "steps_low" and meta["aas_submit_refusals"] == 0


def test_s0_is_unaffected_by_the_gate(tmp_path):
    model, meta = _gate_run(tmp_path, [_sub(1)], AgentEnv(run_stdout=PYTEST_OUT), strategy=s0(),
                            env_extra={}, max_steps=20)
    assert meta["aas_outcome"] == "submitted" and meta["aas_submit_refusals"] == 0
    assert meta["aas_submit_gate"] == {"enabled": False, "refusals": 0, "exit": None,
                                       "run_tests_successes_at_submit": None, "max_refusals": 3}
    assert "submit_refused" not in [r["action"] for r in _rows(tmp_path)]
    assert [t["function"]["name"] for t in model.tools] == ["terminal", "submit"]


def test_gate_metadata_through_the_real_classifier_and_row(tmp_path):
    import importlib.util
    import sys

    path = Path(__file__).resolve().parents[1] / "docs" / "cluster" / "aider-pilot" / "06_run_pilot.py"
    spec = importlib.util.spec_from_file_location("aas_run_pilot_06_gate", path)
    run = importlib.util.module_from_spec(spec)
    sys.modules["aas_run_pilot_06_gate"] = run
    spec.loader.exec_module(run)
    from tests.test_aider_pilot_runner import make_job

    cases = {"forced": [_sub(1), _rt(2), _sub(3)], "voluntary": [_rt(1), _sub(2)]}
    rows = {}
    for name, responses in cases.items():
        sub = tmp_path / name
        sub.mkdir()
        _, meta = _gate_run(sub, list(responses), AgentEnv(run_stdout=PYTEST_OUT), max_steps=20)
        jobs = sub / "jobs"
        make_job(jobs, steps=[{"action": "submit", "seed": 1}], reward=1.0)
        result = next(jobs.glob("*/*/result.json"))
        data = json.loads(result.read_text())
        data["agent_result"]["metadata"].update({k: meta[k] for k in ("aas_run_tests", "aas_submit_gate",
                                                                      "aas_submit_refusals")})
        result.write_text(json.dumps(data))
        ev = {**run.extract_evidence(jobs, 0), "arm": "S1"}
        verdict = run.classify(ev)
        assert verdict["class"] == "PASS", verdict
        rows[name] = run.sanitized_row("t-b", 0, ev, verdict, trials=1, attempt_index=0, measured_wall_s=1.0)
    assert rows["forced"]["run_tests_use"] == "forced" and rows["forced"]["submit_refusals"] == 1
    assert rows["voluntary"]["run_tests_use"] == "voluntary" and rows["voluntary"]["submit_refusals"] == 0
    assert rows["forced"]["submit_gate"]["exit"] == "satisfied" and rows["forced"]["run_tests_successes"] == 1
    # no successful run and 3 refusals: tool use is "none", still scored by the verifier
    assert run.run_tests_use({"successes": 0}, {"enabled": True, "refusals": 3}) == "none"
    assert run.run_tests_use(None, {"enabled": False}) is None
