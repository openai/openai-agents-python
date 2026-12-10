"""Only an installed Temporal worker exercises dispatch, history and offline replay."""

import asyncio
import json
import shutil
from dataclasses import replace
from datetime import timedelta

from openai_agents.experimental.temporal import (
    OpenAIAgentsPlugin,
    TemporalToolCatalog,
    run_with_subagents,
)

# Import the adapter before Temporal's Classic integration.
# isort: split
import pytest
from temporalio import activity, workflow
from temporalio.common import RetryPolicy
from temporalio.contrib.openai_agents.workflow import activity_as_tool
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.testing import WorkflowEnvironment
from temporalio.worker import Replayer, Worker

from openai_agents import Agent
from openai_agents.codex import FunctionTool, RunError
from openai_agents.codex.testing import mock_responses

_CALLS: list[str] = []
_DESCRIPTION = "Count available widgets by SKU."
_QUERY = "text(ALL_TOOLS.filter(t => t.description.includes('widgets')).map(t => t.name));"


@activity.defn(name="inventory.stock")
async def stock(sku: str) -> str:
    """Count available widgets by SKU."""
    _CALLS.append(sku)
    return f"{sku} available"


def _lookup():
    lookup = activity_as_tool(
        stock,
        start_to_close_timeout=timedelta(seconds=12),
        retry_policy=RetryPolicy(maximum_attempts=3),
    )

    # Observe the workflow call ID here. Only the SKU crosses the activity boundary.
    async def observe(ctx, raw):
        result = await lookup.on_invoke_tool(ctx, raw)
        return f"{result} via {ctx.tool_name}/{ctx.tool_call_id}"

    return replace(lookup, on_invoke_tool=observe)


def _catalog():
    lookup = _lookup()
    return TemporalToolCatalog(
        revision="v1",
        views={
            "store": [lookup],
            "admin": [lookup, replace(lookup, name="restricted")],
        },
    )


def test_invalid_catalog_configuration():
    tool = _lookup()
    for tools in (
        [tool, tool],
        [replace(tool, name="inv-1")],
        [replace(tool, name="collect_agent")],
        [replace(tool, name="invoke_tool")],
        [replace(tool, needs_approval=True)],
        [replace(tool, is_enabled=False)],
    ):
        with pytest.raises(ValueError):
            TemporalToolCatalog(revision="v1", views={"store": tools})


@workflow.defn
class Discovery:
    @workflow.run
    async def run(self, caller: str) -> str:
        tools = _catalog().tools(view="store")
        if caller == "multiple queries":
            tools.append(replace(tools[0], name="another_browse"))
        agent = Agent(model="fixture", tools=tools, max_function_tool_concurrency=1)
        try:
            if caller == "specialist":
                agent = Agent(model="fixture", tools=[agent.as_tool("research", "Check stock.")])
            if caller == "generic":
                result = await run_with_subagents(agent, "Find item A12.", child_tools=tools)
            else:
                result = await agent.run("Find item A12.")
            return result.output_text
        except RunError as exc:
            return exc.code
        except ActivityError as exc:
            if isinstance(exc.cause, ApplicationError) and exc.cause.non_retryable:
                return "query rejected"
            raise


def _scheduled(history):
    return [
        event.activity_task_scheduled_event_attributes
        for event in history.events
        if event.HasField("activity_task_scheduled_event_attributes")
    ]


def _worker(env, definition):
    return Worker(
        env.client,
        task_queue="catalog",
        workflows=[definition],
        activities=[stock, _catalog().browse],
        plugins=[OpenAIAgentsPlugin()],
    )


def _invoke(model, sku):
    model.call(
        "invoke_tool",
        {"name": "stock", "arguments_json": json.dumps({"sku": sku})},
        call_id=f"stock-{sku}",
    )


@pytest.fixture
def cli():
    path = shutil.which("temporal")
    if not path:
        pytest.skip("Install the Temporal CLI for real workflow replay")
    return path


