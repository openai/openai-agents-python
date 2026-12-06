"""Resume genuine stock v1 checkpoints through public APIs and the stock runtime."""

import asyncio
from contextlib import aclosing
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from openai_agents.codex import (
    Agent,
    ApprovalRequest,
    ConversationState,
    Engine,
    Environment,
    FunctionTool,
    Hook,
    InMemorySessionStorage,
    LocalEnvironment,
    RunError,
)
from openai_agents.codex.testing import MockModel


def write_tool(effects: list[str], *, needs_approval: bool = False) -> FunctionTool:
    def write(_arguments: dict[str, Any]) -> str:
        effects.append("write")
        return "written"

    return FunctionTool(
        name="write",
        description="Record a synthetic write",
        parameters={"type": "object", "properties": {}},
        handler=write,
        needs_approval=needs_approval,
    )


async def checkpoint(
    agent: Agent, storage: InMemorySessionStorage, *, environment: Environment = None
) -> ConversationState:
    async with agent.session(storage=storage, environment=environment) as session:
        state = session.snapshot()
    assert state is not None
    # Round-trip the actual public writer's output; do not relabel a newer format.
    restored = ConversationState.from_json(state.to_json())
    assert restored["version"] == restored["sdk_settings"]["version"] == 1
    assert restored["sdk_settings"]["tool_policies"] == {}
    return restored


@pytest.mark.parametrize(
    "route", ["session", "run", "stream", "engine_run", "engine_stream", "store", "stored"]
)
@pytest.mark.parametrize("originally_unused", [False, True], ids=["required", "unused-never"])
def test_v1_reviewer_required_before_raw_or_stored_open(
    mock_model: MockModel, monkeypatch: pytest.MonkeyPatch, route: str, originally_unused: bool
) -> None:
    async def run() -> None:
        effects: list[str] = []
        reviews: list[object] = []

        def review(request: object) -> bool:
            reviews.append(request)
            return True

        storage = InMemorySessionStorage()
        original = Agent(
            model="gpt-5.4",
            tools=[write_tool(effects, needs_approval=not originally_unused)],
            approval_handler=review,
            approval_policy="never" if originally_unused else None,
        )
        state = await checkpoint(original, storage)
        assert state["sdk_settings"]["needs_approval_handler"] is True
        assert state["sdk_settings"]["agent"]["approval_handler"] is None
        assert state["sdk_settings"]["agent"]["tools"][0]["needs_approval"] is (
            not originally_unused
        )
        assert state["sdk_settings"]["agent"]["approval_policy"] == (
            "never" if originally_unused else None
        )
        before = deepcopy(state)
        current = Agent(model="gpt-5.4", tools=[write_tool(effects)])
        requests: list[str] = []
        request = Engine._request

        async def track(engine: Engine, method: str, params: dict[str, Any]) -> Any:
            requests.append(method)
            assert method != "open", "Missing bindings reached native open"
            return await request(engine, method, params)

        monkeypatch.setattr(Engine, "_request", track)
        with pytest.raises(RunError, match="approval_handler") as caught:
            if route in ("session", "stored"):
                options: dict[str, Any] = (
                    {"state": state}
                    if route == "session"
                    else {"storage": storage, "session_id": state.session_id}
                )
                async with current.session(environment=None, **options):
                    pytest.fail("Missing reviewer opened the checkpoint")
            elif route == "run":
                await current.run("blocked", state=state, environment=None)
            elif route == "stream":
                async with aclosing(
                    current.stream("blocked", state=state, environment=None)
                ) as events:
                    async for _ in events:
                        pytest.fail("Missing reviewer produced an event")
            elif route in ("engine_run", "engine_stream"):
                async with Engine() as engine:
                    if route == "engine_run":
                        await engine.run(current, "blocked", state=state, environment=None)
                    else:
                        async with aclosing(
                            engine.stream(current, "blocked", state=state, environment=None)
                        ) as events:
                            async for _ in events:
                                pytest.fail("Missing reviewer produced an engine event")
            else:
                await current.run(
                    "blocked", store=storage, conversation_id=state.session_id, environment=None
                )
        assert caught.value.code == "session_bindings_required"
        assert "open" not in requests
        assert mock_model.requests == []
        assert effects == reviews == []
        assert state == before
        async with storage.lock(state.session_id) as record:
            assert record.state == before

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("missing", ["tool", "hooks"])
@pytest.mark.parametrize("stored", [False, True], ids=["raw", "stored"])
def test_v1_other_explicit_bindings_are_required(
    mock_model: MockModel, workspace: Path, missing: str, stored: bool
) -> None:
    async def run() -> None:
        effects: list[str] = []
        original = Agent(
            model="gpt-5.4",
            tools=[write_tool(effects)],
            hooks=[Hook(event="PreToolUse", command="false")] if missing == "hooks" else [],
        )
        storage = InMemorySessionStorage()
        state = await checkpoint(
            original,
            storage,
            environment=LocalEnvironment(workspace_directory=workspace)
            if missing == "hooks"
            else None,
        )
        if missing == "hooks":
            assert state["sdk_settings"]["needs_hooks"] is True
            assert state["sdk_settings"]["agent"]["hooks"] == []
        current = replace(
            original,
            tools=[replace(write_tool(effects), name="other")]
            if missing == "tool"
            else original.tools,
            hooks=[],
        )
        options: dict[str, Any] = (
            {"storage": storage, "session_id": state.session_id} if stored else {"state": state}
        )
        with pytest.raises(RunError, match="write" if missing == "tool" else "hooks") as caught:
            async with current.session(environment=None, **options):
                pytest.fail("A saved live binding was discarded")
        assert caught.value.code == "session_bindings_required"
        assert mock_model.requests == []
        assert effects == []
        environment = (
            LocalEnvironment(workspace_directory=workspace) if missing == "hooks" else None
        )
        async with original.session(environment=environment, **options) as resumed:
            assert resumed.snapshot() is not None
            if missing == "tool":
                mock_model.call("write", {}, call_id="rebound-write")
                mock_model.reply("written")
                result = await resumed.run("Use the rebound tool")
                assert result.output_text == "written"
        assert len(mock_model.requests) == (2 if missing == "tool" else 0)
        assert effects == (["write"] if missing == "tool" else [])

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("stored", [False, True], ids=["raw", "stored"])
@pytest.mark.parametrize("originally_unused", [False, True], ids=["required", "unused-never"])
def test_v1_resume_uses_current_reviewer_not_saved_callback(
    mock_model: MockModel, stored: bool, originally_unused: bool
) -> None:
    async def run() -> None:
        effects: list[str] = []
        previous: list[object] = []
        current_reviews: list[ApprovalRequest] = []

        def old_review(request: object) -> bool:
            previous.append(request)
            return True

        def current_review(request: ApprovalRequest) -> bool:
            current_reviews.append(request)
            return False

        storage = InMemorySessionStorage()
        original = Agent(
            model="gpt-5.4",
            tools=[write_tool(effects, needs_approval=not originally_unused)],
            approval_handler=old_review,
            approval_policy="never" if originally_unused else None,
        )
        state = await checkpoint(original, storage)
        mock_model.call("write", {}, call_id="resume_write")
        mock_model.reply("continued" if originally_unused else "denied")
        current = replace(original, approval_handler=current_review)
        options: dict[str, Any] = (
            {"storage": storage, "session_id": state.session_id} if stored else {"state": state}
        )
        result = await current.run("review this", environment=None, **options)
        assert result.output_text == ("continued" if originally_unused else "denied")
        assert len(current_reviews) == (0 if originally_unused else 1)
        if not originally_unused:
            assert current_reviews[0].kind == "function_tool"
            assert current_reviews[0].call_id == "resume_write"
        assert previous == []
        assert effects == (["write"] if originally_unused else [])
        assert len(mock_model.requests) == 2
        assert result.state["version"] == result.state["sdk_settings"]["version"] == 1
        assert result.state["sdk_settings"]["needs_approval_handler"] is True

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("stored", [False, True], ids=["raw", "stored"])
def test_v1_bindings_do_not_require_identical_current_policy(
    mock_model: MockModel, stored: bool
) -> None:
    async def run() -> None:
        effects: list[str] = []
        original = Agent(
            model="gpt-5.4",
            tools=[write_tool(effects, needs_approval=True)],
            approval_handler=lambda _: True,
        )
        storage = InMemorySessionStorage()
        state = await checkpoint(original, storage)
        current = replace(
            original,
            instructions="Current instructions",
            approval_policy="never",
            tools=[write_tool(effects)],
            approval_handler=lambda _: False,
        )
        options: dict[str, Any] = (
            {"storage": storage, "session_id": state.session_id} if stored else {"state": state}
        )
        async with current.session(environment=None, **options) as resumed:
            assert resumed.snapshot() is not None
        assert mock_model.requests == []
        assert effects == []

    asyncio.run(asyncio.wait_for(run(), 30))


