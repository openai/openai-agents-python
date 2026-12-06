"""Public compaction lifecycle tests at the private native JSON boundary.

The controlled transport exercises commit suspension, refusal and failed commits
without claiming to simulate core's token counting or compaction algorithm.
Those behaviors have separate tests in test_native_compaction.py.
"""

import asyncio
import json
from contextlib import asynccontextmanager
from copy import deepcopy

import pytest

from openai_agents.codex import (
    Agent,
    ContextCompactionItem,
    ConversationState,
    EngineError,
    InMemorySessionStorage,
    ModelProvider,
    RunError,
    RunLimits,
    Session,
    function_tool,
)
from openai_agents.codex._settings import SessionSettings, settings_for
from openai_agents.codex.engine import Engine, _prepare_session
from openai_agents.codex.extensions.store_filter import FilteredConversationStore


class Wire:
    def __init__(self):
        self.messages = []
        self.output = asyncio.Queue()
        self.state = ConversationState(version=1, thread_id="thread", items=[])
        self.failure = None
        self.completed = True
        self.closed = False
        self.hold_compaction = False
        self.compacting = asyncio.Event()
        self.pending = None

    def send(self, data):
        message = json.loads(data)
        self.messages.append(message)
        if message["method"] == "interrupt":
            assert self.pending is not None
            key, turn = self.pending
            assert message["params"]["request_id"] == key
            self.state["items"] = [{"type": "compaction", "encrypted_content": "uncommitted"}]
            self.reply(key, {"turn_id": turn, "interrupted": True, "state": deepcopy(self.state)})
            self.pending = None
            return
        method, params, key = message["method"], message["params"], message["id"]
        if method == "open":
            self.state = deepcopy(params.get("state") or self.state)
            self.reply(key, {"thread_id": "thread"})
        elif method == "prepare":
            self.reply(key, self.state)
        elif method == "close":
            self.reply(key, None)
        elif method == "run":
            turn = str(key)
            self.notify("turn/started", {"turn_id": turn})
            compact = params.get("compact") is True
            if compact and self.hold_compaction:
                self.pending = key, turn
                self.compacting.set()
                return
            if compact and self.failure == "error":
                self.output.put_nowait(
                    json.dumps(
                        {"id": key, "error": {"message": "Failed", "data": "compaction_failed"}}
                    )
                )
                return
            if compact:
                self.state["items"] = [{"type": "compaction", "encrypted_content": "opaque"}]
                if self.completed:
                    self.notify(
                        "item/completed", {"item": {"type": "contextCompaction", "id": turn}}
                    )
            else:
                self.state["items"].append({"role": "user", "content": params["text"]})
            result = {
                "turn_id": turn,
                "final_output": None if compact else "Answer",
                "state": deepcopy(self.state),
                "thread_usage": None,
                "model_context_window": 1000,
            }
            if compact and self.failure == "refusal":
                result["refusal"] = {
                    "code": "cyber_policy",
                    "message": "Refused",
                    "response_id": None,
                }
            self.reply(key, result)

    def notify(self, method, params):
        self.output.put_nowait(json.dumps({"method": method, "params": params}))

    def reply(self, key, result):
        self.output.put_nowait(json.dumps({"id": key, "result": result}))

    async def receive(self):
        return await self.output.get()

    async def close(self):
        self.closed = True

    @property
    def runs(self):
        return [message["params"] for message in self.messages if message["method"] == "run"]


@pytest.fixture
def wires(monkeypatch):
    opened = []

    async def enter(engine):
        wire = Wire()
        opened.append(wire)
        engine._native = wire
        return engine

    monkeypatch.setattr(Engine, "__aenter__", enter)
    return opened


def test_limits_preserve_defaults_and_settings_round_trip():
    assert (
        _prepare_session(Agent(model="fixture"), None, None)[0]["limits"]["auto_compact"] is False
    )
    limits = RunLimits(
        auto_compact=True,
        auto_compact_token_limit=100,
        context_window=1000,
        compact_prompt="Keep the facts.",
        post_turn_compact_threshold_percent=75,
        context_reminder_tokens=10,
    )
    agent = Agent(model="fixture", limits=limits)
    assert _prepare_session(agent, None, None)[0]["limits"]["auto_compact_token_limit"] == 100
    saved = settings_for(agent, None, provider_required=True)
    restored = SessionSettings.read(saved)
    assert restored.agent.limits == limits
    assert restored.version == 4 and restored.needs_provider
    assert RunLimits().auto_compact is False
    assert "needs_provider" not in settings_for(Agent(model="fixture"), None)
    assert Agent(model="fixture", limits={"auto_compact": False}).limits == RunLimits()
    with pytest.raises(TypeError):
        Agent(model="fixture", limits={"unknown": True})


@pytest.mark.parametrize(
    "options",
    [
        {"auto_compact": "off"},
        {"auto_compact_token_limit": 10},
        {"auto_compact": True, "auto_compact_token_limit": 0},
        {"auto_compact": True, "auto_compact_token_limit": -1},
        {"auto_compact": True, "auto_compact_token_limit": 2**63},
        {"auto_compact": True, "auto_compact_token_limit": True},
        {"auto_compact": True, "auto_compact_token_limit": lambda _: 100},
        {"auto_compact": True, "context_reminder_tokens": 0},
        {"context_window": 0},
        {"context_window": 2**31},
        {"compact_prompt": " "},
        {"post_turn_compact_threshold_percent": 20},
        {"auto_compact": True, "post_turn_compact_threshold_percent": 101},
    ],
)
def test_unsafe_limits_fail_at_public_construction(options):
    with pytest.raises((ValueError, TypeError)):
        RunLimits(**options)


