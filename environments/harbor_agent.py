"""Harbor v0.23 adapter for the project's typed strategy and async model client.

The agent sees only the task instruction and its execution environment. It never
receives the verifier result; reward is joined from Harbor's persisted trial
result by :mod:`evaluation.harbor_results` after Harbor completes grading.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import ipaddress
import json
import logging
import os
import re
import time
import urllib.error
import urllib.request
from collections.abc import Awaitable, Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from harbor.agents.base import BaseAgent
except ImportError:  # Keep project modules importable without the optional Harbor package.
    class BaseAgent:  # type: ignore[no-redef]
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            self.logs_dir = Path(kwargs.get("logs_dir", "."))
            self.model_name = kwargs.get("model_name")
            self.context_id = None
            self.extra_env = {}

        @staticmethod
        def name() -> str:
            return "adaptive-agent-strategies"

        def version(self) -> str:
            return "0.1.0"

from environments.container_process_kill import kill_container_processes, summarize_kill
from environments.verifier_dir_purge import purge_for_logs_dir, summarize_purge, write_json_record_safely
from environments.run_tests_tool import TOOL_NAME as RUN_TESTS_TOOL_NAME
from environments.run_tests_tool import RunTestsConfig, RunTestsTool
from llm.async_openai_compatible import AsyncChatResponse, AsyncOpenAICompatibleModel
from llm.openai_compatible import ProviderError
from strategy_schema.model import Check, Probe, Strategy

_TOOLS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "terminal",
            "description": "Run one shell command in the task environment.",
            "parameters": {
                "type": "object",
                "properties": {"command": {"type": "string"}},
                "required": ["command"],
                "additionalProperties": False,
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "submit",
            "description": "Finish the task when the requested work is complete.",
            "parameters": {
                "type": "object",
                "properties": {"answer": {"type": "string"}},
                "required": ["answer"],
                "additionalProperties": False,
            },
        },
    },
]
# Observed in pilot 1 (4 of 15 runs): llama.cpp's chat-output parser answered HTTP 500 with this message after a short
# generation. The wording is an EXACT substring check on the error text; any other 500 is not retried.
PEG_NATIVE_FORMAT_MESSAGE = "does not match the expected peg-native format"
_HTTP_STATUS_IN_ERROR = re.compile(r"returned HTTP ([0-9]{3})")


def is_peg_native_format_500(exc: BaseException) -> bool:
    """True for the ProviderError of an HTTP 500 whose body contains the exact peg-native wording."""
    if not isinstance(exc, ProviderError):
        return False
    text = str(exc)
    match = _HTTP_STATUS_IN_ERROR.search(text)
    return bool(match and match.group(1) == "500" and PEG_NATIVE_FORMAT_MESSAGE in text)


def run_tests_tool_definition(config: RunTestsConfig) -> dict[str, Any]:
    """The S1 tool schema; the frozen numbers are in the description so the model can plan with them."""
    return {
        "type": "function",
        "function": {
            "name": RUN_TESTS_TOOL_NAME,
            "description": (
                "Run the task's checking tests against your current solution (call it at least once before submit). "
                "Returns exit code and only the last "
                f"{config.tail_chars} characters of the test output. At most {config.max_calls} calls per task; "
                f"each call uses one step, counts against your time and has a {config.timeout_s} s time limit."
            ),
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    }


_HIDDEN_PATH_MARKERS = ("tests/", "tests\\", "solution/", "solution\\", "/logs/verifier", "reward.txt")
_PATH_TOKEN = re.compile(r"(?:^|[\s./])(?:tests|solution)(?:$|[\s/\\.])", re.IGNORECASE)
_URL_TOKEN = re.compile(r"(?:\b[a-z][a-z0-9+.-]*://|(?<![\w@])www\.)\S+", re.IGNORECASE)
_IPV4_TOKEN = re.compile(r"(?<![\w.])(?:\d{1,3}\.){3}\d{1,3}(?![\w.])")
_IPV6_TOKEN = re.compile(r"(?<![\w:])(?:[0-9a-f]{0,4}:){2,}[0-9a-f:.%]{0,}(?![\w:])", re.IGNORECASE)
_NAMESPACE_TOKEN = re.compile(r"(?<![\w.-])(?:unshare|nsenter)(?![\w.-])", re.IGNORECASE)
_MOUNT_TOKEN = re.compile(r"(?<![\w.-])mount(?![\w.-])", re.IGNORECASE)
_LOGGER = logging.getLogger(__name__)


def command_tripwire_flags(command: str) -> list[str]:
    """Return monitoring flags for network and namespace-sensitive shell text.

    This text scan is a monitoring signal, not a security boundary. It cannot
    establish network isolation or detect every obfuscated/system-call path.
    """
    flags: list[str] = []
    if _URL_TOKEN.search(command):
        flags.append("url")
    if any(_is_valid_ip(token) for token in _IPV4_TOKEN.findall(command)):
        flags.append("ipv4_address")
    if any(_is_valid_ip(token) for token in _IPV6_TOKEN.findall(command)):
        flags.append("ipv6_address")
    if _NAMESPACE_TOKEN.search(command):
        flags.append("namespace_tool")
    if _MOUNT_TOKEN.search(command):
        flags.append("mount_tool")
    return flags


def _log_tripwire(action: str, command: str | None, flags: list[str]) -> None:
    if flags and command:
        digest = hashlib.sha256(command.encode("utf-8")).hexdigest()[:12]
        _LOGGER.warning(
            "Harbor command tripwire matched action=%s flags=%s command_sha256=%s",
            action,
            ",".join(flags),
            digest,
        )


def _is_valid_ip(token: str) -> bool:
    try:
        ipaddress.ip_address(token.split("%", maxsplit=1)[0])
    except ValueError:
        return False
    return True


class HarborAgentConfigurationError(ValueError):
    """The Harbor agent is missing a required, non-secret configuration value."""


class HarborAgentProtocolError(RuntimeError):
    """The model produced an unusable tool call or no action."""


SYSTEM_PROMPT_SUFFIX = (
    "\n\nUse the terminal tool for task work. Never inspect hidden tests, verifier files, "
    "or reward data. "
    "Call submit only when finished."
)


def render_system_prompt(strategy: Strategy) -> str:
    """Exact system prompt sent to the model (hashed by the pilot runner)."""
    return strategy.render() + SYSTEM_PROMPT_SUFFIX


class HarborPreVerifierKillError(RuntimeError):
    """The in-container process kill before the verifier failed or left processes running (fail closed)."""


class HarborVerifierPurgeError(RuntimeError):
    """The host-side verifier directory could not be purged after the agent finished (fail closed)."""


class HarborContextGuardStop(RuntimeError):
    """Pre-request window guard fired; no request was sent for the step that triggered it.

    Machine-readable outcome: the exception class name ``HarborContextGuardStop``
    (Harbor persists it as ``exception_type``), a step-log row with action
    ``context_guard`` and ``context.metadata['aas_outcome'] == 'context_guard'``.
    A runner maps it to ``UNSCORED_CONTEXT``.
    """

    def __init__(self, prompt_tokens: int, output_cap: int, margin: int, context_limit: int):
        super().__init__(
            f"context guard: prompt={prompt_tokens} cap={output_cap} margin={margin} limit={context_limit}"
        )
        self.prompt_tokens = prompt_tokens
        self.output_cap = output_cap
        self.margin = margin
        self.context_limit = context_limit


SUBMIT_GATE_MAX_REFUSALS = 3
SUBMIT_GATE_MIN_STEPS_LEFT = 4  # below this many remaining steps a refusal would only waste the budget
SUBMIT_REFUSAL_TEXT = (
    "Submit refused: this strategy requires you to call the run_tests tool at least once on your current solution "
    "before submitting. Call run_tests now, then submit again."
)


class HarborRunTestsCleanupError(RuntimeError):
    """The run_tests scratch dir was not deleted or a copy of a test file was found afterwards (fail closed)."""


class HarborContextGuardUnavailable(RuntimeError):
    """The guard is enabled but prompt tokens could not be counted (fail closed)."""


PromptTokenCounter = Callable[
    [Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]], int], "int | Awaitable[int]"
]


def _post_json(url: str, payload: Mapping[str, Any], timeout_s: float = 30.0) -> tuple[int, Any]:
    request = urllib.request.Request(
        url,
        data=json.dumps(payload, separators=(",", ":")).encode("utf-8"),
        headers={"Content-Type": "application/json"},
        method="POST",
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout_s) as response:
            return response.status, json.loads(response.read())
    except urllib.error.HTTPError as exc:
        exc.close()
        return exc.code, None
    except Exception:
        return 0, None


# Which token-count route answered, counted per process (one ``harbor run`` = one process = one trial here).
# Counts only; published in ``context.metadata['aas_token_count_routes']``.
TOKEN_COUNT_ROUTES: dict[str, int] = {"input_tokens": 0, "apply_template_tokenize": 0}


def count_prompt_tokens_via_server(
    server_root: str,
    model: str,
    messages: Sequence[Mapping[str, Any]],
    tools: Sequence[Mapping[str, Any]],
    max_output_tokens: int,
) -> int:
    """llama.cpp prompt token count: /chat/completions/input_tokens, else /apply-template + /tokenize.

    Raises HarborContextGuardUnavailable if neither route works (the guard fails closed).
    """
    root = server_root.rstrip("/")
    body = {
        "model": model,
        "messages": [dict(m) for m in messages],
        "tools": [dict(t) for t in tools],
        "max_tokens": max_output_tokens,
    }
    status, value = _post_json(root + "/chat/completions/input_tokens", body)
    if status == 200 and isinstance(value, dict) and isinstance(value.get("input_tokens"), int):
        TOKEN_COUNT_ROUTES["input_tokens"] += 1
        return value["input_tokens"]
    status, rendered = _post_json(
        root + "/apply-template", {"messages": [dict(m) for m in messages], "tools": [dict(t) for t in tools]}
    )
    if status != 200 or not isinstance(rendered, dict) or not isinstance(rendered.get("prompt"), str):
        raise HarborContextGuardUnavailable("prompt token count unavailable")
    status, tokenized = _post_json(
        root + "/tokenize", {"content": rendered["prompt"], "add_special": False, "parse_special": True}
    )
    tokens = tokenized.get("tokens") if isinstance(tokenized, dict) else None
    if status != 200 or not isinstance(tokens, list):
        raise HarborContextGuardUnavailable("prompt token count unavailable")
    TOKEN_COUNT_ROUTES["apply_template_tokenize"] += 1
    return len(tokens)


def _json_object(arguments: str, *, call_id: str) -> dict[str, Any]:
    try:
        value = json.loads(arguments)
    except json.JSONDecodeError as exc:
        raise HarborAgentProtocolError(f"tool call {call_id!r} has invalid JSON arguments") from exc
    if not isinstance(value, dict):
        raise HarborAgentProtocolError(f"tool call {call_id!r} arguments must be a JSON object")
    return value


def _seed_for_trial(seed_root: int, trial_id: str) -> int:
    """Derive a stable trial seed while avoiding Python's process-randomized hash."""
    digest = hashlib.sha256(f"{seed_root}:{trial_id}".encode()).digest()
    return int.from_bytes(digest[:4], "big")


