"""Restored approvals are visible without blocking snapshots on application work."""

from __future__ import annotations

import asyncio
from contextlib import suppress
from dataclasses import replace

import pytest

from agents import Agent, Allow, FunctionTool, NativeProvider, Session, function_tool
from tests._asyncio import timeout
from tests.native_fixtures import (
    assistant_output,
    function_call,
    responses as responses,
    tool_output,
)
from tests.test_native_configured_agent_tool import MODEL, fixture as configured_agents, peer
from tests.test_native_manual_tools import LookupArgs, next_request, provider


async def test_restored_session_lists_pending_approval(responses):
    ran: list[str] = []

    @function_tool(needs_approval=True)
    async def delete_file(path: str) -> str:
        ran.append(path)
        return f"deleted {path}"

    responses.respond(function_call("delete_file", {"path": "a.txt"}, "call_1"))
    responses.respond(assistant_output("done"))
    agent = Agent(instructions="Delete files.", tools=[delete_file], provider=provider(responses))
    async with timeout(25):
        async with agent.session() as source:
            turn = await source.submit("Delete a.txt.")
            await turn.wait_for_request_or_result()
            state = await source.suspend()

        async with agent.session(state=state) as restored:
            requests = await restored.pending_interactions()
            assert [request.call_id for request in requests] == ["call_1"]
            await requests[0].approve()
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "done"
    assert ran == ["a.txt"]
    assert tool_output(responses.requests[-1], "call_1") == "deleted a.txt"


async def test_restored_snapshot_includes_multiple_approvals_with_one_slot(responses):
    @function_tool(needs_approval=True)
    async def review(key: str) -> str:
        return key

    # A task factory can defer coroutine entry beyond the first event-loop turn.
    def deferred_factory(loop, coro, **kwargs):
        async def deferred():
            await asyncio.sleep(0)
            return await coro

        return asyncio.Task(deferred(), loop=loop, **kwargs)

    responses.respond(
        function_call("review", {"key": "a"}, "first"),
        function_call("review", {"key": "b"}, "second"),
    )
    responses.respond(assistant_output("done"))
    agent = Agent(instructions="Review both.", tools=[review], provider=provider(responses))
    async with timeout(25):
        async with agent.session(max_function_concurrency=1) as source:
            await source.submit("begin")
            stream = source.interactions()
            assert {(await anext(stream)).call_id, (await anext(stream)).call_id} == {
                "first",
                "second",
            }
            state = await source.suspend()

        loop = asyncio.get_running_loop()
        original = loop.get_task_factory()
        loop.set_task_factory(deferred_factory)
        try:
            async with agent.session(state=state, max_function_concurrency=1) as restored:
                requests = await restored.pending_interactions()
                assert {r.call_id for r in requests} == {"first", "second"}
                for request in requests:
                    await request.approve()
                assert restored.restored_turn is not None
                assert (await restored.restored_turn.get_result()).final_output == "done"
        finally:
            loop.set_task_factory(original)


async def suspend_mixed_requests(responses):
    @function_tool(needs_approval=True)
    async def delete_file(path: str) -> str:
        return f"deleted {path}"

    manual = FunctionTool(
        name="lookup", description="Look up.", input_type=LookupArgs, output_type=str
    )
    responses.respond(
        function_call("delete_file", {"path": "a.txt"}, "approval"),
        function_call("lookup", {"key": "a"}, "manual"),
    )
    responses.respond(assistant_output("done"))
    agent = Agent(
        instructions="Use both.", tools=[delete_file, manual], provider=provider(responses)
    )
    async with agent.session() as source:
        await source.submit("begin")
        await next_request(source.interactions(), delete_file)
        await next_request(source.interactions(), manual)
        return agent, await source.suspend()


