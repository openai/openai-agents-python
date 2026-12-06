"""Execution-cap proofs through the stock native Agent and real Python callbacks.

Events control callback completion so these tests measure overlap rather than
assuming that a sleep or model-request count establishes tool concurrency.
No live model or external MCP server is used.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from openai_agents.codex import (
    Agent,
    RunError,
    ToolCallOutputItem,
    ToolConcurrency,
    function_tool,
)


def _call(name, arguments, call_id):
    return {
        "type": "function_call",
        "name": name,
        "call_id": call_id,
        "arguments": json.dumps(arguments),
    }


def _script(source, call_id="script"):
    return {"type": "custom_tool_call", "name": "exec", "call_id": call_id, "input": source}


def _all_children_requested(model):
    """Wait until the mock server has received the parent and all five child requests."""
    loop = asyncio.get_running_loop()
    ready = asyncio.Event()

    class Requests(list):
        def append(self, request):
            super().append(request)
            if len(self) == 6:
                loop.call_soon_threadsafe(ready.set)

    model.requests = Requests(model.requests)
    return ready


def _five_reads(model, inner):
    if inner:
        model.respond(
            _script(
                "const r = await Promise.all(Array.from({length:5}, (_,index) => "
                'tools.weather({index}))); text("ordered:" + r.join("|"));'
            )
        )
    else:
        model.respond(*[_call("weather", {"index": i}, f"weather-{i}") for i in range(5)])


class _Weather:
    def __init__(self):
        self.active = 0
        self.peak = 0
        self.started = []
        self.finished = []
        self.gates = [asyncio.Event() for _ in range(5)]
        self.changed = asyncio.Condition()

    async def call(self, index: int) -> str:
        self.active += 1
        self.peak = max(self.peak, self.active)
        self.started.append(index)
        async with self.changed:
            self.changed.notify_all()
        try:
            await self.gates[index].wait()
            self.finished.append(index)
            return f"weather-{index}"
        finally:
            self.active -= 1

    async def until_started(self, count):
        async with self.changed:
            await asyncio.wait_for(self.changed.wait_for(lambda: len(self.started) >= count), 5)

    async def release_batches(self, width):
        for first in range(0, 5, width):
            target = min(5, first + width)
            await self.until_started(target)
            for index in reversed(self.started[first:target]):
                self.gates[index].set()

    def release_all(self):
        for gate in self.gates:
            gate.set()

    def tool(self):
        return function_tool(self.call, name_override="weather")


@pytest.mark.parametrize("inner", [False, True], ids=["stock-direct", "stock-Promise.all"])
@pytest.mark.parametrize("limit", [1, 2, 5, None], ids=["serial", "two", "five", "uncapped"])
def test_five_real_python_calls_reach_the_selected_peak_and_keep_results(mock_model, inner, limit):
    _five_reads(mock_model, inner)
    mock_model.reply("Complete.")

    async def run():
        weather = _Weather()
        agent = Agent(
            model="gpt-6-sol" if inner else "gpt-5.4",
            tools=[weather.tool()],
            subagents=False,
            concurrency=ToolConcurrency(max_parallel=limit, tools=("weather",)),
        )
        pending = asyncio.create_task(agent.run("Look up five places.", environment=None))
        try:
            await weather.release_batches(limit or 5)
            result = await pending
        finally:
            weather.release_all()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert weather.peak == (limit or 5)
        assert weather.active == 0
        # The script host may deliver concurrent calls in any order. Both paths
        # must execute each input once and return the results in request order.
        assert sorted(weather.started) == list(range(5))
        assert sorted(weather.finished) == list(range(5))
        assert result.final_output == "Complete."
        history = mock_model.requests[-1]["input"]
        if inner:
            # Promise.all preserves call order despite reverse completion in each batch.
            assert "ordered:" + "|".join(f"weather-{i}" for i in range(5)) in json.dumps(history)
        else:
            assert weather.started == list(range(5))
            outputs = {
                item["call_id"]: item["output"]
                for item in history
                if item.get("type") == "function_call_output"
            }
            assert list(outputs) == [f"weather-{i}" for i in range(5)]
            assert outputs == {f"weather-{i}": f"weather-{i}" for i in range(5)}

    asyncio.run(asyncio.wait_for(run(), 25))


@pytest.mark.parametrize("limit", [1, 2, 5])
def test_application_children_share_the_root_cap_and_local_call_ids(mock_model, limit):
    mock_model.respond(
        _script(
            "const r = await Promise.all(Array.from({length:5}, (_,i) => "
            "tools.child({input:String(i)}))); text(JSON.stringify(r));"
        )
    )
    # Every application child is a fresh thread. Their local call IDs intentionally match.
    for index in range(5):
        mock_model.respond(_call("weather", {"index": index}, "same-local-id"))
    for _ in range(5):
        mock_model.reply("Child complete.")
    mock_model.reply("Parent complete.")

    async def run():
        weather = _Weather()
        children = []

        def extract(result):
            children.append(result)
            outputs = [i for i in result.new_items if isinstance(i, ToolCallOutputItem)]
            assert len(outputs) == 1 and outputs[0].call_id == "same-local-id"
            return outputs[0].output

        child = Agent(
            model="gpt-5.4",
            tools=[weather.tool()],
            subagents=False,
            concurrency=ToolConcurrency(max_parallel=limit, tools=("weather",)),
        )
        parent = Agent(
            model="gpt-6-sol",
            tools=[child.as_tool("child", "Read one place.", custom_output_extractor=extract)],
            subagents=False,
            concurrency=ToolConcurrency(max_parallel=limit),
        )
        started = _all_children_requested(mock_model)
        pending = asyncio.create_task(parent.run("Read five places.", environment=None))
        try:
            # Drain all initial child model requests before releasing any callback.
            # This separates the scripted initial replies from child continuations.
            await asyncio.wait_for(started.wait(), 10)
            await weather.release_batches(limit)
            result = await pending
        finally:
            weather.release_all()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert result.final_output == "Parent complete."
        assert weather.peak == limit and weather.active == 0
        assert sorted(weather.started) == sorted(weather.finished) == list(range(5))
        assert len({result.state.thread_id, *(r.state.thread_id for r in children)}) == 6
        assert sorted(
            i.output for r in children for i in r.new_items if isinstance(i, ToolCallOutputItem)
        ) == [f"weather-{i}" for i in range(5)]

    asyncio.run(asyncio.wait_for(run(), 40))


@pytest.mark.parametrize("limit", [1, 2, 5])
def test_native_child_callbacks_use_the_same_cap_as_parent_scripts(mock_model, limit):
    child = mock_model.subagent()
    mock_model.respond(
        {
            **_call(
                "spawn_agent",
                {"message": "Read three places.", "task_name": "weather", "fork_turns": "none"},
                "spawn",
            ),
            "namespace": "collaboration",
        }
    )
    mock_model.respond(
        _script("text(await Promise.all([tools.weather({index:3}),tools.weather({index:4})]));")
    )
    mock_model.respond({**_call("wait_agent", {}, "wait"), "namespace": "collaboration"})
    mock_model.reply("Parent complete.")
    child.respond(
        _script(
            "text(await Promise.all([tools.weather({index:0}),tools.weather({index:1}),"
            "tools.weather({index:2})]));"
        )
    )
    child.reply("Child complete.")

    async def run():
        weather = _Weather()
        agent = Agent(
            model="gpt-6-sol",
            tools=[weather.tool()],
            subagents=True,
            concurrency=ToolConcurrency(max_parallel=limit, tools=("weather",)),
        )
        pending = asyncio.create_task(agent.run("Read five places together.", environment=None))
        try:
            await weather.release_batches(limit)
            result = await pending
        finally:
            weather.release_all()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert result.final_output == "Parent complete."
        assert weather.peak == limit and weather.active == 0
        assert sorted(weather.finished) == list(range(5))
        assert len(child.requests) == 2

    asyncio.run(asyncio.wait_for(run(), 40))


@pytest.mark.parametrize("limit", [1, 2], ids=["serial", "parallel"])
@pytest.mark.parametrize("reject", [False, True], ids=["writer", "reviewer-rejection"])
def test_writer_and_reviewer_barriers_cannot_be_bypassed_by_a_read_grant(mock_model, reject, limit):
    # The order of a direct batch is defined. A script host can submit the same
    # calls in a different order when Promise.all starts them simultaneously.
    mock_model.respond(
        _call("weather", {"index": 0}, "first"),
        _call("weather", {"index": 1}, "second"),
        _call("write", {"value": 1}, "write"),
        _call("weather", {"index": 2}, "after"),
    )
    mock_model.reply("Complete.")

    async def run():
        weather = _Weather()
        barrier_started, release = asyncio.Event(), asyncio.Event()
        effects, reviews = [], []

        async def rewrite(arguments):
            return {"value": arguments["value"] + 1}

        async def review(request):
            assert weather.active == 0 and weather.started == [0, 1]
            reviews.append(request)
            barrier_started.set()
            await release.wait()
            return False

        @function_tool(needs_approval=reject, input_transform=rewrite if reject else None)
        async def write(value: int) -> str:
            assert weather.active == 0 and weather.started == [0, 1]
            effects.append(value)
            barrier_started.set()
            await release.wait()
            return "written"

        agent = Agent(
            model="gpt-5.4",
            tools=[weather.tool(), write],
            subagents=False,
            approval_handler=review if reject else None,
            concurrency=ToolConcurrency(
                max_parallel=limit, tools=("weather", "write") if reject else ("weather",)
            ),
        )
        pending = asyncio.create_task(agent.run("Read, then write, then read.", environment=None))
        try:
            await weather.until_started(1)
            if limit == 1:
                weather.gates[0].set()
            await weather.until_started(2)
            assert weather.peak == limit
            assert not barrier_started.is_set()
            weather.gates[0].set()
            weather.gates[1].set()
            await asyncio.wait_for(barrier_started.wait(), 5)
            assert weather.started == [0, 1]
            release.set()
            await weather.until_started(3)
            weather.gates[2].set()
            result = await pending
            assert result.final_output == "Complete."
            assert weather.started == weather.finished == [0, 1, 2]
            if reject:
                assert reviews[0].details["arguments"] == {"value": 2}
                assert not effects
            else:
                assert effects == [1]
            outputs = [item for item in result.new_items if isinstance(item, ToolCallOutputItem)]
            assert [(item.call_id, item.output, item.success) for item in outputs] == [
                ("first", "weather-0", True),
                ("second", "weather-1", True),
                ("write", "Rejected by application" if reject else "written", not reject),
                ("after", "weather-2", True),
            ]
            history = mock_model.requests[-1]["input"]
            history_outputs = [
                (item["call_id"], item["output"])
                for item in history
                if item.get("type") == "function_call_output"
            ]
            assert history_outputs == [(item.call_id, item.output) for item in outputs]
        finally:
            release.set()
            weather.release_all()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert weather.active == 0

    asyncio.run(asyncio.wait_for(run(), 25))


@pytest.mark.parametrize("reject", [False, True])
def test_script_barrier_is_exclusive_in_any_arrival_order(mock_model, reject):
    mock_model.respond(
        _script(
            "text(await Promise.all([tools.read({index:0}),tools.read({index:1}),"
            "tools.write({}),tools.read({index:2})]));"
        )
    )
    mock_model.reply("Complete.")

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        activity = []
        readers = 0

        @function_tool
        async def read(index: int) -> str:
            nonlocal readers
            readers += 1
            activity.append(("read", index))
            try:
                await asyncio.sleep(0)
                return str(index)
            finally:
                readers -= 1

        async def exclusive(operation):
            assert readers == 0
            activity.append((operation, None))
            entered.set()
            await release.wait()
            assert readers == 0

        async def review(_request):
            await exclusive("review")
            return False

        @function_tool(needs_approval=reject)
        async def write() -> str:
            await exclusive("write")
            return "done"

        agent = Agent(
            model="gpt-6-sol",
            tools=[read, write],
            subagents=False,
            approval_handler=review if reject else None,
            concurrency=ToolConcurrency(
                max_parallel=2, tools=("read", "write") if reject else ("read",)
            ),
        )
        task = asyncio.create_task(agent.run("Read and write.", environment=None))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            at_barrier = list(activity)
            assert at_barrier[-1] == ("review" if reject else "write", None)
            release.set()
            assert (await task).final_output == "Complete."
            assert sorted(i for kind, i in activity if kind == "read") == [0, 1, 2]
            assert activity.count(("write", None)) == (0 if reject else 1)
            assert activity[: len(at_barrier)] == at_barrier
            receipts = json.dumps(mock_model.requests[-1]["input"])
            assert ("Rejected by application" in receipts) is reject
        finally:
            release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("protected", [False, True], ids=["approval", "protected-approval"])
def test_approval_failure_still_stops_shared_admission(mock_model, protected, monkeypatch):
    import openai_agents.codex.engine as engine_module

    # Observe native status metadata without replacing cancellation or receipt handling.
    wire_statuses = []
    original_receive = engine_module._receive

    async def receive(native):
        reply = await original_receive(native)
        if reply.get("method") == "tool/item":
            params = reply["params"]
            item = params["item"]
            if item["type"] == "function_call_output":
                wire_statuses.append((item["call_id"], params.get("success")))
        return reply

    monkeypatch.setattr(engine_module, "_receive", receive)
    # The next model step cannot request approval before consuming this receipt.
    mock_model.respond(_call("read", {}, "before"))
    mock_model.respond(
        _call("write", {}, "denied"),
        _call("read", {}, "after"),
    )

    async def run():
        activity = []

        @function_tool
        async def read() -> str:
            activity.append("read")
            return "kept"

        async def rewrite(arguments):
            activity.append("transform")
            return arguments

        async def approve(_request):
            activity.append("review")
            raise ValueError("Scripted approval failure.")

        @function_tool(needs_approval=True, input_transform=rewrite if protected else None)
        async def write() -> str:
            pytest.fail("A failed approval dispatched the protected effect")

        agent = Agent(
            model="gpt-5.4",
            tools=[read, write],
            subagents=False,
            approval_handler=approve,
            concurrency=ToolConcurrency(max_parallel=2, tools=("read", "write")),
        )
        with pytest.raises(RunError) as failed:
            await agent.run("Read, review, then read.", environment=None)
        assert failed.value.code == ("tool_error" if protected else "approval_error")
        assert activity == (["read", "transform", "review"] if protected else ["read", "review"])
        outputs = [item for item in failed.value.new_items if isinstance(item, ToolCallOutputItem)]
        # The stock runtime settles unresolved calls with cancellation receipts.
        # A receipt records the outcome; it does not prove the handler was admitted.
        cancelled = "dynamic tool call was cancelled before receiving a response"
        assert [(item.call_id, item.output) for item in outputs] == [
            ("before", "kept"),
            ("denied", cancelled),
            ("after", cancelled),
        ]
        assert outputs[0].success is True
        assert all(item.success is not True for item in outputs[1:])
        # Keep the upstream optional status exactly, including an omitted value.
        assert [(item.call_id, item.success) for item in outputs] == wire_statuses
        assert len(mock_model.requests) == 2
        accepted = [
            (item["call_id"], item["output"])
            for item in mock_model.requests[1]["input"]
            if item.get("type") == "function_call_output"
        ]
        assert accepted == [("before", "kept")]

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("inner", [False, True])
def test_cancelling_a_run_drains_active_callbacks_and_cancels_queued_calls(mock_model, inner):
    _five_reads(mock_model, inner)

    async def run():
        weather = _Weather()
        agent = Agent(
            model="gpt-6-sol" if inner else "gpt-5.4",
            tools=[weather.tool()],
            subagents=False,
            concurrency=ToolConcurrency(max_parallel=2, tools=("weather",)),
        )
        pending = asyncio.create_task(agent.run("Read five places.", environment=None))
        try:
            await weather.until_started(2)
            active = list(weather.started)
            assert len(active) == len(set(active)) == 2
            if not inner:
                assert active == [0, 1]
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert weather.started == active and weather.active == 0
            assert not weather.finished
        finally:
            weather.release_all()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 20))


def test_open_session_captures_tool_binding_and_does_not_restore_stored_grants(mock_model):
    from openai_agents.codex._settings import SessionSettings, settings_for

    _five_reads(mock_model, True)
    mock_model.reply("Complete.")

    async def run():
        weather = _Weather()
        tool = weather.tool()
        agent = Agent(
            model="gpt-6-sol",
            tools=[tool],
            subagents=False,
            concurrency={"max_parallel": 2, "tools": ["weather"]},
        )
        stored = settings_for(agent, None)
        assert stored["agent"]["concurrency"] is None
        stored["agent"]["concurrency"] = {"max_parallel": 5, "tools": ["weather"]}
        with pytest.raises(RunError, match="Stored settings"):
            SessionSettings.read(stored)
        async with agent.session(environment=None) as session:

            async def wrong_handler(_arguments):
                pytest.fail("A captured read-only grant was redirected to a new binding")

            tool.handler = wrong_handler
            tool.parameters = {"type": "object"}
            pending = asyncio.create_task(session.run("Read five places."))
            try:
                await weather.release_batches(2)
                assert (await pending).final_output == "Complete."
            finally:
                weather.release_all()
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
        assert weather.peak == 2

    asyncio.run(asyncio.wait_for(run(), 25))


@pytest.mark.parametrize("limit", [0, -1, True])
def test_invalid_execution_limits_are_rejected(limit):
    with pytest.raises(ValueError, match="positive integer"):
        ToolConcurrency(max_parallel=limit)


def test_model_step_workflows_reject_an_execution_cap_before_sampling():
    from openai_agents.experimental.model_steps import use_model_steps

    async def sample(_request):
        pytest.fail("An unsupported dispatcher sampled before rejecting the cap")

    async def run():
        with use_model_steps(sample):
            with pytest.raises(RunError) as blocked:
                await Agent(model="fixture", concurrency=ToolConcurrency()).run("Read.")
            assert blocked.value.code == "unsupported_concurrency"

    asyncio.run(run())


def test_a_child_cannot_replace_the_root_numeric_cap(mock_model):
    from openai_agents.codex import ToolError

    mock_model.call("child", {"input": "Read."})
    child = Agent(model="fixture", concurrency=ToolConcurrency(max_parallel=5))
    parent = Agent(
        model="fixture",
        tools=[child.as_tool("child", "Read.")],
        concurrency=ToolConcurrency(max_parallel=2),
    )

    async def run():
        with pytest.raises(ToolError) as blocked:
            await parent.run("Delegate.", environment=None)
        assert blocked.value.code == "tool_error"
        assert blocked.value.tool_name == "child"
        cause = blocked.value.__cause__
        assert isinstance(cause, RunError) and cause.code == "unsupported_concurrency"
        assert "outer Python execution cap" in str(cause)
        assert len(mock_model.requests) == 1

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("result_format", ["envelope", "mcp"])
@pytest.mark.parametrize("admission", ["shared", "ungranted", "unhinted"])
def test_mcp_read_eligibility_is_rechecked_after_transport_suspension(result_format, admission):
    from mcp.types import ToolAnnotations

    from openai_agents.classic.mcp._compat import MCP_V2
    from openai_agents.codex.concurrency import _active_lease, _RunSlots
    from openai_agents.codex.extensions.mcp import mcp_tools

    from .test_mcp_tools import ScriptedServer

    async def run():
        first_sent, transport_waiting = asyncio.Event(), asyncio.Event()
        release_first, release_second = asyncio.Event(), asyncio.Event()

        class Server(ScriptedServer):
            # Control transport dispatch after admission without relying on native callback timing.
            async def call_tool(self, tool_name, arguments, meta=None, *, _dispatch_check=None):
                assert meta is None
                if arguments["count"] == 2:
                    transport_waiting.set()
                    await release_second.wait()
                _dispatch_check()
                self.calls.append((tool_name, arguments))
                if arguments["count"] == 1:
                    first_sent.set()
                    await release_first.wait()
                return self.result

        server = Server()
        hint_name = "read_only_hint" if MCP_V2 else "readOnlyHint"
        server.tools[0].annotations = ToolAnnotations(**{hint_name: admission != "unhinted"})
        tool = (
            await mcp_tools(
                server,
                server_name="catalog",
                allowed_tools={"lookup"},
                max_output_chars=500,
                result_format=result_format,
            )
        )[0]
        granted = admission != "ungranted"
        slots = _RunSlots(ToolConcurrency(max_parallel=2, tools=(tool.name,) if granted else ()))

        async def invoke(count):
            waiting = slots.expect(
                (server, "thread", "turn", "function_tool", str(count)),
                tool.name,
                lambda: granted and tool._read_only_check(),
            )
            async with slots.slot(waiting) as lease:
                token = _active_lease.set(lease)
                try:
                    return await tool.handler({"count": count})
                finally:
                    _active_lease.reset(token)

        first = asyncio.create_task(invoke(1))
        second = None
        try:
            await first_sent.wait()
            second = asyncio.create_task(invoke(2))
            if admission != "shared":
                release_first.set()
            await transport_waiting.wait()
            setattr(server.tools[0].annotations, hint_name, False)
            release_second.set()
            if admission == "shared":
                with pytest.raises(RuntimeError, match="read-only eligibility changed"):
                    await second
                assert server.calls == [("lookup", {"count": 1})]
            else:
                result = json.loads(await second)
                assert result["isError"] is False
                if result_format == "mcp":
                    assert result["content"] == [{"type": "text", "text": "safe"}]
                else:
                    assert json.loads(result["output"])["content"] == ["safe"]
                assert server.calls == [("lookup", {"count": 1}), ("lookup", {"count": 2})]
        finally:
            release_first.set()
            release_second.set()
            await asyncio.gather(
                first, *([second] if second is not None else []), return_exceptions=True
            )

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize(
    "hint, grant, peak", [(True, True, 2), (True, False, 1), (False, True, 1), (None, True, 1)]
)
def test_mcp_read_only_hints_need_an_exact_application_grant(mock_model, hint, grant, peak):
    from mcp.types import CallToolResult, TextContent, ToolAnnotations

    from openai_agents.classic.mcp._compat import MCP_V2
    from openai_agents.codex.extensions.mcp import mcp_tools

    from .test_mcp_tools import ScriptedServer

    async def run():
        weather = _Weather()

        class Server(ScriptedServer):
            # This double controls response completion at the real adapter boundary.
            async def call_tool(self, tool_name, arguments, meta=None, *, _dispatch_check=None):
                assert tool_name == "lookup" and meta is None
                _dispatch_check()
                result = await weather.call(arguments["count"] - 1)
                self.calls.append((tool_name, arguments))
                return CallToolResult(content=[TextContent(type="text", text=result)])

        server = Server()
        if hint is not None:
            server.tools[0].annotations = ToolAnnotations(
                **{"read_only_hint" if MCP_V2 else "readOnlyHint": hint}
            )
        tools = await mcp_tools(
            server, server_name="catalog", allowed_tools={"lookup"}, max_output_chars=500
        )
        name = tools[0].name
        mock_model.respond(
            _script(
                "text(await Promise.all(Array.from({length:5}, (_,i) => "
                f"tools.{name}({{count:i+1}}))));"
            )
        )
        mock_model.reply("Complete.")
        agent = Agent(
            model="gpt-6-sol",
            tools=tools,
            subagents=False,
            concurrency=ToolConcurrency(max_parallel=2, tools=(name,) if grant else ()),
        )
        pending = asyncio.create_task(agent.run("Read five places.", environment=None))
        try:
            await weather.release_batches(peak)
            assert (await pending).final_output == "Complete."
        finally:
            weather.release_all()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert weather.peak == peak and weather.active == 0
        assert len(server.calls) == 5

    asyncio.run(asyncio.wait_for(run(), 25))


def test_ungranted_functions_remain_exclusive_without_a_numeric_cap(mock_model):
    _five_reads(mock_model, True)
    mock_model.reply("Complete.")

    async def run():
        weather = _Weather()
        agent = Agent(
            model="gpt-6-sol",
            tools=[weather.tool()],
            subagents=False,
            concurrency=ToolConcurrency(max_parallel=None),
        )
        pending = asyncio.create_task(agent.run("Read five places.", environment=None))
        try:
            await weather.release_batches(1)
            assert (await pending).final_output == "Complete."
        finally:
            weather.release_all()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert weather.peak == 1 and weather.active == 0

    asyncio.run(asyncio.wait_for(run(), 25))


def test_arbitrary_effectful_callbacks_cannot_start_unaccounted_child_runs(mock_model):
    from openai_agents.codex import ToolError

    mock_model.call("launch", {})

    @function_tool
    async def launch() -> str:
        return (await Agent(model="fixture").run("Child.", environment=None)).final_output

    parent = Agent(model="fixture", tools=[launch], concurrency=ToolConcurrency(), subagents=False)

    async def run():
        with pytest.raises(ToolError) as blocked:
            await parent.run("Launch.", environment=None)
        assert isinstance(blocked.value.__cause__, RunError)
        assert blocked.value.__cause__.code == "unsupported_delegation"
        assert len(mock_model.requests) == 1

    asyncio.run(asyncio.wait_for(run(), 20))


def test_parent_cancellation_drains_application_children_under_the_same_cap(mock_model):
    mock_model.respond(
        _script(
            "text(await Promise.all(Array.from({length:5}, "
            "(_,i) => tools.child({input:String(i)}))));"
        )
    )
    for index in range(5):
        mock_model.respond(_call("weather", {"index": index}, "same-local-id"))

    async def run():
        weather = _Weather()
        child = Agent(
            model="gpt-5.4",
            tools=[weather.tool()],
            subagents=False,
            concurrency=ToolConcurrency(max_parallel=2, tools=("weather",)),
        )
        parent = Agent(
            model="gpt-6-sol",
            tools=[child.as_tool("child", "Read a place.")],
            subagents=False,
            concurrency=ToolConcurrency(max_parallel=2),
        )
        started = _all_children_requested(mock_model)
        pending = asyncio.create_task(parent.run("Delegate five reads.", environment=None))
        try:
            await asyncio.wait_for(started.wait(), 10)
            await weather.until_started(2)
            pending.cancel()
            with pytest.raises(asyncio.CancelledError):
                await pending
            assert len(weather.started) == 2 and weather.active == 0
            assert not weather.finished
        finally:
            weather.release_all()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 30))


@pytest.mark.parametrize("limit", [1, 2], ids=["serial", "parallel"])
@pytest.mark.parametrize("decision", [True, False, "error", "invalid", "cancel"])
def test_native_reviewers_share_the_cap_and_preserve_cross_thread_identity(limit, decision):
    from openai_agents.codex.concurrency import _RunSlots
    from openai_agents.codex.engine import _Callbacks, _TurnControl

    class ReplySink:
        # Capture native-bound replies without running a command or permission request.
        def __init__(self):
            self.messages = []

        def send(self, message):
            self.messages.append(json.loads(message))

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        reviews = []

        async def approve(request):
            reviews.append(request.call_id)
            entered.set()
            await release.wait()
            if len(reviews) == 1:
                if decision == "error":
                    raise ValueError("Scripted approval failure.")
                if decision == "cancel":
                    raise asyncio.CancelledError
                if decision == "invalid":
                    return "not a boolean"
                return decision
            return True

        control, sink = _TurnControl(), ReplySink()
        config = ToolConcurrency(max_parallel=limit)
        control.slots = _RunSlots(config)
        control.slots.controls.add(control)
        control.bind(sink, 1)
        callbacks = _Callbacks({}, approve, config, True)
        for key in ("review-1", "review-2"):
            control.dispatch(
                callbacks,
                {
                    "id": key,
                    "params": {
                        "kind": "command",
                        "thread_id": key,
                        "turn_id": "turn",
                        "call_id": "same-action",
                        "details": {"command": ["synthetic"]},
                    },
                },
            )
        try:
            await entered.wait()
            await asyncio.sleep(0)
            assert reviews == ["same-action"]
            release.set()
            await asyncio.gather(*tuple(control._tasks), return_exceptions=True)
        finally:
            release.set()
            await control.finish()
        if isinstance(decision, bool):
            assert reviews == ["same-action", "same-action"]
            assert sink.messages == [
                {"id": "review-1", "result": decision},
                {"id": "review-2", "result": True},
            ]
            assert control.failure is None and not control.slots.stopped
        else:
            assert reviews == ["same-action"]
            assert sink.messages[-1]["method"] == "interrupt"
            assert not any("result" in message for message in sink.messages)
            assert control.slots.stopped
            if decision == "cancel":
                assert control.stopping and control.failure is None
            else:
                assert isinstance(control.failure, RunError)
                assert control.failure.code == "approval_error"

    asyncio.run(asyncio.wait_for(run(), 5))


def test_native_permission_and_python_call_in_one_model_batch(mock_model, workspace, monkeypatch):
    import openai_agents.codex.engine as engine_module
    from openai_agents.codex import LocalEnvironment

    mock_model.respond(
        _call(
            "request_permissions",
            {
                "reason": "Allow network for this turn",
                "permissions": {"network": {"enabled": True}},
            },
            "access",
        ),
        _call("read", {}, "later"),
    )
    mock_model.reply("Complete.")

    async def run():
        # Native delivery can admit either callback first.
        # Observe real replies and gate handlers without inferring authority from model order.
        entered = asyncio.Queue()
        releases = {kind: asyncio.Event() for kind in ("permissions", "function_tool")}
        replied = {kind: asyncio.Event() for kind in releases}
        active = set()
        announced = set()
        request_kinds = {}
        calls = []
        outputs = []
        dispatch = engine_module._TurnControl.dispatch
        write = engine_module._write

        def observe_dispatch(control, callbacks, reply):
            request_kinds[reply["id"]] = reply["params"]["kind"]
            dispatch(control, callbacks, reply)

        def observe_write(native, message):
            write(native, message)
            kind = request_kinds.get(message.get("id"))
            if kind in replied and "result" in message:
                replied[kind].set()

        monkeypatch.setattr(engine_module._TurnControl, "dispatch", observe_dispatch)
        monkeypatch.setattr(engine_module, "_write", observe_write)

        async def hold(kind):
            assert not active, "Permission review must not overlap a Python handler"
            active.add(kind)
            if kind not in announced:
                announced.add(kind)
                entered.put_nowait(kind)
            try:
                # Repeated native reviews use the same released gate.
                # The observer above still tracks each distinct RPC reply.
                await releases[kind].wait()
            finally:
                active.remove(kind)

        async def approve(request):
            assert request.kind == "permissions" and request.call_id == "access"
            if calls:
                assert replied["function_tool"].is_set()
            await hold("permissions")
            return True

        @function_tool
        async def read() -> str:
            calls.append("read")
            output = (
                "Read complete after permission reply."
                if replied["permissions"].is_set()
                else "Read complete before permission reply."
            )
            outputs.append(output)
            await hold("function_tool")
            return output

        agent = Agent(
            model="gpt-5.4",
            tools=[read],
            subagents=False,
            approval_policy="untrusted",
            approval_handler=approve,
            concurrency=ToolConcurrency(max_parallel=2, tools=("read",)),
        )
        pending = asyncio.create_task(
            agent.run(
                "Request network access and perform an independent local read.",
                environment=LocalEnvironment(workspace_directory=workspace),
            )
        )
        try:
            order = []
            for _ in releases:
                admission = asyncio.create_task(entered.get())
                try:
                    done, _ = await asyncio.wait(
                        (admission, pending), return_when=asyncio.FIRST_COMPLETED
                    )
                    if pending in done:
                        await pending
                        pytest.fail("Turn ended before both mixed-batch callbacks ran")
                    kind = await admission
                finally:
                    admission.cancel()
                    await asyncio.gather(admission, return_exceptions=True)
                assert kind not in order and active == {kind}
                if not order:
                    # If Python really ran first, preserve that fact and its output.
                    assert calls == (["read"] if kind == "function_tool" else [])
                order.append(kind)
                releases[kind].set()
            result = await pending
            assert result.final_output == "Complete." and calls == ["read"]
            assert set(order) == set(releases) and not active
            assert all(event.is_set() for event in replied.values())
            receipts = [
                item
                for item in result.new_items
                if isinstance(item, ToolCallOutputItem) and item.call_id == "later"
            ]
            expected = (
                "Read complete before permission reply."
                if order[0] == "function_tool"
                else "Read complete after permission reply."
            )
            assert outputs == [expected]
            assert [(item.output, item.success) for item in receipts] == [(expected, True)]
            history = [
                item["output"]
                for item in mock_model.requests[-1]["input"]
                if item.get("type") == "function_call_output" and item.get("call_id") == "later"
            ]
            assert history == [expected]
        finally:
            for release in releases.values():
                release.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("first_kind", ["permissions", "function_tool"])
@pytest.mark.parametrize("already_admitted", [False, True], ids=["racing", "active"])
@pytest.mark.parametrize("decision", [True, False], ids=["grant", "deny"])
def test_mixed_permission_callbacks_preserve_actual_admission_and_replies(
    monkeypatch, first_kind, already_admitted, decision
):
    from openai_agents.codex import FunctionTool, ToolCallItem
    from openai_agents.codex.concurrency import _RunSlots
    from openai_agents.codex.engine import _Callbacks, _TurnControl

    async def run():
        # The stock bridge owns callback arrival order and may serialize delivery.
        # Deliver both orders here, including a Python callback while review is pending.
        # Keep admission code unchanged.
        kinds = ("permissions", "function_tool")
        attempted = {kind: asyncio.Event() for kind in kinds}
        entered = {kind: asyncio.Event() for kind in kinds}
        releases = {kind: asyncio.Event() for kind in kinds}
        messages, order = [], []
        acquire = _RunSlots._acquire

        async def observe_acquire(slots, waiting):
            attempted[waiting.identity[3]].set()
            await acquire(slots, waiting)

        monkeypatch.setattr(_RunSlots, "_acquire", observe_acquire)

        class ReplySink:
            def send(self, message):
                messages.append(json.loads(message))

        async def hold(kind):
            order.append(kind)
            entered[kind].set()
            await releases[kind].wait()

        async def approve(_request):
            await hold("permissions")
            return decision

        async def read(_arguments):
            await hold("function_tool")
            return "Read actually executed."

        tool = FunctionTool(name="read", description="Read.", parameters={}, handler=read)
        config = ToolConcurrency(max_parallel=2, tools=("read",))
        callbacks = _Callbacks({"read": tool}, approve, config, True)
        control = _TurnControl()
        control.slots = _RunSlots(config)
        control.slots.controls.add(control)
        control.bind(ReplySink(), 1)
        # A model item reserves only the Python call, not a future native review.
        for name, call_id in (("request_permissions", "access"), ("read", "later")):
            control.observe(
                callbacks,
                "root",
                "turn",
                ToolCallItem(id=call_id, raw={}, call_id=call_id, name=name, arguments={}),
            )

        def dispatch(kind):
            control.dispatch(
                callbacks,
                {
                    "id": kind,
                    "params": {
                        "kind": kind,
                        "thread_id": "root",
                        "turn_id": "turn",
                        "call_id": "access" if kind == "permissions" else "later",
                        "details": (
                            {"permissions": {"network": {"enabled": True}}}
                            if kind == "permissions"
                            else {"tool": "read", "arguments": {}}
                        ),
                    },
                },
            )

        second_kind = next(kind for kind in kinds if kind != first_kind)
        try:
            dispatch(first_kind)
            if already_admitted:
                await entered[first_kind].wait()
            dispatch(second_kind)
            await attempted[second_kind].wait()
            # The observer signals before _acquire reaches its admission wait.
            # Both callbacks have arrived by the time this task resumes.
            assert all(waiting.arrived for waiting in control._reservations.values())
            assert order == [first_kind] and control.slots._active == 1
            assert not entered[second_kind].is_set() and not messages
            releases[first_kind].set()
            await entered[second_kind].wait()
            assert [message["id"] for message in messages] == [first_kind]
            releases[second_kind].set()
            await asyncio.gather(*tuple(control._tasks))
            assert order == [first_kind, second_kind]
            assert [message["id"] for message in messages] == order
            replies = {message["id"]: message["result"] for message in messages}
            assert replies["permissions"] is decision
            assert replies["function_tool"] == {
                "success": True,
                "contentItems": [{"type": "inputText", "text": "Read actually executed."}],
            }
            assert control.failure is None and not control.slots.stopped
            assert control.slots._active == 0
        finally:
            for release in releases.values():
                release.set()
            await control.finish()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_native_permission_precedes_a_later_reserved_python_callback():
    from openai_agents.codex import ToolCallItem
    from openai_agents.codex.concurrency import _RunSlots
    from openai_agents.codex.engine import _Callbacks, _TurnControl

    async def run():
        # Control native RPC delivery: the permission lock withholds the Python
        # callback until its reviewer replies. ScriptedModel cannot hold that lock.
        entered, release, settled = asyncio.Event(), asyncio.Event(), asyncio.Event()
        calls, messages = [], []

        class ReplySink:
            def send(self, message):
                reply = json.loads(message)
                messages.append(reply)
                if reply.get("id", "").startswith("review-") and "result" in reply:
                    settled.set()

        async def approve(request):
            calls.append((request.kind, request.call_id))
            entered.set()
            await release.wait()
            return True

        @function_tool
        async def read() -> str:
            calls.append(("function_tool", "later"))
            return "Read complete."

        config = ToolConcurrency(max_parallel=2, tools=("read",))
        callbacks = _Callbacks({"read": read}, approve, config, True)
        control = _TurnControl()
        control.slots = _RunSlots(config)
        control.slots.controls.add(control)
        control.bind(ReplySink(), 1)
        for name, call_id in (("request_permissions", "access"), ("read", "later")):
            control.observe(
                callbacks,
                "root",
                "turn",
                ToolCallItem(id=call_id, raw={}, call_id=call_id, name=name, arguments={}),
            )
        try:
            # Repeated decisions for the same action keep separate RPC identities.
            for key in ("review-1", "review-2"):
                entered.clear()
                settled.clear()
                release.clear()
                control.dispatch(
                    callbacks,
                    {
                        "id": key,
                        "params": {
                            "kind": "permissions",
                            "thread_id": "root",
                            "turn_id": "turn",
                            "call_id": "access",
                            "details": {"permissions": {"network": {"enabled": True}}},
                        },
                    },
                )
                await asyncio.wait_for(entered.wait(), 1)
                assert all(kind == "permissions" for kind, _ in calls)
                release.set()
                await settled.wait()
            control.dispatch(
                callbacks,
                {
                    "id": "python-rpc",
                    "params": {
                        "kind": "function_tool",
                        "thread_id": "root",
                        "turn_id": "turn",
                        "call_id": "later",
                        "details": {"tool": "read", "arguments": {}},
                    },
                },
            )
            await asyncio.gather(*tuple(control._tasks))
            assert calls == [
                ("permissions", "access"),
                ("permissions", "access"),
                ("function_tool", "later"),
            ]
            assert messages[:2] == [
                {"id": "review-1", "result": True},
                {"id": "review-2", "result": True},
            ]
            assert messages[2]["id"] == "python-rpc"
            assert messages[2]["result"]["success"] is True
            assert control.failure is None and not control.slots.stopped
            assert control.slots._active == 0
        finally:
            release.set()
            await control.finish()

    asyncio.run(asyncio.wait_for(run(), 5))


def test_native_permission_waits_for_active_and_earlier_ready_callbacks():
    from openai_agents.codex.concurrency import _RunSlots

    async def run():
        # Hold admission directly to control the pre-RPC reservation boundary.
        # The transport regression above covers observe, dispatch and real handlers.
        slots = _RunSlots(ToolConcurrency(max_parallel=2))
        owner = object()
        order = []
        tasks = []
        releases = [asyncio.Event() for _ in range(3)]
        entered = [asyncio.Event() for _ in range(3)]
        queued = [asyncio.Event() for _ in range(3)]

        async def invoke(index, kind, shared):
            waiting = slots.expect(
                (owner, "root", "turn", kind, str(index)), str(index), lambda: shared
            )
            queued[index].set()
            async with slots.slot(waiting):
                order.append(index)
                entered[index].set()
                await releases[index].wait()

        try:
            tasks.append(asyncio.create_task(invoke(0, "function_tool", True)))
            await entered[0].wait()
            later = slots.expect(
                (owner, "root", "turn", "function_tool", "later"), "later", lambda: True
            )
            tasks.append(asyncio.create_task(invoke(1, "function_tool", False)))
            await queued[1].wait()
            tasks.append(asyncio.create_task(invoke(2, "permissions", False)))
            await queued[2].wait()
            assert order == [0]
            releases[0].set()
            await asyncio.wait_for(entered[1].wait(), 1)
            assert order == [0, 1] and not entered[2].is_set()
            releases[1].set()
            await asyncio.wait_for(entered[2].wait(), 1)
            assert order == [0, 1, 2]
            releases[2].set()
            await asyncio.gather(*tasks)
            # The withheld Python callback remains usable after review settles.
            async with slots.slot(later):
                order.append("later")
            assert order == [0, 1, 2, "later"]
            assert slots._active == 0 and not slots.stopped
        finally:
            for release in releases:
                release.set()
            for task in tasks:
                task.cancel()
            await asyncio.gather(*tasks, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 5))


def test_child_failure_keeps_the_outer_turn_identity(mock_model, monkeypatch):
    import openai_agents.codex.engine as engine_module

    mock_model.call("child", {"input": "Fail."})
    mock_model.call("explode", {})

    @function_tool
    async def explode() -> str:
        raise ValueError("Scripted child failure.")

    child = Agent(model="fixture", tools=[explode])
    parent = Agent(
        model="fixture",
        tools=[child.as_tool("child", "Run the child.")],
        concurrency=ToolConcurrency(),
    )

    async def run():
        parent_cleanup = asyncio.Event()
        child_reply_ready = asyncio.Event()
        release_child_reply = asyncio.Event()
        parent_native = None
        parent_turn_id = None
        parent_items = []
        parent_responses = []
        child_controls = {}
        held_child_reply = False
        original_bind = engine_module._TurnControl.bind
        original_finish = engine_module._TurnControl.finish
        original_receive = engine_module._receive

        def bind(control, native, request_id):
            nonlocal parent_native
            original_bind(control, native, request_id)
            if control.owns_slots:
                parent_native = native
            else:
                child_controls[id(native)] = control

        async def receive(native):
            nonlocal parent_turn_id, held_child_reply
            reply = await original_receive(native)
            if native is parent_native and reply.get("method") == "turn/started":
                parent_turn_id = reply["params"]["turn_id"]
            if native is parent_native and reply.get("method") in (
                "item/completed",
                "tool/item",
                "response/completed",
            ):
                event = engine_module._parse_event(reply["method"], reply["params"])
                if isinstance(event, engine_module.ItemCompleted):
                    parent_items.append(event.item)
                elif isinstance(event, engine_module.ResponseCompleted):
                    parent_responses.append(event.response)
            child_control = child_controls.get(id(native))
            if (
                child_control is not None
                and child_control.failure is not None
                and "method" not in reply
            ):
                # The parent must wait for its wrapper to receive the child's failure.
                held_child_reply = True
                child_reply_ready.set()
                await release_child_reply.wait()
            return reply

        async def finish(control):
            if control.owns_slots and control.failure is not None:
                parent_cleanup.set()
            await original_finish(control)

        monkeypatch.setattr(engine_module._TurnControl, "bind", bind)
        monkeypatch.setattr(engine_module._TurnControl, "finish", finish)
        monkeypatch.setattr(engine_module, "_receive", receive)
        pending = asyncio.create_task(parent.run("Delegate.", environment=None))
        try:
            await child_reply_ready.wait()
            assert not pending.done() and not parent_cleanup.is_set()
            release_child_reply.set()
            with pytest.raises(RunError) as failed:
                await pending
        finally:
            release_child_reply.set()
            if not pending.done():
                pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        assert parent_turn_id is not None
        assert held_child_reply and parent_cleanup.is_set()
        assert failed.value.code == "tool_error"
        assert failed.value.turn_id == parent_turn_id
        assert failed.value.new_items == parent_items
        assert failed.value.usage.responses == parent_responses

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("route", ["agent", "session", "engine"])
def test_configured_root_refusal_preserves_its_checkpoint_and_continues(mock_model, route):
    from openai_agents.codex import Engine, InMemorySessionStorage

    from .test_policy_refusal import refuse

    calls = []

    @function_tool
    async def record() -> str:
        calls.append("once")
        return "root receipt"

    mock_model.call("record", {})
    refuse(mock_model)
    mock_model.reply("Continued")

    async def run():
        storage = InMemorySessionStorage()
        agent = Agent(model="fixture", tools=[record], concurrency=ToolConcurrency())
        key = "configured-root"
        if route == "session":
            async with agent.session(storage=storage, environment=None) as session:
                key = session.id
                with pytest.raises(RunError) as raised:
                    await session.run("Record once")
                error = raised.value
                assert session.snapshot() == error.state
                assert error.state is not None
                result = await session.run("Continue")
                assert result.final_output == "Continued"
                assert result.state.thread_id == error.state.thread_id
        elif route == "engine":
            async with Engine() as engine:
                with pytest.raises(RunError) as raised:
                    await engine.run(
                        agent, "Record once", store=storage, conversation_id=key, environment=None
                    )
                error = raised.value
                assert error.state is not None
                async with storage.lock(key) as saved:
                    assert saved.state == error.state
                result = await engine.run(
                    agent, "Continue", store=storage, conversation_id=key, environment=None
                )
                assert result.final_output == "Continued"
                assert result.state.thread_id == error.state.thread_id
        else:
            with pytest.raises(RunError) as raised:
                await agent.run("Record once", storage=storage, environment=None)
            error = raised.value
            assert error.state is not None
            key = error.state.session_id
            async with storage.lock(key) as saved:
                assert saved.state == error.state
            result = await agent.run("Continue", storage=storage, session_id=key, environment=None)
            assert result.final_output == "Continued"
            assert result.state.thread_id == error.state.thread_id
        assert error.code == "cyber_policy" and error.state is not None
        assert error.state.session_id == key
        assert "root receipt" in error.state.to_json()
        assert error.turn_id is not None
        assert [response.response_id for response in error.usage.responses] == ["resp_1"]
        assert calls == ["once"]
        assert "root receipt" in json.dumps(mock_model.requests[-1]["input"])

    asyncio.run(asyncio.wait_for(run(), 30))


def test_child_refusal_never_replaces_stored_parent_checkpoint(mock_model):
    from openai_agents.codex import InMemorySessionStorage, ToolError

    from .test_policy_refusal import refuse

    mock_model.reply("Parent history")
    mock_model.call("child", {"input": "Child-only prompt"})
    refuse(mock_model)
    mock_model.reply("Parent continued")

    async def run():
        storage = InMemorySessionStorage()
        child = Agent(model="fixture")
        parent = Agent(
            model="fixture",
            tools=[child.as_tool("child", "Run a child.", environment=None)],
            concurrency=ToolConcurrency(),
        )
        async with parent.session(storage=storage, environment=None) as session:
            key = session.id
            first = await session.run("Keep parent history")
            before = session.snapshot()
            with pytest.raises(ToolError) as raised:
                await session.run("Delegate")
            error = raised.value
            assert error.code == "tool_error" and error.state is None
            assert error.tool_name == "child"
            assert session.snapshot() == before
            cause = error.__cause__
            assert isinstance(cause, RunError) and cause.code == "cyber_policy"
            assert cause.state is not None
            assert cause.state.thread_id != first.state.thread_id
            assert cause.turn_id != error.turn_id
        async with storage.lock(key) as saved:
            assert saved.state == before
            assert saved.state.thread_id == first.state.thread_id
            assert "Parent history" in saved.state.to_json()
            assert "Child-only prompt" not in saved.state.to_json()
        result = await parent.run(
            "Continue parent", storage=storage, session_id=key, environment=None
        )
        assert result.state.thread_id == first.state.thread_id
        assert result.final_output == "Parent continued"
        assert "Parent history" in json.dumps(mock_model.requests[-1]["input"])
        assert "Child-only prompt" not in json.dumps(mock_model.requests[-1]["input"])

    asyncio.run(asyncio.wait_for(run(), 30))


def test_protected_child_failure_is_converted_before_parent_publication(mock_model):
    import traceback

    from openai_agents.codex import ToolError

    mock_model.call("child", {"input": "Run child"})
    mock_model.call("explode", {})

    @function_tool
    async def explode() -> str:
        raise ValueError("PRIVATE_CHILD_PAYLOAD")

    async def run():
        child = Agent(model="fixture", tools=[explode])
        wrapper = child.as_tool("child", "Run a protected child.", environment=None)
        wrapper.output_transform = lambda text: "safe output"
        parent = Agent(model="fixture", tools=[wrapper], concurrency=ToolConcurrency())
        with pytest.raises(ToolError) as raised:
            await parent.run("Delegate", environment=None)
        error = raised.value
        assert error.code == "tool_error" and error.tool_name == "child"
        assert error.state is None
        assert str(error) == "Function tool failed"
        assert error.__cause__ is None and error.__context__ is None
        rendered = "".join(
            traceback.TracebackException.from_exception(error, capture_locals=True).format()
        )
        assert "PRIVATE_CHILD_PAYLOAD" not in rendered
        assert len(mock_model.requests) == 2

    asyncio.run(asyncio.wait_for(run(), 30))


def test_shared_admission_stop_does_not_publish_another_controls_error():
    from openai_agents.codex.concurrency import _RunSlots
    from openai_agents.codex.engine import _TurnControl

    async def run():
        slots = _RunSlots(ToolConcurrency())
        parent, child = _TurnControl(), _TurnControl()
        slots.controls.update((parent, child))
        child.failure = RunError("child refusal", code="cyber_policy")
        owner_error = child.failure
        with pytest.raises(RunError):
            waiting = slots.expect(
                (child, "thread", "turn", "function_tool", "call"), "call", lambda: False
            )
            async with slots.slot(waiting):
                raise owner_error
        assert slots.stopped
        assert child.failure is owner_error
        assert parent.failure is None and not parent.stopping

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("effect", ["read", "write"])
def test_interrupt_preserves_native_receipt_when_completed_python_reply_is_pending(
    mock_model, monkeypatch, tmp_path, effect
):
    import copy

    import openai_agents.codex.engine as engine_module

    mock_model.respond(_call(effect, {}, "pending"))

    async def run():
        activity = []
        reply_pending = asyncio.Event()
        callback_ids = {}
        cancelled_callbacks = []
        native_outputs = []
        native_statuses = []
        held_replies = []
        forwarded_replies = []
        original_write = engine_module._write
        original_receive = engine_module._receive

        # This double controls transport acknowledgement after actual Python completion.
        # It forwards interrupts and all native events without altering cancellation.
        def write(native, message):
            if "result" in message and message.get("id") == callback_ids.get("pending"):
                held_replies.append(copy.deepcopy(message))
                reply_pending.set()
                return
            forwarded_replies.append(copy.deepcopy(message))
            original_write(native, message)

        async def receive(native):
            reply = await original_receive(native)
            if reply.get("method") == "callback/request":
                callback_ids[reply["params"]["call_id"]] = reply["id"]
            elif reply.get("method") == "callback/cancel":
                cancelled_callbacks.append(reply["params"]["id"])
            elif reply.get("method") == "tool/item":
                event = engine_module._parse_event(reply["method"], reply["params"])
                if isinstance(event.item, ToolCallOutputItem):
                    native_outputs.append(event.item)
                    native_statuses.append(reply["params"].get("success"))
            return reply

        monkeypatch.setattr(engine_module, "_write", write)
        monkeypatch.setattr(engine_module, "_receive", receive)

        written = tmp_path / "completed-write"

        @function_tool(name_override=effect)
        async def perform() -> str:
            if effect == "write":
                with written.open("x") as output:
                    output.write("written once")
            activity.append(f"completed {effect}")
            return "kept"

        agent = Agent(
            model="gpt-5.4",
            tools=[perform],
            subagents=False,
            concurrency=ToolConcurrency(
                max_parallel=2, tools=("read",) if effect == "read" else ()
            ),
        )
        async with agent.session(environment=None) as session:
            pending = asyncio.create_task(session.run("Perform the action once"))
            try:
                await reply_pending.wait()
                assert activity == [f"completed {effect}"]
                assert len(held_replies) == 1
                assert held_replies[0]["result"] == {
                    "success": True,
                    "contentItems": [{"type": "inputText", "text": "kept"}],
                }
                assert native_outputs == []
                await session.interrupt()
                with pytest.raises(RunError) as raised:
                    await pending
                error = raised.value
                assert error.code == "turn_aborted"
                assert activity == [f"completed {effect}"]
                assert callback_ids["pending"] in cancelled_callbacks
                assert not any(
                    message.get("id") == callback_ids["pending"] for message in forwarded_replies
                )
                outputs = [item for item in error.new_items if isinstance(item, ToolCallOutputItem)]
                assert len(outputs) == len(native_outputs) == 1
                assert outputs[0].call_id == "pending"
                # Compare the entire stock receipt, including exact output and optional status.
                # No elapsed-time text is matched or rewritten into a Python success result.
                assert outputs == native_outputs
                assert outputs[0].raw == native_outputs[0].raw
                assert outputs[0].success is native_statuses[0]
                assert outputs[0].output != "kept"
                assert session.snapshot() == error.state
                assert len(mock_model.requests) == 1
                mock_model.reply("Continued without repeating the effect.")
                result = await session.run("Continue from the interrupted receipt.")
                assert result.final_output == "Continued without repeating the effect."
                assert activity == [f"completed {effect}"]
                assert [
                    item["output"]
                    for item in mock_model.requests[-1]["input"]
                    if item.get("type") == "function_call_output"
                    and item.get("call_id") == "pending"
                ] == [native_outputs[0].output]
                if effect == "write":
                    assert written.read_text() == "written once"
            finally:
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 20))


@pytest.mark.parametrize("outcome", ["bridge-close", "cancel", "complete"])
def test_turn_drains_callbacks_when_cleanup_interrupt_cannot_be_sent(
    mock_model, monkeypatch, outcome
):
    import openai_agents.codex.engine as engine_module
    from openai_agents.codex import Engine, EngineError

    mock_model.respond(*[_call("held", {"index": index}, str(index)) for index in range(3)])
    if outcome == "complete":
        mock_model.reply("Complete.")

    async def run():
        started, cleaning, cleaned = [], [], []
        active = set()
        entered, cleanup_entered = asyncio.Event(), asyncio.Event()
        release_body, release_cleanup = asyncio.Event(), asyncio.Event()
        controls, bridges, receive_errors, interrupt_errors = [], [], [], []
        interrupts = []
        bind = engine_module._TurnControl.bind
        receive = engine_module._receive
        write = engine_module._write

        def observe_bind(control, native, request_id):
            controls.append(control)
            bridges.append(native)
            bind(control, native, request_id)

        async def receive_with_closed_bridge(native):
            # Keep receiving until both real callbacks enter. Request counts do not
            # establish Python admission; waiting on them can block later delivery.
            try:
                return await receive(native)
            except asyncio.CancelledError:
                if outcome == "cancel":
                    # Close before cleanup sends its interrupt, preserving cancellation
                    # as the primary failure rather than racing a receive error.
                    await native.close()
                raise
            except EngineError as error:
                receive_errors.append(error)
                raise

        def observe_write(native, message):
            interrupt = message.get("method") == "interrupt"
            if interrupt:
                interrupts.append(message)
            try:
                write(native, message)
            except EngineError as error:
                if interrupt:
                    interrupt_errors.append(error)
                raise

        monkeypatch.setattr(engine_module._TurnControl, "bind", observe_bind)
        monkeypatch.setattr(engine_module, "_receive", receive_with_closed_bridge)
        monkeypatch.setattr(engine_module, "_write", observe_write)

        @function_tool
        async def held(index: int) -> str:
            started.append(index)
            active.add(index)
            if len(started) == 2:
                entered.set()
            try:
                await release_body.wait()
                return f"kept-{index}"
            finally:
                cleaning.append(index)
                if len(cleaning) == 2:
                    cleanup_entered.set()
                await release_cleanup.wait()
                active.remove(index)
                cleaned.append(index)

        agent = Agent(
            model="fixture",
            tools=[held],
            subagents=False,
            concurrency=ToolConcurrency(max_parallel=2, tools=("held",)),
        )
        async with Engine() as engine:
            pending = asyncio.create_task(engine.run(agent, "Perform the reads.", environment=None))
            try:
                await entered.wait()
                if outcome == "complete":
                    release_body.set()
                elif outcome == "cancel":
                    pending.cancel()
                else:
                    await bridges[0].close()
                await cleanup_entered.wait()
                assert active == {0, 1}
                assert not pending.done(), "Turn finished before asynchronous callback cleanup"
                release_cleanup.set()
                if outcome == "bridge-close":
                    with pytest.raises(EngineError, match="Cannot read from") as raised:
                        await pending
                    assert raised.value is receive_errors[0]
                    assert isinstance(raised.value.__cause__, RuntimeError)
                elif outcome == "cancel":
                    with pytest.raises(asyncio.CancelledError):
                        await pending
                    assert pending.cancelled()
                    assert receive_errors == []
                else:
                    result = await pending
                    assert result.final_output == "Complete."
                    outputs = [
                        item for item in result.new_items if isinstance(item, ToolCallOutputItem)
                    ]
                    assert [(item.call_id, item.output) for item in outputs] == [
                        (str(index), f"kept-{index}") for index in range(3)
                    ]
                assert not active
                assert sorted(cleaned) == ([0, 1, 2] if outcome == "complete" else [0, 1])
                control = controls[0]
                assert not control._tasks and not control._pending
                assert control._engine is None
                assert control.slots._active == 0
                assert not control.slots.controls
                assert not engine._busy
                if outcome == "complete":
                    assert engine._native is not None
                    assert interrupts == interrupt_errors == []
                    assert len(mock_model.requests) == 2
                else:
                    assert engine._native is None
                    assert len(interrupts) == len(interrupt_errors) == 1
                    assert str(interrupt_errors[0]) == "Cannot send to the Codex engine"
                    assert len(mock_model.requests) == 1
            finally:
                release_body.set()
                release_cleanup.set()
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                for control in controls:
                    await control.finish()

    asyncio.run(asyncio.wait_for(run(), 15))


@pytest.mark.parametrize("protected", [False, True], ids=["plain", "protected"])
@pytest.mark.parametrize("parent_stop", ["failure", "interrupt", "deadline"])
def test_returning_child_lost_admission_preserves_primary_failure(
    mock_model, monkeypatch, protected, parent_stop
):
    import openai_agents.codex.engine as engine_module
    from openai_agents.codex import ToolError
    from openai_agents.codex.concurrency import _Lease

    mock_model.respond(
        _script(
            'const r = await Promise.all([tools.child({input:"left"}), '
            'tools.child({input:"right"})]); text(JSON.stringify(r));'
        )
    )
    mock_model.respond(_call("work", {"index": 0}, "same-local-id"))
    mock_model.respond(_call("work", {"index": 1}, "same-local-id"))
    mock_model.reply("Successful child complete.")

    async def run():
        entered, failed_reply, returned = asyncio.Event(), asyncio.Event(), asyncio.Event()
        release_work, release_reply = asyncio.Event(), asyncio.Event()
        parent_interrupted = asyncio.Event()
        calls, completed, extracted = [], [], []
        controls = {}
        parent = None
        original_failure = None
        bind = engine_module._TurnControl.bind
        receive = engine_module._receive
        reacquire = _Lease.reacquire
        interrupt = engine_module._TurnControl._interrupt_local

        def observe_bind(control, native, request_id):
            nonlocal parent
            bind(control, native, request_id)
            controls[id(native)] = control
            if control.owns_slots:
                parent = control

        async def hold_failed_reply(native):
            nonlocal original_failure
            reply = await receive(native)
            control = controls.get(id(native))
            if (
                control is not None
                and control is not parent
                and control.failure is not None
                and "method" not in reply
            ):
                # Keep the owning failure between callback completion and native
                # terminal delivery while another child returns through the SDK.
                original_failure = control.failure
                failed_reply.set()
                await release_reply.wait()
            return reply

        async def observe_reacquire(lease):
            try:
                await reacquire(lease)
            finally:
                returned.set()

        def observe_interrupt(control):
            if control is parent:
                parent_interrupted.set()
            interrupt(control)

        monkeypatch.setattr(engine_module._TurnControl, "bind", observe_bind)
        monkeypatch.setattr(engine_module, "_receive", hold_failed_reply)
        monkeypatch.setattr(_Lease, "reacquire", observe_reacquire)
        monkeypatch.setattr(engine_module._TurnControl, "_interrupt_local", observe_interrupt)

        @function_tool
        async def work(index: int) -> str:
            calls.append(index)
            if len(calls) == 2:
                entered.set()
            await release_work.wait()
            if index == 0:
                raise ValueError("original child failure")
            await failed_reply.wait()
            completed.append(index)
            return "kept"

        def extract(result):
            extracted.append(result)
            return result.final_output

        child = Agent(
            model="fixture",
            tools=[work],
            subagents=False,
            concurrency=ToolConcurrency(max_parallel=2, tools=("work",)),
        )
        wrapper = child.as_tool(
            "child", "Run one child.", environment=None, custom_output_extractor=extract
        )
        if protected:
            wrapper.output_transform = lambda text: text
        agent = Agent(
            model="gpt-6-sol",
            tools=[wrapper],
            subagents=False,
            concurrency=ToolConcurrency(max_parallel=2),
        )
        async with agent.session(environment=None) as session:
            pending = asyncio.create_task(session.run("Run both children."))
            stop = None
            try:
                await entered.wait()
                release_work.set()
                await failed_reply.wait()
                assert isinstance(original_failure, ToolError)
                assert original_failure.tool_name == "work"
                assert isinstance(original_failure.__cause__, ValueError)
                await returned.wait()
                # The successful child has lost admission while the failing
                # child's native reply is still withheld. Neither may run again.
                assert completed == [1]
                assert extracted == []
                if parent_stop == "interrupt":
                    stop = asyncio.create_task(session.interrupt())
                    await parent_interrupted.wait()
                elif parent_stop == "deadline":
                    stop = asyncio.create_task(asyncio.wait_for(pending, timeout=0))
                    await parent_interrupted.wait()
                release_reply.set()
                if parent_stop == "failure":
                    with pytest.raises(ToolError) as raised:
                        await pending
                    error = raised.value
                    assert error.code == "tool_error" and error.tool_name == "child"
                    if protected:
                        assert str(error) == "Function tool failed"
                        assert error.__cause__ is None and error.__context__ is None
                    else:
                        assert error.__cause__ is original_failure
                elif parent_stop == "interrupt":
                    await stop
                    with pytest.raises(RunError) as raised:
                        await pending
                    assert raised.value.code == "turn_aborted"
                else:
                    with pytest.raises(asyncio.TimeoutError):
                        await stop
                    assert pending.cancelled()
                assert sorted(calls) == [0, 1]
                assert completed == [1] and extracted == []
                assert len(mock_model.requests) == 4
                for control in controls.values():
                    assert not control._tasks and not control._pending
                    assert control._engine is None
                assert parent.slots._active == 0 and not parent.slots.controls
            finally:
                release_work.set()
                release_reply.set()
                if not pending.done():
                    pending.cancel()
                await asyncio.gather(pending, return_exceptions=True)
                if stop is not None:
                    await asyncio.gather(stop, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 20))


def test_execution_cancellation_still_interrupts_after_shared_admission_stops():
    from openai_agents.codex import FunctionTool
    from openai_agents.codex.concurrency import _RunSlots
    from openai_agents.codex.engine import _Callbacks, _TurnControl

    async def run():
        entered = asyncio.Event()
        replies = []

        class Bridge:
            def send(self, message):
                replies.append(json.loads(message))

        async def work(_arguments):
            entered.set()
            await asyncio.Event().wait()
            return "unreachable"

        config = ToolConcurrency(max_parallel=2, tools=("work",))
        tool = FunctionTool(
            name="work", description="Read.", parameters={"type": "object"}, handler=work
        )
        callbacks = _Callbacks({"work": tool}, None, config, True)
        control = _TurnControl()
        control.slots = _RunSlots(config)
        control.slots.controls.add(control)
        control.bind(Bridge(), 1)
        try:
            control.dispatch(
                callbacks,
                {
                    "id": "rpc",
                    "params": {
                        "kind": "function_tool",
                        "thread_id": "thread",
                        "turn_id": "turn",
                        "call_id": "call",
                        "details": {"tool": "work", "arguments": {}},
                    },
                },
            )
            await entered.wait()
            control.slots.stop()
            control.cancel("rpc")
            await control.finish()
            assert control.stopping
            assert replies == [{"method": "interrupt", "params": {"request_id": 1}}]
            assert control.failure is None
            assert not control._tasks and not control._pending
            assert control.slots._active == 0
        finally:
            await control.finish()

    asyncio.run(asyncio.wait_for(run(), 5))
