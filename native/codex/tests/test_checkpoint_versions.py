"""Protect presentation preferences at both SDK and native reader boundaries."""

import asyncio
import json
import os
from copy import deepcopy
from pathlib import Path
from typing import Any, Literal

import pytest

from openai_agents.codex import (
    Agent,
    ConversationState,
    Engine,
    InMemorySessionStorage,
    ModelProvider,
    RunError,
    SQLiteSessionStorage,
    function_tool,
)
from openai_agents.codex.engine import _prepare_session
from openai_agents.codex.testing import MockModel


@pytest.mark.parametrize("route", ["raw", "storage"])
@pytest.mark.parametrize("options", [{}, {"tool_mode": "direct"}], ids=["default", "explicit"])
def test_direct_checkpoint_versions_block_native_rollback_and_resume(
    mock_model: MockModel, tmp_path: Path, route: Literal["raw", "storage"], options: dict[str, Any]
) -> None:
    calls: list[int] = []

    @function_tool
    def observe(value: int) -> str:
        calls.append(value)
        return str(value)

    mock_model.reply("Before.")

    async def run() -> None:
        agent = Agent(model="fixture", tools=[observe], **options)
        storage = SQLiteSessionStorage(tmp_path / "session.db") if route == "storage" else None
        first = await agent.run("Start.", storage=storage, environment=None)
        saved = ConversationState.from_json(first.state.to_json())
        original = saved.to_json()
        assert saved["version"] == saved["sdk_settings"]["version"] == 4
        params, _ = _prepare_session(agent, None, saved)
        # Earlier explicit-state Python readers pass this header to the same native gate.
        async with Engine() as native:
            with pytest.raises(RunError, match="unsupported state version") as error:
                await native._request("open", params)
            assert error.value.code == "invalid_state"
        assert len(mock_model.requests) == 1
        mock_model.call("observe", {"value": 7})
        mock_model.reply("After.")
        resume = (
            {"storage": storage, "session_id": first.session_id}
            if storage is not None
            else {"state": saved}
        )
        result = await agent.run("Continue.", environment=None, **resume)
        assert result.final_output == "After."
        assert result.state["version"] == result.state["sdk_settings"]["version"] == 4
        assert saved.to_json() == original

    asyncio.run(run())
    assert calls == [7]


@pytest.mark.parametrize("route", ["raw", "storage"])
def test_prepared_checkpoints_are_guarded_without_inventing_raw_state(
    mock_model: MockModel, route: Literal["raw", "storage"]
) -> None:
    async def run() -> None:
        storage = InMemorySessionStorage() if route == "storage" else None
        agent = Agent(model="fixture")
        async with agent.session(storage=storage, environment=None) as session:
            saved = session.snapshot()
            if storage is None:
                # An unstarted raw session has never emitted a checkpoint.
                assert saved is None
                return
            assert saved is not None
            assert saved["version"] == saved["sdk_settings"]["version"] == 4
            identity = session.id
        if storage is not None:
            async with storage.lock(identity) as record:
                assert record.state is not None
                assert record.state["version"] == record.state["sdk_settings"]["version"] == 4
        resume = (
            {"storage": storage, "session_id": identity}
            if storage is not None
            else {"state": saved}
        )
        async with agent.session(environment=None, **resume) as session:
            restored = session.snapshot()
            assert restored is not None and restored["version"] == 4

    asyncio.run(run())
    assert not mock_model.requests


