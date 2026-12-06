"""Exercise resume admission with the installed native runtime and offline model.

Unlike the bridge tests, these tests use real portable histories. The unguarded
v1 history comes from its writer, without relabelling a protected snapshot.
"""

import asyncio
from copy import deepcopy

import pytest

from openai_agents.codex import Agent, Engine, InMemorySessionStorage, RunError, Runner, Session
from openai_agents.codex.extensions.controls import checked_agent
from openai_agents.codex.testing import mock_responses

_REQUIREMENTS = (
    "needs_input_check",
    "needs_run_input_check",
    "needs_provider",
    "needs_tool_policies",
)
_APIS = (
    "agent_run",
    "agent_stream",
    "runner",
    "session_run",
    "session_stream",
    "engine_run",
    "engine_stream",
)


@pytest.fixture(scope="module")
def resume_histories(tmp_path_factory):
    root = tmp_path_factory.mktemp("resume-histories")

    async def allow(_text):
        return True

    async def capture():
        async with Agent(model="gpt-5.4").session(storage=InMemorySessionStorage()) as session:
            legacy = await session.run("Legacy seed")
        protected = await Agent(model="gpt-5.4", input_check=allow).run(
            "Protected seed", input_check=allow
        )
        return legacy.state, protected.state

    with mock_responses(root) as model:
        model.reply("Legacy response")
        model.reply("Protected response")
        legacy, protected = asyncio.run(capture())
    assert legacy["version"] == legacy["sdk_settings"]["version"] == 1
    assert not any(field in legacy["sdk_settings"] for field in _REQUIREMENTS)
    assert protected["version"] == protected["sdk_settings"]["version"] == 4
    assert protected["sdk_settings"]["needs_input_check"]
    assert protected["sdk_settings"]["needs_run_input_check"]
    stripped = deepcopy(protected)
    stripped["version"] = stripped["sdk_settings"]["version"] = 1
    for field in _REQUIREMENTS:
        stripped["sdk_settings"].pop(field)
    return {"legacy": legacy, "protected": protected, "stripped": stripped}


async def _resume(agent, api, root, state, storage=None, **options):
    if storage is None:
        options["state"] = state
    else:
        async with storage.lock("resume") as saved:
            saved.state = deepcopy(state)
        if api.startswith("engine"):
            options.update(store=storage, conversation_id="resume")
        else:
            options.update(storage=storage, session_id="resume")
    options["workspace"] = root
    if api == "runner":
        return await Runner.run(agent, "Next input", **options)
    if api.startswith("agent"):
        if api == "agent_run":
            return await agent.run("Next input", **options)
        async with agent.stream("Next input", **options) as events:
            return await events.get_final_result()
    if api.startswith("engine"):
        async with Engine() as engine:
            if api == "engine_run":
                return await engine.run(agent, "Next input", **options)
            async with engine.stream(agent, "Next input", **options) as events:
                return await events.get_final_result()
    async with agent.session(**options) as session:
        if api == "session_run":
            return await session.run("Next input")
        async with session.stream("Next input") as events:
            return await events.get_final_result()


@pytest.mark.parametrize("history", ["legacy", "stripped"])
@pytest.mark.parametrize("stored", [False, True], ids=["state", "storage"])
@pytest.mark.parametrize(
    ("api", "binding"),
    [(api, "agent") for api in _APIS]
    + [(api, "run") for api in _APIS if not api.startswith("engine")],
)
def test_live_guard_cannot_be_removed_with_saved_metadata(
    mock_model, workspace, resume_histories, history, stored, api, binding
):
    seen = []

    async def deny(text):
        seen.append(text)
        return False

    async def allow(_text):
        return True

    agent = Agent(model="gpt-5.4", input_check=deny if binding == "agent" else allow)
    options = {"input_check": deny} if binding == "run" else {}
    state = deepcopy(resume_histories[history])
    storage = InMemorySessionStorage() if stored else None

    async def run():
        with pytest.raises(RunError) as error:
            await _resume(agent, api, workspace, state, storage, **options)
        assert error.value.code == "input_rejected"
        if storage is not None:
            async with storage.lock("resume") as saved:
                if api.startswith("session"):
                    # Opening a session persists current bindings, before receiving input.
                    assert saved.state["items"] == state["items"]
                    assert saved.state.thread_id == state.thread_id
                    assert saved.state["sdk_settings"]["needs_input_check"]
                    if binding == "run":
                        assert saved.state["sdk_settings"]["needs_run_input_check"]
                else:
                    assert saved.state == state

    asyncio.run(run())
    assert seen == ["Next input"]
    assert not mock_model.requests
    assert state == resume_histories[history]


