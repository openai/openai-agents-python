import asyncio
from pathlib import Path
from typing import cast

import pytest

from openai_agents.codex import (
    Agent,
    EngineError,
    InMemorySessionStorage,
    ModelInput,
    RunError,
    RunHooks,
    Session,
    SQLiteSessionStorage,
    function_tool,
)
from openai_agents.codex.testing import MockModel


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_rejection_blocks_submission_and_keeps_history_unchanged(
    mock_model: MockModel, tmp_path: Path, stream: bool
) -> None:
    rejected = "  private prompt\n"
    checked: list[str] = []
    writes: list[str] = []
    starts: list[Agent] = []

    async def check(prompt: str) -> bool:
        checked.append(prompt)
        return prompt != rejected

    class Watch(RunHooks):
        async def on_agent_start(self, context, agent):
            assert context is None
            starts.append(agent)

    @function_tool
    def reserve() -> str:
        writes.append("booked")
        return "receipt"

    agent = Agent(model="test", tool_mode="direct", tools=[reserve])
    storage = SQLiteSessionStorage(tmp_path / "session.sqlite")
    mock_model.call("reserve", {})
    mock_model.reply("Done")
    mock_model.reply("Next")

    async def exercise() -> None:
        async with agent.session(storage=storage, input_guardrail=check, hooks=Watch()) as session:
            before = session.snapshot()
            with pytest.raises(RunError) as denied:
                if stream:
                    async for _ in session.stream(rejected):
                        pytest.fail("A rejected prompt must produce no events")
                else:
                    await session.run(rejected)
            error = denied.value
            assert error.code == "input_rejected" and error.retryable is False
            assert error.turn_id is None and not error.new_items and not error.usage.responses
            assert "private prompt" not in str(error) + repr(vars(error))
            assert not mock_model.requests and not writes and not starts
            assert checked == [rejected]
            assert session.snapshot() == before
            async with storage.lock(session.id) as saved:
                assert saved.state == before

            result = await session.run("Book once")
            assert result.final_output == "Done"
            assert starts == [agent] and writes == ["booked"]
            assert checked == [rejected, "Book once"]

        with pytest.raises(RunError, match="input_guardrail"):
            await agent.run("Continue", storage=storage, session_id=session.id)
        result = await agent.run(
            "Continue", storage=storage, session_id=session.id, input_guardrail=check
        )
        assert result.final_output == "Next" and checked == [rejected, "Book once", "Continue"]
        assert len(mock_model.requests) == 3 and writes == ["booked"]
        assert "private prompt" not in result.state.to_json() + str(mock_model.requests)
        assert "receipt" in str(mock_model.requests[-1]["input"])

    asyncio.run(exercise())


def test_retry_and_handoff_check_the_original_prompt_once(mock_model: MockModel) -> None:
    receiver = Agent(name="Help", model="specialist")
    agent = Agent(model="test", tool_mode="direct", handoffs=[receiver])
    storage = InMemorySessionStorage()
    checked: list[str] = []
    prompt = "  Help me.\n"

    def check(text: str) -> bool:
        checked.append(text)
        return text != "private handoff prompt"

    def edit(data: ModelInput) -> ModelInput:
        data.input.append({"role": "user", "content": "Temporary note."})
        return data

    mock_model.events(
        {"type": "response.created", "response": {"id": "retry"}},
        {
            "type": "response.failed",
            "response": {"id": "retry", "error": {"code": "server_error", "message": "Retry"}},
        },
    )
    mock_model.call("transfer_to_help", {})
    mock_model.reply("Accepted")
    mock_model.reply("Rejected answer")

    async def exercise() -> None:
        result = await agent.stream(
            prompt,
            storage=storage,
            input_guardrail=check,
            model_input_filter=edit,
            output_guardrail=lambda _: True,
        ).get_final_result()
        assert result.final_output == "Accepted" and checked == [prompt]
        assert [r["model"] for r in mock_model.requests] == ["test", "test", "specialist"]
        assert all("Temporary note." in str(r["input"]) for r in mock_model.requests)
        assert "Temporary note." not in result.state.to_json()
        with pytest.raises(RunError, match="input_guardrail"):
            await receiver.run("Continue", state=result.state, output_guardrail=lambda _: True)
        with pytest.raises(RunError, match="output_guardrail"):
            async with Session.resume(result.session_id, storage=storage, input_guardrail=check):
                pass
        async with Session.resume(
            result.session_id,
            storage=storage,
            input_guardrail=check,
            output_guardrail=lambda _: False,
        ) as session:
            with pytest.raises(RunError) as denied:
                await session.run("private handoff prompt")
            assert denied.value.code == "input_rejected"
            assert denied.value.state == session.snapshot() == result.state
            assert len(mock_model.requests) == 3
            with pytest.raises(RunError) as rejected:
                await session.run("Next")
            assert rejected.value.code == "output_rejected" and rejected.value.state is not None
            assert "Rejected answer" not in rejected.value.state.to_json()
            assert "private handoff prompt" not in str(mock_model.requests[-1]["input"])
        assert checked == [prompt, "private handoff prompt", "Next"]

    asyncio.run(exercise())


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_failed_input_check_precedes_the_model_filter(mock_model: MockModel, stream: bool) -> None:
    def check(text: str) -> bool:
        if stream:
            return cast(bool, 1)
        raise ValueError(text)

    def unexpected(_data: ModelInput) -> ModelInput:
        pytest.fail("A failed guardrail must not reach the model filter")

    async def exercise() -> None:
        agent = Agent(model="test")
        with pytest.raises(RunError) as failed:
            if stream:
                await agent.stream(
                    "private prompt", input_guardrail=check, model_input_filter=unexpected
                ).get_final_result()
            else:
                await agent.run(
                    "private prompt", input_guardrail=check, model_input_filter=unexpected
                )
        error = failed.value
        assert error.code == "input_guardrail_failed" and error.retryable is False
        assert error.state is error.__cause__ is error.__context__ is None
        assert "private prompt" not in str(error) + repr(vars(error))
        assert not mock_model.requests

    asyncio.run(exercise())


@pytest.mark.parametrize("stop", ["interrupt", "timeout"])
def test_stopping_during_input_check_keeps_session_usable(mock_model: MockModel, stop: str) -> None:
    async def exercise() -> None:
        entered = asyncio.Event()
        release = asyncio.Event()

        async def late_accept(text: str) -> bool:
            if text == "private prompt":
                entered.set()
                try:
                    await asyncio.Future[None]()
                except asyncio.CancelledError:
                    await release.wait()
            return True

        async with Agent(model="test").session(input_guardrail=late_accept) as session:
            run = asyncio.create_task(session.run("private prompt"))
            try:
                await entered.wait()
                with pytest.raises(EngineError, match="active turn"):
                    await session.run("Concurrent")
                if stop == "timeout":
                    with pytest.raises(asyncio.TimeoutError):
                        await asyncio.wait_for(run, timeout=0.01)
                else:
                    await session.interrupt()
                    with pytest.raises(RunError) as interrupted:
                        await run
                    assert interrupted.value.code == "turn_aborted"
                assert not mock_model.requests
            finally:
                release.set()
            mock_model.reply("Accepted")
            result = await session.run("Next")
            assert result.final_output == "Accepted"
            assert "private prompt" not in result.state.to_json()
            assert len(mock_model.requests) == 1

    asyncio.run(asyncio.wait_for(exercise(), 10))