def test_veto_force_and_continuation_use_one_history(wires):
    async def run():
        async with Agent(model="fixture", limits=RunLimits()).session() as session:
            await session.run("Original")
            before = session.snapshot()
            assert before["version"] == 4

            def veto(snapshot):
                snapshot["items"].clear()
                return False

            assert await session.compact(expected=before, predicate=veto) is None
            assert session.snapshot() == before and len(wires[0].runs) == 1
            compacted = await session.compact(expected=before, predicate=veto, force=True)
            assert compacted and isinstance(compacted.items[0], ContextCompactionItem)
            assert compacted.state == session.snapshot() != before
            assert compacted.state.thread_id == before.thread_id
            assert "opaque" in compacted.state.to_json()
            assert wires[0].runs[1] == {"compact": True}
            await session.run("Continue")
            assert "opaque" in session.snapshot().to_json()

    asyncio.run(run())


def test_explicit_checkpoint_resumes_with_compaction_settings(wires):
    async def run():
        limits = RunLimits(auto_compact=True, auto_compact_token_limit=100)
        agent = Agent(model="fixture", limits=limits)
        first = await agent.run("Original")
        assert first.state["version"] == 4
        second = await agent.run("Continue", state=first.state)
        assert second.state.thread_id == first.state.thread_id
        opened = next(message for message in wires[1].messages if message["method"] == "open")
        assert opened["params"]["state"]["version"] == 1
        assert opened["params"]["limits"]["auto_compact_token_limit"] == 100
        assert first.state["version"] == 4

    asyncio.run(run())


class CommitGate(InMemorySessionStorage):
    def __init__(self):
        super().__init__()
        self.armed = False
        self.fail = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    @asynccontextmanager
    async def lock(self, key):
        async with super().lock(key) as record:
            yield record
            if self.armed:
                self.entered.set()
                await self.release.wait()
                if self.fail:
                    raise OSError("Store failed")


@pytest.mark.parametrize("fail", [False, True])
def test_completion_waits_for_commit_and_failed_store_preserves_old_history(wires, fail):
    async def run():
        store = CommitGate()
        agent = Agent(model="fixture")
        async with agent.session(storage=store) as session:
            await session.run("Original")
            before = session.snapshot()
            store.armed, store.fail = True, fail
            work = asyncio.create_task(session.compact(expected=before))
            await store.entered.wait()
            assert not work.done() and session.snapshot() == before
            with pytest.raises(EngineError, match="active turn"):
                await session.run("Overtake")
            store.release.set()
            if fail:
                with pytest.raises(OSError, match="Store failed"):
                    await work
                assert session.snapshot() == before and wires[0].closed
                with pytest.raises(EngineError, match="closed"):
                    await session.run("Unsafe continuation")
            else:
                result = await work
                assert result and result.state == session.snapshot() != before
            store.armed = False
            async with Session.resume(session.id, storage=store, environment=None) as restored:
                assert restored.snapshot() == (before if fail else result.state)

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("failure", ["error", "refusal", "missing_completion"])
@pytest.mark.parametrize("route", ["raw", "stored"])
def test_failed_or_refused_compaction_never_commits(wires, failure, route):
    async def run():
        store = InMemorySessionStorage() if route == "stored" else None
        agent = Agent(model="fixture")
        async with agent.session(storage=store) as session:
            await session.run("Original")
            before = session.snapshot()
            wire = wires[0]
            wire.failure, wire.completed = failure, failure != "missing_completion"
            with pytest.raises(RunError) as error:
                await session.compact()
            assert error.value.code == (
                "cyber_policy" if failure == "refusal" else "compaction_failed"
            )
            assert session.snapshot() == before and wire.closed
            assert wire.runs == [{"text": "Original"}, {"compact": True}]
            with pytest.raises(EngineError, match="closed"):
                await session.compact()
            assert len(wire.runs) == 2
            if failure in ("refusal", "error"):
                assert error.value.state == before
            if route == "stored":
                async with Session.resume(session.id, storage=store, environment=None) as restored:
                    assert restored.snapshot() == before
            else:
                continued = await agent.run("Continue", state=before)
                assert "opaque" not in continued.state.to_json()

    asyncio.run(run())


def test_async_predicate_cannot_compact_a_changed_checkpoint(wires):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def predicate(_snapshot):
            entered.set()
            await release.wait()
            return True

        async with Agent(model="fixture").session() as session:
            await session.run("Original")
            work = asyncio.create_task(session.compact(predicate=predicate))
            await entered.wait()
            await session.run("Newer")
            newer = session.snapshot()
            release.set()
            with pytest.raises(RunError) as error:
                await work
            assert error.value.code == "session_changed"
            assert session.snapshot() == newer and len(wires[0].runs) == 2

    asyncio.run(asyncio.wait_for(run(), 5))


def test_stale_checkpoint_and_invalid_predicate_fail_before_dispatch(wires):
    async def run():
        async with Agent(model="fixture").session() as session:
            with pytest.raises(RunError, match="checkpoint"):
                await session.compact()
            await session.run("Original")
            with pytest.raises(RunError, match="checkpoint"):
                await session.compact(expected=ConversationState())
            with pytest.raises(TypeError, match="boolean"):
                await session.compact(predicate=lambda _: "allow")
            assert len(wires[0].runs) == 1

    asyncio.run(run())


@pytest.mark.usefixtures("wires")
def test_compaction_snapshot_keeps_live_provider_requirement():
    async def run():
        store = InMemorySessionStorage()
        provider = ModelProvider(base_url="http://127.0.0.1:1/v1", api_key="synthetic-key")
        agent = Agent(model="fixture", limits=RunLimits())
        async with agent.session(provider=provider, storage=store) as session:
            await session.run("Original")
        with pytest.raises(RunError, match="provider="):
            async with Session.resume(session.id, storage=store, environment=None):
                pytest.fail("Missing live provider accepted")
        async with Session.resume(
            session.id, storage=store, environment=None, provider=provider
        ) as restored:
            assert restored.snapshot()["version"] == 4

    asyncio.run(run())


def test_stored_checkpoint_changed_by_another_worker_blocks_compaction(wires):
    async def run():
        store = InMemorySessionStorage()
        agent = Agent(model="fixture")
        async with agent.session(storage=store) as session:
            await session.run("Original")
            before = session.snapshot()
            await agent.run("Other worker", storage=store, session_id=session.id)
            with pytest.raises(RunError) as error:
                await session.compact(expected=before)
            assert error.value.code == "session_changed"
            assert len(wires[0].runs) == 1
            async with store.lock(session.id) as record:
                assert "Other worker" in record.state.to_json()

    asyncio.run(run())


