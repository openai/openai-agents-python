"""Generic child ownership checks and real local-worker replay tests."""

import asyncio
import json
import shutil
from datetime import timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

import pytest

from openai_agents.experimental.temporal import OpenAIAgentsPlugin, run_with_subagents

# The adapter must load before Temporal's Classic integration.
# isort: split
from temporalio import activity, workflow
from temporalio.client import WorkflowFailureError
from temporalio.common import RetryPolicy
from temporalio.contrib.openai_agents.workflow import activity_as_tool
from temporalio.exceptions import ApplicationError, CancelledError as TemporalCancelled
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from openai_agents import Agent
from openai_agents.codex import FunctionTool, RunError
from openai_agents.codex.testing import mock_responses
from openai_agents.experimental.model_steps import use_model_steps


def _tool(name, field, handler):
    return FunctionTool(
        name=name,
        description=f"Test {name}.",
        parameters={
            "type": "object",
            "properties": {field: {"type": "string"}},
            "required": [field],
            "additionalProperties": False,
        },
        handler=handler,
    )


async def _unused_step(_request):
    raise AssertionError("The controlled task test must not sample a model")


async def _controlled(monkeypatch, parent, children, **options):
    # Exact task suspension and cleanup need a controlled run boundary, not a model double.
    original = Agent(model="fixture")

    async def run(agent, prompt, *, max_turns=None):
        if any(tool.name == "start_agent" for tool in agent.tools):
            assert prompt == "manager"
            assert agent is not original
            return await parent({tool.name: tool.handler for tool in agent.tools})
        assert not agent.tools and max_turns == options.get("child_max_turns")
        return SimpleNamespace(output_text=await children(prompt))

    monkeypatch.setattr(Agent, "run", run)
    with patch.object(workflow, "in_workflow", return_value=True), use_model_steps(_unused_step):
        result = await run_with_subagents(original, "manager", child_tools=[], **options)
    assert original.tools == []
    return result


def test_controlled_reverse_completion_and_repeated_collection(monkeypatch):
    async def scenario():
        released = {name: asyncio.Event() for name in ("one", "two")}
        started = {name: asyncio.Event() for name in released}
        finished = []

        async def child(prompt):
            started[prompt].set()
            await released[prompt].wait()
            finished.append(prompt)
            return prompt.upper()

        async def parent(tools):
            ids = await asyncio.gather(*(tools["start_agent"]({"input": p}) for p in released))
            assert ids == ["agent-1", "agent-2"]
            await asyncio.gather(*(event.wait() for event in started.values()))
            released["two"].set()
            assert await tools["collect_agent"]({"id": ids[1]}) == "TWO"
            assert finished == ["two"]
            released["one"].set()
            assert await tools["collect_agent"]({"id": ids[0]}) == "ONE"
            assert await tools["collect_agent"]({"id": ids[1]}) == "TWO"
            return "parent usage and result"

        result = await _controlled(monkeypatch, parent, child, child_max_turns=None)
        assert result == "parent usage and result"
        assert finished == ["two", "one"]

    asyncio.run(scenario())


@pytest.mark.parametrize("limit", ["active", "total"])
def test_controlled_child_limits(monkeypatch, limit):
    async def scenario():
        started = asyncio.Event()
        ended = asyncio.Event()

        async def child(_prompt):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                ended.set()

        async def parent(tools):
            if limit == "active":
                results = await asyncio.gather(
                    tools["start_agent"]({"input": "one"}),
                    tools["start_agent"]({"input": "two"}),
                    return_exceptions=True,
                )
                assert results[0] == "agent-1"
                assert isinstance(results[1], RunError) and "active" in str(results[1])
            else:
                assert await tools["start_agent"]({"input": "one"}) == "agent-1"
                with pytest.raises(RunError, match="total"):
                    await tools["start_agent"]({"input": "two"})
            await started.wait()
            return "done"

        kwargs = {"max_active": 1} if limit == "active" else {"max_children": 1}
        assert await _controlled(monkeypatch, parent, child, **kwargs) == "done"
        assert ended.is_set()

    asyncio.run(scenario())


