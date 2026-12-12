import asyncio
import json

import pytest

from openai_agents.codex import (
    Agent,
    Engine,
    GuardianAssessment,
    LocalEnvironment,
    RunError,
    RunHooks,
    RunResult,
    function_tool,
)


def command(model, name):
    model.call(
        "exec_command",
        {
            "cmd": f"touch {name}",
            "sandbox_permissions": "require_escalated",
            "justification": "Create the requested file",
        },
        call_id=name,
    )


@pytest.mark.parametrize("policy", ["on-request", "untrusted"])
@pytest.mark.parametrize("stream", [False, True])
def test_command_approval_identifies_each_scope(mock_model, workspace, policy, stream):
    # A forced removal prompts under both policies. Deny it in both scopes.
    marker = workspace / "marker"
    marker.touch()
    for call_id, scope in (("first", "use_default"), ("second", "require_escalated")):
        mock_model.call(
            "exec_command",
            {"cmd": "rm -f marker", "justification": "Clean up", "sandbox_permissions": scope},
            call_id=call_id,
        )
    mock_model.reply("Done.")
    approvals = []

    def deny(request):
        approvals.append(request)
        return False

    async def run():
        agent = Agent(model="offline-test", approval_policy=policy, approval_handler=deny)
        env = LocalEnvironment(workspace_directory=workspace)
        if stream:
            async for _ in agent.stream("Clean up.", environment=env):
                pass
        else:
            await agent.run("Clean up.", environment=env)

    asyncio.run(run())
    assert marker.exists()
    assert [r.kind for r in approvals] == ["command", "command"]
    ordinary, escalated = approvals
    assert ordinary.thread_id == escalated.thread_id
    assert ordinary.turn_id == escalated.turn_id
    assert ordinary.details["command"] == escalated.details["command"]
    assert ordinary.details["cwd"] == escalated.details["cwd"] == str(workspace)
    assert ordinary.details["reason"] == escalated.details["reason"] == "Clean up"
    assert ordinary.details["sandbox_permissions"] == "use_default"
    assert ordinary.details["effective_sandbox"] == "workspace-write"
    assert escalated.details["sandbox_permissions"] == "require_escalated"
    assert escalated.details["effective_sandbox"] == "none"


def test_untrusted_policy_still_asks_the_application_with_guardian_enabled(mock_model, workspace):
    mock_model.call("exec_command", {"cmd": "touch marker"})
    mock_model.reply("Done.")
    approvals = []

    def approve(request):
        approvals.append(request)
        return request.details["effective_sandbox"] == "workspace-write"

    agent = Agent(
        model="offline-test",
        guardian=True,
        approval_policy="untrusted",
        approval_handler=approve,
    )
    asyncio.run(
        agent.run("Create a marker.", environment=LocalEnvironment(workspace_directory=workspace))
    )
    assert [r.details["sandbox_permissions"] for r in approvals] == ["use_default"]
    assert (workspace / "marker").is_file()


def test_command_approval_includes_permissions_granted_for_the_turn(mock_model, workspace):
    mock_model.call(
        "request_permissions",
        {"reason": "Allow network", "permissions": {"network": {"enabled": True}}},
    )
    mock_model.call("exec_command", {"cmd": "touch marker"})
    mock_model.reply("Done.")
    approvals = []

    def review(request):
        approvals.append(request)
        return request.kind == "permissions"

    agent = Agent(model="offline-test", approval_policy="untrusted", approval_handler=review)
    asyncio.run(
        agent.run("Check permissions.", environment=LocalEnvironment(workspace_directory=workspace))
    )
    assert [r.kind for r in approvals] == ["permissions", "command"]
    details = approvals[1].details
    assert details["sandbox_permissions"] == "with_additional_permissions"
    assert details["additional_permissions"]["network"]["enabled"] is True
    assert details["effective_sandbox"] == "workspace-write-with-additional-permissions"
    assert not (workspace / "marker").exists()


@pytest.mark.parametrize("policy,scope", [("never", "require_escalated"), ("untrusted", "unknown")])
def test_invalid_or_forbidden_scope_cannot_be_approved(mock_model, workspace, policy, scope):
    mock_model.call(
        "exec_command",
        {"cmd": "touch marker", "sandbox_permissions": scope, "justification": "Create marker"},
    )
    mock_model.reply("Done.")
    approvals = []
    agent = Agent(
        model="offline-test",
        approval_policy=policy,
        approval_handler=lambda request: approvals.append(request) or True,
    )
    asyncio.run(
        agent.run("Create a marker.", environment=LocalEnvironment(workspace_directory=workspace))
    )
    assert approvals == []
    assert not (workspace / "marker").exists()