async def test_restored_snapshot_rechecks_live_manual_and_managed_requests(responses):
    async with timeout(25):
        agent, state = await suspend_mixed_requests(responses)
        async with agent.session(state=state) as restored:
            requests = {r.call_id: r for r in await restored.pending_interactions()}
            assert requests.keys() == {"approval", "manual"}
            await requests["approval"].approve()
            snapshot = await restored.pending_interactions()
            assert [r.call_id for r in snapshot] == ["manual"]
            await requests["manual"].respond("found")
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "done"
            assert await restored.pending_interactions() == ()


def delay_preparation(monkeypatch, call_id):
    entered, release = asyncio.Event(), asyncio.Event()
    prepare = Session._prepare_managed_approval

    async def delayed(self, state, entry, request, *args):
        if request.call_id == call_id:
            entered.set()
            await release.wait()
        await prepare(self, state, entry, request, *args)

    monkeypatch.setattr(Session, "_prepare_managed_approval", delayed)
    return entered, release


async def start_snapshot(session):
    reading = asyncio.Event()

    async def snapshot():
        reading.set()
        return await session.pending_interactions()

    task = asyncio.create_task(snapshot())
    await reading.wait()
    return task


async def test_cancelled_snapshot_does_not_cancel_restored_preparation(responses, monkeypatch):
    async with timeout(25):
        agent, state = await suspend_mixed_requests(responses)
        entered, release = delay_preparation(monkeypatch, "approval")
        async with agent.session(state=state) as restored:
            try:
                await entered.wait()
                cancelled = await start_snapshot(restored)
                cancelled.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await cancelled
                snapshot = await start_snapshot(restored)
            finally:
                release.set()
            requests = {r.call_id: r for r in await snapshot}
            assert requests.keys() == {"approval", "manual"}
            await requests["approval"].approve()
            await requests["manual"].respond("found")
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "done"


async def test_parent_snapshot_during_child_restore(monkeypatch):
    async with timeout(25), configured_agents(sibling_approval=True) as values:
        parent, _, context, _, _, effects, _, sibling_done = values
        async with parent.session(context=context) as source:
            await source.submit("begin")
            stream = source.interactions()
            assert {(await anext(stream)).call_id, (await anext(stream)).call_id} == {
                "held-sibling-call",
                "child-approval-call",
            }
            await stream.aclose()
            state = await source.suspend()

        entered, release = delay_preparation(monkeypatch, "child-approval-call")
        async with parent.session(context=context, state=state) as restored:
            try:
                stream = restored.interactions()
                sibling = await anext(stream)
                await stream.aclose()
                assert sibling.call_id == "held-sibling-call"
                await entered.wait()
                # Native preparation can start before the child joins the parent.
                while not any(
                    restored._configured_child_active(child)
                    for child in restored._configured_children
                ):
                    await asyncio.sleep(0)
                snapshot = await start_snapshot(restored)
                await sibling.approve()
                await sibling_done.wait()
            finally:
                release.set()
            [child] = await snapshot
            assert child.call_id == "child-approval-call"
            assert [r.call_id for r in await restored.pending_interactions()] == [child.call_id]
            await child.approve()
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "parent complete"
            assert effects == ["accepted-sibling", "child-effect"]


@pytest.mark.parametrize("cancel", [False, True])
async def test_snapshot_does_not_wait_for_running_approval_predicate(responses, cancel):
    started, release = asyncio.Event(), asyncio.Event()

    async def needs_approval(*_args) -> bool:
        started.set()
        await release.wait()
        return True

    @function_tool(needs_approval=needs_approval)
    async def delete_file(path: str) -> str:
        return f"deleted {path}"

    responses.respond(function_call("delete_file", {"path": "a.txt"}, "call_1"))
    responses.respond(assistant_output("done"))
    agent = Agent(instructions="Delete files.", tools=[delete_file], provider=provider(responses))
    async with timeout(25), agent.session() as session:
        turn = await session.submit("Delete a.txt.")
        try:
            await started.wait()
            assert await session.pending_interactions() == ()
            if cancel:
                await session.cancel_all(mode="force")
                assert await session.pending_interactions() == ()
                return
        finally:
            release.set()
        request = await next_request(session.interactions(), delete_file)
        await request.approve()
        assert (await turn.get_result()).final_output == "done"