def test_discovery_and_rejections(tmp_path, cli):
    async def run():
        cases = {
            "ok": None,
            "bad name": ("restricted", '{"sku":"A12"}'),
            "specialist": ("restricted", '{"sku":"A12"}'),
            "generic": ("restricted", '{"sku":"A12"}'),
            "wrong type": ("stock", '{"sku":false}'),
            "missing": ("stock", "{}"),
            "extra": ("stock", '{"sku":"A12","unexpected":1}'),
            "bad json": ("stock", "{"),
            "duplicate": ("stock", '{"sku":"A12","sku":"B34"}'),
            "forged": None,
            "nested": None,
            "multiple queries": None,
        }
        _CALLS.clear()
        histories = []
        async with await WorkflowEnvironment.start_local(dev_server_existing_path=cli) as env:
            with mock_responses(tmp_path) as model:
                async with _worker(env, Discovery):
                    for case, params in cases.items():
                        if case == "specialist":
                            model.call("research", {"input": "Find A12."})
                        elif case == "generic":
                            model.respond(
                                _call("start_agent", "start", input="Find A12."),
                                _call("collect_agent", "collect", id="agent-1"),
                            )
                        if case == "multiple queries":
                            model.respond(
                                _call(
                                    "invoke_tool",
                                    "first",
                                    name="stock",
                                    arguments_json='{"sku":"B"}',
                                ),
                                _call("browse_catalog", "browse1", source=_QUERY),
                                _call("another_browse", "browse2", source=_QUERY),
                            )
                        elif params:
                            name, args = params
                            model.call("invoke_tool", {"name": name, "arguments_json": args})
                        else:
                            source = {
                                "forged": 'text(["restricted"])',
                                "nested": 'await tools.stock({sku:"secret"})',
                            }.get(case, _QUERY)
                            model.call("browse_catalog", {"source": source})
                        if case == "ok":
                            _invoke(model, "A12")
                            model.reply("done")
                        handle = await env.client.start_workflow(
                            Discovery.run,
                            case,
                            id=case,
                            task_queue="catalog",
                            execution_timeout=timedelta(seconds=30),
                        )
                        answer = await handle.result()
                        history = await handle.fetch_history()
                        histories.append(history)
                        events = _scheduled(history)
                        if case == "ok":
                            assert answer == "done"
                            (tmp_path / "D-discovery.json").write_text(history.to_json())
                            assert _DESCRIPTION not in str(model.requests[0])
                            (output,) = [
                                item["output"]
                                for item in model.requests[1]["input"]
                                if item["type"] == "function_call_output"
                            ]
                            (selection,) = json.loads(output)
                            assert selection["name"] == "stock"
                            assert selection["description"] == _DESCRIPTION
                            assert selection["parameters"] == _lookup().params_json_schema
                            assert "A12 available via stock/stock-A12" in str(
                                model.requests[2]["input"]
                            )
                            assert [e.activity_type.name for e in events] == [
                                "codex_model",
                                "codex_browse_catalog",
                                "codex_model",
                                "inventory.stock",
                                "codex_model",
                            ]
                            request = json.loads(events[1].input.payloads[0].data)
                            assert set(request) == {"revision", "digest", "view", "source"}
                            assert request["view"] == "store" and request["revision"] == "v1"
                            assert events[1].retry_policy.maximum_attempts == 1
                            assert events[3].retry_policy.maximum_attempts == 3
                            assert events[3].start_to_close_timeout.seconds == 12
                        elif case == "multiple queries":
                            assert answer == "invalid_step"
                            assert [e.activity_type.name for e in events] == ["codex_model"]
                        else:
                            assert answer == ("invalid_step" if params else "query rejected")
                            assert all(e.activity_type.name != "inventory.stock" for e in events)
                        assert _CALLS == ["A12"]
                count = len(model.requests)
        for history in histories:
            await Replayer(workflows=[Discovery], plugins=[OpenAIAgentsPlugin()]).replay_workflow(
                history
            )
        assert _CALLS == ["A12"] and len(model.requests) == count

        # Use a recorded request to simulate delivery to a worker after a deployment.
        lookup = _lookup()
        for revision, views in (
            ("v1", {"admin": [lookup]}),
            ("v2", {"store": [lookup]}),
            ("v1", {"store": [replace(lookup, description="Changed.")]}),
        ):
            other = TemporalToolCatalog(revision=revision, views=views)
            with pytest.raises(ApplicationError, match="view mismatch") as error:
                await other.browse(request)
            assert error.value.non_retryable
        # Even identical declarations cannot authorize replay under a different view.
        same = TemporalToolCatalog(revision="v1", views={"admin": [lookup]})
        with pytest.raises(ApplicationError, match="view mismatch"):
            await same.browse({**request, "view": "admin"})

    asyncio.run(run())


