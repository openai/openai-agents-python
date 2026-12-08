import asyncio

import pytest

from openai_agents.codex import Agent, InMemorySessionStorage, ModelInput, Session


@pytest.mark.parametrize("ttl", ["30m", "12h"])
def test_shared_cache_key_and_ttl_survive_turns_sessions_and_restore(mock_model, ttl):
    for _ in range(4):
        mock_model.reply("Done.")

    async def run():
        agent = Agent(
            model="test",
            instructions="Use the shared catalog.",
            prompt_cache_key="workspace:shared",
            prompt_cache_ttl=ttl,
        )
        storage = InMemorySessionStorage()
        async with agent.session(storage=storage, environment=None) as session:
            await session.run("First.")
            await session.run("Second.")
            identity = session.id
        async with Session.resume(identity, storage=storage) as session:
            await session.run("Restored.")
        await agent.run("New session.", environment=None)

    asyncio.run(run())
    assert len(mock_model.requests) == 4

    def developer_text(request):
        return [
            block["text"]
            for item in request["input"]
            if item.get("role") == "developer"
            for block in item.get("content", [])
            if block.get("type") == "input_text"
        ]

    prefix = developer_text(mock_model.requests[0])
    assert prefix[0] == "Use the shared catalog."
    assert developer_text(mock_model.requests[-1]) == prefix
    assert all("collaboration_mode" not in text for text in prefix)
    for request in mock_model.requests:
        assert request["prompt_cache_key"] == "workspace:shared"
        assert request["prompt_cache_options"] == {"ttl": ttl}


def test_filter_can_select_explicit_cache_mode_and_breakpoint(mock_model):
    mock_model.reply("Done.")

    def cache_prefix(data: ModelInput) -> ModelInput:
        data.prompt_cache_options = {"mode": "explicit", "ttl": "30m"}
        data.input.insert(
            0,
            {
                "role": "developer",
                "content": [
                    {
                        "type": "input_text",
                        "text": "Reusable reference material.",
                        "prompt_cache_breakpoint": {"mode": "explicit", "ttl": "12h"},
                    }
                ],
            },
        )
        return data

    result = asyncio.run(
        Agent(model="test").run("Question.", environment=None, model_input_filter=cache_prefix)
    )
    request = mock_model.requests[0]
    assert request["prompt_cache_options"] == {"mode": "explicit", "ttl": "30m"}
    reference = next(
        item
        for item in request["input"]
        if isinstance(item.get("content"), list)
        and item["content"][0].get("text") == "Reusable reference material."
    )
    assert reference["content"][0]["prompt_cache_breakpoint"] == {"mode": "explicit", "ttl": "12h"}
    assert "Reusable reference material." not in result.state.to_json()


def test_handoff_uses_each_agents_cache_settings(mock_model):
    mock_model.call("transfer_to_specialist", {})
    mock_model.reply("Done.")
    specialist = Agent(
        name="Specialist", model="test", prompt_cache_key="workspace:shared", prompt_cache_ttl="12h"
    )
    agent = Agent(
        model="test",
        handoffs=[specialist],
        prompt_cache_key="workspace:shared",
        prompt_cache_ttl="30m",
    )
    result = asyncio.run(agent.run("Delegate.", environment=None))
    assert result.output_text == "Done."
    assert [request["prompt_cache_key"] for request in mock_model.requests] == [
        "workspace:shared"
    ] * 2
    assert [request["prompt_cache_options"] for request in mock_model.requests] == [
        {"ttl": "30m"},
        {"ttl": "12h"},
    ]


def test_model_steps_keep_cache_settings_across_tool_results(mock_model):
    from openai_agents.codex import FunctionTool
    from openai_agents.experimental.model_steps import run_model_step, use_model_steps

    async def lookup(_args) -> str:
        return "Found."

    mock_model.call("lookup", {})
    mock_model.reply("Done.")

    async def run():
        agent = Agent(
            model="test",
            tools=[FunctionTool(name="lookup", description="", parameters={}, handler=lookup)],
            prompt_cache_key="workspace:steps",
            prompt_cache_ttl="12h",
        )
        with use_model_steps(run_model_step):
            return await agent.run("Look up.")

    assert asyncio.run(run()).output_text == "Done."
    assert len(mock_model.requests) == 2
    for request in mock_model.requests:
        assert request["prompt_cache_key"] == "workspace:steps"
        assert request["prompt_cache_options"] == {"ttl": "12h"}


def test_remote_history_preserves_cache_settings_and_storage_policy(mock_model):
    from openai_agents.codex import function_tool

    @function_tool
    def lookup() -> str:
        return "Found."

    mock_model.call("lookup", {})
    mock_model.reply("Done.")
    agent = Agent(
        model="test",
        tools=[lookup],
        tool_mode="direct",
        subagents=False,
        prompt_cache_key="workspace:history",
        prompt_cache_ttl="30m",
    )
    result = asyncio.run(agent.run("Look up.", previous_response_id="resp_stored"))
    assert result.output_text == "Done."
    first, following = mock_model.requests
    for request in mock_model.requests:
        assert request["prompt_cache_key"] == "workspace:history"
        assert request["prompt_cache_options"] == {"ttl": "30m"}
        assert request["store"] is True
    assert first["previous_response_id"] == "resp_stored"
    assert following["previous_response_id"] == "resp_1"
    assert [item["type"] for item in following["input"]] == ["function_call_output"]