async def test_snapshot_does_not_wait_for_occupied_function_slot(responses):
    started, release = asyncio.Event(), asyncio.Event()

    @function_tool
    async def hold() -> str:
        started.set()
        await release.wait()
        return "released"

    @function_tool(needs_approval=True)
    async def review() -> str:
        return "approved"

    async def before_event(event):
        if event.get("item", {}).get("call_id") == "approval":
            await started.wait()

    responses.before_event = before_event
    manual = FunctionTool(
        name="lookup", description="Look up.", input_type=LookupArgs, output_type=str
    )
    responses.respond(
        function_call("hold", {}, "hold"),
        function_call("review", {}, "approval"),
        function_call("lookup", {"key": "a"}, "manual"),
    )
    responses.respond(assistant_output("done"))
    agent = Agent(
        instructions="Use the tools.", tools=[hold, review, manual], provider=provider(responses)
    )
    async with timeout(25), agent.session(max_function_concurrency=1) as session:
        turn = await session.submit("begin")
        try:
            request = await next_request(session.interactions(), manual)
            assert [r.call_id for r in await session.pending_interactions()] == ["manual"]
            await request.respond("found")
        finally:
            release.set()
        approval = await next_request(session.interactions(), review)
        await approval.approve()
        assert (await turn.get_result()).final_output == "done"


async def test_snapshot_does_not_wait_when_nothing_is_preparing(responses):
    @function_tool(needs_approval=True)
    async def delete_file(path: str) -> str:
        return f"deleted {path}"

    agent = Agent(instructions="Delete files.", tools=[delete_file], provider=provider(responses))
    async with timeout(25), agent.session() as session:
        assert await asyncio.wait_for(session.pending_interactions(), 1) == ()


async def suspend_child_requests(parent, context, count=1):
    async with parent.session(context=context) as source:
        await source.submit("begin")
        stream = source.interactions()
        calls = {(await anext(stream)).call_id for _ in range(count)}
        await stream.aclose()
        return calls, await source.suspend()


def delay_child_join(monkeypatch, error=None):
    entered, release = asyncio.Event(), asyncio.Event()
    invoke = Session._invoke_configured_agent

    async def delayed(self, state, *args):
        if state.restored_pending:
            entered.set()
            await release.wait()
            if error is not None:
                raise error
        return await invoke(self, state, *args)

    monkeypatch.setattr(Session, "_invoke_configured_agent", delayed)
    return entered, release


async def assert_snapshot_returns(snapshot):
    done, _ = await asyncio.wait({snapshot}, timeout=5)
    assert done
    # Stopping a restored agent tool can also break the Session.
    with suppress(RuntimeError):
        assert await snapshot == ()


async def test_restored_snapshot_lists_child_approval():
    async with timeout(25), configured_agents() as values:
        parent, _, context, _, _, effects, _, _ = values
        _, state = await suspend_child_requests(parent, context)
        async with parent.session(context=context, state=state) as restored:
            [child] = await restored.pending_interactions()
            assert child.call_id == "child-approval-call"
            await child.approve()
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "parent complete"
        assert effects == ["accepted-sibling", "child-effect"]


async def test_restored_snapshot_lists_parent_and_child_approvals():
    async with timeout(25), configured_agents(sibling_approval=True) as values:
        parent, _, context, _, _, effects, _, _ = values
        calls, state = await suspend_child_requests(parent, context, count=2)
        assert calls == {"held-sibling-call", "child-approval-call"}
        async with parent.session(context=context, state=state) as restored:
            requests = await restored.pending_interactions()
            assert [r.call_id for r in requests] == ["held-sibling-call", "child-approval-call"]
            for request in requests:
                await request.approve()
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "parent complete"
        assert effects == ["accepted-sibling", "child-effect"]