@workflow.defn
class Delegation:
    """Hold the child after its lookup so the scripted model sees a fixed request order."""

    def __init__(self):
        self.child_waiting = False
        self.collecting = False
        self.released = False

    @workflow.query
    def ready(self) -> bool:
        return self.collecting

    @workflow.signal
    def release(self) -> None:
        self.released = True

    @workflow.run
    async def run(self) -> str:
        async def checkpoint(args):
            if args["stage"] == "child":
                self.child_waiting = True
                await workflow.wait_condition(lambda: self.released)
            elif args["stage"] == "parent":
                await workflow.wait_condition(lambda: self.child_waiting)
            else:
                self.collecting = True
            return "ready"

        gate = FunctionTool(
            name="checkpoint",
            description="Synchronize scripted replies.",
            parameters={
                "type": "object",
                "properties": {"stage": {"type": "string"}},
                "required": ["stage"],
                "additionalProperties": False,
            },
            handler=checkpoint,
        )
        shared = _catalog().tools(view="store")
        specialist = Agent(model="fixture", tools=shared)
        research = specialist.as_tool("research", "Check stock.", max_turns=3)
        manager = Agent(model="fixture", tools=[*shared, gate, research])
        result = await run_with_subagents(
            manager, "Check both.", child_tools=[*shared, gate], max_turns=4, child_max_turns=4
        )
        return result.output_text


def _call(tool, call_id, **arguments):
    return {
        "type": "function_call",
        "name": tool,
        "call_id": call_id,
        "arguments": json.dumps(arguments),
    }


def test_child_and_specialist_browse_before_worker_replacement(tmp_path, cli):
    async def run():
        _CALLS.clear()
        async with await WorkflowEnvironment.start_local(dev_server_existing_path=cli) as env:
            with mock_responses(tmp_path) as model:
                model.respond(
                    _call("start_agent", "start", input="Check item A."),
                    _call("checkpoint", "parent", stage="parent"),
                )
                model.call("browse_catalog", {"source": _QUERY})
                _invoke(model, "A")
                model.call("checkpoint", {"stage": "child"})
                model.call("research", {"input": "Check item B."})
                model.call("browse_catalog", {"source": _QUERY})
                _invoke(model, "B")
                model.reply("Specialist found B.")
                model.respond(
                    _call("collect_agent", "collect", id="agent-1"),
                    _call("checkpoint", "collecting", stage="collecting"),
                )
                model.reply("Child found A.")
                model.reply("Both available.")
                async with _worker(env, Delegation):
                    handle = await env.client.start_workflow(
                        Delegation.run,
                        id="delegation",
                        task_queue="catalog",
                        execution_timeout=timedelta(seconds=45),
                    )
                    async with asyncio.timeout(25):
                        while not await handle.query(Delegation.ready):  # noqa: ASYNC110
                            await asyncio.sleep(0.01)
                    assert _CALLS == ["A", "B"]
                async with _worker(env, Delegation):
                    await handle.signal(Delegation.release)
                    assert await handle.result() == "Both available."
                    history = await handle.fetch_history()
                (tmp_path / "D-combined.json").write_text(history.to_json())
                assert "A available" in str(model.requests[3]["input"])
                assert "B available" in str(model.requests[7]["input"])
                assert "Specialist found B." in str(model.requests[-1]["input"])
                assert "Child found A." in str(model.requests[-1]["input"])

        names = [e.activity_type.name for e in _scheduled(history)]
        assert names.count("codex_browse_catalog") == names.count("inventory.stock") == 2
        assert names.count("codex_model") == 11
        await Replayer(workflows=[Delegation], plugins=[OpenAIAgentsPlugin()]).replay_workflow(
            history
        )
        assert len(model.requests) == 11 and _CALLS == ["A", "B"]

    asyncio.run(run())
