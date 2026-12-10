from __future__ import annotations

import asyncio

import pytest

from openai_agents.codex import Agent, FunctionTool, Runner, RunResult


def test_manager_receives_specialist_returns_and_continues(mock_model):
    mock_model.call("research", {"input": "Find the evidence."})
    mock_model.reply("Verified evidence.")
    mock_model.call("slides", {"input": "Build slides from Verified evidence."})
    mock_model.reply("Slides ready.")
    mock_model.reply("Delivered.")
    results: list[RunResult] = []

    def collect(result: RunResult) -> str:
        results.append(result)
        assert result.final_output is not None
        return result.final_output

    research = Agent(model="fixture", instructions="Research only.", subagents=False)
    slides = Agent(model="fixture", instructions="Build slides only.", subagents=False)
    research_tool = research.as_tool("research", "Find evidence.", custom_output_extractor=collect)
    assert isinstance(research_tool, FunctionTool)
    manager = Agent(
        model="fixture",
        tools=[
            research_tool,
            slides.as_tool("slides", "Build slides.", custom_output_extractor=collect),
        ],
        subagents=False,
    )
    result = asyncio.run(asyncio.wait_for(Runner.run(manager, "Prepare slides."), timeout=20))
    assert result.final_output == "Delivered."
    assert len({r.state.thread_id for r in [result, *results]}) == 3
    assert [r.final_output for r in results] == ["Verified evidence.", "Slides ready."]
    requests = mock_model.requests
    assert len(requests) == 5
    assert "Verified evidence." in str(requests[2]["input"])
    assert "Build slides from Verified evidence." in str(requests[3]["input"])
    assert "Slides ready." in str(requests[4]["input"])
    assert "Find the evidence." not in str(requests[3]["input"])
    for index in (1, 3):
        assert "exec_command" not in str(requests[index]["tools"])
        assert "collaboration" not in str(requests[index]["tools"])


def test_reusing_tool_starts_independent_conversations(mock_model):
    mock_model.call("specialist", {"input": "First isolated request."})
    mock_model.reply("First private answer.")
    mock_model.call("specialist", {"input": "Second isolated request."})
    mock_model.reply("Second answer.")
    mock_model.reply("Finished.")
    results: list[RunResult] = []

    async def collect(result: RunResult) -> str:
        results.append(result)
        assert result.final_output is not None
        return result.final_output

    specialist = Agent(model="fixture", instructions="Only specialist instructions.")
    returning = specialist.as_tool(
        "specialist", "Answer independently.", custom_output_extractor=collect
    )
    manager = Agent(model="fixture", instructions="Only manager instructions.", tools=[returning])
    asyncio.run(asyncio.wait_for(manager.run("Manage both requests."), timeout=20))
    assert len(results) == 2
    assert results[0].state.thread_id != results[1].state.thread_id
    second = str(mock_model.requests[3]["input"])
    assert "Second isolated request." in second
    assert "First private answer." not in second
    assert "First isolated request." not in second
    assert "Only manager instructions." not in second
    assert "Only specialist instructions." in str(mock_model.requests[3])


def test_outer_and_child_approvals_keep_their_own_identity(mock_model):
    from openai_agents.codex import function_tool

    effects: list[str] = []
    outer_reviews = []
    child_reviews = []

    @function_tool(needs_approval=True)
    def publish() -> str:
        effects.append("published")
        return "Published."

    mock_model.call("specialist", {"input": "Denied request."}, call_id="denied")
    mock_model.call("specialist", {"input": "Allowed request."}, call_id="allowed")
    mock_model.call("publish", {}, call_id="child_publish")
    mock_model.reply("Publication rejected.")
    mock_model.reply("Finished.")

    async def run():
        reviewing = asyncio.Event()
        release = asyncio.Event()

        async def review_outer(request):
            outer_reviews.append(request)
            if request.call_id == "allowed":
                reviewing.set()
                await release.wait()
                return True
            return False

        def review_child(request):
            child_reviews.append(request)
            return False

        child = Agent(model="fixture", tools=[publish], approval_handler=review_child)
        manager = Agent(
            model="fixture",
            tools=[child.as_tool("specialist", "Review publication.", needs_approval=True)],
            approval_handler=review_outer,
        )
        pending = asyncio.create_task(manager.run("Review both requests."))
        await reviewing.wait()
        assert len(mock_model.requests) == 2
        assert not child_reviews
        release.set()
        return await pending

    result = asyncio.run(asyncio.wait_for(run(), timeout=20))
    assert result.final_output == "Finished."
    assert [r.call_id for r in outer_reviews] == ["denied", "allowed"]
    assert [r.call_id for r in child_reviews] == ["child_publish"]
    assert all(r.thread_id == result.state.thread_id for r in outer_reviews)
    assert child_reviews[0].thread_id != result.state.thread_id
    assert "Rejected by application" in str(mock_model.requests[3]["input"])
    assert not effects
    assert len(mock_model.requests) == 5