async def test_restored_snapshot_waits_for_child_to_join(monkeypatch):
    async with timeout(25), configured_agents() as values:
        parent, _, context, _, _, _, _, _ = values
        _, state = await suspend_child_requests(parent, context)
        entered, release = delay_child_join(monkeypatch)
        async with parent.session(context=context, state=state) as restored:
            try:
                await entered.wait()
                snapshot = await start_snapshot(restored)
                await asyncio.sleep(0.05)
                assert not snapshot.done()
            finally:
                release.set()
            [child] = await snapshot
            assert child.call_id == "child-approval-call"
            await child.approve()
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "parent complete"


def hold_child_call(monkeypatch, cancel):
    invoke, start = Session._invoke_tool, Session._start_native_callback
    child_calls = []

    def invoke_tool(self, state, message):
        callback = invoke(self, state, message)
        if state.restored_pending and message["callId"] == "nested-parent-call":
            child_calls.append(callback)
        return callback

    def start_callback(self, state, callback, *args, **kwargs):
        if callback not in child_calls:
            return start(self, state, callback, *args, **kwargs)
        if cancel:
            task = start(self, state, callback, *args, **kwargs)
            task.cancel()
            return task
        # A stopping reader drops the request before any callback task exists.
        callback.close()
        return asyncio.get_running_loop().create_future()

    monkeypatch.setattr(Session, "_invoke_tool", invoke_tool)
    monkeypatch.setattr(Session, "_start_native_callback", start_callback)


async def test_snapshot_returns_when_turn_stops_before_child_call_starts(monkeypatch):
    async with timeout(25), configured_agents() as values:
        parent, _, context, _, _, _, _, _ = values
        _, state = await suspend_child_requests(parent, context)
        hold_child_call(monkeypatch, cancel=False)
        async with parent.session(context=context, state=state) as restored:
            snapshot = await start_snapshot(restored)
            await asyncio.sleep(0.05)
            assert not snapshot.done()
            await restored.cancel_all()
            await assert_snapshot_returns(snapshot)


async def test_snapshot_returns_when_child_fails_to_join(monkeypatch):
    async with timeout(25), configured_agents() as values:
        parent, _, context, _, _, _, _, _ = values
        _, state = await suspend_child_requests(parent, context)
        entered, release = delay_child_join(monkeypatch, RuntimeError("child failed"))
        async with parent.session(context=context, state=state) as restored:
            await entered.wait()
            snapshot = await start_snapshot(restored)
            await asyncio.sleep(0.05)
            assert not snapshot.done()
            release.set()
            await assert_snapshot_returns(snapshot)


def scripted_agent(name, server, tools):
    provider = NativeProvider(base_url=server.url, api_key=f"synthetic-{name}")
    return Agent(
        name=name, instructions=f"Run {name}.", model=MODEL, provider=provider, tools=tools
    )


async def test_restored_snapshot_lists_nested_child_approval():
    ran: list[str] = []

    @function_tool(needs_approval=True)
    async def delete_file(path: str) -> str:
        ran.append(path)
        return f"deleted {path}"

    async with timeout(25), peer() as root, peer() as middle, peer() as leaf:
        root.respond(function_call("middle", {"input": "clean"}, "root-call"))
        root.respond(assistant_output("root done"))
        middle.respond(function_call("leaf", {"input": "delete"}, "middle-call"))
        middle.respond(assistant_output("middle done"))
        leaf.respond(function_call("delete_file", {"path": "a.txt"}, "leaf-call"))
        leaf.respond(assistant_output("leaf done"))
        inner = scripted_agent("leaf", leaf, [delete_file])
        outer = scripted_agent(
            "middle", middle, [inner.as_tool(tool_name="leaf", tool_description="Leaf.")]
        )
        agent = scripted_agent(
            "root", root, [outer.as_tool(tool_name="middle", tool_description="Middle.")]
        )
        _, state = await suspend_child_requests(agent, None)
        async with agent.session(state=state) as restored:
            [request] = await restored.pending_interactions()
            assert request.call_id == "leaf-call"
            await request.approve()
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "root done"
    assert ran == ["a.txt"]


