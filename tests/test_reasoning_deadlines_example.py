from typing import Any

import pytest
from openai.types.responses import ResponseCompactionItem, ResponseReasoningDeadline

from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    MaxTurnsExceeded,
    RunConfig,
    RunContextWrapper,
    Runner,
    TResponseInputItem,
)
from agents.decorators import input_guardrail, tool
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from examples.agent_patterns.reasoning_deadlines import main, make_agent, stage_renewal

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
    result = await main(agent, max_turns=3)

    assert result.final_output == "Shortfall: 30."
    assert result.checkpoint_reason is None
    assert result.max_turns == 3
    assert actions == ["read"]
    initial, before_expiry, resumed = model.calls
    assert initial.model_settings.reasoning is not None
    assert initial.model_settings.reasoning.model_dump(exclude_none=True) == {
        "experimental": {"persistent": {"deadline": "24h"}}
    }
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
    result = await main(make_agent(model), max_turns=4, max_renewals=cap)

    assert result.to_state().checkpoint_reason == reason
    assert result.final_output is None
    assert model.calls[0].model_settings.context_management is None
    assert UPDATE not in result.to_input_list()


async def test_renew_after_approval_and_a_drained_stream_without_repeating_the_tool() -> None:
    actions: list[str] = []

    @tool(needs_approval=True)
    async def send_report() -> str:
        actions.append("sent")
        return "Sent."

    model = ScriptedModel(
        [
            [function_call("send_report", {}, call_id="send")],
            ModelStep(checkpoint_reason=EXPIRY),
            [assistant_message("Report sent.")],
        ]
    )
    agent = make_agent(model)
    agent.tools.append(send_report)
    config = RunConfig(tracing_disabled=True)
    paused = await Runner.run(agent, "Send the report.", max_turns=3, run_config=config)
    assert stage_renewal(paused, renewals_sent=0, previous_deadline=None) is None
    assert [item.call_id for item in paused.interruptions] == ["send"]
    assert UPDATE not in paused.to_input_list()
    assert not actions

    state = paused.to_state()
    state.approve(paused.interruptions[0])
    stream = Runner.run_streamed(agent, state, run_config=config)
    async for _ in stream.stream_events():
        pass
    assert stream.checkpoint_reason == EXPIRY
    assert actions == ["sent"]

    renewal = stage_renewal(stream, renewals_sent=0, previous_deadline=None)
    assert renewal is not None
    resumed, _ = renewal
    assert resumed.pending_input == [UPDATE]
    done = await Runner.run(agent, resumed, run_config=config)
    assert done.final_output == "Report sent."
    assert done.to_input_list().count(UPDATE) == 1
    assert actions == ["sent"]


async def test_user_message_guardrail_can_reject_the_update_before_another_request() -> None:
    checked: list[str | list[TResponseInputItem]] = []

    @input_guardrail(run_in_parallel=False)
    def require_user_message(
        context: RunContextWrapper[None], agent: Agent[Any], input: str | list[TResponseInputItem]
    ) -> GuardrailFunctionOutput:
        checked.append(input)
        has_user = isinstance(input, str) or any(item.get("role") == "user" for item in input)
        return GuardrailFunctionOutput(output_info=None, tripwire_triggered=not has_user)

    model = ScriptedModel([ModelStep(checkpoint_reason=EXPIRY)])
    agent = make_agent(model)
    agent.input_guardrails = [require_user_message]
    with pytest.raises(InputGuardrailTripwireTriggered):
        await main(agent, max_turns=2)

    assert checked[-1] == [UPDATE]
    assert len(model.calls) == 1


@pytest.mark.parametrize(
    ("max_turns", "max_renewals", "turns_remain"),
    [(4, 3, False), (10, 2, True)],
    ids=["turn-cap", "renewal-cap"],
)
async def test_renewals_respect_both_budgets(
    max_turns: int, max_renewals: int, turns_remain: bool
) -> None:
    model = ScriptedModel(
        [
            ModelStep(checkpoint_reason=EXPIRY),
            ModelStep(output=[renewed(2)], end_turn=False),
            ModelStep(checkpoint_reason=EXPIRY),
            ModelStep(output=[renewed(3)], checkpoint_reason=EXPIRY),
        ]
    )
    result = await main(make_agent(model), max_turns=max_turns, max_renewals=max_renewals)

    assert result.checkpoint_reason == EXPIRY
    state = result.to_state()
    assert state.checkpoint_reason == EXPIRY
    assert state.has_remaining_turns is turns_remain
    assert not state.pending_input
    assert len(model.calls) == 4
    assert [call.input.count(UPDATE) for call in model.calls[1:]] == [1, 1, 2]


async def test_compaction_can_reactivate_a_confirmed_deadline_before_the_next_renewal() -> None:
    confirmed = renewed(2)
    reactivated = ResponseReasoningDeadline(
        type="reasoning_deadline",
        id="reactivated",
        reason="activated",
        deadline=confirmed.deadline,
    )
    model = ScriptedModel(
        [
            ModelStep(checkpoint_reason=EXPIRY),
            ModelStep(output=[confirmed], end_turn=False),
            ModelStep(
                output=[
                    ResponseCompactionItem(
                        type="compaction", id="compact", encrypted_content="synthetic"
                    ),
                    reactivated,
                ],
                end_turn=False,
            ),
            ModelStep(checkpoint_reason=EXPIRY),
            [renewed(3), assistant_message("Shortfall: 30.")],
        ]
    )
    result = await main(make_agent(model, compact=True), max_turns=5, max_renewals=2)

    assert result.final_output == "Shortfall: 30."
    assert result.checkpoint_reason is None
    assert model.calls[1].input[-1] == model.calls[4].input[-1] == UPDATE


async def test_progress_on_the_last_turn_after_renewal_raises_max_turns_exceeded() -> None:
    model = ScriptedModel(
        [
            ModelStep(checkpoint_reason=EXPIRY),
            ModelStep(output=[renewed(2)], end_turn=False),
        ]
    )

    with pytest.raises(MaxTurnsExceeded):
        await main(make_agent(model), max_turns=2)

    assert len(model.calls) == 2
    assert model.calls[1].input[-1] == UPDATE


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
    result = await main(make_agent(model), max_turns=8, max_renewals=4)

    assert result.checkpoint_reason == EXPIRY
    assert len(model.calls) == 3
    assert result.to_input_list().count(UPDATE) == 2
