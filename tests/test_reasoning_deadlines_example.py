import pytest
from openai.types.responses import ResponseReasoningDeadline

from agents import TResponseInputItem
from agents.decorators import tool
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from examples.agent_patterns.reasoning_deadlines import make_agent, run_with_renewals

EXPIRY = "reasoning_deadline_exceeded"
UPDATE: TResponseInputItem = {
    "type": "configuration_update",
    "reasoning": {"experimental": {"persistent": {"deadline": "24h"}}},
}


def renewed(day: int) -> ResponseReasoningDeadline:
    return ResponseReasoningDeadline(
        type="reasoning_deadline",
        id=f"deadline_{day}",
        reason="updated",
        deadline=f"2027-01-{day:02d}T12:00:00Z",
    )


async def test_renewal_resumes_the_same_task_without_repeating_an_action() -> None:
    actions: list[str] = []

    @tool
    async def read_report() -> str:
        actions.append("read")
        return "Planned 150. Shipped 120."

    model = ScriptedModel(
        [
            [function_call("read_report", {}, call_id="report")],
            ModelStep(checkpoint_reason=EXPIRY),
            [assistant_message("Shortfall: 30.")],
        ]
    )
    agent = make_agent(model, compact=True)
    agent.tools.append(read_report)
    result = await run_with_renewals(agent, "Check the report.", max_turns=3)

    assert result.final_output == "Shortfall: 30."
    assert result.checkpoint_reason is None
    assert result.max_turns == 3
    assert actions == ["read"]
    initial, before_expiry, resumed = model.calls
    assert initial.model_settings.persistent_reasoning is True
    assert initial.model_settings.context_management == [{"type": "compaction"}]
    assert initial.system_instructions == resumed.system_instructions == agent.instructions
    assert UPDATE not in before_expiry.input
    assert resumed.input == [*before_expiry.input, UPDATE]


@pytest.mark.parametrize(
    ("reason", "cap"),
    [(EXPIRY, 0), ("another_pause", 1)],
    ids=["opt-out", "unrelated-pause"],
)
async def test_other_pauses_return_without_an_update(reason: str, cap: int) -> None:
    model = ScriptedModel([ModelStep(checkpoint_reason=reason)])
    result = await run_with_renewals(make_agent(model), "Check.", max_turns=4, max_renewals=cap)

    assert result.to_state().checkpoint_reason == reason
    assert result.final_output is None
    assert model.calls[0].model_settings.context_management is None
    assert UPDATE not in result.to_input_list()


async def test_approval_still_belongs_to_the_application() -> None:
    @tool(needs_approval=True)
    async def send_report() -> str:
        pytest.fail("A deadline policy must never approve a tool.")

    model = ScriptedModel([[function_call("send_report", {}, call_id="send")]])
    agent = make_agent(model)
    agent.tools.append(send_report)
    result = await run_with_renewals(agent, "Send the report.", max_turns=3)

    assert [item.call_id for item in result.interruptions] == ["send"]
    assert UPDATE not in result.to_input_list()


@pytest.mark.parametrize(
    ("max_turns", "max_renewals"),
    [(4, 3), (10, 2)],
    ids=["turn-cap", "renewal-cap"],
)
async def test_renewals_respect_both_budgets(max_turns: int, max_renewals: int) -> None:
    model = ScriptedModel(
        [
            ModelStep(checkpoint_reason=EXPIRY),
            ModelStep(output=[renewed(2)], end_turn=False),
            ModelStep(checkpoint_reason=EXPIRY),
            ModelStep(output=[renewed(3)], checkpoint_reason=EXPIRY),
        ]
    )
    result = await run_with_renewals(
        make_agent(model), "Check.", max_turns=max_turns, max_renewals=max_renewals
    )

    assert result.checkpoint_reason == EXPIRY
    assert not result.to_state().pending_input
    assert len(model.calls) == 4
    assert [call.input.count(UPDATE) for call in model.calls[1:]] == [1, 1, 2]


@pytest.mark.parametrize(
    "last_deadline",
    [
        None,
        renewed(2),
        ResponseReasoningDeadline(
            type="reasoning_deadline",
            id="activation",
            reason="activated",
            deadline="2027-01-03T12:00:00Z",
        ),
    ],
    ids=["missing", "unchanged", "not-an-update"],
)
async def test_no_further_update_without_a_fresh_acknowledgement(
    last_deadline: ResponseReasoningDeadline | None,
) -> None:
    model = ScriptedModel(
        [
            ModelStep(checkpoint_reason=EXPIRY),
            ModelStep(output=[renewed(2)], checkpoint_reason=EXPIRY),
            ModelStep(output=[last_deadline] if last_deadline else [], checkpoint_reason=EXPIRY),
        ]
    )
    result = await run_with_renewals(make_agent(model), "Check.", max_turns=8, max_renewals=4)

    assert result.checkpoint_reason == EXPIRY
    assert len(model.calls) == 3
    assert result.to_input_list().count(UPDATE) == 2