async def test_restored_snapshot_does_not_wait_for_child_slot():
    ran: list[str] = []

    @function_tool(needs_approval=True)
    async def delete_file(path: str) -> str:
        ran.append(path)
        return f"deleted {path}"

    async with timeout(25), peer() as root, peer() as first, peer() as second:
        root.respond(
            function_call("first", {"input": "a"}, "first-call"),
            function_call("second", {"input": "b"}, "second-call"),
        )
        root.respond(assistant_output("root done"))
        first.respond(function_call("delete_file", {"path": "a.txt"}, "first-approval"))
        first.respond(assistant_output("first done"))
        second.respond(function_call("delete_file", {"path": "b.txt"}, "second-approval"))
        second.respond(assistant_output("second done"))
        children = [
            scripted_agent(name, server, [delete_file]).as_tool(
                tool_name=name, tool_description=name
            )
            for name, server in (("first", first), ("second", second))
        ]
        agent = scripted_agent("root", root, children)
        calls, state = await suspend_child_requests(agent, None, count=2)
        assert calls == {"first-approval", "second-approval"}
        async with agent.session(state=state, max_function_concurrency=1) as restored:
            [request] = await restored.pending_interactions()
            await request.approve()
            stream = restored.interactions()
            waiting = await anext(stream)
            await stream.aclose()
            assert {request.call_id, waiting.call_id} == calls
            await waiting.approve()
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "root done"
    assert sorted(ran) == ["a.txt", "b.txt"]


async def test_snapshot_returns_when_child_call_is_cancelled_before_it_starts(monkeypatch):
    async with timeout(25), configured_agents(sibling_approval=True) as values:
        parent, _, context, _, _, _, _, _ = values
        _, state = await suspend_child_requests(parent, context, count=2)
        hold_child_call(monkeypatch, cancel=True)
        async with parent.session(context=context, state=state) as restored:
            requests = await asyncio.wait_for(restored.pending_interactions(), 5)
            assert [r.call_id for r in requests] == ["held-sibling-call"]
            await restored.cancel_all()


async def test_restored_snapshot_does_not_wait_for_child_before_hook():
    restoring, entered, release = asyncio.Event(), asyncio.Event(), asyncio.Event()

    async def before(_context):
        if restoring.is_set():
            entered.set()
            await release.wait()
        return Allow()

    @function_tool(needs_approval=True)
    async def delete_file(path: str) -> str:
        return f"deleted {path}"

    async with timeout(25), peer() as root, peer() as child:
        root.respond(function_call("child", {"input": "delete"}, "root-call"))
        root.respond(assistant_output("root done"))
        child.respond(function_call("delete_file", {"path": "a.txt"}, "child-approval"))
        child.respond(assistant_output("child done"))
        tool = scripted_agent("child", child, [delete_file]).as_tool(
            tool_name="child", tool_description="Child."
        )
        agent = scripted_agent("root", root, [replace(tool, before=before)])
        _, state = await suspend_child_requests(agent, None)
        restoring.set()
        async with agent.session(state=state) as restored:
            try:
                assert await restored.pending_interactions() == ()
                assert entered.is_set()
            finally:
                release.set()
            stream = restored.interactions()
            request = await anext(stream)
            await stream.aclose()
            assert request.call_id == "child-approval"
            await request.approve()
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "root done"


async def test_restored_snapshot_waits_through_inline_child_before_hook():
    async def before(_context):
        return Allow()

    async with timeout(25), configured_agents() as values:
        parent, _, context, _, _, effects, _, _ = values
        tool, sibling = parent.tools
        parent = replace(parent, tools=[replace(tool, before=before), sibling])
        _, state = await suspend_child_requests(parent, context)
        async with parent.session(context=context, state=state) as restored:
            [request] = await restored.pending_interactions()
            assert request.call_id == "child-approval-call"
            await request.approve()
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "parent complete"
        assert effects == ["accepted-sibling", "child-effect"]