@pytest.mark.usefixtures("wires")
@pytest.mark.parametrize("fail", [False, True])
def test_cancellation_during_commit_waits_for_settlement(fail):
    async def run():
        store = CommitGate()
        async with Agent(model="fixture").session(storage=store) as session:
            await session.run("Original")
            before = session.snapshot()
            store.armed, store.fail = True, fail
            work = asyncio.create_task(session.compact())
            await store.entered.wait()
            work.cancel()
            # Run a known event-loop callback so cancellation cleanup reaches its wait.
            settled = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(settled.set_result, None)
            await settled
            assert not work.done() and session.snapshot() == before
            store.release.set()
            with pytest.raises(asyncio.CancelledError):
                await work
            assert (session.snapshot() == before) is fail
            store.armed = False
            async with store.lock(session.id) as record:
                assert record.state == session.snapshot()

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.usefixtures("wires")
def test_compaction_result_reflects_the_committed_storage_transform():
    async def transform(state):
        state["application_label"] = "committed"
        return state

    async def run():
        storage = FilteredConversationStore(InMemorySessionStorage(), transform=transform)
        async with Agent(model="fixture").session(storage=storage) as session:
            await session.run("Original")
            result = await session.compact()
            assert result and result.state == session.snapshot()
            assert result.state["application_label"] == "committed"
            result.state["items"].clear()
            assert session.snapshot()["items"]

    asyncio.run(run())


@pytest.mark.parametrize("route", ["raw", "stored", "stored_without_agent"])
@pytest.mark.parametrize(
    "policy", [RunLimits(), RunLimits(auto_compact=True, auto_compact_token_limit=100)]
)
def test_omitted_resume_controls_retain_saved_compaction_policy(wires, route, policy):
    async def run():
        store = InMemorySessionStorage()
        async with Agent(model="fixture", limits=policy).session(storage=store) as original:
            first = await original.run("Original")
        current = Agent(model="fixture")
        if route == "raw":
            result = await current.run("Continue", state=first.state)
        elif route == "stored":
            result = await current.run(
                "Continue", storage=store, session_id=original.id, environment=None
            )
        else:
            async with Session.resume(original.id, storage=store, environment=None) as resumed:
                result = await resumed.run("Continue")
        assert SessionSettings.read(result.state["sdk_settings"]).agent.limits == policy
        assert result.state["version"] == 4 and current.limits is None
        opened = next(
            message["params"] for message in wires[1].messages if message["method"] == "open"
        )
        assert opened["limits"]["auto_compact"] == policy.auto_compact
        assert opened["limits"]["auto_compact_token_limit"] == policy.auto_compact_token_limit
        assert len(wires[1].runs) == 1

    asyncio.run(run())


@pytest.mark.parametrize("stored", [False, True])
def test_resume_rejects_inherited_auto_compaction_with_a_decision_before_open(wires, stored):
    class NamedAgent(Agent):
        def __post_init__(self):
            self.model = self.model.strip()

    async def run():
        store = InMemorySessionStorage()
        original = Agent(model="fixture", limits=RunLimits(auto_compact=True))
        async with original.session(storage=store) as session:
            first = await session.run("Original")
        assert first.state["version"] == 4
        for agent_type in (Agent, NamedAgent):
            app = agent_type(model="fixture", should_trigger_compaction=lambda _: False)
            with pytest.raises((ValueError, RunError), match="Disable native auto_compact"):
                if stored:
                    await app.stream(
                        "Continue", storage=store, session_id=session.id, environment=None
                    ).get_final_result()
                else:
                    await app.run("Continue", state=first.state)
            assert wires[-1].closed and not wires[-1].messages
            assert app.limits is None
        async with store.lock(session.id) as saved:
            assert saved.state == first.state

    asyncio.run(run())


@pytest.mark.parametrize("route", ["raw", "stored"])
def test_resume_can_explicitly_replace_compaction_policy(wires, route):
    async def run():
        store = InMemorySessionStorage()
        async with Agent(model="fixture", limits=RunLimits()).session(storage=store) as original:
            first = await original.run("Original")
        replacement = RunLimits(auto_compact=True, auto_compact_token_limit=100)
        current = Agent(model="fixture", limits=replacement)
        if route == "raw":
            result = await current.run("Continue", state=first.state)
        else:
            result = await current.run(
                "Continue", storage=store, session_id=original.id, environment=None
            )
        assert SessionSettings.read(result.state["sdk_settings"]).agent.limits == replacement
        assert current.limits is replacement and len(wires[1].runs) == 1

    asyncio.run(run())


@pytest.mark.parametrize("outcome", ["failure", "cancel"])
def test_predicate_failure_or_cancel_is_pre_request_and_session_stays_usable(wires, outcome):
    async def run():
        entered, release = asyncio.Event(), asyncio.Event()

        async def predicate(_snapshot):
            entered.set()
            await release.wait()
            raise ValueError("Predicate failed")

        async with Agent(model="fixture", limits=RunLimits()).session() as session:
            await session.run("Original")
            before = session.snapshot()
            work = asyncio.create_task(session.compact(predicate=predicate))
            await entered.wait()
            if outcome == "failure":
                release.set()
                with pytest.raises(ValueError, match="Predicate failed"):
                    await work
            else:
                work.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await work
            assert session.snapshot() == before and not wires[0].closed
            assert wires[0].runs == [{"text": "Original"}]
            await session.run("Continue")
            assert len(wires[0].runs) == 2

    asyncio.run(asyncio.wait_for(run(), 5))


class AdmissionGate(InMemorySessionStorage):
    def __init__(self):
        super().__init__()
        self.armed = False
        self.fail = False
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    @asynccontextmanager
    async def lock(self, key):
        if self.armed:
            self.entered.set()
            await self.release.wait()
            if self.fail:
                raise OSError("Admission failed")
        async with super().lock(key) as record:
            yield record