def test_child_failure_propagates_without_retry_and_tool_remains_reusable(mock_model):
    from openai_agents.codex import ToolError, function_tool

    calls: list[str] = []

    @function_tool
    def retrieve() -> str:
        calls.append("retrieval")
        raise ValueError("Retrieval failed.")

    mock_model.call("specialist", {"input": "Retrieve evidence."}, call_id="delegate")
    mock_model.call("retrieve", {}, call_id="retrieve")
    child = Agent(model="fixture", tools=[retrieve])
    manager = Agent(model="fixture", tools=[child.as_tool("specialist", "Retrieve evidence.")])

    async def run():
        with pytest.raises(ToolError) as error:
            await manager.run("Research.")
        assert error.value.tool_name == "specialist"
        assert error.value.call_id == "delegate"
        cause = error.value.__cause__
        assert isinstance(cause, ToolError)
        assert cause.tool_name == "retrieve"
        assert isinstance(cause.__cause__, ValueError)
        mock_model.call("specialist", {"input": "Answer without retrieval."})
        mock_model.reply("No retrieval attempted.")
        mock_model.reply("Finished.")
        return await manager.run("Try a different request.")

    assert asyncio.run(asyncio.wait_for(run(), timeout=20)).final_output == "Finished."
    assert calls == ["retrieval"]
    assert len(mock_model.requests) == 5


def test_trusted_extractor_rejects_incomplete_specialist_output(mock_model):
    from openai_agents.codex import ToolError

    mock_model.call("research", {"input": "Verify all evidence."})
    mock_model.reply("Retrieval incomplete.")
    seen: list[RunResult] = []

    def verify(result: RunResult) -> str:
        seen.append(result)
        raise ValueError("Evidence remains unprocessed.")

    child = Agent(model="fixture")
    manager = Agent(
        model="fixture",
        tools=[child.as_tool("research", "Verify evidence.", custom_output_extractor=verify)],
    )

    async def run():
        with pytest.raises(ToolError) as error:
            await manager.run("Prepare a verified report.")
        assert isinstance(error.value.__cause__, ValueError)

    asyncio.run(asyncio.wait_for(run(), timeout=20))
    assert len(seen) == 1
    assert seen[0].final_output == "Retrieval incomplete."
    assert len(mock_model.requests) == 2


# Controlled suspension exercises callback cancellation and cleanup in the stock engine.
@pytest.mark.parametrize("stop", ["session", "task", "deadline"])
def test_stop_waits_for_child_cleanup_and_preserves_completed_effects(mock_model, stop):
    from openai_agents.codex import RunError, function_tool

    effects: list[str] = []
    mock_model.call("specialist", {"input": "Record then wait."})
    mock_model.call("record", {})
    mock_model.call("wait", {})

    async def run():
        started = asyncio.Event()
        cleaning = asyncio.Event()
        release_cleanup = asyncio.Event()
        finished = asyncio.Event()

        @function_tool
        def record() -> str:
            effects.append("recorded")
            return "Recorded."

        @function_tool
        async def wait() -> str:
            started.set()
            try:
                await asyncio.Future()
            finally:
                cleaning.set()
                await release_cleanup.wait()
                finished.set()
            return "Done."

        child = Agent(model="fixture", tools=[record, wait])
        manager = Agent(model="fixture", tools=[child.as_tool("specialist", "Record then wait.")])
        async with manager.session() as session:
            pending = asyncio.create_task(session.run("Delegate."))
            await started.wait()
            if stop == "session":
                stopping = asyncio.create_task(session.cancel())
            elif stop == "deadline":
                stopping = asyncio.create_task(asyncio.wait_for(pending, timeout=0))
            else:
                pending.cancel()
                stopping = pending
            await cleaning.wait()
            assert not pending.done()
            assert not stopping.done()
            assert not finished.is_set()
            release_cleanup.set()
            if stop == "session":
                await stopping
                with pytest.raises(RunError) as error:
                    await pending
                assert error.value.code == "turn_aborted"
            elif stop == "deadline":
                with pytest.raises(TimeoutError):
                    await stopping
                assert pending.cancelled()
            else:
                with pytest.raises(asyncio.CancelledError):
                    await pending
            assert finished.is_set()
            assert effects == ["recorded"]
            assert session.snapshot() is not None
            assert len(mock_model.requests) == 3
            mock_model.reply("Stopped; retaining the recorded effect.")
            result = await session.run("Stop work; do not replay.")
            assert result.final_output == "Stopped; retaining the recorded effect."
        assert effects == ["recorded"]
        assert len(mock_model.requests) == 4

    asyncio.run(asyncio.wait_for(run(), timeout=20))


