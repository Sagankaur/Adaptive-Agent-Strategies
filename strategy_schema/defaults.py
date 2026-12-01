"""The hand-written starting strategy S0 used by baseline B0 (TECHNICAL_PLAN.md, section 4.1).

S0 explores briefly, plans, acts and checks before submitting. The numbers
are starting values, not tuned ones; Phase 1 will revisit them once a real
model has been run on the adaptation and selection splits.
"""

from __future__ import annotations

from strategy_schema.edits import apply_edits
from strategy_schema.model import (
    Budget,
    Check,
    CheckpointPolicy,
    ContextMode,
    Edit,
    Exploration,
    Memory,
    OnRepeatedFailure,
    Planning,
    PlanningMode,
    Probe,
    Recovery,
    ReplanTrigger,
    RetryOn,
    RollbackTarget,
    Strategy,
    Tool,
    ToolPolicy,
    Verification,
    VerifyWhen,
)


def s0(strategy_id: str = "s0") -> Strategy:
    return Strategy(
        strategy_id=strategy_id,
        version=0,
        exploration=Exploration(
            probes=[Probe.LIST_WORKDIR, Probe.READ_README],
            probe_budget_steps=3,
            read_tests_first=True,
        ),
        planning=Planning(
            mode=PlanningMode.UPFRONT_WITH_REPLAN,
            planning_depth=6,
            replan_trigger=ReplanTrigger.ON_VERIFY_FAIL,
        ),
        tool_policy=ToolPolicy(
            tools_allowed=frozenset({Tool.BASH, Tool.FILE_VIEW, Tool.FILE_EDIT}),
            command_timeout_s=120,
            max_observation_chars=4000,
            forbidden_patterns=["rm -rf /"],
            edit_via_tool_not_shell=True,
        ),
        memory=Memory(
            context_mode=ContextMode.FULL,
            window_or_summary_k=20,
            state_notes=False,
            lessons_k=0,
            lesson_store_version="none",
        ),
        verification=Verification(
            verification_required=True,
            checks=[Check.RUN_VISIBLE_TESTS],
            when=VerifyWhen.BEFORE_SUBMIT,
            max_verify_cycles=2,
        ),
        recovery=Recovery(
            max_retries=1,
            retry_on=frozenset({RetryOn.NONZERO_EXIT, RetryOn.TIMEOUT}),
            on_repeated_failure=OnRepeatedFailure.REPLAN,
            checkpoint_policy=CheckpointPolicy.NONE,
            rollback_target=RollbackTarget.LAST_CHECKPOINT,
            max_rollbacks=0,
        ),
        budget=Budget(max_steps=60, max_tokens=64_000, max_wall_s=1200),
    )


def s1_run_tests(parent: Strategy | None = None) -> Strategy:
    """Pilot 2's S1: S0 plus ONE hand-written edit to ``verification``: an ENFORCED run_tests check (the agent gets a
    run_tests tool and a submit is refused in code until it has run successfully once; see ``HarborStrategyAgent``).
    The strategy hash covers the schema edit and its rationale, not the agent code that enforces it.

    Built by the real edit-application code (``apply_edits``), so the changelog, ``parent_version`` and the
    strategy hash come out of the same path a proposed edit would take. The edit is written by the researcher,
    NOT proposed by the agent from failures: ``diagnosis_ids`` is empty and the rationale says so.
    """
    edit = Edit(
        op="add",
        path="/verification/checks/-",
        value=Check.RUN_TESTS_TOOL.value,
        rationale=("Hand-written pilot-2 edit (not agent-proposed): enforce a run_tests check before submit "
                   "(submit is refused until run_tests has run once)."),
        diagnosis_ids=[],
    )
    return apply_edits(parent if parent is not None else s0(), [edit], version=1)