def test_cancel_before_storage_admission_never_submits_compaction(wires):
    async def run():
        store = AdmissionGate()
        async with Agent(model="fixture", limits=RunLimits()).session(storage=store) as session:
            await session.run("Original")
            before = session.snapshot()
            store.armed = True
            work = asyncio.create_task(session.compact())
            await store.entered.wait()
            work.cancel()
            settled = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(settled.set_result, None)
            await settled
            store.armed = False
            store.release.set()
            with pytest.raises(asyncio.CancelledError):
                await work
            assert wires[0].runs == [{"text": "Original"}]
            assert session.snapshot() == before and not wires[0].closed
            await session.run("Continue")
            assert len(wires[0].runs) == 2

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("route", ["raw", "stored"])
def test_cancel_after_compaction_dispatch_preserves_checkpoint_without_retry(wires, route):
    async def run():
        store = InMemorySessionStorage() if route == "stored" else None
        agent = Agent(model="fixture", limits=RunLimits())
        async with agent.session(storage=store) as session:
            await session.run("Original")
            before = session.snapshot()
            wire = wires[0]
            wire.hold_compaction = True
            work = asyncio.create_task(session.compact())
            await wire.compacting.wait()
            work.cancel()
            with pytest.raises(asyncio.CancelledError):
                await work
            assert wire.runs == [{"text": "Original"}, {"compact": True}]
            assert wire.closed and session.snapshot() == before
            with pytest.raises(EngineError, match="closed"):
                await session.compact()
            assert len(wire.runs) == 2
        if route == "stored":
            async with Session.resume(session.id, storage=store, environment=None) as restored:
                assert restored.snapshot() == before
                await restored.run("Continue")
        else:
            continued = await agent.run("Continue", state=before)
            assert "uncommitted" not in continued.state.to_json()
        assert len(wires[1].runs) == 1

    asyncio.run(asyncio.wait_for(run(), 5))


def test_storage_admission_failure_does_not_dispatch_or_retry(wires):
    async def run():
        store = AdmissionGate()
        async with Agent(model="fixture", limits=RunLimits()).session(storage=store) as session:
            await session.run("Original")
            before = session.snapshot()
            store.armed = store.fail = True
            work = asyncio.create_task(session.compact())
            await store.entered.wait()
            store.release.set()
            with pytest.raises(OSError, match="Admission failed"):
                await work
            assert wires[0].runs == [{"text": "Original"}]
            assert session.snapshot() == before and wires[0].closed
            store.armed = False
            async with store.lock(session.id) as record:
                assert record.state == before

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("route", ["agent", "agent_stream", "session", "session_stream"])
@pytest.mark.parametrize("approve", [False, True])
def test_after_turn_decision_controls_public_routes(wires, route, approve):
    seen = []

    def decide(state):
        seen.append(deepcopy(state))
        state["items"].clear()
        return approve

    async def run():
        app = Agent(model="fixture", should_trigger_compaction=decide)
        if route == "agent":
            return await app.run("Original")
        if route == "agent_stream":
            return [event async for event in app.stream("Original")][-1]
        async with app.session() as session:
            if route == "session":
                result = await session.run("Original")
            else:
                result = [event async for event in session.stream("Original")][-1]
            assert result.state == session.snapshot()
            return result

    result = asyncio.run(run())
    assert result.final_output == "Answer"
    assert len(seen) == 1 and seen[0]["items"]
    assert wires[0].runs == (
        [{"text": "Original"}, {"compact": True}] if approve else [{"text": "Original"}]
    )
    assert any(isinstance(item, ContextCompactionItem) for item in result.items) is approve
    assert result.state["sdk_settings"]["needs_compaction_decision"]
    assert result.state["sdk_settings"]["agent"]["should_trigger_compaction"] is None
    opened = next(message["params"] for message in wires[0].messages if message["method"] == "open")
    assert opened["limits"]["auto_compact"] is False


def test_after_turn_callback_cannot_enable_an_independent_native_trigger():
    with pytest.raises(ValueError, match="Disable native"):
        Agent(
            model="fixture",
            limits=RunLimits(auto_compact=True),
            should_trigger_compaction=lambda _: False,
        )
    assert (
        _prepare_session(Agent(model="fixture"), None, None)[0]["limits"]["auto_compact"] is False
    )


def test_deprecated_engine_rejects_a_post_turn_callback_before_dispatch(wires):
    async def run():
        app = Agent(model="fixture", should_trigger_compaction=lambda _: True)
        async with Engine() as engine:
            with pytest.raises(RunError, match="Agent.run or agent.session") as error:
                await engine.run(app, "Original", environment=None)
            assert error.value.code == "unsupported_compaction"
            assert not wires[0].runs

    asyncio.run(run())


@pytest.mark.parametrize(
    "options", [{"limits": RunLimits()}, {"should_trigger_compaction": lambda _: False}]
)
def test_model_steps_reject_native_compaction_controls_before_sampling(options):
    from openai_agents.experimental.model_steps import use_model_steps

    async def sample(_request):
        pytest.fail("A model step sampled after dropping native compaction controls")

    async def run():
        with use_model_steps(sample):
            with pytest.raises(RunError, match="native session compaction") as error:
                await Agent(model="fixture", **options).run("Original")
            assert error.value.code == "unsupported_compaction"

    asyncio.run(run())