def test_controlled_sequential_exhaustion_and_invalid_ids(monkeypatch):
    async def scenario():
        calls = []

        async def child(prompt):
            calls.append(prompt)
            return prompt

        async def parent(tools):
            for bad in ({"id": []}, {"id": "agent-99"}, {}):
                with pytest.raises(RunError, match="known child ID"):
                    await tools["collect_agent"](bad)
            for bad in ({"input": " "}, {"input": "text", "tools": ["extra"]}):
                with pytest.raises(RunError, match="nonempty"):
                    await tools["start_agent"](bad)
            for index in range(2):
                identifier = await tools["start_agent"]({"input": str(index)})
                with pytest.raises(RunError, match="known child ID"):
                    await tools["collect_agent"]({"id": identifier, "other": True})
                assert await tools["collect_agent"]({"id": identifier}) == str(index)
            with pytest.raises(RunError, match="total"):
                await tools["start_agent"]({"input": "third"})
            return "done"

        await _controlled(monkeypatch, parent, child, max_active=1, max_children=2)
        assert calls == ["0", "1"]

    asyncio.run(scenario())


@pytest.mark.parametrize("collect_failure", [False, True])
def test_controlled_failed_child_keeps_healthy_sibling(monkeypatch, collect_failure):
    async def scenario():
        async def child(prompt):
            if prompt == "bad":
                raise RunError("child failure", code="fixture")
            return "healthy"

        async def parent(tools):
            bad = await tools["start_agent"]({"input": "bad"})
            good = await tools["start_agent"]({"input": "good"})
            assert await tools["collect_agent"]({"id": good}) == "healthy"
            if collect_failure:
                with pytest.raises(RunError, match="child failure"):
                    await tools["collect_agent"]({"id": bad})
            return "parent survived"

        assert await _controlled(monkeypatch, parent, child) == "parent survived"

    asyncio.run(scenario())


@pytest.mark.parametrize("cancel", [False, True])
def test_controlled_parent_exit_drains_child(monkeypatch, cancel):
    async def scenario():
        started = asyncio.Event()
        ended = asyncio.Event()
        parent_task = None

        async def child(_prompt):
            started.set()
            try:
                await asyncio.Event().wait()
            finally:
                ended.set()

        async def parent(tools):
            identifier = await tools["start_agent"]({"input": "pending"})
            await started.wait()
            if cancel:
                parent_task.cancel()
                await tools["collect_agent"]({"id": identifier})
            raise RunError("original parent failure", code="fixture")

        parent_task = asyncio.create_task(_controlled(monkeypatch, parent, child))
        with pytest.raises(asyncio.CancelledError if cancel else RunError) as failure:
            await parent_task
        if not cancel:
            assert str(failure.value) == "original parent failure"
        assert ended.is_set()

    asyncio.run(scenario())


@pytest.mark.parametrize(
    "options",
    [
        {"max_active": 0},
        {"max_active": None},
        {"max_children": True},
        {"max_children": None},
        {"child_max_turns": 0},
    ],
)
def test_invalid_configuration_before_inference(options):
    async def scenario():
        with (
            patch.object(workflow, "in_workflow", return_value=True),
            use_model_steps(_unused_step),
        ):
            with pytest.raises(RunError, match="positive integer"):
                await run_with_subagents(
                    Agent(model="fixture"), "prompt", child_tools=[], **options
                )

    asyncio.run(scenario())


def test_requires_workflow_dispatcher():
    with pytest.raises(RunError, match="Temporal workflow dispatcher"):
        asyncio.run(run_with_subagents(Agent(model="fixture"), "prompt", child_tools=[]))