async def approve_sibling_then_child(restored):
    [sibling] = await asyncio.wait_for(restored.pending_interactions(), 5)
    assert sibling.call_id == "held-sibling-call"
    await sibling.approve()
    await approve_child_and_finish(restored)


async def approve_child_and_finish(restored):
    stream = restored.interactions()
    request = await anext(stream)
    await stream.aclose()
    assert request.call_id == "child-approval-call"
    await request.approve()
    assert restored.restored_turn is not None
    assert (await restored.restored_turn.get_result()).final_output == "parent complete"


async def test_restored_snapshot_does_not_wait_for_child_credentials(monkeypatch):
    from agents import SignInWithChatGPT
    from tests.test_native_sign_in_with_chatgpt import (
        MODEL as PLAN_MODEL,
        access_token,
        plan_credentials,
        set_endpoint,
    )

    restoring, entered = asyncio.Event(), asyncio.Event()
    async with timeout(25), configured_agents(sibling_approval=True) as values:
        parent, child, context, _, child_model, effects, _, sibling_done = values

        async def credentials():
            if restoring.is_set():
                entered.set()
                await sibling_done.wait()
            return plan_credentials(access_token())

        set_endpoint(monkeypatch, child_model.url)
        async with NativeProvider(auth=SignInWithChatGPT(get_credentials=credentials)) as auth:
            child = replace(child, model=PLAN_MODEL, provider=auth)
            parent = replace(parent, tools=[child.as_tool("nested_child"), parent.tools[1]])
            _, state = await suspend_child_requests(parent, context, count=2)
            restoring.set()
            async with parent.session(context=context, state=state) as restored:
                try:
                    await entered.wait()
                    await approve_sibling_then_child(restored)
                finally:
                    sibling_done.set()
        assert effects == ["accepted-sibling", "child-effect"]


async def test_restored_snapshot_does_not_wait_for_failed_child_error_formatter():
    entered, release = asyncio.Event(), asyncio.Event()

    async def format_error(_context, error):
        assert isinstance(error, ValueError)
        entered.set()
        await release.wait()
        return "Child unavailable"

    async with timeout(25), configured_agents(sibling_approval=True) as values:
        parent, child, context, _, _, effects, _, _ = values

        def configure(agent):
            tool = replace(agent.as_tool("nested_child"), error_function=format_error)
            return replace(parent, tools=[tool, parent.tools[1]])

        _, state = await suspend_child_requests(configure(child), context, count=2)
        changed = configure(replace(child, instructions="Changed since suspension."))
        async with changed.session(context=context, state=state) as restored:
            try:
                await entered.wait()
                [sibling] = await asyncio.wait_for(restored.pending_interactions(), 5)
                assert sibling.call_id == "held-sibling-call"
                await sibling.approve()
            finally:
                release.set()
            assert restored.restored_turn is not None
            assert (await restored.restored_turn.get_result()).final_output == "parent complete"
        assert effects == ["accepted-sibling"]


@pytest.mark.parametrize("in_profile", [False, True])
async def test_restored_snapshot_does_not_wait_for_child_mcp_startup(in_profile):
    from agents import HttpMCP
    from tests.test_native_mcp_tools import Peer

    mcp = Peer()
    async with timeout(25), configured_agents(sibling_approval=True) as values, mcp.serve() as url:
        parent, child, context, _, _, effects, _, sibling_done = values
        server = HttpMCP(name="records", url=url, tools=["search"], approval_mode="preapproved")
        if in_profile:
            target = Agent(
                name="other",
                instructions="Read records.",
                model=child.model,
                provider=child.provider,
                tools=[server],
            )
            child = replace(child, handoffs=[target])
        else:
            child = replace(child, tools=[*child.tools, server])
        parent = replace(parent, tools=[child.as_tool("nested_child"), parent.tools[1]])
        _, state = await suspend_child_requests(parent, context, count=2)
        mcp.ready_entered.clear()
        mcp.release_ready = sibling_done
        async with parent.session(context=context, state=state) as restored:
            try:
                await mcp.ready_entered.wait()
                await approve_sibling_then_child(restored)
            finally:
                sibling_done.set()
        assert effects == ["accepted-sibling", "child-effect"]