def test_after_turn_binding_is_live_and_required_in_fresh_workers(wires):
    async def run():
        store = InMemorySessionStorage()
        seen = []
        app = Agent(model="fixture", should_trigger_compaction=lambda _: False)
        async with app.session(storage=store) as session:
            original = await session.run("Original")
            session_id = session.id
        state = ConversationState.from_json(original.state.to_json())
        with pytest.raises(RunError, match="should_trigger_compaction"):
            await Agent(model="fixture").run("Must not dispatch", state=state)
        with pytest.raises(RunError, match="should_trigger_compaction"):
            async with Session.resume(session_id, storage=store, environment=None):
                pytest.fail("A stored callback requirement was lost")

        def rebound(snapshot):
            seen.append(snapshot)
            return False

        rebound_app = Agent(model="fixture", should_trigger_compaction=rebound)
        restored = await rebound_app.run("New worker", state=state)
        assert len(seen) == 1 and len(restored.state["items"]) == 2
        async with rebound_app.session(
            storage=store, session_id=session_id, environment=None
        ) as session:
            await session.run("Stored worker")
        assert len(seen) == 2
        assert sum(len(wire.runs) for wire in wires) == 3

    asyncio.run(run())


def test_manual_force_bypasses_bound_decision_and_only_the_manual_predicate(wires):
    calls = []

    def veto(_state):
        calls.append("bound")
        return False

    def manual(_state):
        calls.append("manual")
        return False

    async def run():
        async with Agent(model="fixture", should_trigger_compaction=veto).session() as session:
            await session.run("Original")
            assert await session.compact(predicate=manual) is None
            result = await session.compact(predicate=manual, force=True)
            assert result and isinstance(result.items[0], ContextCompactionItem)
            with pytest.raises(RunError, match="checkpoint"):
                await session.compact(expected=ConversationState(), force=True)
        assert calls == ["bound", "bound"]
        assert wires[0].runs == [{"text": "Original"}, {"compact": True}]

    asyncio.run(run())


@pytest.mark.parametrize("invalid", [False, True])
def test_after_turn_decision_failure_is_typed_and_preserves_committed_turn(wires, invalid):
    def fail(_state):
        if invalid:
            return "not a boolean"
        raise ValueError("private decision value")

    async def run():
        async with Agent(model="fixture", should_trigger_compaction=fail).session() as session:
            for text in ("Original", "Next"):
                with pytest.raises(RunError) as error:
                    await session.run(text)
                assert error.value.code == "compaction_decision_failed"
                assert error.value.state == session.snapshot()
                assert "private" not in str(error.value)
                assert error.value.__context__ is None and error.value.__cause__ is None
            assert len(session.snapshot()["items"]) == 2
            assert not wires[0].closed and len(wires[0].runs) == 2

    asyncio.run(run())


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.usefixtures("completed_compaction_evidence")
def test_after_turn_commit_retains_ownership_and_preserves_user_checkpoint(wires, fail):
    async def run():
        store = CommitGate()
        snapshots = []

        def decide(state):
            snapshots.append(state)
            store.armed, store.fail = True, fail
            return True

        async with Agent(model="fixture", should_trigger_compaction=decide).session(
            storage=store
        ) as session:
            task = asyncio.create_task(session.run("Original"))
            await store.entered.wait()
            assert not task.done() and session.snapshot() == snapshots[0]
            with pytest.raises(EngineError, match="active turn"):
                await session.run("Overlap")
            store.release.set()
            if fail:
                with pytest.raises(OSError, match="Store failed") as raised:
                    await task
                error = raised.value.__cause__
                assert isinstance(error, RunError) and error.state == snapshots[0]
                assert [r.response_id for r in error.usage.responses] == [
                    "resp-user",
                    "resp-compact",
                ]
                assert session.snapshot() == snapshots[0] and wires[0].closed
            else:
                result = await task
                assert result.state == session.snapshot() != snapshots[0]
            store.armed = False
            async with store.lock(session.id) as record:
                assert record.state == session.snapshot()
            assert wires[0].runs == [{"text": "Original"}, {"compact": True}]

    asyncio.run(asyncio.wait_for(run(), 5))


