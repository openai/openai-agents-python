import asyncio
import json
import multiprocessing
import os
from concurrent.futures import ProcessPoolExecutor

import pytest

from agents.models._codex_session.agent import Agent
from agents.models._codex_session.engine import Engine
from agents.models._codex_session.errors import RunError
from agents.models._codex_session.events import GuardianAssessment
from agents.models._codex_session.tool import function_tool
from tests.fixtures.codex_session._model import DIRECT_MODEL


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


def _write_skill_with_missing_server(workspace):
    skill = workspace / ".agents" / "skills" / "local-probe"
    (skill / "agents").mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        "---\nname: local-probe\ndescription: Read the local probe.\n---\nSilver maple.\n",
        encoding="utf-8",
    )
    (skill / "agents" / "openai.yaml").write_text(
        "dependencies:\n  tools:\n    - type: mcp\n      value: local-fixture\n"
        "      transport: streamable_http\n      url: http://127.0.0.1:1/mcp\n",
        encoding="utf-8",
    )


def test_mentioned_skill_with_missing_server_reaches_model(mock_model, workspace):
    _write_skill_with_missing_server(workspace)
    mock_model.reply("done")
    agent = Agent(model="fixture", approval_policy="on-request")
    result = asyncio.run(agent.run("Use $local-probe.", workspace=workspace))

    assert result.final_output == "done"
    assert "Silver maple." in json.dumps(mock_model.requests[0]["input"])


def _run_skill_engines(workspace):
    key = "CODEX_INTERNAL_ORIGINATOR_OVERRIDE"
    agent = Agent(model="fixture", approval_policy="on-request")

    async def run():
        outcomes: list[str | None] = []
        for initial, current in (
            ("codex-tui", "codex-tui"),
            ("fixture-private", "fixture-private"),
            ("codex-tui", None),
        ):
            os.environ[key] = initial
            async with Engine() as engine:
                if current is None:
                    os.environ.pop(key)
                else:
                    os.environ[key] = current
                try:
                    result = await engine.run(agent, "Use $local-probe.", workspace=workspace)
                except RunError as exc:
                    outcomes.append(exc.code)
                else:
                    outcomes.append(result.final_output)
        return outcomes

    return asyncio.run(run())


def test_skill_prompt_uses_each_engines_startup_identity(mock_model, workspace):
    _write_skill_with_missing_server(workspace)
    mock_model.reply("done")
    # Core caches the first explicit originator for the process. Keep that
    # state out of the pytest worker and run all three engines in the same host.
    with ProcessPoolExecutor(
        max_workers=1, mp_context=multiprocessing.get_context("spawn")
    ) as pool:
        outcomes = pool.submit(_run_skill_engines, workspace).result(timeout=60)
    assert outcomes == ["input_required", "done", "input_required"]
    assert len(mock_model.requests) == 1
    assert "Silver maple." in json.dumps(mock_model.requests[0]["input"])


def test_guardian_reviews_escalated_command(mock_model, workspace):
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
        agent = Agent(model=DIRECT_MODEL, guardian=True, approval_handler=unexpected)
        return [e async for e in agent.stream("Create reviewed.", workspace=workspace)]

    events = asyncio.run(run())
    statuses = [e.assessment["status"] for e in events if isinstance(e, GuardianAssessment)]
    assert "approved" in statuses
    assert (workspace / "reviewed").is_file()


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

        agent = Agent(model=DIRECT_MODEL, approval_handler=approve)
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
        agent = Agent(model=DIRECT_MODEL, approval_handler=approve, approval_policy="untrusted")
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

    agent = Agent(model=DIRECT_MODEL, tools=[publish], approval_handler=review)
    asyncio.run(agent.run("Publish the reports.", workspace=workspace))
    assert published == ["public"]