@pytest.mark.parametrize("damage", ["missing", "mismatched"])
def test_presentation_header_cannot_be_unwrapped_without_matching_settings(
    mock_model: MockModel, damage: str
) -> None:
    mock_model.reply("Before.")

    async def run() -> None:
        agent = Agent(model="fixture")
        saved = (await agent.run("Start.", environment=None)).state
        malformed = ConversationState.from_json(saved.to_json())
        if damage == "missing":
            malformed.pop("sdk_settings")
        else:
            malformed["sdk_settings"]["version"] = 1
        with pytest.raises(RunError) as error:
            await agent.run("Continue.", state=malformed, environment=None)
        assert error.value.code == "invalid_state"

    asyncio.run(run())
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("route", ["raw", "storage"])
@pytest.mark.parametrize("version", [1, 2, 3])
def test_prior_settings_resume_and_upgrade_with_current_bindings(
    mock_model: MockModel, route: Literal["raw", "storage"], version: int
) -> None:
    # SDK metadata was captured from settings_for at the recorded previous commit.
    # The pinned native producer still emits version 1; wrap it using that metadata
    # through the unchanged legacy serialization branch, without editing its history.
    fixture = json.loads(
        (
            Path(__file__).with_name("fixtures") / "tool_presentation_legacy_settings.json"
        ).read_text()
    )
    legacy_settings = fixture["settings"][str(version)]
    calls: list[str] = []

    def kept(value: str) -> str:
        calls.append(value)
        return value

    async def run() -> None:
        agent = Agent(
            model="fixture", tools=[function_tool(kept, policy_timeout=5)] if version == 2 else []
        )
        async with Engine() as producer:
            params, _ = _prepare_session(agent, None, None)
            await producer._request("open", params)
            saved = ConversationState(await producer._request("prepare", {}))
            producer._settings = deepcopy(legacy_settings)
            producer._save_settings(saved)
        assert saved["version"] == saved["sdk_settings"]["version"] == version
        original = saved.to_json()
        storage = InMemorySessionStorage()
        async with storage.lock("legacy") as record:
            record.state = saved
        resume = (
            {"storage": storage, "session_id": "legacy"} if route == "storage" else {"state": saved}
        )
        if version == 3:
            with pytest.raises(RunError, match="Supply provider=") as error:
                await agent.run("Missing provider.", environment=None, **resume)
            assert error.value.code == "session_bindings_required"
        if version == 2:
            with pytest.raises(RunError, match="policy_timeout"):
                await Agent(model="fixture", tools=[function_tool(kept)]).run(
                    "Missing policy.", environment=None, **resume
                )
        assert not mock_model.requests
        provider = (
            ModelProvider(base_url=os.environ["OPENAI_BASE_URL"], api_key="synthetic-legacy")
            if version == 3
            else None
        )
        if version == 2:
            mock_model.call("kept", {"value": "legacy"})
        mock_model.reply("Continued.")
        result = await agent.run("Continue.", environment=None, provider=provider, **resume)
        expected = 6 if version == 3 else 5 if version == 2 else 4
        assert result.state["version"] == result.state["sdk_settings"]["version"] == expected
        assert result.final_output == "Continued."
        assert saved.to_json() == original

    asyncio.run(run())
    assert calls == (["legacy"] if version == 2 else [])


@pytest.mark.parametrize("damage", ["missing", "empty"])
def test_policy_checkpoint_still_requires_its_policy_metadata(
    mock_model: MockModel, damage: str
) -> None:
    def kept(value: str) -> str:
        return value

    mock_model.reply("Before.")

    async def run() -> None:
        guarded = Agent(model="fixture", tools=[function_tool(kept, policy_timeout=5)])
        saved = (await guarded.run("Start.", environment=None)).state
        assert saved["version"] == saved["sdk_settings"]["version"] == 5
        malformed = ConversationState.from_json(saved.to_json())
        if damage == "missing":
            malformed["sdk_settings"].pop("tool_policies")
        else:
            malformed["sdk_settings"]["tool_policies"] = {}
        unguarded = Agent(model="fixture", tools=[function_tool(kept)])
        with pytest.raises(RunError, match="Missing tool policy requirements") as error:
            await unguarded.run("Continue.", state=malformed, environment=None)
        assert error.value.code == "invalid_state"

    asyncio.run(run())
    assert len(mock_model.requests) == 1
