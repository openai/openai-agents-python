"""Input admission at public APIs, with controlled bridge completion and no runtime process.

The bridge double records submissions and checkpoints through the real Python lifecycle.

It avoids native builds and model clients. Package tests must verify the stock runtime.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import replace

import pytest

from openai_agents.codex import Agent, Engine, InMemorySessionStorage, RunError, Runner, Session
from openai_agents.codex.extensions.controls import checked_agent
from openai_agents.codex.usage import Usage


@pytest.fixture
def bridge(monkeypatch):
    instances = []

    class Bridge:
        def __init__(self):
            self.messages = []
            self.replies = asyncio.Queue()
            self.active = False
            self.state = {"version": 1, "thread_id": f"thread-{len(instances)}", "items": []}
            instances.append(self)

        def send(self, text):
            request = json.loads(text)
            self.messages.append(request)
            method, params = request["method"], request.get("params", {})
            if method == "open":
                assert not self.active, "A native session is already open"
                self.active = True
                self.state = deepcopy(params.get("state") or self.state)
                result = {"thread_id": self.state["thread_id"]}
            elif method == "prepare":
                result = deepcopy(self.state)
            elif method == "run":
                self.state["items"].append({"role": "user", "content": params["text"]})
                turn_id = str(len(self.state["items"]))
                self.replies.put_nowait({"method": "turn/started", "params": {"turn_id": turn_id}})
                result = {
                    "turn_id": turn_id,
                    "final_output": "accepted",
                    "state": deepcopy(self.state),
                    "thread_usage": None,
                    "model_context_window": None,
                }
            elif method == "close":
                self.active = False
                result = {}
            else:
                raise AssertionError(f"Unexpected bridge method: {method}")
            self.replies.put_nowait({"id": request["id"], "result": result})

        async def receive(self):
            return json.dumps(await self.replies.get())

        async def close(self):
            self.active = False

    async def enter(engine):
        engine._native = Bridge()
        return engine

    monkeypatch.setattr(Engine, "__aenter__", enter)
    return instances


async def allow(_):
    return True


@pytest.mark.parametrize("api", ["run", "stream", "runner"])
@pytest.mark.parametrize("decision", [False, "yes", None, "raises"])
def test_one_shot_denial_precedes_engine_and_storage(bridge, api, decision):
    async def check(text):
        assert text == "synthetic-rejected-prompt"
        if decision == "raises":
            raise ValueError(text)
        return decision

    async def run():
        store = InMemorySessionStorage()
        agent = Agent(model="fixture", input_check=check)
        with pytest.raises(RunError) as caught:
            if api == "stream":
                async for _ in agent.stream("synthetic-rejected-prompt", storage=store):
                    pytest.fail("Denied input produced an event")
            else:
                invoke = agent.run if api == "run" else lambda *a, **kw: Runner.run(agent, *a, **kw)
                await invoke("synthetic-rejected-prompt", storage=store)
        assert caught.value.code == "input_rejected"
        assert caught.value.state is None and caught.value.new_items == []
        assert caught.value.usage == Usage(responses=[])
        assert caught.value.__cause__ is caught.value.__context__ is None
        assert "synthetic-rejected-prompt" not in str(caught.value)
        assert not store._states

    asyncio.run(run())
    assert not bridge


@pytest.mark.parametrize("agent_allows,run_allows", [(False, True), (True, False), (True, True)])
@pytest.mark.parametrize("api", ["run", "stream"])
def test_agent_and_run_checks_are_additional(bridge, agent_allows, run_allows, api):
    checks = []

    async def first(text):
        checks.append(("agent", text))
        return agent_allows

    async def second(text):
        checks.append(("run", text))
        return run_allows

    async def run():
        agent = Agent(model="fixture", input_check=first)

        async def invoke():
            if api == "stream":
                async with agent.stream("accepted", input_check=second) as events:
                    return await events.get_final_result()
            return await agent.run("accepted", input_check=second)

        if agent_allows and run_allows:
            result = await invoke()
            assert result.final_output == "accepted"
        else:
            with pytest.raises(RunError, match="Input rejected"):
                await invoke()
            assert not bridge

    asyncio.run(run())
    assert checks == [("agent", "accepted")] + ([("run", "accepted")] if agent_allows else [])


@pytest.mark.parametrize("api", ["run", "stream"])
def test_open_session_rejects_without_changing_history_and_can_retry(bridge, api):
    seen = []

    async def check(text):
        seen.append(text)
        return text != "synthetic-rejected-prompt"

    async def run():
        store = InMemorySessionStorage()
        async with Agent(model="fixture", input_check=check).session(storage=store) as session:
            await session.run("first")
            saved = session.snapshot()
            with pytest.raises(RunError) as caught:
                if api == "stream":
                    async for _ in session.stream("synthetic-rejected-prompt"):
                        pytest.fail("Denied input produced an event")
                else:
                    await session.run("synthetic-rejected-prompt")
            assert caught.value.code == "input_rejected"
            assert session.snapshot() == saved
            async with store.lock(session.id) as record:
                assert record.state == saved
            result = await session.run("retry with accepted correction")
            assert "synthetic-rejected-prompt" not in result.state.to_json()
            assert [i["content"] for i in result.state["items"]] == [
                "first",
                "retry with accepted correction",
            ]

    asyncio.run(run())
    assert seen == ["first", "synthetic-rejected-prompt", "retry with accepted correction"]
    assert [m["params"]["text"] for b in bridge for m in b.messages if m["method"] == "run"] == [
        "first",
        "retry with accepted correction",
    ]


@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("missing", ["agent", "run"])
def test_resume_requires_both_original_check_options(bridge, stored, missing):
    async def run():
        store = InMemorySessionStorage()
        agent = Agent(model="fixture", input_check=allow)
        result = await agent.run("first", storage=store, input_check=allow)
        assert result.state["version"] == result.state["sdk_settings"]["version"] == 4
        assert result.state["sdk_settings"]["agent"].get("input_check") is None
        target = replace(agent, input_check=None) if missing == "agent" else agent
        options = (
            {"storage": store, "session_id": result.session_id}
            if stored
            else {"state": result.state}
        )
        options["environment"] = None
        if missing != "run":
            options["input_check"] = allow
        before = sum(m["method"] == "run" for b in bridge for m in b.messages)
        with pytest.raises(RunError) as caught:
            await target.run("next", **options)
        assert caught.value.code == "session_bindings_required"
        assert sum(m["method"] == "run" for b in bridge for m in b.messages) == before
        options["input_check"] = allow
        accepted = await agent.run("next", **options)
        assert accepted.final_output == "accepted"
        assert [i["content"] for i in accepted.state["items"]] == ["first", "next"]

    asyncio.run(run())


def test_resume_rechecks_new_text_and_cannot_use_saved_callbacks(bridge):
    async def deny(_):
        return False

    async def checked():
        agent = Agent(model="fixture", input_check=allow)
        store = InMemorySessionStorage()
        result = await agent.run("first", storage=store)
        with pytest.raises(RunError, match="input_check"):
            async with Session.resume(result.session_id, storage=store):
                pass
        before = len(bridge)
        with pytest.raises(RunError) as caught:
            await replace(agent, input_check=deny).run(
                "synthetic-rejected-prompt", state=result.state
            )
        assert caught.value.code == "input_rejected" and len(bridge) == before

    asyncio.run(checked())


def test_interrupt_during_required_check_discards_late_allow(bridge):
    async def run():
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def check(text):
            if text == "next":
                return True
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            finished.set()
            return True

        async with Agent(model="fixture", input_check=check).session() as session:
            task = asyncio.create_task(session.run("synthetic-rejected-prompt"))
            await entered.wait()
            await session.interrupt()
            with pytest.raises(RunError) as caught:
                await task
            assert caught.value.code == "turn_aborted"
            release.set()
            await finished.wait()
            result = await session.run("next")
            assert [i["content"] for i in result.state["items"]] == ["next"]

    asyncio.run(asyncio.wait_for(run(), 3))
    assert [m["params"]["text"] for b in bridge for m in b.messages if m["method"] == "run"] == [
        "next"
    ]


def test_required_composition_and_advisory_checks(bridge):
    async def run():
        started, release, reported = asyncio.Event(), asyncio.Event(), asyncio.Event()
        outcomes = []

        async def advisory(_):
            started.set()
            await release.wait()
            outcome = False
            outcomes.append(("advisory", outcome))
            reported.set()
            return outcome

        guarded = checked_agent(
            Agent(model="fixture"), input_checks=[allow, allow], advisory_inputs=[advisory]
        )
        try:
            result = await guarded.run("accepted")
            await started.wait()
            assert result.final_output == "accepted" and not reported.is_set()
        finally:
            release.set()
        await reported.wait()
        assert outcomes == [("advisory", False)]

        async def reject(_):
            return False

        rejected = checked_agent(guarded, input_checks=[reject])
        before = len(bridge)
        with pytest.raises(RunError, match="Input rejected"):
            await rejected.run("synthetic-rejected-prompt")
        assert len(bridge) == before

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("stored", [False, True], ids=["raw", "stored"])
@pytest.mark.parametrize("binding", ["agent", "run"])
def test_advisory_only_composition_cannot_satisfy_required_resume_binding(bridge, stored, binding):
    async def run():
        async def first_only(text):
            return text == "first"

        async def observe(_):
            return False

        storage = InMemorySessionStorage()
        agent = Agent(model="fixture", input_check=first_only if binding == "agent" else None)
        checks = {"input_check": first_only} if binding == "run" else {}
        result = await agent.run("first", storage=storage, **checks)
        saved = deepcopy(result.state)
        target = checked_agent(Agent(model="fixture"), advisory_inputs=[observe])
        # Recomposition must preserve the absence of a required predicate.
        target = checked_agent(target, advisory_inputs=[observe])
        options = (
            {"storage": storage, "session_id": result.session_id}
            if stored
            else {"state": result.state}
        )
        if binding == "run":
            options["input_check"] = target.input_check
        messages = [message for instance in bridge for message in instance.messages]
        with pytest.raises(RunError) as caught:
            await target.run("second", environment=None, **options)
        assert caught.value.code == "session_bindings_required"
        assert f"input_check on the {binding}" in str(caught.value)
        assert [message for instance in bridge for message in instance.messages] == messages
        assert result.state == saved
        async with storage.lock(result.session_id) as record:
            assert record.state == saved

        # A real current callback satisfies binding but still rejects the next input.
        if binding == "agent":
            target = checked_agent(target, input_checks=[first_only])
        else:
            options["input_check"] = first_only
        with pytest.raises(RunError) as caught:
            await target.run("second", environment=None, **options)
        assert caught.value.code == "input_rejected"
        assert [message for instance in bridge for message in instance.messages] == messages
        async with storage.lock(result.session_id) as record:
            assert record.state == saved

    asyncio.run(run())


@pytest.mark.parametrize("stored", [False, True], ids=["raw", "stored"])
@pytest.mark.parametrize("binding", ["agent", "run"])
@pytest.mark.usefixtures("bridge")
def test_advisory_only_history_does_not_require_a_callback_on_resume(stored, binding):
    async def run():
        observed = asyncio.Event()
        observations = []

        async def observe(text):
            observations.append(text)
            observed.set()
            return False

        storage = InMemorySessionStorage()
        agent = checked_agent(Agent(model="fixture"), advisory_inputs=[observe])
        agent = checked_agent(agent)
        options = {}
        if binding == "run":
            options["input_check"] = agent.input_check
            agent = Agent(model="fixture")
        result = await agent.run("first", storage=storage, **options)
        await observed.wait()
        assert observations == ["first"]
        settings = result.state["sdk_settings"]
        assert result.state["version"] == settings["version"] == 1
        assert "needs_input_check" not in settings
        assert "needs_run_input_check" not in settings
        assert "input_check" not in settings["agent"]
        options = (
            {"storage": storage, "session_id": result.session_id}
            if stored
            else {"state": result.state}
        )
        resumed = await Agent(model="fixture").run("second", environment=None, **options)
        assert [item["content"] for item in resumed.state["items"]] == ["first", "second"]
        assert observations == ["first"]

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.usefixtures("bridge")
def test_checked_agent_keeps_the_original_callback_required():
    async def run():
        calls = []
        observed = asyncio.Event()

        async def first_only(text):
            calls.append(text)
            return text == "first"

        async def observe(_):
            observed.set()
            return False

        agent = checked_agent(
            Agent(model="fixture", input_check=first_only), advisory_inputs=[observe]
        )
        agent = checked_agent(agent, advisory_inputs=[observe])
        async with agent.session() as session:
            result = await session.run("first")
            await observed.wait()
            assert result.state["sdk_settings"]["needs_input_check"] is True
            assert result.state["sdk_settings"]["version"] == 4
            before = session.snapshot()
            with pytest.raises(RunError) as caught:
                await session.run("second")
            assert caught.value.code == "input_rejected"
            assert session.snapshot() == before
        assert calls == ["first", "second"]

    asyncio.run(asyncio.wait_for(run(), 3))


def test_reporting_callback_is_not_an_admission_option(bridge):
    async def report(_):
        pytest.fail("Reporting must not enter the admission deadline")

    with pytest.raises(TypeError, match="report"):
        checked_agent(Agent(model="fixture"), input_checks=[allow, allow], report=report)  # type: ignore[call-arg]
    assert not bridge


@pytest.mark.parametrize("outcome", ["deny", "error"])
def test_pending_or_failed_advisory_does_not_delay_required_checks_or_successor(bridge, outcome):
    async def run():
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        observed = []

        async def advisory(text):
            observed.append(text)
            entered.set()
            try:
                await release.wait()
                if outcome == "error":
                    raise RuntimeError("private advisory failure")
                return False
            finally:
                finished.set()

        guarded = checked_agent(
            Agent(model="fixture"), input_checks=[allow, allow], advisory_inputs=[advisory]
        )
        try:
            async with guarded.session() as session:
                assert (await session.run("first")).final_output == "accepted"
                await entered.wait()
                assert not finished.is_set()
                assert (await session.run("next")).final_output == "accepted"
                saved = session.snapshot()
                release.set()
                await finished.wait()
                assert session.snapshot() == saved
                assert [item["content"] for item in saved["items"]] == ["first", "next"]
        finally:
            release.set()
        assert observed == ["first", "next"]

    asyncio.run(asyncio.wait_for(run(), 3))
    assert [m["params"]["text"] for b in bridge for m in b.messages if m["method"] == "run"] == [
        "first",
        "next",
    ]


def test_late_advisory_allow_cannot_reverse_additional_check_rejection(bridge):
    async def run():
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def advisory(_):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            finished.set()
            return True

        async def reject(_):
            await entered.wait()
            return False

        guarded = checked_agent(
            Agent(model="fixture"), input_checks=[allow, allow], advisory_inputs=[advisory]
        )
        try:
            with pytest.raises(RunError) as caught:
                await guarded.run("rejected", input_check=reject)
            assert caught.value.code == "input_rejected" and not bridge
        finally:
            release.set()
            await finished.wait()
        assert not bridge

    asyncio.run(asyncio.wait_for(run(), 3))


def test_cancelling_admission_does_not_wait_for_advisory_reporting(bridge):
    async def run():
        entered, checking, release, finished = (
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
            asyncio.Event(),
        )

        async def advisory(_):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            finished.set()
            return True

        async def required(_):
            await entered.wait()
            checking.set()
            await asyncio.Event().wait()

        guarded = checked_agent(
            Agent(model="fixture"), input_checks=[allow], advisory_inputs=[advisory]
        )
        task = asyncio.create_task(guarded.run("cancelled", input_check=required))
        try:
            await checking.wait()
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert not finished.is_set() and not bridge
        finally:
            release.set()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
            await finished.wait()
        assert not bridge
        assert (await guarded.run("next")).final_output == "accepted"
        assert [
            m["params"]["text"] for b in bridge for m in b.messages if m["method"] == "run"
        ] == ["next"]

    asyncio.run(asyncio.wait_for(run(), 3))


def test_child_agent_tool_uses_destination_input_policy_before_open(bridge):
    async def run():
        async def deny(_):
            return False

        tool = Agent(model="fixture", input_check=deny).as_tool("child", "Run child")
        with pytest.raises(RunError, match="Input rejected"):
            await tool.handler({"input": "synthetic-rejected-prompt"})
        assert not bridge

    asyncio.run(run())


@pytest.mark.parametrize("api", ["run", "stream"])
def test_legacy_engine_entry_point_checks_before_submission(bridge, api):
    async def run():
        async with Engine() as engine:

            async def deny(_):
                return False

            with pytest.raises(RunError, match="Input rejected"):
                agent = Agent(model="fixture", input_check=deny)
                if api == "stream":
                    async for _ in engine.stream(agent, "synthetic-rejected-prompt"):
                        pytest.fail("Denied input produced an event")
                else:
                    await engine.run(agent, "synthetic-rejected-prompt")
        assert all(not b.messages for b in bridge)

    asyncio.run(run())


def test_stalled_required_check_times_out_before_work_even_after_late_allow(bridge):
    async def run():
        release, finished = asyncio.Event(), asyncio.Event()

        async def late(_):
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            finished.set()
            return True

        agent = checked_agent(Agent(model="fixture"), input_checks=[late], timeout=0.01)
        try:
            with pytest.raises(RunError) as caught:
                await agent.run("synthetic-rejected-prompt")
            assert caught.value.code == "input_rejected" and not bridge
        finally:
            release.set()
            await finished.wait()
        assert not bridge

    asyncio.run(asyncio.wait_for(run(), 3))


def test_unguarded_runs_keep_the_base_checkpoint_format(bridge):
    async def run():
        result = await Agent(model="fixture").run("accepted")
        assert result.state["version"] == 1 and "sdk_settings" not in result.state
        store = InMemorySessionStorage()
        saved = await Agent(model="fixture").run("accepted", storage=store)
        assert saved.state["sdk_settings"]["version"] == 1
        assert "needs_input_check" not in saved.state["sdk_settings"]
        assert "input_check" not in saved.state["sdk_settings"]["agent"]

    asyncio.run(run())
    assert len(bridge) == 2


def test_cancelling_one_shot_check_cannot_start_engine_when_policy_suppresses_it(bridge):
    async def run():
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

        async def late(_):
            entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                await release.wait()
            finished.set()
            return True

        task = asyncio.create_task(Agent(model="fixture", input_check=late).run("rejected"))
        await entered.wait()
        task.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
            await finished.wait()
        assert not bridge

    asyncio.run(asyncio.wait_for(run(), 3))


def test_guarded_resume_rejects_deferred_inflight_context(bridge):
    async def run():
        state = {"version": 0, "thread_id": "deferred", "items": [], "_step_context": {}}
        with pytest.raises(RunError) as caught:
            await Agent(model="fixture", input_check=allow).run("next", state=state)
        assert caught.value.code == "unsupported_step"
        assert all(not b.messages for b in bridge)

    asyncio.run(run())


def test_provider_binding_remains_required_with_input_policy(bridge):
    from openai_agents.codex import ModelProvider

    async def run():
        provider = ModelProvider(base_url="https://fixture.example/v1", api_key="synthetic-key")
        agent = Agent(model="fixture", input_check=allow)
        result = await agent.run("accepted", provider=provider)
        with pytest.raises(RunError) as caught:
            await agent.run("next", state=result.state)
        assert caught.value.code == "session_bindings_required"
        restored = await agent.run("next", state=result.state, provider=provider)
        assert restored.final_output == "accepted"
        assert "synthetic-key" not in restored.state.to_json()
        assert len(bridge) == 3

    asyncio.run(run())


def test_model_step_override_cannot_bypass_input_admission(bridge):
    from openai_agents.codex.agent import _model_steps

    async def unexpected(*_):
        pytest.fail("The experimental override cannot skip the input barrier")

    async def run():
        token = _model_steps.set(unexpected)
        try:
            with pytest.raises(RunError) as caught:
                await Agent(model="fixture", input_check=allow).run("accepted")
            assert caught.value.code == "unsupported_step"
            assert not bridge
        finally:
            _model_steps.reset(token)

    asyncio.run(run())


def test_changed_policy_during_preflight_cannot_dispatch_or_save(bridge):
    agent = Agent(model="fixture")

    async def revoked(_):
        agent.input_check = None
        return True

    async def run():
        agent.input_check = revoked
        store = InMemorySessionStorage()
        with pytest.raises(RunError) as caught:
            await agent.run("synthetic-rejected-prompt", storage=store)
        assert caught.value.code == "input_rejected"
        assert not store._states and not bridge

    asyncio.run(run())


async def _combined_policy_snapshot(before_first_turn):
    from openai_agents.codex import FunctionTool, ModelProvider

    tool = FunctionTool(
        name="checked",
        description="Policy binding fixture.",
        parameters={"type": "object", "properties": {}},
        handler=lambda _: "unused",
        input_transform=lambda arguments: arguments,
        output_transform=lambda text: text,
        policy_timeout=10,
        needs_approval=True,
    )
    agent = Agent(model="fixture", tools=[tool], input_check=allow, approval_handler=allow)
    provider = ModelProvider(base_url="https://fixture.example/v1", api_key="synthetic-key")
    storage = InMemorySessionStorage()
    async with agent.session(storage=storage, provider=provider, input_check=allow) as session:
        if not before_first_turn:
            await session.run("accepted")
        state = session.snapshot()
    return agent, tool, provider, storage, state


@pytest.mark.parametrize("stored", [False, True], ids=["raw", "stored"])
@pytest.mark.parametrize("before_first_turn", [False, True], ids=["settled", "unstarted"])
@pytest.mark.parametrize(
    "damage",
    [
        "missing_provider",
        "missing_agent_check",
        "missing_run_check",
        "missing_tool_marker",
        "invalid_provider",
        "invalid_agent_check",
        "invalid_run_check",
        "invalid_tool_marker",
        "missing_map",
        "empty_map",
        "empty_list",
        "approval_only",
        "truncated_timeout",
        "truncated_approval",
        "cleared_tool_marker",
        "cleared_input_flags",
        "lowered_versions",
    ],
)
def test_v4_resume_rejects_inconsistent_policy_signals(bridge, stored, before_first_turn, damage):
    async def run():
        agent, _, provider, storage, state = await _combined_policy_snapshot(before_first_turn)
        original = deepcopy(state)
        damaged = deepcopy(state)
        settings = damaged["sdk_settings"]
        flags = {
            "provider": "needs_provider",
            "agent_check": "needs_input_check",
            "run_check": "needs_run_input_check",
            "tool_marker": "needs_tool_policies",
        }
        if damage.startswith("missing_") and damage != "missing_map":
            settings.pop(flags[damage.removeprefix("missing_")])
        elif damage.startswith("invalid_"):
            settings[flags[damage.removeprefix("invalid_")]] = 1
        elif damage == "missing_map":
            settings.pop("tool_policies")
        elif damage == "empty_map":
            settings["tool_policies"] = {}
        elif damage == "empty_list":
            settings["tool_policies"]["checked"] = []
        elif damage == "approval_only":
            settings["tool_policies"]["checked"] = ["needs_approval"]
        elif damage == "truncated_timeout":
            settings["tool_policies"]["checked"].remove("policy_timeout")
        elif damage == "truncated_approval":
            settings["tool_policies"]["checked"].remove("needs_approval")
        elif damage == "cleared_tool_marker":
            settings["needs_tool_policies"] = False
        elif damage == "lowered_versions":
            damaged["version"] = settings["version"] = 1
        else:
            settings["needs_input_check"] = settings["needs_run_input_check"] = False
        if stored:
            async with storage.lock(state.session_id) as record:
                record.state = deepcopy(damaged)
            options = {"storage": storage, "session_id": state.session_id}
        else:
            options = {"state": damaged}
        submitted = sum(len(instance.messages) for instance in bridge)
        untouched = deepcopy(damaged)
        with pytest.raises(RunError) as caught:
            async with agent.session(
                provider=provider, input_check=allow, environment=None, **options
            ):
                pytest.fail("Inconsistent requirements reached an open session")
        assert caught.value.code == "invalid_state"
        assert sum(len(instance.messages) for instance in bridge) == submitted
        assert damaged == untouched and state == original
        if stored:
            async with storage.lock(state.session_id) as record:
                assert record.state == untouched

    asyncio.run(run())


@pytest.mark.parametrize("stored", [False, True], ids=["raw", "stored"])
@pytest.mark.parametrize("before_first_turn", [False, True], ids=["settled", "unstarted"])
@pytest.mark.parametrize(
    "missing",
    [
        "agent_check",
        "run_check",
        "provider",
        "input_transform",
        "output_transform",
        "policy_timeout",
        "needs_approval",
        "approval_handler",
    ],
)
def test_v4_multiple_controls_survive_reopen_before_dispatch(
    bridge, stored, before_first_turn, missing
):
    async def run():
        agent, tool, provider, storage, state = await _combined_policy_snapshot(before_first_turn)
        original = deepcopy(state)
        options = (
            {"storage": storage, "session_id": state.session_id} if stored else {"state": state}
        )
        async with agent.session(
            provider=provider, input_check=allow, environment=None, **options
        ) as reopened:
            copied = reopened.snapshot()
            assert copied["sdk_settings"] == state["sdk_settings"]
        assert state == original
        if stored:
            options = {"storage": storage, "session_id": copied.session_id}
        else:
            options = {"state": copied}
        target, run_check, route = agent, allow, provider
        if missing in ("input_transform", "output_transform", "policy_timeout", "needs_approval"):
            target = replace(
                agent,
                tools=[replace(tool, **{missing: False if missing == "needs_approval" else None})],
            )
        elif missing == "agent_check":
            target = replace(agent, input_check=None)
        elif missing == "run_check":
            run_check = None
        elif missing == "provider":
            route = None
        else:
            target = replace(agent, approval_handler=None)
        submitted = sum(len(instance.messages) for instance in bridge)
        with pytest.raises(RunError) as caught:
            async with target.session(
                provider=route, input_check=run_check, environment=None, **options
            ):
                pytest.fail("A weaker binding reached an open session")
        assert caught.value.code == "session_bindings_required"
        assert sum(len(instance.messages) for instance in bridge) == submitted
        async with agent.session(
            provider=provider, input_check=allow, environment=None, **options
        ) as resumed:
            assert (await resumed.run("accepted next")).final_output == "accepted"
        assert copied["sdk_settings"] == original["sdk_settings"]

    asyncio.run(run())


@pytest.mark.parametrize("version", [1, 2, 3])
def test_legacy_settings_keep_their_defaults_and_serialized_shape(version):
    from openai_agents.codex import FunctionTool
    from openai_agents.codex._settings import SessionSettings, settings_for

    tool = FunctionTool(name="legacy", description="", parameters={}, handler=lambda _: "unused")
    if version == 2:
        tool = replace(tool, input_transform=lambda arguments: arguments)
    agent = Agent(model="fixture", tools=[tool])
    saved = settings_for(agent, None, provider_required=version == 3)
    assert saved["version"] == version and "needs_tool_policies" not in saved
    assert not any(name.startswith("needs_input") for name in saved)
    assert "needs_run_input_check" not in saved and "needs_provider" not in saved
    legacy = deepcopy(saved)
    legacy.pop("tool_policies")
    settings = SessionSettings.read(legacy)
    assert settings.tool_policies == {} and settings.bind(agent) is agent


@pytest.mark.parametrize("field", ["input_transform", "output_transform", "policy_timeout"])
def test_v4_individual_tool_policy_remains_a_valid_binding(field):
    from openai_agents.codex import FunctionTool
    from openai_agents.codex._settings import SessionSettings, settings_for

    tool = FunctionTool(
        name="checked",
        description="",
        parameters={},
        handler=lambda _: "unused",
        **{field: 10 if field == "policy_timeout" else lambda value: value},
    )
    agent = Agent(model="fixture", tools=[tool], input_check=allow)
    saved = settings_for(agent, None)
    assert saved["needs_tool_policies"] is True
    assert saved["tool_policies"] == {"checked": [field]}
    assert SessionSettings.read(saved).bind(agent) is agent


@pytest.mark.parametrize("api", ["agent_run", "agent_stream", "engine_run", "engine_stream"])
@pytest.mark.parametrize("version", [1, 2, 3, True, 4.0, "4"])
def test_legacy_versions_cannot_hide_input_requirements(bridge, api, version):
    async def run():
        protected = Agent(model="fixture", input_check=allow)
        state = (await protected.run("first")).state
        assert state["version"] == state["sdk_settings"]["version"] == 4
        state["version"] = state["sdk_settings"]["version"] = version
        original = deepcopy(state)
        submitted = sum(len(instance.messages) for instance in bridge)
        with pytest.raises(RunError) as caught:
            await _invoke_admission_path(Agent(model="fixture"), api, "next", state=state)
        assert caught.value.code == "invalid_state"
        assert state == original
        assert sum(len(instance.messages) for instance in bridge) == submitted

    asyncio.run(run())


def test_live_input_requirement_still_applies_to_plain_history(bridge):
    async def run():
        state = (await Agent(model="fixture").run("first")).state
        seen = []

        async def deny(text):
            seen.append(text)
            return False

        with pytest.raises(RunError) as caught:
            await Agent(model="fixture", input_check=deny).run("next", state=state)
        assert caught.value.code == "input_rejected"
        assert seen == ["next"]
        assert not any(
            message.get("params", {}).get("text") == "next"
            for instance in bridge
            for message in instance.messages
        )

    asyncio.run(run())


async def _invoke_admission_path(agent, api, text, **options):
    if api == "agent_run":
        return await agent.run(text, **options)
    if api == "agent_stream":
        async with agent.stream(text, **options) as events:
            return await events.get_final_result()
    if api == "runner":
        return await Runner.run(agent, text, **options)
    if api == "child":
        return await agent.as_tool("child", "Destination").handler({"input": text})
    if api.startswith("engine"):
        async with Engine() as engine:
            if api == "engine_run":
                return await engine.run(agent, text, **options)
            async with engine.stream(agent, text, **options) as events:
                return await events.get_final_result()
    async with agent.session(**options) as session:
        if api == "session_run":
            return await session.run(text)
        async with session.stream(text) as events:
            return await events.get_final_result()


@pytest.mark.parametrize(
    "api",
    [
        "agent_run",
        "agent_stream",
        "session_run",
        "session_stream",
        "engine_run",
        "engine_stream",
        "runner",
        "child",
    ],
)
def test_falsey_input_check_is_required_on_every_entry_path(bridge, api):
    calls = []

    class Deny:
        def __bool__(self):
            return False

        async def __call__(self, text):
            calls.append(text)
            return False

    async def run():
        with pytest.raises(RunError) as caught:
            await _invoke_admission_path(Agent(model="fixture", input_check=Deny()), api, "denied")
        assert caught.value.code == "input_rejected"

    asyncio.run(run())
    assert calls == ["denied"]
    assert not any(m["method"] == "run" for instance in bridge for m in instance.messages)


@pytest.mark.parametrize(
    "api",
    [
        "agent_run",
        "agent_stream",
        "session_run",
        "session_stream",
        "engine_run",
        "engine_stream",
        "runner",
    ],
)
def test_callback_replacement_cannot_reuse_equal_old_authority(bridge, api):
    calls = []
    agent = Agent(model="fixture")

    class Check:
        def __eq__(self, _):
            return True

        async def __call__(self, text):
            calls.append(("old", text))
            agent.input_check = deny
            return True

    async def deny(_):
        return False

    async def additional(text):
        calls.append(("run", text))
        return True

    async def run():
        agent.input_check = Check()
        options = {} if api.startswith("engine") else {"input_check": additional}
        with pytest.raises(RunError) as caught:
            await _invoke_admission_path(agent, api, "stale", **options)
        assert caught.value.code == "input_rejected"

    asyncio.run(run())
    assert calls == [("old", "stale")] + ([] if api.startswith("engine") else [("run", "stale")])
    assert not any(m["method"] == "run" for instance in bridge for m in instance.messages)


class _WaitingAdmissionStorage(InMemorySessionStorage):
    """Suspend lock acquisition after admission, before the real store grants ownership."""

    def __init__(self):
        super().__init__()
        self.waiting = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    @asynccontextmanager
    async def lock(self, session_id):
        if self.waiting:
            self.entered.set()
            await self.release.wait()
        async with super().lock(session_id) as record:
            yield record


@pytest.mark.parametrize("stream", [False, True])
@pytest.mark.parametrize("resume", ["live", "stored", "raw"])
def test_storage_wait_cannot_reuse_either_old_check_on_resumed_turns(bridge, stream, resume):
    async def run():
        calls = []
        storage = _WaitingAdmissionStorage()

        async def first(text):
            calls.append(("agent", text))
            return True

        async def second(text):
            calls.append(("run", text))
            return True

        async def deny(_):
            return False

        agent = Agent(model="fixture", input_check=first)
        async with agent.session(storage=storage, input_check=second) as session:
            await session.run("accepted")
            saved, session_id = session.snapshot(), session.id
            if resume == "live":
                storage.waiting = True
                task = asyncio.create_task(
                    session.stream("stale").get_final_result() if stream else session.run("stale")
                )
                try:
                    await storage.entered.wait()
                    agent.input_check = deny
                    storage.release.set()
                    with pytest.raises(RunError) as caught:
                        await task
                    assert caught.value.code == "input_rejected"
                    assert session.snapshot() == saved
                    agent.input_check = first
                    storage.waiting = False
                    result = await session.run("corrected")
                    assert [item["content"] for item in result.state["items"]] == [
                        "accepted",
                        "corrected",
                    ]
                finally:
                    storage.release.set()
                    if not task.done():
                        task.cancel()
                    await asyncio.gather(task, return_exceptions=True)
                assert calls[:4] == [
                    ("agent", "accepted"),
                    ("run", "accepted"),
                    ("agent", "stale"),
                    ("run", "stale"),
                ]
                return
        storage.waiting = True
        if resume == "stored":
            options = {"storage": storage, "session_id": session_id, "environment": None}
        else:
            storage = _WaitingAdmissionStorage()
            storage.waiting = True
            options = {"storage": storage, "state": saved}
        task = asyncio.create_task(
            agent.stream("stale", input_check=second, **options).get_final_result()
            if stream
            else agent.run("stale", input_check=second, **options)
        )
        try:
            await storage.entered.wait()
            agent.input_check = deny
            storage.release.set()
            with pytest.raises(RunError) as caught:
                await task
            assert caught.value.code == "input_rejected"
            assert calls == [
                ("agent", "accepted"),
                ("run", "accepted"),
                ("agent", "stale"),
                ("run", "stale"),
            ]
            async with storage.lock(session_id) as record:
                if resume == "stored":
                    assert record.state == saved
            assert not any(
                m["params"].get("text") == "stale" for instance in bridge for m in instance.messages
            )
        finally:
            storage.release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 3))


def test_interruption_while_waiting_for_storage_cannot_submit_a_turn(bridge):
    async def run():
        storage = _WaitingAdmissionStorage()
        async with Agent(model="fixture", input_check=allow).session(storage=storage) as session:
            saved = session.snapshot()
            storage.waiting = True
            work = asyncio.create_task(session.run("interrupted"))
            stop = None
            try:
                await storage.entered.wait()
                stop = asyncio.create_task(session.interrupt())
                await asyncio.sleep(0)
                assert session._turn.control.stopping
                storage.release.set()
                await stop
                with pytest.raises(RunError) as caught:
                    await work
                assert caught.value.code == "turn_aborted"
                assert session.snapshot() == saved
                assert not any(
                    m["method"] == "run" for instance in bridge for m in instance.messages
                )
                storage.waiting = False
                result = await session.run("corrected")
                assert [item["content"] for item in result.state["items"]] == ["corrected"]
            finally:
                storage.release.set()
                if not work.done():
                    work.cancel()
                await asyncio.gather(
                    work, *([stop] if stop is not None else []), return_exceptions=True
                )

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("api", ["agent_run", "agent_stream", "runner"])
@pytest.mark.parametrize("change", ["remove", "replace_with_allow", "unchanged"])
def test_legacy_lock_preserves_the_original_admission_tuple(bridge, api, change):
    async def run():
        calls = []
        storage = _WaitingAdmissionStorage()
        storage.waiting = True

        async def first(text):
            calls.append(("agent", text))
            return True

        async def second(text):
            calls.append(("run", text))
            return True

        async def replacement(text):
            calls.append(("replacement", text))
            return True

        agent = Agent(model="fixture", input_check=first)
        work = asyncio.create_task(
            _invoke_admission_path(
                agent, api, "pending", store=storage, conversation_id="legacy", input_check=second
            )
        )
        try:
            await storage.entered.wait()
            admitted_before_lock = list(calls)
            if change == "remove":
                agent.input_check = None
            elif change == "replace_with_allow":
                agent.input_check = replacement
            storage.release.set()
            if change == "unchanged":
                result = await work
                assert result.final_output == "accepted"
                assert [item["content"] for item in storage._states["legacy"]["items"]] == [
                    "pending"
                ]
            else:
                with pytest.raises(RunError) as caught:
                    await work
                assert caught.value.code == "input_rejected"
                assert not storage._states
                assert not bridge
            # Each original check approves once, before the store can grant ownership.
            assert admitted_before_lock == calls == [("agent", "pending"), ("run", "pending")]
        finally:
            storage.release.set()
            if not work.done():
                work.cancel()
            await asyncio.gather(work, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("api", ["agent_run", "agent_stream", "runner"])
def test_legacy_denial_precedes_lock_acquisition_and_engine_start(bridge, api):
    async def run():
        storage = _WaitingAdmissionStorage()
        storage.waiting = True
        calls = []

        async def deny(text):
            calls.append(text)
            return False

        work = asyncio.create_task(
            _invoke_admission_path(
                Agent(model="fixture", input_check=deny),
                api,
                "denied",
                store=storage,
                conversation_id="legacy",
            )
        )
        waiting = asyncio.create_task(storage.entered.wait())
        try:
            await asyncio.wait((work, waiting), return_when=asyncio.FIRST_COMPLETED)
            assert not storage.entered.is_set()
            with pytest.raises(RunError) as caught:
                await work
            assert caught.value.code == "input_rejected"
            assert calls == ["denied"]
            assert not storage._states
            assert not bridge
        finally:
            storage.release.set()
            for task in (work, waiting):
                if not task.done():
                    task.cancel()
            await asyncio.gather(work, waiting, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("api", ["engine_run", "engine_stream", "agent_run", "agent_stream"])
@pytest.mark.parametrize("boundary", ["storage", "open"])
def test_entry_paths_recheck_after_each_admission_await(bridge, monkeypatch, api, boundary):
    async def run():
        storage = _WaitingAdmissionStorage()
        agent = Agent(model="fixture", input_check=allow)

        async def deny(_):
            return False

        if boundary == "storage":
            storage.waiting = True
            options = {"store": storage, "conversation_id": "checked"}
        else:
            options = {}
            request = Engine._request

            async def pause(engine, method, params):
                result = await request(engine, method, params)
                if method == "open":
                    storage.entered.set()
                    await storage.release.wait()
                return result

            monkeypatch.setattr(Engine, "_request", pause)
        if api.startswith("agent"):
            options["input_check"] = allow
        task = asyncio.create_task(_invoke_admission_path(agent, api, "stale", **options))
        try:
            await storage.entered.wait()
            agent.input_check = deny
            storage.release.set()
            with pytest.raises(RunError) as caught:
                await task
            assert caught.value.code == "input_rejected"
            assert not any(m["method"] == "run" for instance in bridge for m in instance.messages)
        finally:
            storage.release.set()
            if not task.done():
                task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("outcome", ["deny", "raise"])
def test_advisory_sibling_outcome_does_not_suppress_other_observations(bridge, outcome):
    from openai_agents.codex.extensions import controls

    async def run():
        audit = []

        async def first(text):
            audit.append(("first", text))
            if outcome == "raise":
                raise RuntimeError("synthetic private observation failure")
            return False

        async def second(text):
            audit.append(("second", text))
            return True

        agent = checked_agent(Agent(model="fixture"), advisory_inputs=[first, second])
        result = await agent.run("accepted")
        await asyncio.gather(*tuple(controls._advisories), return_exceptions=True)
        assert sorted(audit) == [("first", "accepted"), ("second", "accepted")]
        assert result.final_output == "accepted"
        assert "observation failure" not in result.state.to_json()
        assert not controls._advisories

    asyncio.run(asyncio.wait_for(run(), 3))
    assert len(bridge) == 1


def test_slow_advisory_does_not_consume_a_siblings_timeout(bridge):
    from openai_agents.codex.extensions import controls

    async def run():
        entered, cancelled, observed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        audit = []

        async def slow(_):
            entered.set()
            try:
                await asyncio.Event().wait()
            finally:
                cancelled.set()

        async def sibling(text):
            await entered.wait()
            audit.append((text, cancelled.is_set()))
            observed.set()
            return False

        agent = checked_agent(Agent(model="fixture"), advisory_inputs=[slow, sibling], timeout=0.02)
        try:
            result = await agent.run("accepted")
            await cancelled.wait()
            await asyncio.gather(*tuple(controls._advisories), return_exceptions=True)
            # Finished callbacks release ownership on the next loop iteration.
            await asyncio.sleep(0)
            assert observed.is_set() and audit == [("accepted", False)]
            assert result.final_output == "accepted"
            assert not controls._advisories
        finally:
            for task in tuple(controls._advisories):
                task.cancel()
            await asyncio.gather(*tuple(controls._advisories), return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 3))
    assert len(bridge) == 1


def test_advisory_capacity_cannot_exhaust_required_checks_and_keeps_ownership(bridge, caplog):
    from openai_agents.codex.extensions import controls

    async def run():
        entered, expired, release = asyncio.Event(), asyncio.Event(), asyncio.Event()
        starts, cancellations = [], []

        async def resistant(text):
            starts.append(text)
            if len(starts) == 32:
                entered.set()
            try:
                await release.wait()
            except asyncio.CancelledError:
                cancellations.append(text)
                if len(cancellations) == 32:
                    expired.set()
                await release.wait()
            return False

        agent = checked_agent(
            Agent(model="fixture"),
            input_checks=[allow],
            advisory_inputs=[resistant] * 32,
            timeout=0.02,
        )
        try:
            assert (await agent.run("first")).final_output == "accepted"
            await entered.wait()
            await expired.wait()
            assert len(controls._advisories) == 32
            assert (await agent.run("next")).final_output == "accepted"
            assert starts == ["first"] * 32
            assert len(controls._advisories) == 32
            assert len(caplog.records) == 32
            assert all("capacity" in record.message for record in caplog.records)
            assert all(
                "first" not in record.message and "next" not in record.message
                for record in caplog.records
            )
        finally:
            release.set()
            await asyncio.gather(*tuple(controls._advisories), return_exceptions=True)
        assert not controls._advisories
        assert (await agent.run("after release")).final_output == "accepted"
        await asyncio.gather(*tuple(controls._advisories), return_exceptions=True)
        assert starts == ["first"] * 32 + ["after release"] * 32
        assert not controls._advisories

    asyncio.run(asyncio.wait_for(run(), 3))
    assert len(bridge) == 3


@pytest.mark.parametrize("owner", ["agent", "run"])
@pytest.mark.parametrize("api", ["agent_run", "session_run"])
def test_checked_native_subagents_are_rejected_before_open(bridge, owner, api):
    async def run():
        agent = Agent(
            model="fixture", subagents=True, input_check=allow if owner == "agent" else None
        )
        options = {"input_check": allow} if owner == "run" else {}
        with pytest.raises(RunError) as caught:
            await _invoke_admission_path(agent, api, "checked root", **options)
        assert caught.value.code == "unsupported_subagents"
        assert "Agent.as_tool()" in str(caught.value)

    asyncio.run(run())
    assert not any(instance.messages for instance in bridge)


@pytest.mark.parametrize("api", ["agent_run", "session_run", "engine_run", "child"])
def test_checked_sessions_disable_implicit_native_children(bridge, api):
    class Allow:
        def __bool__(self):
            return False

        async def __call__(self, _):
            return True

    async def run():
        agent = Agent(model="fixture", input_check=Allow())
        await _invoke_admission_path(agent, api, "checked root")
        assert agent.subagents is None

    asyncio.run(run())
    opened = [m for instance in bridge for m in instance.messages if m["method"] == "open"]
    assert len(opened) == 1 and opened[0]["params"]["subagents"] is False
    assert any(m["method"] == "run" for instance in bridge for m in instance.messages)


@pytest.mark.parametrize("subagents", [None, False, True])
def test_unchecked_sessions_preserve_native_child_configuration(bridge, subagents):
    async def run():
        await Agent(model="fixture", subagents=subagents).run("unguarded root")

    asyncio.run(run())
    opened = [m for instance in bridge for m in instance.messages if m["method"] == "open"]
    assert len(opened) == 1 and opened[0]["params"]["subagents"] is subagents


@pytest.mark.parametrize("owner", ["agent", "run"])
@pytest.mark.parametrize("stored", [False, True])
def test_checked_resume_rejects_native_child_history_before_open(bridge, owner, stored):
    async def run():
        storage = InMemorySessionStorage()
        original = await Agent(model="fixture", subagents=True).run("prior root")
        # Native capture stores open child histories in this top-level collection.
        state = deepcopy(original.state)
        state["children"] = [{"thread_id": "prior-child", "items": []}]
        saved = deepcopy(state)
        if stored:
            async with storage.lock(state.session_id) as record:
                record.state = state
            options = {"storage": storage, "session_id": state.session_id, "environment": None}
        else:
            options = {"state": state}
        agent = Agent(
            model="fixture", subagents=False, input_check=allow if owner == "agent" else None
        )
        if owner == "run":
            options["input_check"] = allow
        before = sum(len(instance.messages) for instance in bridge)
        with pytest.raises(RunError) as caught:
            await agent.run("checked follow-up", **options)
        assert caught.value.code == "unsupported_subagents"
        assert sum(len(instance.messages) for instance in bridge) == before
        assert state == saved
        if stored:
            async with storage.lock(state.session_id) as record:
                assert record.state == saved

    asyncio.run(run())


def test_run_check_alone_disables_implicit_native_children(bridge):
    async def run():
        await Agent(model="fixture").run("checked root", input_check=allow)

    asyncio.run(run())
    opened = [m for instance in bridge for m in instance.messages if m["method"] == "open"]
    assert len(opened) == 1 and opened[0]["params"]["subagents"] is False


@pytest.mark.parametrize("stream", [False, True])
def test_legacy_engine_closes_stale_open_and_accepts_corrected_retry(bridge, monkeypatch, stream):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        request = Engine._request
        agent = Agent(model="fixture", input_check=allow)
        paused = False

        async def pause(engine, method, params):
            nonlocal paused
            result = await request(engine, method, params)
            if method == "open" and not paused:
                paused = True
                entered.set()
                await release.wait()
            return result

        async def deny(_):
            return False

        monkeypatch.setattr(Engine, "_request", pause)
        async with Engine() as engine:

            async def invoke(text):
                if stream:
                    async with engine.stream(agent, text) as events:
                        return await events.get_final_result()
                return await engine.run(agent, text)

            task = asyncio.create_task(invoke("stale"))
            try:
                await entered.wait()
                agent.input_check = deny
                release.set()
                with pytest.raises(RunError) as caught:
                    await task
                assert caught.value.code == "input_rejected"
                assert not bridge[-1].active and not engine._busy
                assert [m["method"] for m in bridge[-1].messages] == ["open", "close"]
                agent.input_check = allow
                result = await invoke("corrected")
                assert [item["content"] for item in result.state["items"]] == ["corrected"]
                assert [m["method"] for m in bridge[-1].messages] == [
                    "open",
                    "close",
                    "open",
                    "run",
                    "close",
                ]
            finally:
                release.set()
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 3))


def test_legacy_engine_preserves_stale_rejection_when_session_close_fails(bridge, monkeypatch):
    async def run():
        agent = Agent(model="fixture", input_check=allow)
        request = Engine._request

        async def deny(_):
            return False

        async def request_with_failed_close(engine, method, params):
            if method == "close":
                raise RunError("Synthetic close failure", code="close_failed")
            result = await request(engine, method, params)
            if method == "open":
                agent.input_check = deny
            return result

        monkeypatch.setattr(Engine, "_request", request_with_failed_close)
        async with Engine() as engine:
            with pytest.raises(RunError) as caught:
                await engine.run(agent, "stale")
            assert caught.value.code == "input_rejected"
            assert engine._native is None and not engine._busy
            assert not bridge[-1].active

    asyncio.run(run())


@pytest.mark.parametrize(
    "subagents,session_check",
    [(None, False), (False, False), (True, False), (None, True), (False, True)],
)
@pytest.mark.parametrize("stream", [False, True])
def test_changed_live_input_policy_precedes_native_subagent_checks(
    bridge, subagents, session_check, stream
):
    async def run():
        calls = []

        async def added(text):
            calls.append(("added", text))
            return True

        async def additional(text):
            calls.append(("session", text))
            return True

        storage = InMemorySessionStorage()
        agent = Agent(model="fixture", subagents=subagents)
        options = {"input_check": additional} if session_check else {}
        async with agent.session(storage=storage, **options) as session:
            await session.run("first")
            saved, records = session.snapshot(), deepcopy(storage._states)
            native = bridge[-1]
            messages, decisions = deepcopy(native.messages), list(calls)
            agent.input_check = added
            with pytest.raises(RunError) as caught:
                if stream:
                    async with session.stream("role-changed") as events:
                        await events.get_final_result()
                else:
                    await session.run("role-changed")
            assert caught.value.code == "input_rejected"
            assert "Reopen the session" in str(caught.value)
            assert caught.value.state is None and caught.value.new_items == []
            assert session.snapshot() == saved and storage._states == records
            assert native.messages == messages and calls == decisions
            assert native.active and session._callbacks is not None
            agent.input_check = None
            corrected = await session.run("corrected")
            assert [item["content"] for item in corrected.state["items"]] == ["first", "corrected"]
            session_id = session.id
        submitted = [
            m["params"]["text"] for b in bridge for m in b.messages if m["method"] == "run"
        ]
        assert submitted == ["first", "corrected"]

        # Reopening is an explicit configuration decision, unlike mutating a live role.
        agent.input_check = added
        records = deepcopy(storage._states)
        messages = [deepcopy(b.messages) for b in bridge]
        reopening = agent.session(
            storage=storage, session_id=session_id, environment=None, **options
        )
        if subagents is True:
            with pytest.raises(RunError) as caught:
                async with reopening:
                    pytest.fail("A checked session enabled native children")
            assert caught.value.code == "unsupported_subagents"
            assert storage._states == records
            assert [b.messages for b in bridge[: len(messages)]] == messages
            assert not any(b.messages for b in bridge[len(messages) :])
        else:
            async with reopening as guarded:
                assert bridge[-1].messages[0]["params"]["subagents"] is False
                result = await guarded.run("guarded after reopen")
                assert [item["content"] for item in result.state["items"]] == [
                    "first",
                    "corrected",
                    "guarded after reopen",
                ]
            assert ("added", "guarded after reopen") in calls

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("resume", ["live", "stored", "raw"])
@pytest.mark.parametrize("checked", [False, True], ids=["add", "remove"])
def test_session_check_roles_remain_bound_to_open_checkpoint(bridge, resume, checked):
    async def run():
        calls = []

        async def check(text):
            calls.append(text)
            return True

        agent = Agent(model="fixture", input_check=check if checked else None)
        storage = InMemorySessionStorage()

        async def verify(session):
            saved = session.snapshot()
            records = deepcopy(storage._states)
            agent.input_check = None if checked else check
            with pytest.raises(RunError) as caught:
                await session.run("role-changed")
            assert caught.value.code == "input_rejected"
            assert session.snapshot() == saved
            assert storage._states == records
            assert "role-changed" not in calls
            agent.input_check = check if checked else None
            result = await session.run("corrected")
            assert result.state["sdk_settings"]["version"] == (4 if checked else 1)
            assert "role-changed" not in result.state.to_json()

        async with agent.session(storage=storage) as session:
            await session.run("accepted")
            saved, session_id = session.snapshot(), session.id
            if resume == "live":
                await verify(session)
                return
        options = (
            {"session_id": session_id, "environment": None}
            if resume == "stored"
            else {"state": saved}
        )
        async with agent.session(storage=storage, **options) as session:
            await verify(session)

    asyncio.run(run())
    assert not any(
        m["params"].get("text") == "role-changed" for instance in bridge for m in instance.messages
    )


@pytest.mark.parametrize("api", ["run", "stream"])
def test_one_shot_policy_replacement_during_prepare_does_not_create_storage(
    bridge, monkeypatch, api
):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        request = Engine._request
        storage = InMemorySessionStorage()
        agent = Agent(model="fixture", input_check=allow)

        async def pending_prepare(engine, method, params):
            result = await request(engine, method, params)
            if method == "prepare":
                entered.set()
                await release.wait()
            return result

        monkeypatch.setattr(Engine, "_request", pending_prepare)
        work = asyncio.create_task(
            agent.stream("stale", storage=storage).get_final_result()
            if api == "stream"
            else agent.run("stale", storage=storage)
        )
        try:
            await entered.wait()
            agent.input_check = lambda _: False
            release.set()
            with pytest.raises(RunError) as caught:
                await work
            assert caught.value.code == "input_rejected"
            assert not storage._states
            assert not any(m["method"] == "run" for b in bridge for m in b.messages)
        finally:
            release.set()
            if not work.done():
                work.cancel()
            await asyncio.gather(work, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("resume", ["fresh", "stored", "raw"])
def test_one_shot_keeps_opening_storage_staged_until_final_admission(bridge, monkeypatch, resume):
    class StagingStorage(_WaitingAdmissionStorage):
        def __init__(self):
            super().__init__()
            self.writes = 0

        @asynccontextmanager
        async def lock(self, session_id):
            async with super().lock(session_id) as record:
                yield record
                if record.state is not None:
                    self.writes += 1

    async def run():
        storage = StagingStorage()
        agent = Agent(model="fixture")
        options = {}
        if resume != "fresh":
            async with agent.session(storage=storage) as session:
                await session.run("accepted")
                saved, session_id = session.snapshot(), session.id
            options = (
                {"session_id": session_id, "environment": None}
                if resume == "stored"
                else {"state": saved}
            )
        records, writes = deepcopy(storage._states), storage.writes
        agent.input_check = allow
        request = Engine._request

        async def wait_before_turn_lock(engine, method, params):
            result = await request(engine, method, params)
            if method == "open":
                storage.waiting = True
            return result

        monkeypatch.setattr(Engine, "_request", wait_before_turn_lock)
        work = asyncio.create_task(agent.run("stale", storage=storage, **options))
        try:
            await storage.entered.wait()
            # Opening must neither create a record nor upgrade an existing checkpoint.
            assert storage._states == records
            assert storage.writes == writes
            agent.input_check = lambda _: False
            storage.release.set()
            with pytest.raises(RunError) as caught:
                await work
            assert caught.value.code == "input_rejected"
            assert storage._states == records
            assert storage.writes == writes
            assert not any(m["params"].get("text") == "stale" for b in bridge for m in b.messages)
        finally:
            storage.release.set()
            if not work.done():
                work.cancel()
            await asyncio.gather(work, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.parametrize("subagents", [None, False])
@pytest.mark.parametrize("accepted", [False, True])
def test_same_role_replacement_uses_new_verdict_with_native_children_disabled(
    bridge, subagents, accepted
):
    async def run():
        calls = []

        async def first(text):
            calls.append(("first", text))
            return True

        async def replacement(text):
            calls.append(("replacement", text))
            return accepted

        async def additional(text):
            calls.append(("session", text))
            return True

        agent = Agent(model="fixture", subagents=subagents, input_check=first)
        storage = InMemorySessionStorage()
        async with agent.session(storage=storage, input_check=additional) as session:
            await session.run("first")
            assert bridge[-1].messages[0]["params"]["subagents"] is False
            saved, records = session.snapshot(), deepcopy(storage._states)
            messages = deepcopy(bridge[-1].messages)
            agent.input_check = replacement
            if accepted:
                assert (await session.run("replacement")).final_output == "accepted"
                assert calls[-2:] == [("replacement", "replacement"), ("session", "replacement")]
            else:
                with pytest.raises(RunError) as caught:
                    await session.run("replacement")
                assert caught.value.code == "input_rejected"
                assert calls[-1] == ("replacement", "replacement")
                assert session.snapshot() == saved and storage._states == records
                assert bridge[-1].messages == messages and bridge[-1].active
            agent.input_check = first
            result = await session.run("corrected")
            expected = ["first", "replacement", "corrected"] if accepted else ["first", "corrected"]
            assert [item["content"] for item in result.state["items"]] == expected

    asyncio.run(asyncio.wait_for(run(), 3))


@pytest.mark.usefixtures("bridge")
def test_one_shot_staging_does_not_overwrite_a_concurrent_checkpoint(monkeypatch):
    async def run():
        storage = _WaitingAdmissionStorage()
        agent = Agent(model="fixture", input_check=allow)
        async with agent.session(storage=storage) as initial:
            await initial.run("accepted")
            session_id = initial.id
        async with agent.session(storage=storage, session_id=session_id, environment=None) as other:
            request = Engine._request

            async def wait_before_turn_lock(engine, method, params):
                result = await request(engine, method, params)
                if method == "open":
                    storage.waiting = True
                return result

            monkeypatch.setattr(Engine, "_request", wait_before_turn_lock)
            work = asyncio.create_task(
                agent.run("stale", storage=storage, session_id=session_id, environment=None)
            )
            try:
                await storage.entered.wait()
                storage.waiting = False
                survivor = await other.run("concurrent")
                committed = deepcopy(storage._states)
                storage.release.set()
                with pytest.raises(RunError) as caught:
                    await work
                assert caught.value.code == "session_changed"
                assert storage._states == committed
                assert survivor.state == other.snapshot() == committed[session_id]
                assert [item["content"] for item in survivor.state["items"]] == [
                    "accepted",
                    "concurrent",
                ]
            finally:
                storage.release.set()
                if not work.done():
                    work.cancel()
                await asyncio.gather(work, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 3))


def test_one_shot_staged_checkpoint_rolls_back_if_turn_commit_fails(bridge):
    class FailingStorage(InMemorySessionStorage):
        def __init__(self):
            super().__init__()
            self.entries = 0

        @asynccontextmanager
        async def lock(self, session_id):
            async with super().lock(session_id) as record:
                self.entries += 1
                yield record
                if self.entries == 2:
                    raise OSError("synthetic commit failure")

    async def run():
        storage = FailingStorage()
        with pytest.raises(OSError, match="synthetic commit failure"):
            await Agent(model="fixture", input_check=allow).run("accepted", storage=storage)
        assert not storage._states
        assert [m["method"] for b in bridge for m in b.messages].count("run") == 1

    asyncio.run(run())


@pytest.mark.parametrize("resume", ["live", "stored", "raw"])
@pytest.mark.parametrize(
    "required", [True, False], ids=["required-to-advisory", "advisory-to-required"]
)
def test_session_cannot_rebind_between_required_and_advisory_roles(bridge, resume, required):
    async def run():
        calls = []

        async def check(text):
            calls.append(text)
            return text != "role-changed"

        async def observe(_):
            return True

        advisory = checked_agent(Agent(model="fixture"), advisory_inputs=[observe]).input_check
        original, replacement = (check, advisory) if required else (advisory, check)
        agent = Agent(model="fixture", input_check=original)
        storage = InMemorySessionStorage()

        async def verify(session):
            saved = session.snapshot()
            records = deepcopy(storage._states)
            agent.input_check = replacement
            with pytest.raises(RunError) as caught:
                await session.run("role-changed")
            assert caught.value.code == "input_rejected"
            assert session.snapshot() == saved
            assert storage._states == records
            assert "role-changed" not in calls
            agent.input_check = original
            result = await session.run("corrected")
            assert result.state["sdk_settings"]["version"] == (4 if required else 1)
            assert [item["content"] for item in result.state["items"]] == [
                "accepted",
                "corrected",
            ]

        async with agent.session(storage=storage) as session:
            await session.run("accepted")
            saved, session_id = session.snapshot(), session.id
            if resume == "live":
                await verify(session)
                return
        options = (
            {"session_id": session_id, "environment": None}
            if resume == "stored"
            else {"state": saved}
        )
        async with agent.session(storage=storage, **options) as session:
            await verify(session)

    asyncio.run(run())
    assert not any(
        m["params"].get("text") == "role-changed" for instance in bridge for m in instance.messages
    )


@pytest.mark.parametrize("allow_inner", [True, False], ids=["accepted-inner", "rejected-inner"])
def test_input_check_can_run_the_same_agent_without_sharing_admission(bridge, allow_inner):
    async def run():
        storage = InMemorySessionStorage()
        calls = []
        nested = []

        async def check(text):
            calls.append(text)
            if text == "outer":
                if allow_inner:
                    nested.append(await agent.run("inner", storage=storage))
                else:
                    with pytest.raises(RunError) as caught:
                        await agent.run("inner", storage=storage)
                    assert caught.value.code == "input_rejected"
                return True
            return allow_inner

        agent = Agent(model="fixture", input_check=check)
        result = await agent.run("outer", storage=storage)
        assert calls == ["outer", "inner"]
        assert [item["content"] for item in result.state["items"]] == ["outer"]
        assert result.state["sdk_settings"]["needs_input_check"] is True
        assert len(storage._states) == (2 if allow_inner else 1)
        if allow_inner:
            assert nested[0].session_id != result.session_id
            assert [item["content"] for item in nested[0].state["items"]] == ["inner"]
            assert storage._states[nested[0].session_id] == nested[0].state
        assert storage._states[result.session_id] == result.state

    asyncio.run(asyncio.wait_for(run(), 3))
    assert [m["params"]["text"] for b in bridge for m in b.messages if m["method"] == "run"] == (
        ["inner", "outer"] if allow_inner else ["outer"]
    )


@pytest.mark.parametrize("owner", ["agent", "run"])
@pytest.mark.parametrize("api", ["agent_run", "agent_stream", "session_run", "session_stream"])
def test_fresh_admission_and_native_prohibition_have_distinct_error_precedence(bridge, owner, api):
    async def run():
        calls = []

        async def check(text):
            calls.append(text)
            return False

        agent = Agent(
            model="fixture", subagents=True, input_check=check if owner == "agent" else None
        )
        options = {"input_check": check} if owner == "run" else {}
        with pytest.raises(RunError) as caught:
            await _invoke_admission_path(agent, api, "fresh", **options)
        one_shot = api.startswith("agent")
        expected = "input_rejected" if one_shot else "unsupported_subagents"
        assert caught.value.code == expected
        assert calls == (["fresh"] if one_shot else [])
        assert not any(b.messages for b in bridge)

    asyncio.run(asyncio.wait_for(run(), 3))
