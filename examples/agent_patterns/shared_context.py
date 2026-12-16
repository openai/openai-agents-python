"""Resume a support case on a new channel without handing over the transcript.

Run `uv run python examples/agent_patterns/shared_context.py`. This example checks what
the SDK sends to scripted models. It makes no network calls and plays no audio.
"""

import asyncio
from collections.abc import Mapping
from dataclasses import dataclass

from agents import Agent, RunConfig, RunContextWrapper, Runner
from agents.decorators import tool
from agents.extensions.shared_context import SharedContext
from agents.realtime import RealtimeAgent, RealtimeRunner
from agents.realtime.testing import ScriptedRealtimeModel
from agents.testing import ScriptedModel, assistant_message, function_call

SUPPORT_RULES = (
    "If the customer asks to stop, acknowledge and end the conversation without another question. "
    "If access has expired, only ask the customer to sign in again."
)


@dataclass(frozen=True)
class SignIn:
    account: str
    session: str


def recovery_step(action: str) -> str:
    # The lookup selects one action. Standing rules stay in the agent's instructions.
    return (
        f"Required next step: {action} "
        "If the customer wants to continue, take this step before other troubleshooting requests. "
        "Never start a reset on this call."
    )


async def main() -> None:
    # The app authenticates each channel. Never use a phone number or model input as proof.
    grants = {"chat": "account-1"}
    profiles = {"account-1": {"language": "English", "step": "reset", "tier": "standard"}}

    def signed_in(identity: SignIn) -> bool:
        return grants.get(identity.session) == identity.account

    def read_profile(identity: SignIn) -> dict[str, str]:
        if not signed_in(identity):
            raise PermissionError("Sign in again.")
        return profiles[identity.account]

    shared = SharedContext(
        memory=read_profile,
        skills={
            "reset": recovery_step("Warn about disconnection and ask for confirmation."),
            "resume": recovery_step("Ask whether service returned."),
            "billing": "Compare the last two bills before explaining the difference.",
        },
    )

    def support_skills(facts: Mapping[str, object]) -> list[str]:
        if facts.get("step") == "reset":
            return ["reset"]
        if facts.get("step") == "check_service":
            return ["resume"]
        return []

    @tool(failure_error_function=None)
    def lookup_case(ctx: RunContextWrapper[SignIn]) -> str:
        """Look up the next step for the signed-in customer."""
        case = read_profile(ctx.context)
        # Tool results can stay in history. Return the selected skill, not the record.
        return shared.tool_result("Case verified.", skills=support_skills(case))

    config = RunConfig(tracing_disabled=True)
    chat_model = ScriptedModel(
        [
            [function_call("lookup_case", {}, call_id="case")],
            [assistant_message("A reset will end the call. Proceed?")],
        ]
    )
    chat = Agent[SignIn](
        name="Support",
        instructions=f"Look up the case before explaining the next step. {SUPPORT_RULES}",
        tools=[lookup_case],
        model=chat_model,
    )

    async def reply(identity: SignIn, text: str, *, stopped: bool = False) -> str:
        # Use the app's stop event, not a keyword match. The tool checks access again.
        if stopped:
            return "I'll stop here."
        if not signed_in(identity):
            return "Please sign in again."
        result = await Runner.run(chat, text, context=identity, run_config=config)
        return str(result.final_output)

    customer = SignIn("account-1", "chat")
    message = "I thought the last agent already did it. Can you check whether it worked?"
    await reply(customer, message)
    output = chat_model.calls[1].input[-1]["output"]
    assert "Required next step: Warn about disconnection" in output
    assert "Ask whether service returned" not in output and "standard" not in output
    print("Chat: the case lookup returned the reset procedure.")

    # After confirmation and a successful reset, the app updates its own case record.
    profiles["account-1"]["step"] = "check_service"

    # Closing chat ends the session. A later message needs a new sign-in.
    stopped = await reply(customer, "", stopped=True)
    del grants["chat"]
    expired = await reply(customer, message)
    assert stopped == "I'll stop here." and expired == "Please sign in again."
    assert len(chat_model.calls) == 2  # Neither event made another model request.

    grants["call"] = "account-1"
    caller = SignIn("account-1", "call")
    voice = RealtimeAgent[SignIn](
        name="Support",
        instructions=shared.instructions(
            f"Ask one short question at a time. {SUPPORT_RULES}",
            fields=["language", "step"],
            skills=support_skills,
        ),
    )
    phone = ScriptedRealtimeModel()
    async with await RealtimeRunner(voice, model=phone).run(context=caller):
        prompt = phone.connect_calls[0]["initial_model_settings"]["instructions"]
        assert prompt and "Skill: resume" in prompt and "Skill: reset" not in prompt
        assert "Required next step: Ask whether service returned." in prompt
        assert message not in prompt and "standard" not in prompt
        print("New call: check service instead of repeating the reset.")

    # A specialist uses the same source, but needs neither the case step nor the support policy.
    billing_model = ScriptedModel([[assistant_message("I'll compare the two bills.")]])
    billing = Agent[SignIn](
        name="Billing",
        instructions=shared.instructions(
            "Explain charges.", fields=["language"], skills=["billing"]
        ),
        model=billing_model,
    )
    await Runner.run(billing, "Why did my bill change?", context=caller, run_config=config)
    prompt = billing_model.calls[0].system_instructions
    assert prompt and "English" in prompt and "Skill: billing" in prompt
    assert "check_service" not in prompt and "Skill: resume" not in prompt
    print("Billing: shared language, separate policy, no troubleshooting history.")


if __name__ == "__main__":
    asyncio.run(main())
