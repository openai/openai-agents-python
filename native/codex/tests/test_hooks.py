import asyncio
from copy import deepcopy
from dataclasses import replace

import pytest

from openai_agents.codex import (
    Agent,
    Hook,
    LocalEnvironment,
    RunError,
    SQLiteSessionStorage,
    SubagentRole,
)


def test_hook_can_block_a_native_tool(mock_model, workspace):
    mock_model.call("exec_command", {"cmd": "touch blocked"})
    mock_model.reply("Skipped.")
    agent = Agent(
        model="gpt-5.4",
        hooks=[
            Hook(event="PreToolUse", matcher="Bash", command="echo 'Read only today' >&2; exit 2"),
        ],
    )
    result = asyncio.run(agent.run("Try to write.", workspace=workspace))
    assert result.final_output == "Skipped."
    assert "Read only today" in str(mock_model.requests[-1]["input"])
    assert not (workspace / "blocked").exists()


async def run_turn(agent, stream, prompt, **kwargs):
    if stream:
        return await agent.stream(prompt, **kwargs).get_final_result()
    return await agent.run(prompt, **kwargs)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
@pytest.mark.parametrize("block", [False, True], ids=["default", "block"])
def test_pre_tool_timeout_before_and_after_resume(mock_model, workspace, tmp_path, stream, block):
    # The marker distinguishes native expiry after launch from a failure to start the hook.
    command = "printf h >> checked; exec sleep 20"
    default = Hook(event="PreToolUse", matcher="Bash", command=command, timeout=2)
    hook = replace(default, on_failure="block") if block else default

    async def exercise():
        key = None
        for turn in ("first", "second"):
            agent = Agent(model="test", hooks=[hook])
            options = {
                "environment": LocalEnvironment(workspace_directory=workspace),
                "storage": SQLiteSessionStorage(tmp_path / "hooks.db"),
                "session_id": key,
            }
            if block and key is not None:
                with pytest.raises(RunError, match="blocking") as exc:
                    await run_turn(replace(agent, hooks=[default]), stream, "Downgrade.", **options)
                assert exc.value.code == "session_bindings_required"
                assert len(mock_model.requests) == 2
            mock_model.call("exec_command", {"cmd": f"printf x >> {turn}"}, call_id=turn)
            mock_model.reply("Done.")
            if stream:
                events = [event async for event in agent.stream(turn, **options)]
                assert any(
                    event.type == "hook_completed"
                    and event.run["status"] == ("blocked" if block else "failed")
                    and any("timed out" in entry["text"] for entry in event.run["entries"])
                    for event in events
                )
                result = events[-1]
                assert result.type == "result"
            else:
                result = await agent.run(turn, **options)
            assert result.state["version"] == (11 if block else 1)
            assert result.final_output == "Done."
            key = result.session_id
            (receipt,) = (
                item["output"]
                for item in mock_model.requests[-1]["input"]
                if item.get("type") == "function_call_output" and item.get("call_id") == turn
            )
            if block:
                assert "blocked by PreToolUse hook" in receipt
                assert not (workspace / turn).exists()
            else:
                assert "Process exited with code 0" in receipt
                assert (workspace / turn).read_text() == "x"

    asyncio.run(exercise())
    assert (workspace / "checked").read_text() == "hh"
    assert len(mock_model.requests) == 4


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_resume_requires_every_blocking_hook(mock_model, workspace, stream):
    required = Hook(
        event="PreToolUse", command="check-private", matcher="Bash", timeout=2, on_failure="block"
    )
    other = replace(required, matcher="apply_patch")
    agent = Agent(model="test", hooks=[required, other])
    env = LocalEnvironment(workspace_directory=workspace)
    mock_model.reply("First.")
    mock_model.reply("Second.")

    async def exercise():
        first = await run_turn(agent, stream, "Hello.", environment=env)
        snapshot = first.state
        assert snapshot["version"] == snapshot["sdk_settings"]["version"] == 11
        assert required.command not in snapshot.to_json()
        original = deepcopy(snapshot)
        for hooks in (
            [],
            [other],
            [other, replace(required, on_failure="continue")],
            [other, replace(required, command="exit 0")],
            [other, replace(required, matcher="other")],
            [other, replace(required, timeout=10)],
        ):
            with pytest.raises(RunError, match="hook") as exc:
                await run_turn(
                    replace(agent, hooks=hooks), stream, "Retry.", environment=env, state=snapshot
                )
            assert exc.value.code == "session_bindings_required"
            assert required.command not in str(exc.value)
        assert len(mock_model.requests) == 1
        assert snapshot == original
        extra = replace(required, matcher="write_stdin")
        result = await run_turn(
            replace(agent, hooks=[extra, other, required]),
            stream,
            "Again.",
            environment=env,
            state=snapshot,
        )
        assert result.final_output == "Second."
        with pytest.raises(RunError, match="hook"):
            await run_turn(agent, stream, "Missing new rule.", environment=env, state=result.state)
        assert len(mock_model.requests) == 2

    asyncio.run(exercise())


def test_hook_policy_snapshot_preserves_other_bindings(mock_model, workspace):
    hook = Hook(event="PreToolUse", command="check", on_failure="block")
    agent = Agent(
        model="test",
        hooks=[hook, hook],
        subagent_roles={"helper": SubagentRole(description="Help.")},
    )
    env = LocalEnvironment(workspace_directory=workspace)
    mock_model.reply("Ready.")

    async def exercise():
        state = (await agent.run("Hello.", environment=env)).state
        for candidate, reason in (
            (replace(agent, hooks=[hook]), "hook"),
            (replace(agent, subagent_roles={}), "subagent role"),
        ):
            with pytest.raises(RunError, match=reason):
                await candidate.run("Resume.", environment=env, state=state)
        for value in (None, [], ["invalid"]):
            broken = deepcopy(state)
            broken["sdk_settings"]["required_blocking_hooks"] = value
            with pytest.raises(RunError) as exc:
                await agent.run("Resume.", environment=env, state=broken)
            assert exc.value.code == "invalid_state"
        broken = deepcopy(state)
        broken["version"] = broken["sdk_settings"]["version"] = 8
        with pytest.raises(RunError) as exc:
            await agent.run("Resume.", environment=env, state=broken)
        assert exc.value.code == "invalid_state"
        assert len(mock_model.requests) == 1

    asyncio.run(exercise())


def test_hook_failure_policy_requires_pre_tool_use():
    with pytest.raises(ValueError, match="PreToolUse"):
        Hook(event="PostToolUse", command="check", on_failure="block")


def test_resume_after_handoff_requires_the_receivers_blocking_hook(mock_model, workspace):
    env = LocalEnvironment(workspace_directory=workspace)
    hook = Hook(event="PreToolUse", command="check", matcher="Bash", on_failure="block")
    receiver = Agent(name="Writer", model="test", hooks=[hook])
    sender = Agent(model="test", handoffs=[receiver])
    mock_model.call("transfer_to_writer", {})
    mock_model.reply("Transferred.")
    mock_model.reply("Ready.")

    async def exercise():
        result = await sender.run("Transfer.", environment=env)
        with pytest.raises(RunError, match="hooks"):
            await replace(receiver, hooks=[]).run("Try.", environment=env, state=result.state)
        resumed = await receiver.run("Resume.", environment=env, state=result.state)
        assert resumed.final_output == "Ready."

    asyncio.run(exercise())
    assert len(mock_model.requests) == 3