def test_child_uses_explicit_workspace_and_its_own_native_approval(mock_model, tmp_path):
    parent_workspace = tmp_path / "manager"
    child_workspace = tmp_path / "specialist"
    parent_workspace.mkdir()
    child_workspace.mkdir()
    reviews = []
    mock_model.call("specialist", {"input": "Request the operation."})
    mock_model.call(
        "exec_command",
        {
            "cmd": "touch requested",
            "sandbox_permissions": "require_escalated",
            "justification": "Create the requested file",
        },
        call_id="child_operation",
    )
    mock_model.reply("Operation denied.")
    mock_model.reply("Finished.")

    def deny_child(request):
        reviews.append(request)
        return False

    def unexpected_parent_review(request):
        raise AssertionError(request)

    child = Agent(model="fixture", approval_handler=deny_child)
    manager = Agent(
        model="fixture",
        tools=[child.as_tool("specialist", "Request an operation.", workspace=child_workspace)],
        approval_handler=unexpected_parent_review,
    )
    result = asyncio.run(
        asyncio.wait_for(manager.run("Delegate.", workspace=parent_workspace), timeout=20)
    )
    assert result.final_output == "Finished."
    assert len(reviews) == 1
    assert reviews[0].call_id == "child_operation"
    assert reviews[0].thread_id != result.state.thread_id
    assert reviews[0].details["cwd"] == str(child_workspace)
    assert not (child_workspace / "requested").exists()
    assert not (parent_workspace / "requested").exists()


def test_model_arguments_cannot_grant_child_configuration(mock_model):
    from pydantic import ValidationError

    from openai_agents.codex import ToolError

    mock_model.call("specialist", {"input": "Work.", "workspace": "/untrusted"})
    child = Agent(model="fixture")
    manager = Agent(model="fixture", tools=[child.as_tool("specialist", "Work independently.")])

    async def run():
        with pytest.raises(ToolError) as error:
            await manager.run("Delegate.")
        assert isinstance(error.value.__cause__, ValidationError)

    asyncio.run(asyncio.wait_for(run(), timeout=20))
    assert len(mock_model.requests) == 1


def test_cancellation_during_approval_does_not_start_child(mock_model):
    from openai_agents.codex import RunError

    mock_model.call("specialist", {"input": "Wait for authorization."})
    approvals = []

    async def run():
        entered = asyncio.Event()
        cancelled = asyncio.Event()

        async def approve(request):
            approvals.append(request)
            entered.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
            return True

        child = Agent(model="fixture")
        manager = Agent(
            model="fixture",
            tools=[child.as_tool("specialist", "Wait for authorization.", needs_approval=True)],
            approval_handler=approve,
        )
        async with manager.session() as session:
            pending = asyncio.create_task(session.run("Delegate."))
            await entered.wait()
            await session.cancel()
            with pytest.raises(RunError) as error:
                await pending
            assert error.value.code == "turn_aborted"
            assert cancelled.is_set()
            assert len(mock_model.requests) == 1
            mock_model.reply("Cancelled.")
            await session.run("Do not delegate.")
        assert len(approvals) == 1
        assert len(mock_model.requests) == 2

    asyncio.run(asyncio.wait_for(run(), timeout=20))