@pytest.mark.parametrize("api", _APIS)
@pytest.mark.parametrize("advisory", [False, True], ids=["missing", "advisory-only"])
def test_intact_requirements_still_reject_missing_bindings(
    mock_model, workspace, resume_histories, api, advisory
):
    async def observe(_text):
        return False

    agent = Agent(model="gpt-5.4")
    if advisory:
        agent = checked_agent(agent, advisory_inputs=[observe])
    with pytest.raises(RunError) as error:
        asyncio.run(_resume(agent, api, workspace, resume_histories["protected"]))
    assert error.value.code == "session_bindings_required"
    assert not mock_model.requests


@pytest.mark.parametrize("history", ["legacy", "stripped"])
def test_saved_requirements_are_not_an_application_trust_anchor(
    mock_model, resume_histories, history
):
    storage = InMemorySessionStorage()
    state = deepcopy(resume_histories[history])

    async def run():
        async with storage.lock("resume") as saved:
            saved.state = state
        async with Session.resume("resume", storage=storage) as session:
            return await session.run("Next input")

    mock_model.reply("Resumed response")
    result = asyncio.run(run())
    assert result.final_output == "Resumed response"
    assert result.state.thread_id == state.thread_id
    assert len(mock_model.requests) == 1
    messages = mock_model.requests[0]["input"]
    seed = "Legacy seed" if history == "legacy" else "Protected seed"
    assert any(
        item.get("role") == "user" and part.get("text") == seed
        for item in messages
        for part in item.get("content", [])
    )


@pytest.mark.parametrize("binding", ["agent", "run"])
@pytest.mark.parametrize("outcome", ["invalid", "exception"])
def test_stripped_metadata_does_not_hide_live_check_errors(
    mock_model, workspace, resume_histories, binding, outcome
):
    seen = []

    async def check(text):
        seen.append(text)
        if outcome == "exception":
            raise ValueError("Check unavailable")
        return 1

    agent = Agent(model="gpt-5.4", input_check=check if binding == "agent" else None)
    options = {"input_check": check} if binding == "run" else {}
    with pytest.raises(RunError) as error:
        asyncio.run(_resume(agent, "agent_run", workspace, resume_histories["stripped"], **options))
    assert error.value.code == "input_rejected"
    assert seen == ["Next input"]
    assert not mock_model.requests


@pytest.mark.parametrize("history", ["legacy", "stripped"])
def test_live_checks_restore_requirements_after_admission(
    mock_model, workspace, resume_histories, history
):
    seen = []

    async def agent_check(text):
        seen.append(("agent", text))
        return True

    async def run_check(text):
        seen.append(("run", text))
        return True

    mock_model.reply("Checked response")
    result = asyncio.run(
        _resume(
            Agent(model="gpt-5.4", input_check=agent_check),
            "agent_run",
            workspace,
            resume_histories[history],
            input_check=run_check,
        )
    )
    assert seen == [("agent", "Next input"), ("run", "Next input")]
    assert result.final_output == "Checked response"
    assert len(mock_model.requests) == 1
    assert result.state["version"] == result.state["sdk_settings"]["version"] == 4
    assert result.state["sdk_settings"]["needs_input_check"]
    assert result.state["sdk_settings"]["needs_run_input_check"]


@pytest.mark.parametrize("history", ["legacy", "stripped"])
def test_advisory_only_check_does_not_create_a_required_binding(
    mock_model, workspace, resume_histories, history
):
    seen = []

    async def observe(text):
        seen.append(text)
        return False

    agent = checked_agent(Agent(model="gpt-5.4"), advisory_inputs=[observe])
    mock_model.reply("Advisory response")
    result = asyncio.run(_resume(agent, "agent_run", workspace, resume_histories[history]))
    assert seen == ["Next input"]
    assert result.final_output == "Advisory response"
    assert result.state["version"] == result.state["sdk_settings"]["version"] == 1
    assert not any(field in result.state["sdk_settings"] for field in _REQUIREMENTS)
    assert len(mock_model.requests) == 1