def test_controlled_concurrent_parents_isolate_ids_and_results(monkeypatch):
    async def scenario():
        started = set()
        both_started = asyncio.Event()

        async def run(agent, prompt, *, max_turns=None):
            assert max_turns is None
            if agent.tools:
                controls = {tool.name: tool.handler for tool in agent.tools}
                identifier = await controls["start_agent"]({"input": prompt + " child"})
                assert identifier == "agent-1"
                await both_started.wait()
                return await controls["collect_agent"]({"id": identifier})
            started.add(prompt)
            if len(started) == 2:
                both_started.set()
            await both_started.wait()
            return SimpleNamespace(output_text=prompt)

        monkeypatch.setattr(Agent, "run", run)
        manager = Agent(model="fixture")
        with (
            patch.object(workflow, "in_workflow", return_value=True),
            use_model_steps(_unused_step),
        ):
            results = await asyncio.gather(
                *(
                    run_with_subagents(manager, prompt, child_tools=[])
                    for prompt in ("first", "second")
                )
            )
        assert results == ["first child", "second child"]
        assert not manager.tools

    asyncio.run(scenario())


@pytest.mark.parametrize("case", ["subset", "collision", "delegation"])
def test_child_permissions_checked_before_inference(case):
    async def scenario():
        async def handler(_arguments):
            return "unused"

        approved = _tool("approved", "input", handler)
        manager = Agent(model="fixture", tools=[approved])
        child_tools = [approved]
        if case == "subset":
            child_tools = [_tool("approved", "input", handler)]
        elif case == "collision":
            manager.tools.append(_tool("start_agent", "input", handler))
        else:
            specialist = Agent(model="fixture").as_tool("specialist", "A named specialist.")
            manager.tools.append(specialist)
            child_tools = [specialist]
        with (
            patch.object(workflow, "in_workflow", return_value=True),
            use_model_steps(_unused_step),
        ):
            with pytest.raises(
                RunError,
                match={
                    "subset": "explicit subset",
                    "collision": "collide",
                    "delegation": "cannot delegate",
                }[case],
            ):
                await run_with_subagents(manager, "prompt", child_tools=child_tools)

    asyncio.run(scenario())


@activity.defn(name="children.lookup")
async def lookup(idempotency_key: str) -> str:
    # The server fixture is external to workflow replay and models a durable effect ledger.
    key = idempotency_key
    _attempts.append(key)
    _effects.add(key)
    if key == "child-one" and activity.info().attempt == 1:
        raise ApplicationError("Failure after effect", type="FixtureRetry")
    return f"lookup:{key}"


_attempts: list[str] = []
_effects: set[str] = set()


@workflow.defn
class ChildrenWorkflow:
    def __init__(self):
        self.ready = set()
        self.released = set()

    @workflow.query
    def phase(self) -> list[str]:
        return sorted(self.ready)

    @workflow.signal
    def release(self, name: str):
        self.released.add(name)

    @workflow.run
    async def run(self, case: str) -> dict[str, Any]:
        async def child_gate(arguments):
            name = arguments["name"]
            self.ready.add(name)
            try:
                await workflow.wait_condition(lambda: name in self.released)
                return "released"
            finally:
                self.ready.add("closed:" + name)

        async def parent_gate(arguments):
            name = arguments["name"]
            await workflow.wait_condition(lambda: name in self.ready)
            self.ready.add("parent:" + name)
            return "Parent completed independent work"

        lookup_tool = activity_as_tool(
            lookup,
            start_to_close_timeout=timedelta(seconds=10),
            retry_policy=RetryPolicy(
                initial_interval=timedelta(milliseconds=1), maximum_attempts=2
            ),
        )
        child_tools = [_tool("child_gate", "name", child_gate), lookup_tool]
        manager = Agent(
            model="fixture",
            tools=[*child_tools, _tool("parent_gate", "name", parent_gate)],
            max_function_tool_concurrency=2 if case == "parallel" else 1,
        )
        limits = {"child_max_turns": 1} if case == "exhaust" else {}
        result = await run_with_subagents(
            manager,
            "Manager task",
            child_tools=child_tools,
            max_turns=3 if case == "unlimited" else 8,
            **limits,
        )
        return {
            "text": result.output_text,
            "responses": len(result.usage.responses),
            "closed": sorted(self.ready),
        }


