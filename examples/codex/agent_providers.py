"""Configure reusable Agent providers and independently routed specialists offline.

Run this file with the SDK dependencies available. ScriptedModel supplies local
responses; replace it with your trusted Classic models or resolvers in production.
Both implementations deliberately use the same model name. A configured child
keeps its own provider, and an unconfigured child inherits its parent's provider.
Per-call provider overrides leave the Agent's reusable default unchanged.
ClassicProvider accepts ModelSettings or an equivalent settings dictionary.
For an identified adapter whose name differs from the Agent route, use
expected_adapter_model to assert its identifier; it does not rewrite the wire model.

provider=None uses the Agent default. Live providers are not saved in state;
rebind the matching provider and resume key when restoring a conversation.
"""

import asyncio

from openai_agents import Agent
from openai_agents.classic.testing import ScriptedModel, assistant_message, function_call
from openai_agents.classic.tracing.provider import DefaultTraceProvider
from openai_agents.classic.tracing.setup import set_trace_provider
from openai_agents.codex import ClassicProvider


async def main() -> None:
    set_trace_provider(DefaultTraceProvider())
    parent_model = ScriptedModel(
        [
            [
                function_call("specialist", {"input": "Private question"}, call_id="specialist"),
                function_call("inherited", {"input": "Public question"}, call_id="inherited"),
            ],
            [assistant_message("Inherited answer from the parent implementation")],
            [assistant_message("Both specialists completed")],
            [assistant_message("Back to the configured default")],
        ]
    )
    child_model = ScriptedModel([[assistant_message("Answer from the child implementation")]])
    default = ClassicProvider.from_model(
        parent_model, name="shared", resume_key="demo-parent", model_settings={"temperature": 0.2}
    )
    specialist = Agent(
        model="shared",
        provider=ClassicProvider.from_model(child_model, name="shared", resume_key="demo-child"),
    )
    inherited = Agent(model="shared")
    manager = Agent(
        model="shared",
        provider=default,
        tools=[
            specialist.as_tool("specialist", "Ask the specialist"),
            inherited.as_tool("inherited", "Use the parent provider"),
        ],
    )
    print((await manager.run("Ask both specialists")).final_output)
    assert parent_model.calls[0].model_settings.temperature == 0.2

    override = ClassicProvider.from_model(
        ScriptedModel([[assistant_message("One call with an override")]]),
        name="shared",
        resume_key="demo-override",
    )
    print((await manager.run("Override once", provider=override)).final_output)
    print((await manager.stream("Use the default again").get_final_result()).final_output)


if __name__ == "__main__":
    asyncio.run(main())