@pytest.mark.parametrize("accept_empty", [False, True])
def test_absent_final_text_requires_explicit_acceptance(mock_model, accept_empty):
    from openai_agents.codex import EngineError, ToolError, function_tool

    @function_tool
    def evidence() -> str:
        return "Earlier tool output must not replace missing final text."

    mock_model.call("specialist", {"input": "Return empty text after retrieving evidence."})
    mock_model.call("evidence", {})
    mock_model.reply("")
    results: list[RunResult] = []

    def accept(result: RunResult) -> str:
        results.append(result)
        assert result.final_output is None
        return ""

    child = Agent(model="fixture", tools=[evidence])
    manager = Agent(
        model="fixture",
        tools=[
            child.as_tool(
                "specialist",
                "Return text.",
                custom_output_extractor=accept if accept_empty else None,
            )
        ],
    )

    async def run():
        if accept_empty:
            mock_model.reply("Received empty text.")
            result = await manager.run("Delegate.")
            assert result.final_output == "Received empty text."
        else:
            with pytest.raises(ToolError) as error:
                await manager.run("Delegate.")
            assert isinstance(error.value.__cause__, EngineError)
            assert str(error.value.__cause__) == "Agent tool completed without a final message"

    asyncio.run(asyncio.wait_for(run(), timeout=20))
    assert len(mock_model.requests) == (4 if accept_empty else 3)
    if accept_empty:
        assert len(results) == 1
        output = next(
            item["output"]
            for item in mock_model.requests[-1]["input"]
            if item["type"] == "function_call_output"
        )
        assert output == ""


@pytest.mark.parametrize("fail", [False, True])
def test_child_session_closes_before_return_or_failure(mock_model, fail):
    from openai_agents.codex import EngineError, Session, ToolError, function_tool

    # Observe the public session lifecycle without replacing the engine or Runner.
    sessions: list[Session] = []

    class ObservedAgent(Agent):
        def session(self, **kwargs):
            session = super().session(**kwargs)
            sessions.append(session)
            return session

    @function_tool
    def retrieve() -> str:
        raise ValueError("Retrieval failed.")

    mock_model.call("specialist", {"input": "Answer."})
    if fail:
        mock_model.call("retrieve", {})
    else:
        mock_model.reply("Answer ready.")
        mock_model.reply("Finished.")

    async def collect(result: RunResult) -> str:
        with pytest.raises(EngineError, match="closed"):
            await sessions[0].run("Must not start another turn.")
        assert result.final_output is not None
        return result.final_output

    child = ObservedAgent(model="fixture", tools=[retrieve])
    manager = Agent(
        model="fixture",
        tools=[child.as_tool("specialist", "Answer.", custom_output_extractor=collect)],
    )

    async def run():
        if fail:
            with pytest.raises(ToolError):
                await manager.run("Delegate.")
        else:
            assert (await manager.run("Delegate.")).final_output == "Finished."
        assert len(sessions) == 1
        with pytest.raises(EngineError, match="closed"):
            await sessions[0].run("Must not start another turn.")

    asyncio.run(asyncio.wait_for(run(), timeout=20))


def test_child_refusal_without_final_text_fails_without_dispatch_retry(mock_model):
    from openai_agents.codex import EngineError, ToolError

    mock_model.call("specialist", {"input": "Request the unavailable work."})
    mock_model.respond(
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "refusal", "refusal": "Cannot complete this request."}],
        }
    )
    child = Agent(model="fixture")
    manager = Agent(model="fixture", tools=[child.as_tool("specialist", "Do the requested work.")])

    async def run():
        with pytest.raises(ToolError) as error:
            await manager.run("Delegate.")
        assert isinstance(error.value.__cause__, EngineError)
        assert str(error.value.__cause__) == "Agent tool completed without a final message"

    asyncio.run(asyncio.wait_for(run(), timeout=20))
    assert len(mock_model.requests) == 2


@pytest.mark.parametrize("limit", [-1, True, 1.5])
def test_agent_tool_rejects_invalid_turn_limit(limit):
    with pytest.raises(ValueError, match="max_turns"):
        Agent(model="fixture").as_tool("specialist", "Answer.", max_turns=limit)


def test_agent_tool_turn_limit_is_independent_of_manager(mock_model):
    from openai_agents.codex import MaxTurnsExceeded, ToolError, function_tool

    @function_tool
    async def lookup() -> str:
        return "Evidence."

    mock_model.call("specialist", {"input": "Find evidence."})
    mock_model.call("lookup", {})
    child = Agent(model="fixture", tools=[lookup])
    manager = Agent(
        model="fixture", tools=[child.as_tool("specialist", "Find evidence.", max_turns=1)]
    )
    with pytest.raises(ToolError) as failure:
        asyncio.run(manager.run("Delegate.", max_turns=8))
    assert isinstance(failure.value.__cause__, MaxTurnsExceeded)
    assert len(mock_model.requests) == 2