def _call(name, cid, arguments):
    return {
        "type": "function_call",
        "name": name,
        "call_id": cid,
        "arguments": json.dumps(arguments),
    }


def _worker(env, queue):
    return Worker(
        env.client,
        task_queue=queue,
        workflows=[ChildrenWorkflow],
        activities=[lookup],
        plugins=[OpenAIAgentsPlugin()],
    )


async def _wait_phase(handle, expected):
    # Queries wait for server-observed transitions; the deadline bounds a failed test.
    async with asyncio.timeout(20):
        while not expected <= set(await handle.query(ChildrenWorkflow.phase)):  # noqa: ASYNC110
            await asyncio.sleep(0.01)


async def _wait_models(handle, expected):
    # The model server runs in a thread; wait for Temporal to record its result before replacement.
    async with asyncio.timeout(20):
        while True:
            history = await handle.fetch_history()
            scheduled = {
                event.event_id
                for event in history.events
                if event.HasField("activity_task_scheduled_event_attributes")
                and event.activity_task_scheduled_event_attributes.activity_type.name
                == "codex_model"
            }
            completed = sum(
                event.HasField("activity_task_completed_event_attributes")
                and event.activity_task_completed_event_attributes.scheduled_event_id in scheduled
                for event in history.events
            )
            if completed == expected:
                return
            await asyncio.sleep(0.01)


def _script(model, case):
    model.respond(
        _call("start_agent", "start-one", {"input": "Child one only"}),
        _call("parent_gate", "parent-one", {"name": "one"}),
    )
    model.call("child_gate", {"name": "one"})
    if case == "restart":
        model.respond(
            _call("start_agent", "start-two", {"input": "Child two only"}),
            _call("parent_gate", "parent-two", {"name": "two"}),
        )
        model.call("child_gate", {"name": "two"})
        model.respond(
            _call("collect_agent", "collect-one", {"id": "agent-1"}),
            _call("collect_agent", "collect-two", {"id": "agent-2"}),
        )
        model.reply("Second child result")
        model.reply("First child result")
        model.call("collect_agent", {"id": "agent-2"})
        model.reply("Manager collected both")
    elif case == "early":
        model.reply("Manager returned early")
    else:
        model.call("collect_agent", {"id": "agent-1"})
        if case in ("serial", "parallel"):
            model.respond(
                _call("lookup", "left", {"idempotency_key": "left"}),
                _call("lookup", "right", {"idempotency_key": "right"}),
            )
        elif case == "retry":
            model.call("lookup", {"idempotency_key": "child-one"})
        elif case == "unlimited":
            # The gate and five lookups put the child's final answer on call seven.
            for i in range(5):
                model.call("lookup", {"idempotency_key": f"step-{i}"})
        if case in ("serial", "parallel", "retry", "unlimited"):
            model.reply("Child one result")
            model.reply("Manager collected child one")