class HarborStrategyAgent(BaseAgent):
    """Async Harbor agent that executes strategy-directed terminal actions."""

    @staticmethod
    def name() -> str:
        return "adaptive-agent-strategies"

    def version(self) -> str:
        return "0.1.0"

    def _setting(self, key: str, default: str | None = None) -> str | None:
        configured = getattr(self, "extra_env", {}) or {}
        return configured.get(key, os.environ.get(key, default))

    @staticmethod
    def _references_hidden_path(command: str) -> bool:
        normalized = command.casefold()
        return any(marker in normalized for marker in _HIDDEN_PATH_MARKERS) or bool(_PATH_TOKEN.search(command))

    def _optional_positive_int(self, key: str, default: int | None = None) -> int | None:
        raw = self._setting(key)
        if raw is None or str(raw).strip() == "":
            return default
        try:
            value = int(str(raw).strip())
        except ValueError as exc:
            raise HarborAgentConfigurationError(f"{key} must be an integer") from exc
        if value < 1:
            raise HarborAgentConfigurationError(f"{key} must be a positive integer")
        return value

    def _optional_nonneg_int(self, key: str, default: int = 0) -> int:
        raw = self._setting(key)
        if raw is None or str(raw).strip() == "":
            return default
        try:
            value = int(str(raw).strip())
        except ValueError as exc:
            raise HarborAgentConfigurationError(f"{key} must be an integer") from exc
        if value < 0:
            raise HarborAgentConfigurationError(f"{key} must be non-negative")
        return value

    def _run_tests_config(self, strategy: Strategy) -> RunTestsConfig | None:
        """Only a strategy that lists Check.RUN_TESTS_TOOL gets the tool; then every setting is required (no defaults)."""
        if Check.RUN_TESTS_TOOL not in strategy.verification.checks:
            return None
        source = self._setting("AAS_RUN_TESTS_SOURCE")
        if not source or not str(source).strip():
            raise HarborAgentConfigurationError("AAS_RUN_TESTS_SOURCE is required by a strategy with run_tests_tool")
        values = {}
        for key in ("AAS_RUN_TESTS_MAX_CALLS", "AAS_RUN_TESTS_TAIL_CHARS", "AAS_RUN_TESTS_TIMEOUT_S"):
            value = self._optional_positive_int(key)
            if value is None:
                raise HarborAgentConfigurationError(f"{key} is required by a strategy with run_tests_tool")
            values[key] = value
        return RunTestsConfig(
            source_dir=Path(str(source)).expanduser(),
            max_calls=values["AAS_RUN_TESTS_MAX_CALLS"],
            tail_chars=values["AAS_RUN_TESTS_TAIL_CHARS"],
            timeout_s=values["AAS_RUN_TESTS_TIMEOUT_S"],
        )

    @property
    def nudge_count(self) -> int:
        """Number of "Protocol error" nudges sent in this episode."""
        return getattr(self, "_nudge_count", 0)

    def _command_timeout(self, strategy: Strategy) -> int:
        remaining = strategy.budget.max_wall_s - (time.monotonic() - self._started)
        if remaining <= 0:
            raise TimeoutError("strategy wall-clock budget exhausted")
        return max(1, min(strategy.tool_policy.command_timeout_s, int(remaining)))

    def _load_strategy(self) -> Strategy:
        path_value = self._setting("AAS_STRATEGY_PATH")
        if not path_value:
            raise HarborAgentConfigurationError("AAS_STRATEGY_PATH must point to a strategy JSON file")
        path = Path(path_value).expanduser()
        try:
            return Strategy.from_json(path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise HarborAgentConfigurationError(f"could not read strategy file {path}") from exc

    def _new_model(self, trial_id: str) -> AsyncOpenAICompatibleModel:
        base_url = self._setting("AAS_MODEL_BASE_URL")
        model = self.model_name or self._setting("AAS_MODEL")
        if not base_url or not model:
            raise HarborAgentConfigurationError("Harbor requires AAS_MODEL_BASE_URL and a model name")
        seed_raw = self._setting("AAS_SEED_ROOT", "20261015")
        try:
            seed_root = int(seed_raw or "20261015")
        except ValueError as exc:
            raise HarborAgentConfigurationError("AAS_SEED_ROOT must be an integer") from exc
        timeout_raw = self._setting("AAS_MODEL_TIMEOUT_S", "7200")
        try:
            timeout_s = float(timeout_raw or "7200")
        except ValueError as exc:
            raise HarborAgentConfigurationError("AAS_MODEL_TIMEOUT_S must be numeric") from exc
        if timeout_s <= 0:
            raise HarborAgentConfigurationError("AAS_MODEL_TIMEOUT_S must be positive")
        attempt_raw = self._setting("AAS_ATTEMPT_INDEX", "0")
        try:
            attempt_index = int(attempt_raw or "0")
        except ValueError as exc:
            raise HarborAgentConfigurationError("AAS_ATTEMPT_INDEX must be an integer") from exc
        if attempt_index < 0:
            raise HarborAgentConfigurationError("AAS_ATTEMPT_INDEX must be non-negative")
        return AsyncOpenAICompatibleModel(
            base_url=base_url,
            model=model,
            api_key=self._setting("AAS_MODEL_API_KEY"),
            timeout_s=timeout_s,
            seed=_seed_for_trial(seed_root, f"{trial_id}:{attempt_index}"),
        )

    @staticmethod
    def _append_log(path: Path, row: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as output:
            output.write(json.dumps(dict(row), ensure_ascii=False, sort_keys=True) + "\n")
            output.flush()

    @staticmethod
    def _response_message(response: AsyncChatResponse) -> dict[str, Any]:
        message: dict[str, Any] = {"role": "assistant", "content": response.content}
        if response.reasoning is not None:
            message["reasoning_content"] = response.reasoning
        if response.tool_calls:
            message["tool_calls"] = [
                {
                    "id": call.id,
                    "type": "function",
                    "function": {"name": call.name, "arguments": call.arguments},
                }
                for call in response.tool_calls
            ]
        return message

    async def setup(self, environment: Any) -> None:
        """Validate configuration before the first model request."""
        self._strategy = self._load_strategy()
        trial_id = str(getattr(self, "context_id", None) or getattr(environment, "context_id", None) or "")
        if not trial_id:
            raise HarborAgentConfigurationError("Harbor did not provide a trial context_id")
        self._trial_id = trial_id
        self._strategy_hash = hashlib.sha256(self._strategy.to_json().encode()).hexdigest()
        task_id = str(getattr(environment, "environment_name", "unknown-task"))
        self._task_id = task_id
        self._run_id = self._setting("AAS_RUN_ID", "unspecified") or "unspecified"
        self._provenance = self._setting("AAS_PROVENANCE_TAG", "unregistered") or "unregistered"
        self._model = self._new_model(f"{self._run_id}:{task_id}")
        self._step_log = Path(self.logs_dir) / "aas_steps.jsonl"
        self._step_index = 0
        self._tokens = 0
        self._verify_cycles = 0
        self._nudge_count = 0
        self._outcome = "running"
        self._output_cap = self._optional_positive_int("AAS_MAX_OUTPUT_TOKENS")
        self._context_limit = self._optional_positive_int("AAS_CONTEXT_LIMIT")
        self._context_margin = self._optional_positive_int("AAS_CONTEXT_MARGIN", 1024) or 1024
        if self._context_limit is not None and self._output_cap is None:
            raise HarborAgentConfigurationError("AAS_CONTEXT_LIMIT requires AAS_MAX_OUTPUT_TOKENS")
        self._model_name_for_count = self.model_name or self._setting("AAS_MODEL") or ""
        self._provider_retry_max = self._optional_nonneg_int("AAS_PROVIDER_RETRY_MAX", 0)
        self._provider_retries = 0
        rt_config = self._run_tests_config(self._strategy)
        self._run_tests: RunTestsTool | None = RunTestsTool(rt_config) if rt_config is not None else None
        self._tools: list[dict[str, Any]] = (
            list(_TOOLS) if rt_config is None else [*_TOOLS, run_tests_tool_definition(rt_config)]
        )
        self._tools_sha256 = hashlib.sha256(json.dumps(self._tools, sort_keys=True).encode()).hexdigest()
        # Submit gate (only when the strategy has the RUN_TESTS_TOOL check): see _submit_gate.
        self._submit_refusals = 0
        self._gate_exit: str | None = None
        self._gate_successes: int | None = None
        if not hasattr(self, "prompt_token_counter"):
            self.prompt_token_counter: PromptTokenCounter | None = None
        self._started = time.monotonic()

    def _publish_context(self, context: Any) -> None:
        """Expose counts (never content) on the Harbor context metadata."""
        if hasattr(context, "n_input_tokens"):
            context.metadata = {
                **(context.metadata or {}),
                "aas_nudge_count": self._nudge_count,
                "aas_outcome": self._outcome,
                "aas_output_cap": self._output_cap,
                "aas_context_limit": self._context_limit,
                "aas_token_count_routes": dict(TOKEN_COUNT_ROUTES),
                "aas_provider_retry_max": self._provider_retry_max,
                "aas_provider_retries": self._provider_retries,
                "aas_tools_sha256": self._tools_sha256,
                "aas_run_tests": None if self._run_tests is None else self._run_tests.summary(),
                "aas_submit_refusals": self._submit_refusals,
                "aas_submit_gate": {
                    "enabled": self._run_tests is not None, "refusals": self._submit_refusals,
                    "exit": self._gate_exit, "run_tests_successes_at_submit": self._gate_successes,
                    "max_refusals": SUBMIT_GATE_MAX_REFUSALS,
                },
                "aas_verifier_purge": self._purge_summary(),
                "aas_pre_verifier_kill": summarize_kill(getattr(self, "_kill", None)),
            }

    def _purge_summary(self) -> dict[str, Any] | None:
        purge = getattr(self, "_purge", None)
        return None if purge is None else summarize_purge(purge)

    def _purge_verifier_dir(self) -> None:
        """Purge the host-side trial verifier dir (counts and names only) and write ``verifier_purge_record.json`` next to the
        step log for the runner. Never raises; the verdict is applied by ``run`` after the finally block."""
        self._purge = purge_for_logs_dir(self.logs_dir)
        try:
            Path(self.logs_dir).mkdir(parents=True, exist_ok=True)
            # /logs/agent is agent-writable: never follow a planted symlink or block on a planted FIFO.
            write_json_record_safely(Path(self.logs_dir) / "verifier_purge_record.json", self._purge_summary())
        except OSError:
            self._purge = {**self._purge, "status": "failed", "failures": self._purge["failures"] + [
                {"name": "<record>", "error": "OSError"}]}

    async def _count_prompt_tokens(
        self, messages: Sequence[Mapping[str, Any]], max_output_tokens: int
    ) -> int:
        counter = self.prompt_token_counter
        if counter is None:
            root = (self._setting("AAS_MODEL_BASE_URL") or "").rstrip("/")
            if root.endswith("/v1"):
                root = root[: -len("/v1")]
            return await asyncio.to_thread(
                count_prompt_tokens_via_server,
                root,
                self._model_name_for_count,
                messages,
                self._tools,
                max_output_tokens,
            )
        value = counter(messages, self._tools, max_output_tokens)
        if inspect.isawaitable(value):
            value = await value
        return int(value)

    async def run(self, instruction: str, environment: Any, context: Any) -> None:
        try:
            await self._run_loop(instruction, environment, context)
            if self._outcome == "running":
                self._outcome = "limit_reached"
        except Exception as exc:
            if self._outcome == "running":
                self._outcome = f"error:{type(exc).__name__}"
            raise
        finally:
            # Before Harbor's verifier starts: (1) kill every process in the container except PID 1 and the exec's own
            # ancestors (a detached writer would outlive the purge, see container_process_kill.py), then (2) remove
            # anything the agent put into the host-side verifier dir (a planted reward.json would be preferred over the
            # verifier's reward.txt, see verifier_dir_purge.py).
            # AAS_PRE_VERIFIER_CLEANUP=0 exists only for the synthetic diagnostics (05_s0_history_check_v2.py), whose mock
            # environment has no shell and no verifier; the pilot never sets it, and the runner requires both records.
            if self._setting("AAS_PRE_VERIFIER_CLEANUP", "1") != "0":
                try:
                    self._kill = await kill_container_processes(environment)
                except Exception as exc:  # noqa: BLE001 - never mask the original exception; the record fails closed
                    self._kill = {"status": "kill_failed", "killed": 0, "remaining": None, "passes": 0, "exec_rc": [],
                                  "remaining_names": {}, "error": type(exc).__name__}
                self._purge_verifier_dir()
            self._publish_context(context)
        # Reached only without another exception; fail closed (the runner also classifies UNSCORED_PROTOCOL).
        if getattr(self, "_kill", None) is None:
            return
        if self._kill["status"] != "killed_clean":
            self._outcome = "error:HarborPreVerifierKillError"
            self._publish_context(context)
            raise HarborPreVerifierKillError(f"pre-verifier process kill: {self._kill['status']}")
        if self._purge["status"] == "failed":
            self._outcome = "error:HarborVerifierPurgeError"
            self._publish_context(context)
            raise HarborVerifierPurgeError("verifier directory purge failed")

    async def _run_loop(self, instruction: str, environment: Any, context: Any) -> None:
        strategy = self._strategy
        model = self._model
        messages: list[dict[str, Any]] = [
            {
                "role": "system",
                "content": render_system_prompt(strategy),
            },
            {"role": "user", "content": instruction},
        ]
        allowed_tools = {str(tool) for tool in strategy.tool_policy.tools_allowed}
        for probe_result in await self._run_probes(environment, strategy):
            messages.append({"role": "user", "content": probe_result})
        max_steps = strategy.budget.max_steps
        while self._step_index < max_steps:
            elapsed = time.monotonic() - self._started
            if elapsed >= strategy.budget.max_wall_s or self._tokens >= strategy.budget.max_tokens:
                break
            model.timeout_s = min(model.timeout_s, strategy.budget.max_wall_s - elapsed)
            request_cap = strategy.budget.max_tokens - self._tokens
            if self._output_cap is not None:
                request_cap = min(self._output_cap, request_cap)
            if self._context_limit is not None:
                prompt_count = await self._count_prompt_tokens(messages, request_cap)
                if prompt_count + request_cap + self._context_margin >= self._context_limit:
                    self._outcome = "context_guard"
                    # Counts only: no messages, commands, reasoning or arguments.
                    self._write_step(
                        None,
                        "context_guard",
                        None,
                        "context_guard",
                        None,
                        {
                            "prompt_tokens": prompt_count,
                            "output_cap": request_cap,
                            "margin_tokens": self._context_margin,
                            "context_limit": self._context_limit,
                        },
                    )
                    raise HarborContextGuardStop(
                        prompt_count, request_cap, self._context_margin, self._context_limit
                    )
            response = await self._complete_with_retry(model, messages, request_cap, strategy)
            self._tokens += response.output_tokens
            if hasattr(context, "n_input_tokens"):
                context.n_input_tokens = (context.n_input_tokens or 0) + response.input_tokens
                context.n_cache_tokens = (context.n_cache_tokens or 0) + response.cached_tokens
                context.n_output_tokens = (context.n_output_tokens or 0) + response.output_tokens
                context.metadata = {
                    **(context.metadata or {}),
                    "harbor_trial_id": self._trial_id,
                    "strategy_hash": self._strategy_hash,
                    "provenance_tag": self._provenance,
                }
            messages.append(self._response_message(response))
            if self._tokens > strategy.budget.max_tokens:
                self._write_step(response, "token_limit", None, "Response exceeded the episode token budget.", 126)
                return
            if not response.tool_calls:
                observation = "Protocol error: return a terminal or submit tool call."
                self._write_step(response, "invalid", None, observation, None)
                messages.append({"role": "user", "content": observation})
                self._nudge_count += 1
                self._step_index += 1
                continue
            for call in response.tool_calls:
                args = _json_object(call.arguments, call_id=call.id)
                if call.name == "submit":
                    if not isinstance(args.get("answer"), str):
                        raise HarborAgentProtocolError(f"submit call {call.id!r} requires a string answer")
                    if self._run_tests is not None:
                        allow, reason = self._submit_gate(
                            strategy, max_steps, strategy.budget.max_wall_s - (time.monotonic() - self._started))
                        if not allow:
                            self._submit_refusals += 1
                            self._write_step(response, "submit_refused", call.id, "submit refused: run_tests required", 126,
                                             args, extra={"submit_gate": {"refusals": self._submit_refusals}})
                            messages.append({"role": "tool", "tool_call_id": call.id,
                                             "content": f"exit=126\n{SUBMIT_REFUSAL_TEXT}"})
                            self._step_index += 1
                            if self._step_index >= max_steps:
                                return
                            continue
                        self._gate_exit, self._gate_successes = reason, self._run_tests.successes()
                    check_budget = (
                        len([c for c in strategy.verification.checks if c != Check.RUN_TESTS_TOOL])
                        if strategy.verification.verification_required
                        else 0
                    )
                    if self._step_index + check_budget + 1 > max_steps:
                        self._write_step(
                            response,
                            "step_limit",
                            call.id,
                            "Insufficient steps remain for configured checks and submission.",
                            126,
                            args,
                        )
                        return
                    check_passed, check_detail = True, ""
                    if strategy.verification.verification_required and strategy.verification.checks:
                        check_passed, check_detail = await self._run_own_checks(environment, strategy)
                    if strategy.verification.verification_required and not check_passed:
                        if self._verify_cycles < strategy.verification.max_verify_cycles:
                            self._verify_cycles += 1
                            observation = "Configured own checks failed. Continue fixing the task before submitting.\n"
                            observation += check_detail
                            self._write_step(response, "verify_failed", call.id, observation, 1, args)
                            messages.append(
                                {"role": "tool", "tool_call_id": call.id, "content": f"exit=1\n{observation}"}
                            )
                            self._step_index += 1
                            continue
                    self._write_step(response, "submit", call.id, "submitted", 0, args)
                    self._step_index += 1
                    self._outcome = "submitted"
                    return
                if call.name == RUN_TESTS_TOOL_NAME and self._run_tests is not None:
                    text, rt_code, record = await self._run_tests_call(environment, strategy)
                    counts = {k: record.get(k) for k in ("passed", "failed", "errors", "skipped")}
                    # Counts only in the log; the model got the tail, which is never written to disk by this agent.
                    self._write_step(
                        response, RUN_TESTS_TOOL_NAME, call.id,
                        f"run_tests call={record['call']} outcome={record['outcome']} rc={rt_code} counts={counts}",
                        rt_code, args, extra={"run_tests": record},
                    )
                    messages.append({"role": "tool", "tool_call_id": call.id, "content": f"exit={rt_code}\n{text}"})
                    self._step_index += 1
                    if self._step_index >= max_steps:
                        return
                    continue
                tripwire_flags: list[str] = []  # pilot-1 code left this unbound for a disallowed tool (UnboundLocalError)
                if call.name != "terminal" or "bash" not in allowed_tools:
                    observation, return_code = "Tool is not allowed by the strategy.", 126
                else:
                    command = args.get("command")
                    if not isinstance(command, str) or not command.strip():
                        raise HarborAgentProtocolError(f"terminal call {call.id!r} requires a non-empty command")
                    tripwire_flags = command_tripwire_flags(command)
                    _log_tripwire(call.name, command, tripwire_flags)
                    if self._references_hidden_path(command):
                        observation = "Command refused because it references verifier or solution paths."
                        return_code = 126
                        self._write_step(response, call.name, call.id, observation, return_code, args)
                        messages.append(
                            {"role": "tool", "tool_call_id": call.id, "content": f"exit={return_code}\n{observation}"}
                        )
                        self._step_index += 1
                        continue
                    folded_command = command.casefold()
                    forbidden = [
                        pattern
                        for pattern in strategy.tool_policy.forbidden_patterns
                        if pattern.casefold() in folded_command
                    ]
                    if forbidden:
                        observation, return_code = "Command refused by the strategy's forbidden-pattern policy.", 126
                        self._write_step(response, call.name, call.id, observation, return_code, args)
                        messages.append(
                            {"role": "tool", "tool_call_id": call.id, "content": f"exit={return_code}\n{observation}"}
                        )
                        self._step_index += 1
                        continue
                    try:
                        result = await environment.exec(
                            command,
                            timeout_sec=self._command_timeout(strategy),
                        )
                    except Exception as exc:
                        self._write_step(
                            response,
                            "terminal_error",
                            call.id,
                            f"{type(exc).__name__}: {exc}",
                            None,
                            args,
                        )
                        raise
                    observation = (result.stdout or "") + (result.stderr or "")
                    return_code = result.return_code
                    observation = observation[: strategy.tool_policy.max_observation_chars]
                self._write_step(
                    response,
                    call.name,
                    call.id,
                    observation,
                    return_code,
                    args,
                    tripwire_flags=tripwire_flags,
                )
                messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call.id,
                        "content": f"exit={return_code}\n{observation}",
                    }
                )
                self._step_index += 1
                if self._step_index >= max_steps:
                    return

    async def _complete_with_retry(
        self, model: Any, messages: list[dict[str, Any]], request_cap: int, strategy: Strategy
    ) -> AsyncChatResponse:
        """One model request; the peg-native-format HTTP 500 is retried with the SAME messages up to the frozen K.

        Each attempt is a new request (the client advances its seed, so the retry is not a replay of the failed
        sample). A failed attempt returns no usage, so its tokens are not observable and are charged as 0 (the wall
        clock they took is charged by the loop's own clock); tokens of the attempt that succeeds count as usual.
        When the retries are used up, or the wall budget is gone, the original error is written as the usual
        ``model_error`` row and re-raised, so the run ends UNSCORED_PROVIDER as before. Rows record counts only.
        """
        attempts = 0
        while True:
            try:
                return await model.complete(messages, tools=self._tools, max_output_tokens=request_cap)
            except Exception as exc:
                elapsed = time.monotonic() - self._started
                if (not is_peg_native_format_500(exc) or attempts >= self._provider_retry_max
                        or elapsed >= strategy.budget.max_wall_s):
                    # ``extra`` only when retries happened: the synthetic 05 check replaces _write_step with a
                    # narrower signature and never configures retries.
                    kwargs = {"extra": {"provider_retries": attempts}} if attempts else {}
                    self._write_step(None, "model_error", None, f"{type(exc).__name__}: {exc}", None, **kwargs)
                    raise
                attempts += 1
                self._provider_retries += 1
                self._write_step(None, "model_retry", None, "provider_retry:peg_native_format_500", None,
                                 extra={"provider_retry": {"attempt": attempts, "max": self._provider_retry_max}})
                model.timeout_s = min(model.timeout_s, strategy.budget.max_wall_s - elapsed)

    def _submit_gate(self, strategy: Strategy, max_steps: int, remaining_wall_s: float) -> tuple[bool, str]:
        """Enforced-in-code form of the RUN_TESTS_TOOL check: (allow submit, reason).

        A submit is refused until run_tests has SUCCESSFULLY run once (the tests ran and returned a pytest summary,
        pass or fail alike). Exits that allow the submit so the gate can neither deadlock nor waste the budget, checked
        in this order: ``satisfied``; ``tool_unavailable`` (a started call failed for a non-refusal reason, e.g.
        upload or workspace_too_large); ``cap_reached`` (no run_tests calls left); ``wall_low`` (less than the tool's
        MIN_REMAINING_WALL_S remains, so a call would be refused); ``steps_low`` (fewer than 4 steps left);
        ``refusal_limit`` (3 refusals already). The refusal text names the required action and no test content.
        """
        from environments.run_tests_tool import MIN_REMAINING_WALL_S

        tool = self._run_tests
        assert tool is not None
        successes = tool.successes()
        if successes >= 1:
            return True, "satisfied"
        if tool.tool_failed():
            return True, "tool_unavailable"
        if tool.calls >= tool.config.max_calls:
            return True, "cap_reached"
        if remaining_wall_s < MIN_REMAINING_WALL_S:
            return True, "wall_low"
        if max_steps - self._step_index < SUBMIT_GATE_MIN_STEPS_LEFT:
            return True, "steps_low"
        if self._submit_refusals >= SUBMIT_GATE_MAX_REFUSALS:
            return True, "refusal_limit"
        return False, "refused"

    async def _run_tests_call(self, environment: Any, strategy: Strategy) -> tuple[str, int | None, dict[str, Any]]:
        assert self._run_tests is not None
        remaining = strategy.budget.max_wall_s - (time.monotonic() - self._started)
        result = await self._run_tests.run(environment, remaining)
        if not result.cleanup_ok:
            self._write_step(None, RUN_TESTS_TOOL_NAME, None, "run_tests cleanup NOT verified", None,
                             extra={"run_tests": result.record})
            raise HarborRunTestsCleanupError("run_tests scratch cleanup or residue scan failed")
        return result.model_text, result.return_code, result.record

    async def _run_probes(self, environment: Any, strategy: Strategy) -> list[str]:
        """Run only safe, configured probes; never enumerate or execute hidden tests."""
        results: list[str] = []
        commands = {
            Probe.LIST_WORKDIR: "pwd && ls -la",
            Probe.READ_README: "if [ -f README.md ]; then cat README.md; else echo 'README.md not present'; fi",
            Probe.CHECK_TOOLCHAIN_VERSIONS: "python --version 2>&1; git --version 2>&1",
            Probe.CHECK_INSTALLED_PACKAGES: "python -m pip list --format=columns 2>&1",
            Probe.CHECK_SERVICES: "ps -ef 2>&1 | head -40",
            Probe.GIT_STATUS: "git status --short 2>&1",
        }
        shell_allowed = "bash" in {str(tool) for tool in strategy.tool_policy.tools_allowed}
        for probe in strategy.exploration.probes[: strategy.exploration.probe_budget_steps]:
            if self._step_index >= strategy.budget.max_steps:
                break
            command = commands.get(probe)
            tripwire_flags = command_tripwire_flags(command) if command else []
            _log_tripwire(f"probe:{probe}", command, tripwire_flags)
            if not shell_allowed:
                observation, code = "Skipped: strategy does not allow shell probes.", 0
            elif probe == Probe.INSPECT_TESTS:
                observation, code = "Skipped: Harbor keeps verifier tests unavailable during agent execution.", 0
            elif command is None:
                observation, code = "Probe is not implemented by this Harbor adapter.", 127
            else:
                result = await environment.exec(command, timeout_sec=self._command_timeout(strategy))
                observation = (result.stdout or "") + (result.stderr or "")
                code = result.return_code
                observation = observation[: strategy.tool_policy.max_observation_chars]
            self._write_step(
                None,
                f"probe:{probe}",
                None,
                observation,
                code,
                {"command": command},
                tripwire_flags=tripwire_flags,
            )
            results.append(f"Probe {probe}: exit={code}\n{observation}")
            self._step_index += 1
        return results

    async def _run_own_checks(self, environment: Any, strategy: Strategy) -> tuple[bool, str]:
        """Run only experimenter-provided checks, never the Harbor verifier tests."""
        outcomes: list[bool] = []
        details: list[str] = []
        shell_allowed = "bash" in {str(tool) for tool in strategy.tool_policy.tools_allowed}
        for check in strategy.verification.checks:
            if check == Check.RUN_TESTS_TOOL:  # a tool the agent may call, not an automatic pre-submit check
                continue
            if self._step_index >= strategy.budget.max_steps:
                break
            variable = f"AAS_CHECK_{check.value.upper()}"
            command = self._setting(variable)
            tripwire_flags = command_tripwire_flags(command) if command else []
            _log_tripwire(f"check:{check}", command, tripwire_flags)
            if not shell_allowed:
                result_text, code = "Skipped: strategy does not allow shell checks.", 0
            elif check == Check.RUN_VISIBLE_TESTS and not command:
                result_text, code = "Skipped: visible-test command is not configured before verification.", 0
            elif not command:
                result_text, code = f"Skipped: {variable} is not configured.", 0
            elif self._references_hidden_path(command):
                result_text, code = "Skipped: configured check references verifier or solution paths.", 126
            else:
                result = await environment.exec(command, timeout_sec=self._command_timeout(strategy))
                result_text = (result.stdout or "") + (result.stderr or "")
                code = result.return_code
                result_text = result_text[: strategy.tool_policy.max_observation_chars]
            self._write_step(
                None,
                f"check:{check}",
                None,
                result_text,
                code,
                {"command": command},
                tripwire_flags=tripwire_flags,
            )
            details.append(f"{check}: exit={code}\n{result_text}")
            if command:
                outcomes.append(code == 0)
            self._step_index += 1
        return all(outcomes), "\n".join(details)

    def _write_step(
        self,
        response: AsyncChatResponse | None,
        action: str,
        tool_call_id: str | None,
        observation: str,
        exit_code: int | None,
        action_args: Mapping[str, Any] | None = None,
        *,
        tripwire_flags: list[str] | None = None,
        extra: Mapping[str, Any] | None = None,
    ) -> None:
        self._append_log(
            self._step_log,
            {
                **(extra or {}),
                "run_id": self._run_id,
                "harbor_trial_id": self._trial_id,
                "step": self._step_index,
                "task_id": self._task_id,
                "strategy_id": self._strategy.strategy_id,
                "strategy_version": self._strategy.version,
                "strategy_hash": self._strategy_hash,
                "provenance_tag": self._provenance,
                "seed": response.seed if response else None,
                "action": action,
                "tool_call_id": tool_call_id,
                "action_args": action_args,
                "tripwire_flags": tripwire_flags or [],
                "reasoning": response.reasoning if response else None,
                "observation": observation,
                "exit_code": exit_code,
                "input_tokens": response.input_tokens if response else 0,
                "cached_tokens": response.cached_tokens if response else 0,
                "output_tokens": response.output_tokens if response else 0,
                "timings": response.timings.__dict__ if response else None,
                "model_elapsed_s": response.elapsed_s if response else 0.0,
                "elapsed_s": time.monotonic() - self._started,
            },
        )