def test_native_only_public_snapshot_remains_compatible(mock_model: MockModel) -> None:
    async def run() -> None:
        agent = Agent(model="gpt-5.4")
        mock_model.reply("seed")
        first = await agent.run("first", environment=None)
        state = ConversationState.from_json(first.state.to_json())
        assert state["version"] == 1 and "sdk_settings" not in state
        mock_model.reply("continued")
        result = await replace(agent, instructions="Current instructions").run(
            "next", state=state, environment=None
        )
        assert result.output_text == "continued"
        assert len(mock_model.requests) == 2

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("rebound", [False, True], ids=["missing", "bound"])
def test_v1_optional_tool_policy_default_keeps_required_reviewer(
    mock_model: MockModel, rebound: bool
) -> None:
    async def run() -> None:
        effects: list[str] = []
        original = Agent(
            model="gpt-5.4",
            tools=[write_tool(effects, needs_approval=True)],
            approval_handler=lambda _: True,
        )
        state = await checkpoint(original, InMemorySessionStorage())
        # This is a compatibility projection, not output attributed to an older writer.
        # The existing reader defaults an omitted optional tool_policies field to {}.
        del state["sdk_settings"]["tool_policies"]
        current = replace(
            original,
            tools=[write_tool(effects)],
            approval_handler=(lambda _: False) if rebound else None,
        )
        if rebound:
            async with current.session(state=state, environment=None):
                pass
        else:
            with pytest.raises(RunError, match="approval_handler") as caught:
                async with current.session(state=state, environment=None):
                    pytest.fail("An optional field default discarded the required callback")
            assert caught.value.code == "session_bindings_required"
        assert mock_model.requests == []
        assert effects == []

    asyncio.run(asyncio.wait_for(run(), 30))
