"""Offline tests: optional output cap, pre-request window guard, nudge count."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest

from environments import harbor_agent
from environments.harbor_agent import HarborAgentConfigurationError, HarborContextGuardStop
from tests.test_harbor_adapter import (
    _configured_agent,
    _response,
    _ScriptedModel,
    _ToyEnvironment,
)

SECRET_INSTRUCTION = "UNIQUE-INSTRUCTION-TEXT-9f3a"


def _text_response(seed: int) -> SimpleNamespace:
    r = _response("x", "submit", {"answer": "a"}, seed)
    r.tool_calls = ()
    r.content = "plain prose"
    return r


def _run(agent, model_env=None, instruction=SECRET_INSTRUCTION):
    environment = model_env or _ToyEnvironment()
    context = SimpleNamespace(n_input_tokens=0, n_cache_tokens=0, n_output_tokens=0, metadata={})

    async def go():
        await agent.setup(environment)
        await agent.run(instruction, environment, context)

    return go, context


def _submit_flow(tmp_path, monkeypatch, env: dict[str, str], responses=None):
    model = _ScriptedModel(
        responses
        or [
            _response("c1", "terminal", {"command": "printf smoke"}, 1),
            _response("c2", "submit", {"answer": "done"}, 2),
        ]
    )
    agent = _configured_agent(tmp_path, monkeypatch, model)
    agent.extra_env.update(env)
    return agent, model


def test_cap_applied_as_min_of_cap_and_remaining_budget(tmp_path, monkeypatch):
    agent, model = _submit_flow(tmp_path, monkeypatch, {"AAS_MAX_OUTPUT_TOKENS": "600"})
    go, _ = _run(agent)
    asyncio.run(go())
    # budget is 1000; first request min(600, 1000), second min(600, 1000 - 4)
    assert model.output_limits == [600, 600]


def test_cap_limited_by_remaining_budget(tmp_path, monkeypatch):
    agent, model = _submit_flow(tmp_path, monkeypatch, {"AAS_MAX_OUTPUT_TOKENS": "998"})
    go, _ = _run(agent)
    asyncio.run(go())
    assert model.output_limits == [998, 996]


def test_cap_absent_keeps_existing_behaviour(tmp_path, monkeypatch):
    agent, model = _submit_flow(tmp_path, monkeypatch, {})
    go, context = _run(agent)
    asyncio.run(go())
    assert model.output_limits == [1000, 996]
    assert context.metadata["aas_output_cap"] is None


@pytest.mark.parametrize("bad", ["0", "-5", "abc", "1.5"])
def test_invalid_cap_is_a_configuration_error(tmp_path, monkeypatch, bad):
    agent, _ = _submit_flow(tmp_path, monkeypatch, {"AAS_MAX_OUTPUT_TOKENS": bad})
    go, _ = _run(agent)
    with pytest.raises(HarborAgentConfigurationError):
        asyncio.run(go())


def test_guard_requires_cap(tmp_path, monkeypatch):
    agent, _ = _submit_flow(tmp_path, monkeypatch, {"AAS_CONTEXT_LIMIT": "32768"})
    go, _ = _run(agent)
    with pytest.raises(HarborAgentConfigurationError):
        asyncio.run(go())


def test_guard_does_not_fire_and_records_nothing_extra(tmp_path, monkeypatch):
    calls = []

    def counter(messages, tools, cap):
        calls.append(cap)
        return 1000

    agent, model = _submit_flow(
        tmp_path, monkeypatch, {"AAS_MAX_OUTPUT_TOKENS": "100", "AAS_CONTEXT_LIMIT": "5000"}
    )
    agent.prompt_token_counter = counter
    go, context = _run(agent)
    asyncio.run(go())
    assert calls == [100, 100]
    assert len(model.requests) == 2
    rows = [json.loads(x) for x in (tmp_path / "agent-logs" / "aas_steps.jsonl").read_text().splitlines()]
    assert "context_guard" not in [r["action"] for r in rows]
    assert context.metadata["aas_outcome"] == "submitted"


def test_guard_boundary_is_inclusive(tmp_path, monkeypatch):
    # prompt + cap + margin == limit must stop (>=)
    agent, model = _submit_flow(
        tmp_path,
        monkeypatch,
        {"AAS_MAX_OUTPUT_TOKENS": "100", "AAS_CONTEXT_LIMIT": "2000", "AAS_CONTEXT_MARGIN": "900"},
    )
    agent.prompt_token_counter = lambda m, t, c: 1000  # 1000 + 100 + 900 == 2000
    go, _ = _run(agent)
    with pytest.raises(HarborContextGuardStop):
        asyncio.run(go())
    assert model.requests == []


def test_guard_fires_before_sending_second_request_and_writes_no_raw_content(tmp_path, monkeypatch):
    seen = {"n": 0}

    def counter(messages, tools, cap):
        seen["n"] += 1
        return 100 if seen["n"] == 1 else 31000  # second request would overflow 32768

    agent, model = _submit_flow(
        tmp_path,
        monkeypatch,
        {"AAS_MAX_OUTPUT_TOKENS": "1024", "AAS_CONTEXT_LIMIT": "32768"},
        responses=[
            _response("c1", "terminal", {"command": "printf SECRET-COMMAND-77"}, 1),
            _response("never", "submit", {"answer": "done"}, 2),
        ],
    )
    agent.prompt_token_counter = counter
    go, context = _run(agent)
    with pytest.raises(HarborContextGuardStop) as info:
        asyncio.run(go())
    assert len(model.requests) == 1  # the guarded request was never sent
    assert info.value.prompt_tokens == 31000 and info.value.output_cap == 996
    assert context.metadata["aas_outcome"] == "context_guard"

    raw = (tmp_path / "agent-logs" / "aas_steps.jsonl").read_text()
    rows = [json.loads(x) for x in raw.splitlines()]
    guard = rows[-1]
    assert guard["action"] == "context_guard"
    assert guard["action_args"] == {
        "prompt_tokens": 31000,
        "output_cap": 996,
        "margin_tokens": 1024,
        "context_limit": 32768,
    }
    assert guard["reasoning"] is None and guard["observation"] == "context_guard"
    assert SECRET_INSTRUCTION not in json.dumps(guard)
    # the guard row itself carries no content from the conversation
    assert "SECRET-COMMAND-77" not in json.dumps(guard)


def test_async_counter_supported(tmp_path, monkeypatch):
    async def counter(messages, tools, cap):
        return 50

    agent, _ = _submit_flow(
        tmp_path, monkeypatch, {"AAS_MAX_OUTPUT_TOKENS": "100", "AAS_CONTEXT_LIMIT": "5000"}
    )
    agent.prompt_token_counter = counter
    go, context = _run(agent)
    asyncio.run(go())
    assert context.metadata["aas_outcome"] == "submitted"


def test_default_counter_unavailable_fails_closed(tmp_path, monkeypatch):
    def unavailable(*args, **kwargs):
        raise harbor_agent.HarborContextGuardUnavailable("x")

    monkeypatch.setattr(harbor_agent, "count_prompt_tokens_via_server", unavailable)
    agent, model = _submit_flow(
        tmp_path, monkeypatch, {"AAS_MAX_OUTPUT_TOKENS": "100", "AAS_CONTEXT_LIMIT": "5000"}
    )
    go, _ = _run(agent)
    with pytest.raises(harbor_agent.HarborContextGuardUnavailable):
        asyncio.run(go())
    assert model.requests == []


def test_server_counter_strips_v1_and_falls_back_to_template(monkeypatch):
    calls = []

    def fake_post(url, payload, timeout_s=30.0):
        calls.append(url)
        if url.endswith("/chat/completions/input_tokens"):
            return 404, None
        if url.endswith("/apply-template"):
            return 200, {"prompt": "abc"}
        return 200, {"tokens": [1, 2, 3, 4]}

    monkeypatch.setattr(harbor_agent, "_post_json", fake_post)
    n = harbor_agent.count_prompt_tokens_via_server("http://127.0.0.1:1/", "m", [], [], 10)
    assert n == 4
    assert calls[0] == "http://127.0.0.1:1/chat/completions/input_tokens"


def test_nudge_count_exposed(tmp_path, monkeypatch):
    agent, model = _submit_flow(
        tmp_path,
        monkeypatch,
        {},
        responses=[
            _text_response(1),
            _text_response(2),
            _response("c", "submit", {"answer": "done"}, 3),
        ],
    )
    go, context = _run(agent)
    asyncio.run(go())
    assert agent.nudge_count == 2
    assert context.metadata["aas_nudge_count"] == 2
    # nudge behaviour unchanged: fixed user message after each no-tool reply
    nudges = [m for m in model.requests[-1] if m.get("content") == "Protocol error: return a terminal or submit tool call."]
    assert len(nudges) == 2


def test_nudge_count_zero_when_none(tmp_path, monkeypatch):
    agent, _ = _submit_flow(tmp_path, monkeypatch, {})
    go, context = _run(agent)
    asyncio.run(go())
    assert agent.nudge_count == 0 and context.metadata["aas_nudge_count"] == 0