@pytest.mark.parametrize(
    "case", ["restart", "early", "cancel", "exhaust", "retry", "serial", "parallel", "unlimited"]
)
def test_local_worker_lifecycle_and_replay(tmp_path, case):
    async def scenario():
        cli = shutil.which("temporal")
        assert cli is not None, "Install Temporal CLI for the isolated integration suite"
        _attempts.clear()
        _effects.clear()
        queue = "children-" + case
        async with await WorkflowEnvironment.start_local(dev_server_existing_path=cli) as env:
            with mock_responses(tmp_path) as model:
                _script(model, case)
                async with _worker(env, queue):
                    handle = await env.client.start_workflow(
                        ChildrenWorkflow.run,
                        case,
                        id=queue,
                        task_queue=queue,
                        execution_timeout=timedelta(seconds=45),
                    )
                    await _wait_phase(handle, {"one", "parent:one"})
                    if case == "restart":
                        await _wait_phase(handle, {"two", "parent:two"})
                        await _wait_models(handle, 5)
                    elif case == "cancel":
                        await _wait_models(handle, 3)
                        await handle.query(ChildrenWorkflow.phase)
                        await handle.cancel()
                        with pytest.raises(WorkflowFailureError) as failure:
                            await handle.result()
                        assert isinstance(failure.value.cause, TemporalCancelled)
                        assert "closed:one" in await handle.query(ChildrenWorkflow.phase)
                    elif case != "early":
                        # The fixture serves replies in order. Record the parent's collect
                        # before releasing the child to request its next model step.
                        await _wait_models(handle, 3)
                        await handle.signal(ChildrenWorkflow.release, "one")
                    if case not in ("restart", "cancel"):
                        if case == "exhaust":
                            with pytest.raises(
                                WorkflowFailureError, match="Workflow execution failed"
                            ) as failure:
                                await handle.result()
                            assert "max_turns" in str(failure.value.cause)
                        else:
                            result = await handle.result()
                if case == "restart":
                    before = len(model.requests)
                    assert before == 5
                    await handle.signal(ChildrenWorkflow.release, "two")
                    async with _worker(env, queue):
                        await _wait_models(handle, 6)
                        assert "Child two only" in str(model.requests[-1]["input"])
                        await handle.signal(ChildrenWorkflow.release, "one")
                        result = await handle.result()
                    assert result["text"] == "Manager collected both"
                    assert result["responses"] == 5
                    assert {"closed:one", "closed:two"} <= set(result["closed"])
                    assert len(model.requests) == 9
                    assert "Child one only" in str(model.requests[6]["input"])
                    assert "Second child result" in str(model.requests[-1]["input"])
                    assert "First child result" in str(model.requests[-2]["input"])
                    assert "Parent completed independent work" in str(model.requests[2]["input"])
                    for index in (1, 3, 5, 6):
                        request = model.requests[index]
                        assert "Manager task" not in str(request["input"])
                        names = {tool["name"] for tool in request["tools"]}
                        assert names == {"child_gate", "lookup"}
                elif case == "early":
                    assert result["text"] == "Manager returned early"
                    assert result["responses"] == 2
                    assert "closed:one" in result["closed"]
                    assert len(model.requests) == 3
                elif case == "retry":
                    assert result["text"] == "Manager collected child one"
                    assert result["responses"] == 3
                    assert len(model.requests) == 6
                    assert _attempts == ["child-one", "child-one"]
                    assert _effects == {"child-one"}
                history = await handle.fetch_history()
                (tmp_path / f"B-{case}.json").write_text(history.to_json())
        counts = (len(model.requests), list(_attempts), set(_effects))
        await Replayer(
            workflows=[ChildrenWorkflow], plugins=[OpenAIAgentsPlugin()]
        ).replay_workflow(history)
        assert counts == (len(model.requests), _attempts, _effects)
        scheduled = [
            e.activity_task_scheduled_event_attributes.activity_type.name
            for e in history.events
            if e.HasField("activity_task_scheduled_event_attributes")
        ]
        assert scheduled.count("codex_model") == len(model.requests)
        if case in ("serial", "parallel"):
            assert result["text"] == "Manager collected child one"
            assert _effects == {"left", "right"}
            first, second = [
                e.event_id
                for e in history.events
                if e.HasField("activity_task_scheduled_event_attributes")
                and e.activity_task_scheduled_event_attributes.activity_type.name
                == "children.lookup"
            ]
            completed = next(
                e.event_id
                for e in history.events
                if e.HasField("activity_task_completed_event_attributes")
                and e.activity_task_completed_event_attributes.scheduled_event_id == first
            )
            assert (completed < second) == (case == "serial")
        elif case == "unlimited":
            assert result["text"] == "Manager collected child one"
            assert result["responses"] == 3
            assert len(model.requests) - result["responses"] == 7
            assert _attempts == [f"step-{i}" for i in range(5)]
            assert "Child one result" in str(model.requests[-1]["input"])
        else:
            assert scheduled.count("children.lookup") == (1 if case == "retry" else 0)

    asyncio.run(scenario())