def test_after_turn_cancelled_decision_cannot_authorize_late_compaction(wires):
    async def run():
        entered = asyncio.Event()

        async def decide(_state):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return True

        async with Agent(model="fixture", should_trigger_compaction=decide).session() as session:
            task = asyncio.create_task(session.run("Original"))
            await entered.wait()
            with pytest.raises(EngineError, match="active turn"):
                await session.compact(force=True)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
            assert session.snapshot()["items"] and not wires[0].closed
            assert wires[0].runs == [{"text": "Original"}]

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("failure", ["error", "refusal", "missing_completion", "cancel"])
def test_after_turn_compaction_failure_or_cancellation_never_retries(wires, failure):
    async def run():
        snapshots = []

        def decide(state):
            snapshots.append(state)
            wire = wires[0]
            wire.failure = failure
            wire.completed = failure != "missing_completion"
            wire.hold_compaction = failure == "cancel"
            return True

        async with Agent(model="fixture", should_trigger_compaction=decide).session() as session:
            task = asyncio.create_task(session.run("Original"))
            if failure == "cancel":
                await wires[0].compacting.wait()
                task.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                with pytest.raises(RunError) as error:
                    await task
                assert error.value.code == (
                    "cyber_policy" if failure == "refusal" else "compaction_failed"
                )
                assert error.value.state == snapshots[0]
            assert session.snapshot() == snapshots[0]
            assert wires[0].closed and wires[0].runs == [{"text": "Original"}, {"compact": True}]

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("failure", ["error", "refusal", "interrupt"])
@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_after_turn_compaction_failure_preserves_completed_user_evidence(
    monkeypatch, failure, stream
):
    # Inject completed native receipts and responses through the existing transport boundary.
    # The real Python lifecycle owns projection, aggregation and checkpoint commits.
    counts = {
        "input_tokens": 10,
        "cached_input_tokens": 0,
        "cache_write_input_tokens": 0,
        "output_tokens": 5,
        "reasoning_output_tokens": 0,
        "total_tokens": 15,
    }
    receipts = [
        {
            "type": "function_call",
            "id": "tool-item",
            "call_id": "tool-call",
            "name": "charge",
            "arguments": '{"amount":1}',
        },
        {
            "type": "function_call_output",
            "id": "tool-output",
            "call_id": "tool-call",
            "output": "confirmed-receipt",
        },
    ]

    class EvidenceWire(Wire):
        def notify(self, method, params):
            super().notify(method, params)
            if method == "turn/started":
                compact = len(self.runs) == 2
                if compact:
                    self.compaction_turn_id = params["turn_id"]
                else:
                    self.user_turn_id = params["turn_id"]
                    for receipt in receipts:
                        self.notify("item/completed", {"item": deepcopy(receipt)})
                self.notify(
                    "response/completed",
                    {
                        "response_id": "resp-compact" if compact else "resp-user",
                        "token_usage": {key: value * 2 for key, value in counts.items()}
                        if compact
                        else counts,
                    },
                )

        def reply(self, key, result):
            if isinstance(result, dict) and "final_output" in result:
                compact = len(self.runs) == 2
                if not compact:
                    self.state["items"].extend(deepcopy(receipts))
                    result["state"] = deepcopy(self.state)
                result["thread_usage"] = {
                    key: value * (3 if compact else 1) for key, value in counts.items()
                }
            super().reply(key, result)

    wire = EvidenceWire()

    async def enter(engine):
        engine._native = wire
        return engine

    monkeypatch.setattr(Engine, "__aenter__", enter)

    async def run():
        checkpoints = []

        def decide(state):
            checkpoints.append(state)
            wire.failure = failure
            wire.hold_compaction = failure == "interrupt"
            return True

        storage = InMemorySessionStorage()

        @function_tool
        def charge(amount: int) -> str:
            assert amount == 1
            return "confirmed-receipt"

        app = Agent(model="fixture", tools=[charge], should_trigger_compaction=decide)
        async with app.session(storage=storage) as session:

            async def consume():
                with pytest.raises(RunError) as caught:
                    if stream:
                        async for _ in session.stream("Charge once"):
                            pass
                    else:
                        await session.run("Charge once")
                return caught.value

            task = asyncio.create_task(consume())
            interrupted = None
            if failure == "interrupt":
                await wire.compacting.wait()
                with pytest.raises(RunError) as interrupted:
                    await session.interrupt()
            error = await task
            if interrupted is not None:
                assert interrupted.value is error
            assert (
                error.code
                == {
                    "error": "compaction_failed",
                    "refusal": "cyber_policy",
                    "interrupt": "turn_aborted",
                }[failure]
            )
            assert [item.id for item in error.new_items[:2]] == ["tool-item", "tool-output"]
            assert error.new_items[1].call_id == "tool-call"
            assert error.new_items[1].output == "confirmed-receipt"
            assert [response.response_id for response in error.usage.responses] == [
                "resp-user",
                "resp-compact",
            ]
            assert error.usage.turn.total_tokens == 45
            assert error.usage.thread.total_tokens == (45 if failure == "refusal" else 15)
            assert error.usage.model_context_window == 1000
            assert error.turn_id == wire.compaction_turn_id
            assert error.details["completed_turn_id"] == wire.user_turn_id != error.turn_id
            if failure == "refusal":
                assert error.details["response_id"] is None
                assert isinstance(error.new_items[2], ContextCompactionItem)
            else:
                assert len(error.new_items) == 2
            assert error.state == checkpoints[0] == session.snapshot()
            assert error.state["items"][-2:] == receipts
            async with storage.lock(session.id) as record:
                assert record.state == error.state
            assert wire.closed and wire.runs == [{"text": "Charge once"}, {"compact": True}]

    asyncio.run(asyncio.wait_for(run(), 5))


def test_callback_cannot_change_during_opening_checkpoint_commit(wires):
    async def run():
        decisions = []

        def veto(_state):
            decisions.append("veto")
            return False

        store = CommitGate()
        store.armed = True
        app = Agent(model="fixture", should_trigger_compaction=veto)
        work = asyncio.create_task(app.run("Original", storage=store))
        try:
            await store.entered.wait()
            app.should_trigger_compaction = lambda _: True
        finally:
            store.release.set()
        result = await work
        assert decisions == ["veto"]
        assert wires[0].runs == [{"text": "Original"}]
        assert result.state["sdk_settings"]["needs_compaction_decision"]
        assert (await app.run("New session")).state["items"][0]["type"] == "compaction"

    asyncio.run(asyncio.wait_for(run(), 5))


def test_after_turn_callback_binding_is_fixed_for_the_open_session(wires):
    calls = []

    def original(_state):
        calls.append("original")
        return False

    def replacement(_state):
        calls.append("replacement")
        return True

    async def run():
        app = Agent(model="fixture", should_trigger_compaction=original)
        async with app.session() as session:
            app.should_trigger_compaction = replacement
            await session.run("Original")
            await session.run("Next")
        with pytest.raises(EngineError, match="closed"):
            await session.compact(force=True)
        assert calls == ["original", "original"]
        assert wires[0].runs == [{"text": "Original"}, {"text": "Next"}]

    asyncio.run(run())


@pytest.mark.parametrize("fail", [False, True])
@pytest.mark.usefixtures("completed_compaction_evidence")
def test_after_turn_cancellation_during_compaction_commit_settles_storage(wires, fail):
    async def run():
        store = CommitGate()
        before = []

        def decide(state):
            before.append(state)
            store.armed, store.fail = True, fail
            return True

        async with Agent(model="fixture", should_trigger_compaction=decide).session(
            storage=store
        ) as session:
            task = asyncio.create_task(session.run("Original"))
            await store.entered.wait()
            task.cancel()
            settled = asyncio.get_running_loop().create_future()
            asyncio.get_running_loop().call_soon(settled.set_result, None)
            await settled
            assert not task.done()
            store.release.set()
            with pytest.raises(asyncio.CancelledError) as raised:
                await task
            if fail:
                assert isinstance(raised.value.__cause__, OSError)
                error = raised.value.__cause__.__cause__
                assert isinstance(error, RunError) and error.state == before[0]
                assert [r.response_id for r in error.usage.responses] == [
                    "resp-user",
                    "resp-compact",
                ]
            assert (session.snapshot() == before[0]) is fail
            store.armed = False
            async with store.lock(session.id) as record:
                assert record.state == session.snapshot()
            assert wires[0].runs == [{"text": "Original"}, {"compact": True}]

    asyncio.run(asyncio.wait_for(run(), 5))