async def test_restored_snapshot_does_not_wait_for_child_model_catalog(tmp_path, monkeypatch):
    from aiohttp import web
    from aiohttp.test_utils import TestServer

    from agents import CodexLogin
    from tests.test_native_codex_login import disable_model_request_compression, saved_login

    disable_model_request_compression(monkeypatch)
    restoring, entered = asyncio.Event(), asyncio.Event()
    async with timeout(25), configured_agents(sibling_approval=True) as values:
        parent, child, context, _, child_model, effects, _, sibling_done = values

        async def catalog(_request):
            if restoring.is_set():
                entered.set()
                await sibling_done.wait()
            raise web.HTTPNotFound()

        app = web.Application()
        app.router.add_get("/v1/models", catalog)
        app.router.add_post("/v1/responses", child_model.handle)
        login = CodexLogin(codex_home=saved_login(tmp_path / "codex"))
        async with TestServer(app) as server, NativeProvider(auth=login) as provider:
            monkeypatch.setattr(
                "_agents_codex.session._CODEX_RESPONSES_BASE_URL", str(server.make_url("/v1"))
            )
            child = replace(child, model="gpt-5.1-codex", provider=provider)
            parent = replace(parent, tools=[child.as_tool("nested_child"), parent.tools[1]])
            _, state = await suspend_child_requests(parent, context, count=2)
            restoring.set()
            async with parent.session(context=context, state=state) as restored:
                try:
                    await entered.wait()
                    await approve_sibling_then_child(restored)
                finally:
                    sibling_done.set()
        assert effects == ["accepted-sibling", "child-effect"]


async def test_restored_snapshot_does_not_wait_for_child_storage():
    import threading
    from contextlib import asynccontextmanager

    from agents import CustomStorage
    from tests.native_storage_fixtures import MemorySessionStore

    loop = asyncio.get_running_loop()
    entered, release = asyncio.Event(), threading.Event()

    class Store(MemorySessionStore):
        restoring = False

        def acquire(self, session_id):
            if self.restoring:
                loop.call_soon_threadsafe(entered.set)
                assert release.wait(15)
            return super().acquire(session_id)

    store = Store()

    class StoredAgent(Agent):
        @asynccontextmanager
        async def session(self, **kwargs):
            async with super().session(storage=CustomStorage(store), **kwargs) as session:
                yield session

    async with timeout(25), configured_agents(sibling_approval=True) as values, peer() as middle:
        parent, child, context, _, _, effects, _, _ = values
        middle.respond(function_call("inner", {"input": "go"}, "middle-call"))
        middle.respond(assistant_output("middle done"))
        async with NativeProvider(base_url=middle.url, api_key="synthetic-middle") as provider:
            stored = StoredAgent(
                name="middle",
                instructions="Run inner.",
                model=MODEL,
                provider=provider,
                tools=[child.as_tool("inner")],
            )
            parent = replace(parent, tools=[stored.as_tool("nested_child"), parent.tools[1]])
            _, state = await suspend_child_requests(parent, context, count=2)
            store.restoring = True
            async with parent.session(context=context, state=state) as restored:
                try:
                    await entered.wait()
                    [sibling] = await asyncio.wait_for(restored.pending_interactions(), 5)
                    assert sibling.call_id == "held-sibling-call"
                    await sibling.approve()
                finally:
                    release.set()
                await approve_child_and_finish(restored)
        assert effects == ["accepted-sibling", "child-effect"]