def test_guardian_reviews_escalated_command(mock_model, workspace):
    observed = []

    class Watch(RunHooks):
        async def on_model_request(self, context, _agent, request):
            context.append(request.thread_id)

        async def on_model_response(self, context, _agent, response):
            context.append(response.response_id)

    command(mock_model, "reviewed")
    mock_model.reply(
        json.dumps(
            {
                "risk_level": "low",
                "user_authorization": "high",
                "outcome": "allow",
                "rationale": "Explicitly requested.",
            }
        )
    )
    mock_model.reply("Done.")

    def unexpected(request):
        raise AssertionError(request)

    async def run():
        agent = Agent(model="gpt-5.4", guardian=True, approval_handler=unexpected)
        return [
            e
            async for e in agent.stream(
                "Create reviewed.", workspace=workspace, hooks=Watch(), context=observed
            )
        ]

    events = asyncio.run(run())
    statuses = [e.assessment["status"] for e in events if isinstance(e, GuardianAssessment)]
    assert "approved" in statuses
    assert (workspace / "reviewed").is_file()
    result = events[-1]
    assert isinstance(result, RunResult)
    assert result.usage.turn is not None and result.usage.turn.total_tokens == 4
    assert result.usage.turn_with_subagents == result.usage.turn
    assert observed.count(result.state.thread_id) == 2
    assert len(observed) == 4 and "resp_1" in observed and "resp_3" in observed


def test_interrupt_approval_then_request_again(mock_model, workspace):
    command(mock_model, "first")
    command(mock_model, "second")
    mock_model.reply("Done.")

    async def run():
        waiting = asyncio.Event()
        cancelled = asyncio.Event()

        async def approve(request):
            if request.call_id == "first":
                waiting.set()
                try:
                    await asyncio.Future()
                finally:
                    cancelled.set()
            return True

        agent = Agent(model="gpt-5.4", approval_handler=approve)
        async with agent.session(workspace=workspace) as session:
            task = asyncio.create_task(session.run("Create first."))
            await waiting.wait()
            await session.interrupt()
            with pytest.raises(RunError) as exc:
                await task
            assert exc.value.code == "turn_aborted"
            assert cancelled.is_set()
            await session.run("Create second.")

    asyncio.run(asyncio.wait_for(run(), timeout=20))
    assert not (workspace / "first").exists()
    assert (workspace / "second").is_file()


def test_engine_handles_permissions_and_patch_requests(mock_model, workspace):
    patch = "*** Begin Patch\n*** Add File: notes\n+Draft\n*** End Patch"
    mock_model.call(
        "exec_command", {"cmd": f"apply_patch <<'PATCH'\n{patch}\nPATCH"}, call_id="edit"
    )
    mock_model.call(
        "request_permissions",
        {
            "reason": "Allow network for this turn",
            "permissions": {"network": {"enabled": True}},
        },
        call_id="access",
    )
    mock_model.reply("Done.")
    requests = []

    def approve(request):
        requests.append(request)
        return request.kind == "permissions"

    async def run():
        agent = Agent(model="gpt-5.4", approval_handler=approve, approval_policy="untrusted")
        async with Engine() as engine:
            await engine.run(agent, "Request access and edit notes.", workspace=workspace)

    asyncio.run(run())
    assert [(r.kind, r.call_id) for r in requests] == [("patch", "edit"), ("permissions", "access")]
    output = next(
        item["output"]
        for item in mock_model.requests[-1]["input"]
        if item["type"] == "function_call_output" and item["call_id"] == "access"
    )
    grant = json.loads(output)
    assert grant["permissions"]["network"]["enabled"] is True
    assert grant["scope"] == "turn"
    assert not (workspace / "notes").exists()


def test_python_tool_runs_only_after_approval(mock_model, workspace):
    published = []

    @function_tool(needs_approval=True)
    def publish(report: str) -> str:
        published.append(report)
        return "Published."

    mock_model.call("publish", {"report": "private"})
    mock_model.call("publish", {"report": "public"})
    mock_model.reply("Done.")

    async def review(request):
        assert request.kind == "function_tool"
        return request.details["arguments"]["report"] == "public"

    agent = Agent(model="gpt-5.4", tools=[publish], approval_handler=review)
    asyncio.run(agent.run("Publish the reports.", workspace=workspace))
    assert published == ["public"]