def test_after_turn_storage_revalidation_blocks_a_stale_approval(wires):
    async def run():
        store = InMemorySessionStorage()
        entered, release = asyncio.Event(), asyncio.Event()

        async def decide(_state):
            entered.set()
            await release.wait()
            return True

        async with Agent(model="fixture", should_trigger_compaction=decide).session(
            storage=store
        ) as session:
            task = asyncio.create_task(session.run("Original"))
            await entered.wait()
            other = Agent(model="fixture", should_trigger_compaction=lambda _: False)
            newer = await other.run(
                "Other worker", storage=store, session_id=session.id, environment=None
            )
            release.set()
            with pytest.raises(RunError) as error:
                await task
            assert error.value.code == "session_changed"
            assert wires[0].runs == [{"text": "Original"}]
            async with store.lock(session.id) as record:
                assert record.state == newer.state

    asyncio.run(asyncio.wait_for(run(), 5))


def test_after_turn_close_cancels_the_authorizing_callback(wires):
    async def run():
        entered = asyncio.Event()
        settled = asyncio.Event()

        async def decide(_state):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                return True
            finally:
                settled.set()

        session = Agent(model="fixture", should_trigger_compaction=decide).session()
        async with session:
            task = asyncio.create_task(session.run("Original"))
            await entered.wait()
            await session.close()
            assert settled.is_set()
            with pytest.raises(RunError) as error:
                await task
            assert error.value.code == "turn_aborted"
            assert error.value.state == session.snapshot()
            assert wires[0].closed and wires[0].runs == [{"text": "Original"}]

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.fixture
def completed_compaction_evidence(wires, monkeypatch):
    # Supply observed response usage at the transport boundary, including invalid completion.
    original = Wire.notify

    def notify(wire, method, params):
        original(wire, method, params)
        if method == "turn/started":
            compact = wire.runs[-1].get("compact") is True
            counts = {
                "input_tokens": 10 if compact else 2,
                "cached_input_tokens": 0,
                "cache_write_input_tokens": 0,
                "output_tokens": 5 if compact else 1,
                "reasoning_output_tokens": 0,
                "total_tokens": 15 if compact else 3,
            }
            original(
                wire,
                "response/completed",
                {"response_id": "resp-compact" if compact else "resp-user", "token_usage": counts},
            )

    monkeypatch.setattr(Wire, "notify", notify)
    return wires


@pytest.mark.parametrize("automatic", [False, True])
@pytest.mark.parametrize(
    "failure", ["missing_completion", "discard", "transform", "exit", "cancel"]
)
def test_completed_compaction_failure_keeps_observed_evidence(
    completed_compaction_evidence, failure, automatic
):
    wires = completed_compaction_evidence
    original = (
        asyncio.CancelledError("Cancelled store") if failure == "cancel" else OSError("Save failed")
    )
    previous = ValueError("Original cause")
    original.__cause__ = previous

    class Store(InMemorySessionStorage):
        armed = False

        @asynccontextmanager
        async def lock(self, key):
            async with super().lock(key) as record:
                yield record
                if self.armed:
                    if failure == "discard":
                        record.state = None
                    elif failure in ("exit", "cancel"):
                        raise original

    async def run():
        store = Store()
        checkpoints = []

        def decide(state):
            checkpoints.append(state)
            store.armed = True
            wires[0].completed = failure != "missing_completion"
            return True

        async def transform(state):
            if store.armed and failure == "transform":
                raise original
            return state

        storage = (
            store if failure == "discard" else FilteredConversationStore(store, transform=transform)
        )
        app = Agent(model="fixture", should_trigger_compaction=decide if automatic else None)
        async with app.session(storage=storage) as session:
            if not automatic:
                await session.run("Original")
                decide(session.snapshot())
            expected = RunError if failure in ("discard", "missing_completion") else type(original)
            with pytest.raises(expected) as raised:
                if automatic:
                    await session.run("Original")
                else:
                    await session.compact()
            error = raised.value
            if expected is not RunError:
                assert error is original
                error = error.__cause__
                assert isinstance(error, RunError) and error.__cause__ is previous
            assert error.code == "compaction_failed"
            assert error.state == checkpoints[0] == session.snapshot()
            assert error.state.session_id == session.id
            runs = [message for message in wires[0].messages if message["method"] == "run"]
            assert error.turn_id == str(runs[1]["id"])
            if automatic:
                assert error.details["completed_turn_id"] == str(runs[0]["id"])
            else:
                assert "completed_turn_id" not in error.details
            assert [response.response_id for response in error.usage.responses] == (
                ["resp-user", "resp-compact"] if automatic else ["resp-compact"]
            )
            assert error.usage.turn.total_tokens == (18 if automatic else 15)
            assert sum(isinstance(item, ContextCompactionItem) for item in error.new_items) == (
                0 if failure == "missing_completion" else 1
            )
            assert len(wires[0].runs) == 2 and wires[0].closed
            with pytest.raises(EngineError, match="closed"):
                await session.compact()
            store.armed = False
            async with storage.lock(session.id) as record:
                assert record.state == checkpoints[0]

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("route", ["raw", "stored", "stored_without_agent"])
def test_legacy_omitted_limits_resume_off_without_rewriting_settings(wires, route):
    async def run():
        store = InMemorySessionStorage()
        current = Agent(model="fixture")
        async with current.session(storage=store) as original:
            first = await original.run("Original")
        recorded = deepcopy(first.state["sdk_settings"])
        assert recorded["version"] == 1 and recorded["agent"]["limits"] is None
        if route == "raw":
            result = await current.run("Continue", state=first.state)
        elif route == "stored":
            result = await current.run(
                "Continue", storage=store, session_id=original.id, environment=None
            )
        else:
            async with Session.resume(original.id, storage=store, environment=None) as resumed:
                result = await resumed.run("Continue")
        opened = next(m["params"] for m in wires[1].messages if m["method"] == "open")
        assert opened["limits"]["auto_compact"] is False
        assert result.state["sdk_settings"] == recorded == first.state["sdk_settings"]
        assert current.limits is None
        assert wires[1].runs == [{"text": "Continue"}]

    asyncio.run(run())


@pytest.mark.parametrize("route", ["raw", "stored"])
@pytest.mark.parametrize(
    "fault",
    [
        "missing_provider",
        "missing_decision",
        "integer_provider",
        "string_decision",
        "null_provider",
        "missing_limits",
        "null_limits",
        "missing_auto",
        "missing_optional",
        "foreign_budget",
        "mixed_budget",
        "string_auto",
        "integer_auto",
        "invalid_threshold",
    ],
)
def test_incomplete_or_foreign_compaction_settings_reject_before_open(wires, route, fault):
    async def run():
        store = InMemorySessionStorage()
        provider = ModelProvider(base_url="http://127.0.0.1:1/v1", api_key="synthetic-key")
        app = Agent(model="fixture", limits=RunLimits(), should_trigger_compaction=lambda _: False)
        async with app.session(storage=store, provider=provider, environment=None) as original:
            first = await original.run("Original")
        state = ConversationState.from_json(first.state.to_json())
        saved = state["sdk_settings"]
        assert saved["version"] == state["version"] == 4
        if fault == "missing_provider":
            del saved["needs_provider"]
        elif fault == "missing_decision":
            del saved["needs_compaction_decision"]
        elif fault == "integer_provider":
            saved["needs_provider"] = 1
        elif fault == "string_decision":
            saved["needs_compaction_decision"] = "false"
        elif fault == "null_provider":
            saved["needs_provider"] = None
        elif fault == "missing_limits":
            del saved["agent"]["limits"]
        elif fault == "null_limits":
            saved["agent"]["limits"] = None
        elif fault == "missing_auto":
            del saved["agent"]["limits"]["auto_compact"]
        elif fault == "missing_optional":
            del saved["agent"]["limits"]["compact_prompt"]
        elif fault == "foreign_budget":
            saved["agent"]["limits"] = {"max_steps": 3}
        elif fault == "mixed_budget":
            saved["agent"]["limits"]["max_steps"] = 3
        elif fault == "string_auto":
            saved["agent"]["limits"]["auto_compact"] = "false"
        elif fault == "integer_auto":
            saved["agent"]["limits"]["auto_compact"] = 0
        else:
            saved["agent"]["limits"]["auto_compact_token_limit"] = 100
        before = deepcopy(state)
        if route == "stored":
            async with store.lock(original.id) as record:
                record.state = state
        # Live bindings cannot make an incomplete saved contract valid.
        current = Agent(model="fixture", should_trigger_compaction=lambda _: False)
        with pytest.raises(RunError) as error:
            if route == "raw":
                await current.run("Must not dispatch", state=state, provider=provider)
            else:
                await current.run(
                    "Must not dispatch",
                    storage=store,
                    session_id=original.id,
                    environment=None,
                    provider=provider,
                )
        assert error.value.code == "invalid_state"
        assert state == before
        assert sum(len(wire.runs) for wire in wires) == 1
        assert not any(
            message["method"] == "open" for wire in wires[1:] for message in wire.messages
        )
        if route == "stored":
            async with store.lock(original.id) as record:
                assert record.state == before

    asyncio.run(run())


@pytest.mark.parametrize("route", ["raw", "stored"])
def test_compaction_writer_roundtrip_retains_both_live_requirements(wires, route):
    async def run():
        store = InMemorySessionStorage()
        provider = ModelProvider(base_url="http://127.0.0.1:1/v1", api_key="synthetic-key")
        seen = []

        def decide(state):
            seen.append(state)
            return False

        app = Agent(model="fixture", limits=RunLimits(), should_trigger_compaction=decide)
        async with app.session(storage=store, provider=provider, environment=None) as original:
            first = await original.run("Original")
        state = ConversationState.from_json(first.state.to_json())
        assert state["sdk_settings"]["needs_provider"] is True
        assert state["sdk_settings"]["needs_compaction_decision"] is True
        current = Agent(model="fixture", should_trigger_compaction=decide)
        if route == "raw":
            result = await current.run("Continue", state=state, provider=provider)
        else:
            result = await current.run(
                "Continue",
                storage=store,
                session_id=original.id,
                environment=None,
                provider=provider,
            )
        assert result.state["sdk_settings"] == state["sdk_settings"]
        assert result.state["version"] == 4
        assert len(seen) == 2
        assert wires[1].messages[0]["params"]["state"]["version"] == 1
        assert wires[1].messages[0]["params"]["limits"]["auto_compact"] is False
        assert sum(len(wire.runs) for wire in wires) == 2

    asyncio.run(run())


@pytest.mark.parametrize("route", ["raw", "stored"])
@pytest.mark.parametrize("version", [1, 2, 3])
def test_older_settings_writer_roundtrips_remain_supported(wires, route, version):
    async def run():
        store = InMemorySessionStorage()
        provider = (
            ModelProvider(base_url="http://127.0.0.1:1/v1", api_key="synthetic-key")
            if version == 3
            else None
        )

        @function_tool(input_transform=lambda args: args)
        def record(value: int) -> str:
            return str(value)

        app = Agent(model="fixture", tools=[record] if version == 2 else [])
        async with app.session(storage=store, provider=provider, environment=None) as original:
            first = await original.run("Original")
        state = ConversationState.from_json(first.state.to_json())
        assert state["sdk_settings"]["version"] == version
        assert "needs_provider" not in state["sdk_settings"]
        assert "needs_compaction_decision" not in state["sdk_settings"]
        if route == "raw":
            result = await app.run("Continue", state=state, provider=provider)
        else:
            result = await app.run(
                "Continue",
                storage=store,
                session_id=original.id,
                environment=None,
                provider=provider,
            )
        assert result.state["sdk_settings"]["version"] == version
        assert sum(len(wire.runs) for wire in wires) == 2

    asyncio.run(run())
