"""Python boundary checks; these do not prove native pre-dispatch admission.

The bridge double supplies fixed terminal receipts. Real dispatch and child
inheritance are covered by test_run_limits.py against a matching native build.
"""

import asyncio
import json
from types import SimpleNamespace

import pytest

from openai_agents.codex import Agent, InMemorySessionStorage, RunError, RunLimits
from openai_agents.codex._settings import SessionSettings, settings_for
from openai_agents.codex.engine import Engine
from openai_agents.codex.limits import _active_budget, _Binding, _StepCounter


def _ownership_reply(model, calls=None):
    # Recorded activity replies isolate admission and settlement from native inference.
    reply = {
        "turn_id": f"{model}-turn",
        "events": [
            {"method": "response/completed", "params": {"response_id": model, "token_usage": None}}
        ],
        "thread_usage": None,
        "model_context_window": None,
    }
    if calls is not None:
        return {**reply, "history": {"thread_id": model, "items": []}, "calls": calls}
    return {
        **reply,
        "state": {"thread_id": model, "version": 1, "items": []},
        "final_output": f"{model} receipt",
    }


def test_stepownership_permit_preserves_json_scalar_types():
    from unittest import TestCase
    from unittest.mock import patch

    from openai_agents.codex import FunctionTool
    from openai_agents.experimental.model_steps import run_model_step, use_model_steps

    class WorkerEntered(Exception):
        pass

    entered = []

    async def enter(_self):
        entered.append(True)
        raise WorkerEntered

    async def unused(_arguments):
        return "unused"

    async def execute(request):
        changed = json.loads(json.dumps(request))
        changed["settings"]["tools"][0]["inputSchema"]["properties"]["flag"]["const"] = 1
        with TestCase().assertRaises(RunError) as denied:
            await run_model_step(changed)
        assert denied.exception.code == "unsupported_step"
        assert entered == []
        copied = json.loads(json.dumps(request, sort_keys=True))
        with TestCase().assertRaises(WorkerEntered):
            await run_model_step(copied)
        assert copied["settings"]["tools"][0]["inputSchema"]["properties"]["flag"]["const"] is True
        return _ownership_reply("parent")

    tool = FunctionTool(
        name="unused",
        description="Unused",
        handler=unused,
        parameters={"type": "object", "properties": {"flag": {"const": True}}},
    )

    async def run():
        with patch.object(Engine, "__aenter__", enter), use_model_steps(execute):
            result = await Agent(model="parent", tools=[tool], limits=RunLimits(max_steps=1)).run(
                "Run"
            )
        assert result.usage.steps == 1 and entered == [True]

    asyncio.run(asyncio.wait_for(run(), 5))


def test_stepownership_private_transport_guard_uses_claimed_permit():
    from copy import deepcopy
    from unittest import TestCase
    from unittest.mock import patch

    from openai_agents.experimental.model_steps import _settings, run_model_step, use_model_steps

    class WorkerStarted(Exception):
        pass

    async def run(mode):
        sent = []

        async def enter(engine):
            return engine

        def start(_engine, method, data):
            assert method == "model_step"
            sent.append(deepcopy(data))
            raise WorkerStarted

        async def execute(request):
            original = deepcopy(request)
            with TestCase().assertRaises(WorkerStarted):
                await run_model_step(json.loads(json.dumps(request)))
            assert request == original
            assert "limits" not in request["settings"]
            return _ownership_reply("parent")

        limits = RunLimits(max_steps=1 if mode == "bounded" else None)
        agent = Agent(model="parent", limits=limits)
        with (
            patch.object(Engine, "__aenter__", enter),
            patch.object(Engine, "_start_request", start),
        ):
            if mode == "standalone":
                await execute(
                    {"settings": _settings(agent)[0], "input": {"kind": "start", "text": "Run"}}
                )
            else:
                with use_model_steps(execute):
                    result = await agent.run("Run")
                    assert result.usage.steps == (1 if mode == "bounded" else None)
        assert len(sent) == 1
        assert sent[0]["agent"].get("limits") == ({"max_steps": 1} if mode == "bounded" else None)

    for mode in ("bounded", "uncapped", "standalone"):
        asyncio.run(asyncio.wait_for(run(mode), 5))


def test_stepownership_inherited_admission_expires_on_success_and_cancellation():
    from unittest import TestCase

    from openai_agents.experimental.model_steps import use_model_steps

    async def run(cancelled):
        release = asyncio.Event()
        entered = asyncio.Event()
        requests = []
        delayed = None

        async def child():
            await release.wait()
            return await Agent(model="late-child").run("Late request")

        async def execute(request):
            nonlocal delayed
            requests.append(request)
            if request["settings"]["model"] == "parent":
                delayed = asyncio.create_task(child())
                entered.set()
                if cancelled:
                    await asyncio.Event().wait()
            return _ownership_reply(request["settings"]["model"])

        with use_model_steps(execute):
            parent = asyncio.create_task(
                Agent(model="parent", limits=RunLimits(max_steps=3)).run("Parent request")
            )
            try:
                await entered.wait()
                if cancelled:
                    parent.cancel()
                    with TestCase().assertRaises(asyncio.CancelledError):
                        await parent
                else:
                    result = await parent
                    assert result.final_output == "parent receipt"
                    assert [receipt.response_id for receipt in result.usage.responses] == ["parent"]
                release.set()
                assert delayed is not None
                with TestCase().assertRaises(RunError) as denied:
                    await delayed
                assert denied.exception.code == "step_limit_exceeded"
                assert denied.exception.usage.steps == 1
                assert len(requests) == 1
            finally:
                release.set()
                parent.cancel()
                if delayed is not None:
                    delayed.cancel()
                await asyncio.gather(
                    parent, *([delayed] if delayed is not None else []), return_exceptions=True
                )

    for cancelled in (False, True):
        asyncio.run(asyncio.wait_for(run(cancelled), 5))


def test_stepownership_root_drains_active_children_before_receipt_snapshot():
    from unittest import TestCase

    from openai_agents.experimental.model_steps import use_model_steps

    async def run():
        entered = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()
        requests = []
        child = None

        async def execute(request):
            nonlocal child
            model = request["settings"]["model"]
            requests.append(model)
            if model == "cleanup-child":
                return _ownership_reply(model)
            if model == "parent":
                child = asyncio.create_task(Agent(model="child").run("Child request"))
                await entered.wait()
            else:
                entered.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    cleaning.set()
                    await release.wait()
                    with TestCase().assertRaises(RunError) as denied:
                        await Agent(model="cleanup-child").run("No new allowance")
                    assert denied.exception.code == "step_limit_exceeded"
            return _ownership_reply(model)

        with use_model_steps(execute):
            parent = asyncio.create_task(
                Agent(model="parent", limits=RunLimits(max_steps=3)).run("Parent request")
            )
            cleanup_started = asyncio.create_task(cleaning.wait())
            try:
                done, _ = await asyncio.wait(
                    {parent, cleanup_started}, return_when=asyncio.FIRST_COMPLETED
                )
                assert cleanup_started in done
                assert not parent.done()
                release.set()
                result = await parent
                assert child is not None and child.done()
                assert (await child).final_output == "child receipt"
                assert [receipt.response_id for receipt in result.usage.responses] == [
                    "parent",
                    "child",
                ]
                assert result.usage.steps == 2
                assert requests == ["parent", "child"]
            finally:
                release.set()
                parent.cancel()
                cleanup_started.cancel()
                if child is not None:
                    child.cancel()
                await asyncio.gather(
                    parent,
                    cleanup_started,
                    *([child] if child is not None else []),
                    return_exceptions=True,
                )

    asyncio.run(asyncio.wait_for(run(), 5))


def test_stepownership_all_stopped_siblings_keep_their_own_receipts():
    from unittest import TestCase

    from openai_agents.codex import FunctionTool
    from openai_agents.experimental.model_steps import use_model_steps

    async def run():
        arrived = set()
        ready = asyncio.Event()
        pending_started = asyncio.Event()
        pending_closed = asyncio.Event()
        effects = []
        requests = []

        async def record(arguments):
            name = arguments["owner"]
            effects.append(name)
            arrived.add(name)
            if len(arrived) == 2:
                ready.set()
            await ready.wait()
            await pending_started.wait()
            return f"{name} completed effect"

        async def consult(arguments):
            name = arguments["owner"]
            tool = FunctionTool(name="record", description="Record", parameters={}, handler=record)
            await Agent(model=name, tools=[tool]).run("Child request")
            raise AssertionError("Each child must stop before its next request")

        async def pending(_arguments):
            pending_started.set()
            try:
                await asyncio.Event().wait()
            finally:
                pending_closed.set()

        async def execute(request):
            name = request["settings"]["model"]
            requests.append(name)
            assert request["input"]["kind"] == "start"
            if name == "parent":
                calls = [
                    {"name": "consult", "call_id": f"call-{child}", "arguments": {"owner": child}}
                    for child in ("left", "right")
                ]
                calls.append({"name": "pending", "call_id": "call-pending", "arguments": {}})
            else:
                calls = [
                    {"name": "record", "call_id": f"effect-{name}", "arguments": {"owner": name}}
                ]
            return _ownership_reply(name, calls)

        tools = [
            FunctionTool(name="consult", description="Consult", parameters={}, handler=consult),
            FunctionTool(name="pending", description="Pending", parameters={}, handler=pending),
        ]
        with use_model_steps(execute), TestCase().assertRaises(RunError) as caught:
            await Agent(model="parent", tools=tools, limits=RunLimits(max_steps=3)).run("Consult")
        error = caught.exception
        assert error.code == "step_limit_exceeded" and error.turn_id == "parent-turn"
        assert error.usage.steps == 3
        assert {receipt.response_id for receipt in error.usage.responses} == {
            "parent",
            "left",
            "right",
        }
        assert error.details["model_step"]["input"]["outputs"] == []
        stopped = error.details["model_step_stops"]
        assert [entry["call_id"] for entry in stopped] == ["call-left", "call-right"]
        assert any(entry["error"] is error.__cause__ for entry in stopped)
        for name, entry in zip(("left", "right"), stopped, strict=True):
            child = entry["error"]
            assert isinstance(child, RunError) and child.code == "step_limit_exceeded"
            assert child.turn_id == f"{name}-turn"
            assert [receipt.response_id for receipt in child.usage.responses] == [name]
            assert child.details["model_step"]["input"] == {
                "kind": "resume",
                "turn_id": f"{name}-turn",
                "outputs": [{"call_id": f"effect-{name}", "output": f"{name} completed effect"}],
            }
        assert sorted(effects) == ["left", "right"]
        assert requests == ["parent", "left", "right"]
        assert pending_closed.is_set()

    asyncio.run(asyncio.wait_for(run(), 5))


@pytest.mark.parametrize("mode", ["bounded", "uncapped", "standalone"])
def test_stepownership_real_http_retry_guard(tmp_path, monkeypatch, mode):
    from openai_agents.codex import testing
    from openai_agents.experimental.model_steps import _settings, run_model_step, use_model_steps

    # A real 503 followed by a success distinguishes HTTP retries from execute calls.
    factory = testing._handler
    posts = []

    def handler(model):
        class RetryHandler(factory(model)):
            def do_POST(self):
                posts.append(self.path)
                if len(posts) == 1:
                    self.rfile.read(int(self.headers.get("Content-Length", "0")))
                    self.respond(503, "application/json", b'{"error":{"message":"retry probe"}}')
                    return
                super().do_POST()

        return RetryHandler

    monkeypatch.setattr(testing, "_handler", handler)
    limits = RunLimits(max_steps=1 if mode == "bounded" else None)
    agent = Agent(model="fixture", limits=limits)
    with testing.mock_responses(tmp_path) as model:
        model.reply("Success after retry")

        async def run():
            if mode == "standalone":
                request = {
                    "settings": _settings(agent)[0],
                    "input": {"kind": "start", "text": "Run"},
                }
                reply = await run_model_step(request)
                assert reply["final_output"] == "Success after retry"
            else:
                with use_model_steps(run_model_step):
                    if mode == "bounded":
                        with pytest.raises(RunError):
                            await agent.run("Run")
                    else:
                        result = await agent.run("Run")
                        assert result.final_output == "Success after retry"
                        assert result.usage.steps is None

        asyncio.run(asyncio.wait_for(run(), 30))
        assert len(posts) == (1 if mode == "bounded" else 2)
        if mode == "bounded":
            # The second response is a trap and must remain unused after the failed POST.
            assert len(model._replies) == 1
            model._replies.pop()


@pytest.mark.parametrize("maximum", [-1, True, 1.5, "3", 2**64])
def test_invalid_limits(maximum):
    with pytest.raises(ValueError):
        RunLimits(max_steps=maximum)


@pytest.mark.parametrize("maximum", [0, 3, 10, None])
def test_limit_values(maximum):
    assert RunLimits(max_steps=maximum).max_steps == maximum
    assert RunLimits().max_steps == 10


@pytest.mark.parametrize("maximum", [3, None])
def test_settings_round_trip_and_prevent_limit_changes(maximum):
    agent = Agent(model="synthetic", limits=RunLimits(max_steps=maximum))
    saved = settings_for(agent, None)
    assert saved["version"] == 4
    restored = SessionSettings.read(saved)
    assert restored.bind(None).limits == agent.limits
    with pytest.raises(RunError, match="matching limits"):
        restored.bind(Agent(model="synthetic", limits=RunLimits(max_steps=2)))


@pytest.mark.parametrize(
    "configured,expected",
    [(None, 10), (RunLimits(max_steps=3), 3), (RunLimits(max_steps=None), None)],
)
def test_open_forwards_the_effective_limit(monkeypatch, configured, expected):
    calls = []

    async def request(_self, method, params):
        calls.append((method, params))
        return {"thread_id": "thread"}

    monkeypatch.setattr(Engine, "_request", request)
    engine = Engine()
    asyncio.run(engine._open_session(Agent(model="synthetic", limits=configured), None, None))
    params = calls[0][1]
    assert params.get("limits") == ({"max_steps": expected} if expected is not None else None)
    if configured is None:
        assert engine._settings is None
    else:
        assert engine._settings["agent"]["limits"] == {"max_steps": expected}


def test_explicit_default_limit_survives_rebinding_and_protects_the_provider(monkeypatch):
    from openai_agents.codex import ModelProvider

    opens = []

    async def request(_self, method, params):
        assert method == "open"
        opens.append(params)
        return {"thread_id": "thread"}

    monkeypatch.setattr(Engine, "_request", request)

    async def run():
        original = Agent(model="synthetic", limits=RunLimits())
        saved = settings_for(original, None, provider_required=True)
        state = {"version": 4, "thread_id": "thread", "items": [], "sdk_settings": saved}
        matching = Agent(model="synthetic")
        with pytest.raises(RunError, match="Supply provider="):
            await Engine()._open_session(matching, None, state)
        provider = ModelProvider(base_url="http://127.0.0.1:1/v1", api_key="test-only")
        engine = Engine()
        await engine._open_session(matching, None, state, provider=provider)
        assert engine._settings == saved
        for field in ("needs_provider", "limits"):
            invalid = settings_for(original, None, provider_required=True)
            del (invalid if field == "needs_provider" else invalid["agent"])[field]
            with pytest.raises(RunError, match="Incomplete limit bindings"):
                await Engine()._open_session(matching, None, {**state, "sdk_settings": invalid})

    asyncio.run(run())
    assert len(opens) == 1


def test_nested_agent_inherits_and_cannot_weaken_the_limit(monkeypatch):
    calls = []

    async def request(_self, _method, params):
        calls.append(params)
        return {"thread_id": "thread"}

    monkeypatch.setattr(Engine, "_request", request)

    async def run():
        token = _active_budget.set(_Binding(RunLimits(max_steps=3), SimpleNamespace(steps=2)))
        try:
            engine = Engine()
            await engine._open_session(Agent(model="synthetic"), None, None)
            assert calls[0]["limits"] == {"max_steps": 3}
            with pytest.raises(RunError, match="parent limits"):
                await Engine()._open_session(
                    Agent(model="synthetic", limits=RunLimits(max_steps=None)), None, None
                )
        finally:
            _active_budget.reset(token)

    asyncio.run(run())
    assert len(calls) == 1


@pytest.mark.parametrize(
    "configured,expected",
    [(None, 10), (RunLimits(max_steps=1), 1), (RunLimits(max_steps=None), None)],
    ids=["default-ten", "finite-one", "uncapped"],
)
def test_guardian_open_and_persisted_reopen_keep_both_review_and_limits(
    monkeypatch, configured, expected
):
    calls = []

    async def request(_self, method, params):
        calls.append((method, params))
        return {"thread_id": "thread"}

    monkeypatch.setattr(Engine, "_request", request)

    async def run():
        agent = Agent(model="synthetic", guardian=True, limits=configured)
        engine = Engine()
        await engine._open_session(agent, None, None, save_settings=True)
        assert engine._settings["agent"]["guardian"] is True
        if configured is None:
            assert "limits" not in engine._settings["agent"]
        else:
            assert engine._settings["agent"]["limits"] == {"max_steps": expected}
        saved = {
            "thread_id": "thread",
            "version": 1 if configured is None else 4,
            "items": [],
            "sdk_settings": engine._settings,
        }
        await Engine()._open_session(agent, None, saved)

    asyncio.run(run())
    assert len(calls) == 2
    for method, params in calls:
        assert method == "open"
        assert params["guardian"] is True
        assert params["approval_policy"] == "on-request"
        assert params.get("limits") == ({"max_steps": expected} if expected is not None else None)


class ReceiptBudget(_StepCounter):
    """Use the real counter in Python boundary checks, without native dispatch."""


class ReceiptBridge:
    def __init__(self, outcome, missing_usage):
        self.outcome = outcome
        self.missing_usage = missing_usage
        self.replies = asyncio.Queue()
        self.budget = None
        self.requests = []

    def bind_budget(self, budget):
        self.budget = budget

    @staticmethod
    def state():
        return {"thread_id": "thread", "version": 1, "items": []}

    def send(self, data):
        request = json.loads(data)
        self.requests.append(request)
        method = request.get("method")
        if method == "open":
            result = {"thread_id": "thread"}
        elif method == "prepare":
            result = self.state()
        elif method == "close":
            result = None
        elif method == "run":
            if self.budget is not None:
                assert self.budget.reserve()
                assert self.budget.reserve()
            self.replies.put_nowait({"method": "turn/started", "params": {"turn_id": "turn"}})
            for index in range(2):
                usage = (
                    None
                    if self.missing_usage and index == 1
                    else {
                        "input_tokens": 1,
                        "cached_input_tokens": 0,
                        "cache_write_input_tokens": 0,
                        "output_tokens": 1,
                        "reasoning_output_tokens": 0,
                        "total_tokens": 2,
                    }
                )
                self.replies.put_nowait(
                    {
                        "method": "response/completed",
                        "params": {"response_id": f"response_{index}", "token_usage": usage},
                    }
                )
            result = {
                "turn_id": "turn",
                "state": self.state(),
                "thread_usage": None,
                "model_context_window": None,
            }
            if self.outcome == "step_limit_exceeded":
                result["failure"] = {"code": self.outcome, "message": "Model step limit exceeded"}
            elif self.outcome == "success":
                result["final_output"] = "Receipt confirmed"
            else:
                result["refusal"] = {
                    "code": self.outcome,
                    "message": "Synthetic refusal",
                    "response_id": "refused",
                }
        else:
            raise AssertionError(method)
        self.replies.put_nowait({"id": request["id"], "result": result})

    async def receive(self):
        return json.dumps(await self.replies.get())

    async def close(self):
        pass


@pytest.mark.parametrize("outcome", ["step_limit_exceeded", "cyber_policy"])
@pytest.mark.parametrize("missing_usage", [False, True])
def test_public_stream_failure_preserves_receipts_and_commits_state(
    monkeypatch, outcome, missing_usage
):
    import openai_agents.codex.engine as module

    bridge = ReceiptBridge(outcome, missing_usage)

    async def enter(self):
        self._native = bridge
        return self

    monkeypatch.setattr(Engine, "__aenter__", enter)
    monkeypatch.setattr(module, "_native", lambda: SimpleNamespace(Budget=ReceiptBudget))

    async def run():
        storage = InMemorySessionStorage()
        async with Agent(model="synthetic", limits=RunLimits(max_steps=2)).session(
            storage=storage, environment=None
        ) as session:
            # Repeated failed streams must leave the live session usable.
            for _ in range(2):
                with pytest.raises(RunError) as failure:
                    async with session.stream("Next user turn") as events:
                        await events.get_final_result()
                error = failure.value
                assert error.code == outcome
                assert error.usage.steps == 2
                assert len(error.usage.responses) == 2
                assert (
                    error.usage.turn is None
                    if missing_usage
                    else error.usage.turn.total_tokens == 4
                )
                assert error.state == session.snapshot()
                assert error.state["version"] == 4
                assert error.state.session_id == session.id
                async with storage.lock(session.id) as saved:
                    assert saved.state == error.state

    asyncio.run(run())


def test_specialist_limit_keeps_its_checkpoint_instead_of_becoming_a_tool_error():
    from openai_agents.codex import ConversationState, function_tool
    from openai_agents.codex.engine import _call_function

    stopped = RunError("Model step limit exceeded", code="step_limit_exceeded")
    stopped.state = ConversationState(thread_id="specialist", version=4, items=[])

    @function_tool
    async def specialist() -> str:
        raise stopped

    async def run():
        token = _active_budget.set(_Binding(RunLimits(max_steps=3), SimpleNamespace(steps=3)))
        try:
            with pytest.raises(RunError) as failure:
                await _call_function(specialist, {}, "call")
            assert failure.value is stopped
            assert failure.value.state.thread_id == "specialist"
        finally:
            _active_budget.reset(token)

    asyncio.run(run())


def test_callback_serialization_limits_each_thread_without_ordering_independent_threads():
    # Controlled suspension distinguishes a queued callback from overlapping
    # execution. The other thread verifies the cap while the first is blocked.
    from openai_agents.codex import FunctionTool
    from openai_agents.codex.engine import _Callbacks, _TurnControl

    async def run():
        first_entered = asyncio.Event()
        release = asyncio.Event()
        all_replied = asyncio.Event()
        active = {"root": 0, "child": 0}
        peak = {"root": 0, "child": 0}
        effects = []
        replies = []

        class Sink:
            def send(self, message):
                replies.append(json.loads(message))
                if sum("result" in reply for reply in replies) == 3:
                    all_replied.set()

        async def handle(arguments):
            group = arguments["group"]
            active[group] += 1
            peak[group] = max(peak[group], active[group])
            try:
                if group == "root":
                    first_entered.set()
                    await release.wait()
                else:
                    await first_entered.wait()
                    assert active["root"] == 1
                    release.set()
                effects.append(arguments["index"])
                return str(arguments["index"])
            finally:
                active[group] -= 1

        control = _TurnControl()
        control.bind(Sink(), 1)
        callbacks = _Callbacks(
            {
                "record": FunctionTool(
                    name="record", description="Record", parameters={}, handler=handle
                )
            },
            None,
        )
        try:
            # Callback arrival order deliberately differs from model call IDs.
            for index, group in [(4, "root"), (3, "root"), (2, "child")]:
                control.dispatch(
                    callbacks,
                    {
                        "id": f"callback_{index}",
                        "params": {
                            "kind": "function_tool",
                            "thread_id": group,
                            "turn_id": "turn",
                            "call_id": f"call_{index}",
                            "details": {
                                "tool": "record",
                                "arguments": {"index": index, "group": group},
                            },
                        },
                    },
                )
            await asyncio.wait_for(all_replied.wait(), 2)
            assert control.failure is None
            assert peak == {"root": 1, "child": 1}
            assert active == {"root": 0, "child": 0}
            assert sorted(effects) == [2, 3, 4]
            assert {
                reply["id"]: reply["result"]["contentItems"][0]["text"] for reply in replies
            } == {f"callback_{index}": str(index) for index in (2, 3, 4)}
        finally:
            release.set()
            await control.finish()

    asyncio.run(run())


def test_model_step_adapter_cannot_override_a_finite_parent_allowance():
    from openai_agents.experimental.model_steps import use_model_steps

    async def execute(_request):
        pytest.fail("A child must not override the shared bound")

    async def run():
        token = _active_budget.set(_Binding(RunLimits(max_steps=3), ReceiptBudget(3)))
        try:
            with use_model_steps(execute), pytest.raises(RunError) as failure:
                await Agent(model="changed-model", limits=RunLimits(max_steps=None)).run("Continue")
            assert failure.value.code == "invalid_input"
        finally:
            _active_budget.reset(token)

    asyncio.run(run())


def test_direct_model_step_worker_rejects_bounded_parent_before_startup(monkeypatch):
    from openai_agents.experimental.model_steps import _settings, run_model_step

    async def enter(_self):
        pytest.fail("The worker must fail closed before native startup")

    monkeypatch.setattr(Engine, "__aenter__", enter)

    async def run():
        token = _active_budget.set(_Binding(RunLimits(max_steps=3), ReceiptBudget(3)))
        try:
            settings, _ = _settings(Agent(model="changed-model", limits=RunLimits(max_steps=None)))
            with pytest.raises(RunError) as failure:
                await run_model_step(
                    {
                        "settings": settings,
                        "input": {"kind": "start", "text": "Continue"},
                    }
                )
            assert failure.value.code == "unsupported_step"
        finally:
            _active_budget.reset(token)

    asyncio.run(run())


def test_uncapped_binding_is_inherited_without_creating_a_native_counter(monkeypatch):
    import openai_agents.codex.engine as module

    bridge = ReceiptBridge("success", False)

    async def enter(self):
        self._native = bridge
        return self

    def native():
        pytest.fail("Uncapped execution must not create a native budget")

    monkeypatch.setattr(Engine, "__aenter__", enter)
    monkeypatch.setattr(module, "_native", native)

    async def run():
        binding = _Binding(RunLimits(max_steps=None), None)
        token = _active_budget.set(binding)
        try:
            result = await Agent(model="different-model").run("Consult", environment=None)
            assert result.final_output == "Receipt confirmed"
            assert result.usage.steps is None
            assert len(binding.responses) == 2
            opened = next(request for request in bridge.requests if request["method"] == "open")
            assert "limits" not in opened["params"]
            assert bridge.budget is None
        finally:
            _active_budget.reset(token)

    asyncio.run(run())


def test_preopened_session_cannot_substitute_a_different_parent_allowance():
    from openai_agents.codex.engine import _Callbacks

    async def run():
        engine = Engine()
        engine._limits = RunLimits(max_steps=2)
        token = _active_budget.set(_Binding(RunLimits(max_steps=3), ReceiptBudget(3)))
        try:
            events = engine._stream_turn("Consult", _Callbacks({}, None))
            with pytest.raises(RunError) as failure:
                await anext(events)
            assert failure.value.code == "invalid_input"
            await events.aclose()
        finally:
            _active_budget.reset(token)

    asyncio.run(run())


def test_explicitly_uncapped_model_step_adapter_remains_available():
    from openai_agents.experimental.model_steps import use_model_steps

    requests = []

    class Scheduled(Exception):
        pass

    async def execute(request):
        requests.append(request)
        raise Scheduled

    async def run():
        token = _active_budget.set(_Binding(RunLimits(max_steps=None), None))
        try:
            with use_model_steps(execute), pytest.raises(Scheduled):
                await Agent(model="different-model").run("Consult")
        finally:
            _active_budget.reset(token)

    asyncio.run(run())
    assert len(requests) == 1
    assert requests[0]["settings"]["model"] == "different-model"
    assert requests[0]["input"] == {"kind": "start", "text": "Consult"}


@pytest.mark.parametrize(
    "configured,expected",
    [(None, 10), (RunLimits(max_steps=3), 3), (RunLimits(max_steps=None), 11)],
)
def test_model_step_loop_admits_before_each_execute_and_preserves_wire_requests(
    configured, expected
):
    from copy import deepcopy

    from openai_agents.codex import FunctionTool
    from openai_agents.experimental.model_steps import use_model_steps

    calls = []
    effects = []

    async def record(arguments):
        effects.append(arguments["index"])
        return f"Receipt {arguments['index']}"

    async def execute(request):
        calls.append(deepcopy(request))
        index = len(calls)
        reply = {
            "turn_id": "turn",
            "events": [
                {
                    "method": "response/completed",
                    "params": {
                        "response_id": f"response_{index}",
                        "token_usage": None,
                    },
                }
            ],
            "model_context_window": None,
            "thread_usage": None,
        }
        if index == 11:
            return {
                **reply,
                "state": {"thread_id": "thread", "version": 1, "items": []},
                "final_output": "Done",
            }
        return {
            **reply,
            "history": {"thread_id": "thread", "items": []},
            "calls": [
                {
                    "name": "record",
                    "call_id": f"call_{index}",
                    "arguments": {"index": index},
                }
            ],
        }

    async def run():
        tool = FunctionTool(name="record", description="Record", parameters={}, handler=record)
        agent = Agent(model="fixture", tools=[tool], limits=configured)
        with use_model_steps(execute):
            if configured is not None and configured.max_steps is None:
                result = await agent.run("Record")
                assert result.usage.steps is None
            else:
                with pytest.raises(RunError) as failure:
                    await agent.run("Record")
                assert failure.value.code == "step_limit_exceeded"
                assert failure.value.usage.steps == expected
                pending = failure.value.details["model_step"]
                assert pending["input"]["kind"] == "resume"
                assert pending["input"]["outputs"] == [
                    {"call_id": f"call_{expected}", "output": f"Receipt {expected}"}
                ]
                assert len(failure.value.usage.responses) == expected

    asyncio.run(run())
    assert len(calls) == expected
    assert effects == list(range(1, min(expected, 10) + 1))
    assert set(calls[0]) == {"settings", "input"}
    assert set(calls[0]["settings"]) == {
        "model",
        "instructions",
        "instructions_mode",
        "effort",
        "summary",
        "tools",
    }
    assert all(set(call) == {"settings", "input", "history"} for call in calls[1:])


def test_nested_model_step_loop_spends_the_same_counter_before_execute():
    from openai_agents.codex import FunctionTool
    from openai_agents.experimental.model_steps import use_model_steps

    calls = []

    async def execute(request):
        model = request["settings"]["model"]
        calls.append(model)
        reply = {"turn_id": model, "events": [], "thread_usage": None, "model_context_window": None}
        if model == "child":
            return {
                **reply,
                "final_output": "Child receipt",
                "state": {"thread_id": "child", "version": 1, "items": []},
            }
        return {
            **reply,
            "history": {"thread_id": "parent", "items": []},
            "calls": [{"name": "consult", "call_id": "consult", "arguments": {}}],
        }

    async def consult(_arguments):
        result = await Agent(model="child").run("Consult")
        assert result.usage.steps == 2
        return result.final_output

    async def run():
        tool = FunctionTool(name="consult", description="Consult", parameters={}, handler=consult)
        with use_model_steps(execute), pytest.raises(RunError) as failure:
            await Agent(model="parent", tools=[tool], limits=RunLimits(max_steps=2)).run("Research")
        assert failure.value.code == "step_limit_exceeded"
        assert failure.value.details["model_step"]["input"]["outputs"] == [
            {"call_id": "consult", "output": "Child receipt"}
        ]

    asyncio.run(run())
    assert calls == ["parent", "child"]


def test_shared_step_counter_reserves_atomically_across_threads():
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    counter = _StepCounter(10)
    for _ in range(9):
        assert counter.reserve()
    ready = Barrier(2)

    def reserve():
        ready.wait()
        return counter.reserve()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(reserve)
        second = pool.submit(reserve)
        assert sum([first.result(), second.result()]) == 1
    assert counter.steps == 10
    assert not counter.reserve()


def test_recorded_execute_result_cannot_leave_worker_permission_in_a_late_task(monkeypatch):
    from openai_agents.experimental.model_steps import run_model_step, use_model_steps

    async def enter(_self):
        pytest.fail("An expired execute permit must not start the native worker")

    monkeypatch.setattr(Engine, "__aenter__", enter)

    async def run():
        release = asyncio.Event()
        late = None

        async def execute(request):
            nonlocal late

            async def worker():
                await release.wait()
                with pytest.raises(RunError) as denied:
                    await run_model_step(request)
                assert denied.value.code == "unsupported_step"

            late = asyncio.create_task(worker())
            return {
                "turn_id": "turn",
                "events": [],
                "thread_usage": None,
                "model_context_window": None,
                "final_output": "Recorded receipt",
                "state": {"thread_id": "thread", "version": 1, "items": []},
            }

        try:
            with use_model_steps(execute):
                result = await Agent(model="fixture", limits=RunLimits(max_steps=1)).run("Replay")
            assert result.usage.steps == 1
        finally:
            release.set()
            if late is not None:
                await late

    asyncio.run(run())


@pytest.mark.parametrize("limits", [None, RunLimits()])
def test_worker_context_materialization_preserves_configured_bindings(monkeypatch, limits):
    from openai_agents.codex import ConversationState
    from openai_agents.experimental import _step_context

    bridge = ReceiptBridge("success", False)

    async def enter(self):
        self._native = bridge
        return self

    async def expand(_engine, _params):
        # Native digest/context validation has its existing embedded regressions.
        # This seam checks only when SDK metadata is attached to the expanded state.
        return bridge.state()

    monkeypatch.setattr(Engine, "__aenter__", enter)
    monkeypatch.setattr(_step_context, "expand_context", expand)

    async def run():
        state = ConversationState(thread_id="thread", version=0, items=[], _step_context={})
        async with Agent(model="fixture", limits=limits).session(
            state=state, environment=None
        ) as session:
            if limits is None:
                assert session.snapshot()["version"] == 1
                assert "sdk_settings" not in session.snapshot()
            else:
                assert session.snapshot()["version"] == 4
                assert session.snapshot()["sdk_settings"]["agent"]["limits"] == {"max_steps": 10}
            result = await session.run("New user turn")
            if limits is None:
                assert result.state["version"] == 1
                assert "sdk_settings" not in result.state
            else:
                assert result.state["version"] == 4
                assert result.state["sdk_settings"]["agent"]["limits"] == {"max_steps": 10}
            assert result.usage.steps == 2

    asyncio.run(run())


def _policy_snapshot_agent():
    from openai_agents.codex import FunctionTool

    return Agent(
        model="synthetic",
        limits=RunLimits(max_steps=3),
        tools=[
            FunctionTool(
                name="protected",
                description="Synthetic policy fixture",
                parameters={"type": "object", "properties": {}},
                handler=lambda _: "receipt",
                input_transform=lambda args: args,
                output_transform=lambda text: text,
                needs_approval=True,
                policy_timeout=5,
            )
        ],
        approval_handler=lambda _: True,
    )


@pytest.mark.parametrize("route", ["raw", "stored"])
@pytest.mark.parametrize("prepared", [True, False], ids=["before-first-turn", "after-turn"])
@pytest.mark.parametrize(
    "damage",
    [
        "missing-provider-marker",
        "nonboolean-provider-marker",
        "missing-policy-marker",
        "nonboolean-policy-marker",
        "false-policy-marker",
        "missing-map",
        "cleared-map",
        "cleared-map-and-marker",
        "empty-list",
        "truncated-list",
        "truncated-approval",
        "approval-only-list",
        "unknown-policy",
    ],
)
def test_v4_policy_metadata_fails_closed_without_changing_input(
    monkeypatch, route, prepared, damage
):
    from copy import deepcopy

    import openai_agents.codex.engine as module
    from openai_agents.codex import ConversationState, ModelProvider

    bridge = ReceiptBridge("success", False)

    async def enter(self):
        self._native = bridge
        return self

    monkeypatch.setattr(Engine, "__aenter__", enter)
    monkeypatch.setattr(module, "_native", lambda: SimpleNamespace(Budget=ReceiptBudget))

    async def run():
        agent = _policy_snapshot_agent()
        provider = ModelProvider(base_url="https://example.invalid/v1", api_key="synthetic")
        async with agent.session(
            storage=InMemorySessionStorage(), environment=None, provider=provider
        ) as session:
            if not prepared:
                await session.run("Synthetic turn")
            state = ConversationState.from_json(session.snapshot().to_json())
        metadata = state["sdk_settings"]
        if damage.startswith("missing-"):
            key = {
                "missing-provider-marker": "needs_provider",
                "missing-policy-marker": "needs_tool_policies",
                "missing-map": "tool_policies",
            }[damage]
            del metadata[key]
        elif damage == "nonboolean-provider-marker":
            metadata["needs_provider"] = 1
        elif damage == "nonboolean-policy-marker":
            metadata["needs_tool_policies"] = "true"
        elif damage == "false-policy-marker":
            metadata["needs_tool_policies"] = False
        elif damage == "cleared-map":
            metadata["tool_policies"] = {}
        elif damage == "cleared-map-and-marker":
            metadata["tool_policies"] = {}
            metadata["needs_tool_policies"] = False
        elif damage == "empty-list":
            metadata["tool_policies"]["protected"] = []
        elif damage == "truncated-list":
            metadata["tool_policies"]["protected"].remove("policy_timeout")
        elif damage == "truncated-approval":
            metadata["tool_policies"]["protected"].remove("needs_approval")
        elif damage == "approval-only-list":
            metadata["tool_policies"]["protected"] = ["needs_approval"]
        else:
            metadata["tool_policies"]["protected"] = ["unknown"]
        original = deepcopy(state)
        storage = InMemorySessionStorage()
        if route == "stored":
            async with storage.lock("copy") as record:
                record.state = state
            options = {"storage": storage, "session_id": "copy"}
        else:
            options = {"state": state}
        before = len(bridge.requests)
        with pytest.raises(RunError) as error:
            async with agent.session(environment=None, provider=provider, **options):
                pytest.fail("Malformed policy metadata must fail before session entry")
        assert error.value.code == "invalid_state"
        assert len(bridge.requests) == before
        assert state == original
        if route == "stored":
            async with storage.lock("copy") as record:
                assert record.state == original

    asyncio.run(run())


@pytest.mark.parametrize("route", ["raw", "stored"])
@pytest.mark.parametrize("weaker", ["provider", "input_transform", "output_transform", "approval"])
def test_v4_multiple_controls_require_and_preserve_live_bindings(monkeypatch, route, weaker):
    from copy import deepcopy
    from dataclasses import replace

    from openai_agents.codex import ConversationState, ModelProvider

    bridge = ReceiptBridge("success", False)

    async def enter(self):
        self._native = bridge
        return self

    monkeypatch.setattr(Engine, "__aenter__", enter)

    async def run():
        agent = _policy_snapshot_agent()
        provider = ModelProvider(base_url="https://example.invalid/v1", api_key="synthetic")
        async with agent.session(
            storage=InMemorySessionStorage(), environment=None, provider=provider
        ) as session:
            state = ConversationState.from_json(session.snapshot().to_json())
        original = deepcopy(state)
        storage = InMemorySessionStorage()
        if route == "stored":
            async with storage.lock("copy") as record:
                record.state = state
            options = {"storage": storage, "session_id": "copy"}
        else:
            options = {"state": state}
        if weaker in ("input_transform", "output_transform"):
            weak_agent = replace(agent, tools=[replace(agent.tools[0], **{weaker: None})])
        elif weaker == "approval":
            weak_agent = replace(agent, tools=[replace(agent.tools[0], needs_approval=False)])
        else:
            weak_agent = agent
        before = len(bridge.requests)
        with pytest.raises(RunError) as error:
            async with weak_agent.session(
                environment=None, provider=None if weaker == "provider" else provider, **options
            ):
                pytest.fail("A weaker binding must fail before session entry")
        assert error.value.code == "session_bindings_required"
        assert len(bridge.requests) == before
        async with agent.session(environment=None, provider=provider, **options) as resumed:
            bound = resumed._callbacks.functions["protected"]
            assert bound.handler is agent.tools[0].handler
            assert bound.input_transform is agent.tools[0].input_transform
            assert bound.output_transform is agent.tools[0].output_transform
            assert resumed._callbacks.approve is agent.approval_handler
            assert resumed.snapshot()["sdk_settings"]["needs_provider"] is True
            assert resumed.snapshot()["sdk_settings"]["needs_tool_policies"] is True
        assert state == original

    asyncio.run(run())


@pytest.mark.parametrize("version", [1, 2, 3])
def test_policy_markers_are_v4_only_and_legacy_reads_keep_defaults(version):
    from dataclasses import replace

    agent = _policy_snapshot_agent()
    if version == 1:
        agent = replace(agent, tools=[], limits=None)
    else:
        agent = replace(agent, limits=None)
    saved = settings_for(agent, None, provider_required=version == 3)
    assert saved["version"] == version
    assert "needs_provider" not in saved
    assert "needs_tool_policies" not in saved
    assert "limits" not in saved["agent"]
    restored = SessionSettings.read(saved)
    assert restored.version == version
    assert restored.bind(agent) is agent


def _deferred_checkpoint_bridge(monkeypatch):
    from copy import deepcopy

    from openai_agents.codex import ConversationState
    from openai_agents.experimental._step_context import defer_context

    # Supply the native context receipt only; use the real Python defer/expand paths.
    prefix = [
        {"type": "session_meta", "payload": {"cwd": "/synthetic", "context_window": 128}},
        {"type": "event_msg", "payload": {"type": "task_started"}},
        {
            "type": "world_state",
            "payload": {
                "state": {
                    "environments": {"current_date": "2026-12-06"},
                    "permissions": {"instructions": "Synthetic permissions"},
                }
            },
        },
        {"type": "turn_context", "payload": {}},
    ]
    state = ConversationState(
        thread_id="thread",
        codex_revision="synthetic",
        version=1,
        items=[*deepcopy(prefix), {"type": "response_item", "payload": {"type": "message"}}],
    )
    defer_context(state)
    bridge = ReceiptBridge("success", False)
    send = bridge.send

    def context_send(data):
        request = json.loads(data)
        if request["method"] == "model_step":
            bridge.requests.append(request)
            assert request["params"]["input"]["kind"] == "context"
            native_agent = request["params"]["agent"]
            assert native_agent["approval_policy"] == "never"
            assert native_agent["subagents"] is False
            assert native_agent.get("state") is None
            assert not native_agent.get("workspace") and not native_agent.get("sandbox")
            assert not native_agent["web_search"]
            assert not native_agent["hooks"] and not native_agent["guardian"]
            bridge.replies.put_nowait(
                {
                    "id": request["id"],
                    "result": {"revision": "synthetic", "items": deepcopy(prefix)},
                }
            )
        else:
            send(data)

    bridge.send = context_send

    async def enter(self):
        self._native = bridge
        return self

    monkeypatch.setattr(Engine, "__aenter__", enter)

    return state, bridge


@pytest.mark.parametrize("limits", [None, RunLimits(max_steps=3)])
@pytest.mark.parametrize("controls", ["provider", "policy", "both"])
def test_worker_expansion_preserves_bindings_on_second_raw_reopen(monkeypatch, limits, controls):
    from copy import deepcopy
    from dataclasses import replace

    from openai_agents.codex import ConversationState, ModelProvider

    state, bridge = _deferred_checkpoint_bridge(monkeypatch)
    original = deepcopy(state)

    async def run():
        provider = ModelProvider(base_url="https://example.invalid/v1", api_key="synthetic")
        agent = (
            replace(_policy_snapshot_agent(), limits=limits, approval_policy="never")
            if controls != "provider"
            else Agent(model="synthetic", limits=limits, approval_policy="never")
        )
        configured_provider = provider if controls != "policy" else None
        async with agent.session(
            state=state, environment=None, provider=configured_provider
        ) as session:
            copied = ConversationState.from_json(session.snapshot().to_json())
        assert state == original
        metadata = copied["sdk_settings"]
        assert copied["version"] == (4 if limits is not None else 2 if controls == "policy" else 3)
        assert metadata == settings_for(
            agent, None, provider_required=configured_provider is not None
        )
        before = len(bridge.requests)
        with pytest.raises(RunError) as missing:
            weak = (
                agent
                if configured_provider is not None
                else Agent(model="synthetic", limits=limits, approval_policy="never")
            )
            async with weak.session(state=copied, environment=None):
                pytest.fail("Worker expansion must retain required live bindings")
        assert missing.value.code == "session_bindings_required"
        assert len(bridge.requests) == before
        if controls == "both":
            with pytest.raises(RunError) as missing_policy:
                async with Agent(model="synthetic", limits=limits, approval_policy="never").session(
                    state=copied, environment=None, provider=provider
                ):
                    pytest.fail("Provider rebinding must not erase tool policy requirements")
            assert missing_policy.value.code == "session_bindings_required"
            assert len(bridge.requests) == before
        async with agent.session(
            state=copied, environment=None, provider=configured_provider
        ) as resumed:
            assert resumed.snapshot()["sdk_settings"] == metadata

    asyncio.run(run())
    assert not any(request["method"] == "run" for request in bridge.requests)


@pytest.mark.parametrize("route", ["raw", "stored"])
@pytest.mark.parametrize(
    "damage",
    [
        "missing-limits",
        "null-limits",
        "empty-limits",
        "boolean",
        "string",
        "float",
        "negative",
        "overflow",
        "version-string",
    ],
)
def test_saved_limit_shape_is_checked_before_conversion(monkeypatch, route, damage):
    from copy import deepcopy

    from openai_agents.codex import ConversationState, Session

    bridge = ReceiptBridge("success", False)

    async def enter(self):
        self._native = bridge
        return self

    monkeypatch.setattr(Engine, "__aenter__", enter)

    async def run():
        agent = Agent(model="synthetic", limits=RunLimits(max_steps=0))
        saved = settings_for(agent, None)
        if damage == "missing-limits":
            del saved["agent"]["limits"]
        elif damage == "null-limits":
            saved["agent"]["limits"] = None
        elif damage == "empty-limits":
            saved["agent"]["limits"] = {}
        elif damage == "version-string":
            saved["version"] = "4"
        else:
            saved["agent"]["limits"]["max_steps"] = {
                "boolean": True,
                "string": "0",
                "float": 0.0,
                "negative": -1,
                "overflow": 2**64,
            }[damage]
        state = ConversationState(version=4, thread_id="thread", items=[], sdk_settings=saved)
        original = deepcopy(state)
        storage = InMemorySessionStorage()
        async with storage.lock("saved") as record:
            record.state = state
        with pytest.raises(RunError) as invalid:
            target = (
                Session.resume("saved", storage=storage, environment=None)
                if route == "stored"
                else agent.session(state=state, environment=None)
            )
            async with target:
                pytest.fail("Malformed saved limits must not open a model session")
        assert invalid.value.code == "invalid_state"
        assert not bridge.requests
        assert state == original
        async with storage.lock("saved") as record:
            assert record.state == original

    asyncio.run(run())


@pytest.mark.parametrize("route", ["raw", "stored"])
@pytest.mark.parametrize("version", [1, 2, 3])
@pytest.mark.parametrize("limit", [None, {"max_steps": None}])
def test_older_settings_cannot_inject_limits(monkeypatch, route, version, limit):
    from dataclasses import replace

    from openai_agents.codex import ConversationState, ModelProvider, Session

    bridge = ReceiptBridge("success", False)

    async def enter(self):
        self._native = bridge
        return self

    monkeypatch.setattr(Engine, "__aenter__", enter)

    async def run():
        agent = Agent(model="synthetic") if version == 1 else _policy_snapshot_agent()
        agent = replace(agent, limits=None)
        saved = settings_for(agent, None, provider_required=version == 3)
        saved["agent"]["limits"] = limit
        state = ConversationState(version=version, thread_id="thread", items=[], sdk_settings=saved)
        storage = InMemorySessionStorage()
        async with storage.lock("saved") as record:
            record.state = state
        provider = ModelProvider(base_url="https://example.invalid/v1", api_key="synthetic")
        with pytest.raises(RunError) as invalid:
            target = (
                Session.resume("saved", storage=storage, environment=None, provider=provider)
                if route == "stored"
                else agent.session(state=state, environment=None, provider=provider)
            )
            async with target:
                pytest.fail("Older settings must not supply step limits")
        assert invalid.value.code == "invalid_state"
        assert not bridge.requests

    asyncio.run(run())


@pytest.mark.parametrize("route", ["raw", "stored"])
def test_child_reopen_resolves_parent_limit_before_binding(monkeypatch, route):
    import openai_agents.codex.engine as module

    bridge = ReceiptBridge("success", False)

    async def enter(self):
        self._native = bridge
        return self

    monkeypatch.setattr(Engine, "__aenter__", enter)
    monkeypatch.setattr(module, "_native", lambda: SimpleNamespace(Budget=ReceiptBudget))

    async def run():
        counter = ReceiptBudget(3)
        assert counter.reserve()
        binding = _Binding(RunLimits(max_steps=3), counter)
        token = _active_budget.set(binding)
        try:
            storage = InMemorySessionStorage()
            child = Agent(model="synthetic")
            async with child.session(storage=storage, environment=None) as first:
                session_id = first.id
                state = first.snapshot()
            assert state["sdk_settings"]["agent"]["limits"] == {"max_steps": 3}
            options = (
                {"storage": storage, "session_id": session_id}
                if route == "stored"
                else {"state": state}
            )
            before = len(bridge.requests)
            for conflict in (RunLimits(max_steps=2), RunLimits(max_steps=None)):
                with pytest.raises(RunError) as invalid:
                    async with Agent(model="synthetic", limits=conflict).session(
                        environment=None, **options
                    ):
                        pytest.fail("An explicit conflicting child limit must be rejected")
                assert invalid.value.code == "invalid_input"
            assert len(bridge.requests) == before
            async with child.session(environment=None, **options) as reopened:
                assert reopened.snapshot()["sdk_settings"]["agent"]["limits"] == {"max_steps": 3}
                result = await reopened.run("Child work")
                assert result.usage.steps == 3
                assert bridge.budget is counter
                assert _active_budget.get() is binding
            assert counter.steps == 3
        finally:
            _active_budget.reset(token)

    asyncio.run(run())
    opens = [request["params"] for request in bridge.requests if request["method"] == "open"]
    assert len(opens) == 2
    assert all(request["limits"] == {"max_steps": 3} for request in opens)


@pytest.mark.parametrize("route", ["raw", "stored"])
@pytest.mark.parametrize("maximum", [0, 3, None])
def test_valid_saved_limits_reopen_without_defaulting(monkeypatch, route, maximum):
    from openai_agents.codex import ConversationState, Session

    bridge = ReceiptBridge("success", False)

    async def enter(self):
        self._native = bridge
        return self

    monkeypatch.setattr(Engine, "__aenter__", enter)

    async def run():
        agent = Agent(model="synthetic", limits=RunLimits(max_steps=maximum))
        state = ConversationState(
            version=4, thread_id="thread", items=[], sdk_settings=settings_for(agent, None)
        )
        storage = InMemorySessionStorage()
        async with storage.lock("saved") as record:
            record.state = state
        target = (
            Session.resume("saved", storage=storage, environment=None)
            if route == "stored"
            else agent.session(state=state, environment=None)
        )
        async with target as resumed:
            assert resumed.snapshot()["sdk_settings"]["agent"]["limits"] == {"max_steps": maximum}
        opened = next(
            request["params"] for request in bridge.requests if request["method"] == "open"
        )
        assert opened.get("limits") == ({"max_steps": maximum} if maximum is not None else None)
        assert not any(request["method"] == "run" for request in bridge.requests)

    asyncio.run(run())


@pytest.mark.parametrize("source", ["zero", "finite", "inherited"])
def test_worker_export_preserves_limit_before_a_new_turn(monkeypatch, source):
    from copy import deepcopy

    from openai_agents.codex import ConversationState

    state, bridge = _deferred_checkpoint_bridge(monkeypatch)
    original = deepcopy(state)
    maximum = 0 if source == "zero" else 3

    async def run():
        counter = ReceiptBudget(3)
        token = (
            _active_budget.set(_Binding(RunLimits(max_steps=3), counter))
            if source == "inherited"
            else None
        )
        try:
            agent = Agent(
                model="synthetic",
                approval_policy="never",
                limits=None if source == "inherited" else RunLimits(max_steps=maximum),
            )
            async with agent.session(state=state, environment=None) as opened:
                copied = ConversationState.from_json(opened.snapshot().to_json())
        finally:
            if token is not None:
                _active_budget.reset(token)
        assert state == original
        assert counter.steps == 0
        assert copied["version"] == 4
        assert copied["sdk_settings"]["agent"]["limits"] == {"max_steps": maximum}
        before = len(bridge.requests)
        with pytest.raises(RunError) as denied:
            async with Agent(
                model="synthetic", limits=RunLimits(max_steps=None), approval_policy="never"
            ).session(state=copied, environment=None):
                pytest.fail("Exporting a worker checkpoint must not erase its configured limit")
        assert denied.value.code == "session_bindings_required"
        assert len(bridge.requests) == before
        async with Agent(
            model="synthetic", limits=RunLimits(max_steps=maximum), approval_policy="never"
        ).session(state=copied, environment=None) as reopened:
            assert reopened.snapshot()["sdk_settings"] == copied["sdk_settings"]
        assert not any(request["method"] == "run" for request in bridge.requests)

    asyncio.run(run())


@pytest.mark.parametrize("method", ["run", "stream"])
@pytest.mark.parametrize("route", ["state", "store"])
@pytest.mark.parametrize("injected", [False, True])
def test_direct_engine_restore_validates_legacy_limit_metadata(
    monkeypatch, method, route, injected
):
    from copy import deepcopy

    import openai_agents.codex.engine as module
    from openai_agents.codex import ConversationState

    bridge = ReceiptBridge("success", False)

    async def enter(self):
        self._native = bridge
        return self

    monkeypatch.setattr(Engine, "__aenter__", enter)
    monkeypatch.setattr(module, "_native", lambda: SimpleNamespace(Budget=ReceiptBudget))

    async def run():
        agent = Agent(model="synthetic", approval_handler=lambda _: False)
        saved = settings_for(agent, None)
        assert saved["version"] == 1
        if injected:
            saved["agent"]["limits"] = {"max_steps": 0}
        state = ConversationState(version=1, thread_id="thread", items=[], sdk_settings=saved)
        original = deepcopy(state)
        storage = InMemorySessionStorage()
        async with storage.lock("saved") as record:
            record.state = state
        options = (
            {"state": state} if route == "state" else {"store": storage, "conversation_id": "saved"}
        )

        async def restore(engine):
            if method == "run":
                return await engine.run(agent, "Next", environment=None, **options)
            async with engine.stream(agent, "Next", environment=None, **options) as events:
                return await events.get_final_result()

        async with Engine() as engine:
            if injected:
                with pytest.raises(RunError) as invalid:
                    await restore(engine)
                assert invalid.value.code == "invalid_state"
                assert not bridge.requests
                async with storage.lock("saved") as record:
                    assert record.state == original
            else:
                assert (await restore(engine)).final_output == "Receipt confirmed"
                assert sum(request["method"] == "run" for request in bridge.requests) == 1
        assert state == original

    asyncio.run(run())


@pytest.mark.parametrize("route", ["raw", "stored"])
def test_v4_rebinding_preserves_standalone_tool_approval(monkeypatch, route):
    from dataclasses import replace

    from openai_agents.codex import ConversationState, FunctionTool

    bridge = ReceiptBridge("success", False)
    approvals = []
    effects = []
    send = bridge.send
    pending = None

    def exchange(data):
        nonlocal pending
        request = json.loads(data)
        if request.get("method") == "run":
            pending = data
            bridge.replies.put_nowait(
                {
                    "id": "approval-call",
                    "method": "callback/request",
                    "params": {
                        "kind": "function_tool",
                        "thread_id": "thread",
                        "turn_id": "turn",
                        "call_id": "approval-call",
                        "details": {"tool": "protected", "arguments": {}},
                    },
                }
            )
        elif request.get("id") == "approval-call":
            assert request["result"]["success"] is False
            assert pending is not None
            send(pending)
        else:
            send(data)

    bridge.send = exchange

    async def enter(self):
        self._native = bridge
        return self

    monkeypatch.setattr(Engine, "__aenter__", enter)

    async def run():
        async def reject(request):
            approvals.append(request.call_id)
            return False

        def effect(_arguments):
            effects.append("invoked")
            return "receipt"

        tool = FunctionTool(
            name="protected",
            description="Synthetic approval fixture",
            parameters={"type": "object", "properties": {}},
            handler=effect,
            needs_approval=True,
        )
        agent = Agent(
            model="synthetic",
            tools=[tool],
            approval_handler=reject,
            approval_policy="never",
            limits=RunLimits(max_steps=3),
        )
        state = ConversationState(
            version=4, thread_id="thread", items=[], sdk_settings=settings_for(agent, None)
        )
        assert state["sdk_settings"]["tool_policies"] == {}
        assert state["sdk_settings"]["agent"]["tools"][0]["needs_approval"] is True
        storage = InMemorySessionStorage()
        async with storage.lock("saved") as record:
            record.state = state
        options = (
            {"state": state} if route == "raw" else {"storage": storage, "session_id": "saved"}
        )
        weak = replace(agent, tools=[replace(tool, needs_approval=False)])
        with pytest.raises(RunError) as denied:
            async with weak.session(environment=None, **options):
                pytest.fail("Rebinding must not drop a standalone approval requirement")
        assert denied.value.code == "session_bindings_required"
        assert "needs_approval" in str(denied.value)
        assert not bridge.requests
        async with agent.session(environment=None, **options) as resumed:
            assert resumed._callbacks.functions["protected"].needs_approval is True
            assert resumed._callbacks.approve is reject
            assert (
                await resumed.run("Ask for the protected function")
            ).final_output == "Receipt confirmed"
        assert approvals == ["approval-call"]
        assert effects == []

    asyncio.run(run())


def _embedded_runtime_available():
    from importlib.util import find_spec

    return (
        find_spec("openai_agents.codex._native") is not None
        and find_spec("codex_cli_bin") is not None
    )


@pytest.mark.skipif(
    not _embedded_runtime_available(),
    reason="Requires the matching installed native binding and Codex executable",
)
@pytest.mark.parametrize("source", ["zero", "finite", "inherited"])
def test_installed_worker_export_preserves_limit_and_python_approval(mock_model, source):
    from dataclasses import replace

    from openai_agents.codex import ConversationState, FunctionTool
    from openai_agents.experimental.model_steps import run_model_step, use_model_steps

    approvals = []
    effects = []

    async def effect(_arguments):
        effects.append("invoked")
        return "receipt"

    async def reject(request):
        approvals.append(request.call_id)
        return False

    tool = FunctionTool(
        name="protected",
        description="Synthetic approval fixture",
        parameters={"type": "object", "properties": {}},
        handler=effect,
    )
    base = Agent(model="fixture", tools=[tool], approval_policy="never")
    maximum = 0 if source == "zero" else 3
    mock_model.reply("Prepared")
    if maximum:
        mock_model.call("protected", {}, call_id="approval-call")
        mock_model.reply("Reviewed")

    async def run():
        with use_model_steps(run_model_step):
            result = await base.run("Prepare a checkpoint")
        assert result.state["version"] == 0
        assert "_step_context" in result.state
        live = replace(
            base,
            tools=[
                replace(
                    tool,
                    needs_approval=True,
                    input_transform=lambda args: args,
                    output_transform=lambda text: text,
                    policy_timeout=5,
                )
            ],
            approval_handler=reject,
            limits=None if source == "inherited" else RunLimits(max_steps=maximum),
        )
        counter = ReceiptBudget(3)
        token = (
            _active_budget.set(_Binding(RunLimits(max_steps=3), counter))
            if source == "inherited"
            else None
        )
        try:
            async with live.session(state=result.state, environment=None) as materialized:
                copied = ConversationState.from_json(materialized.snapshot().to_json())
        finally:
            if token is not None:
                _active_budget.reset(token)
        assert counter.steps == 0
        assert len(mock_model.requests) == 1
        assert copied["version"] == 4
        assert copied["sdk_settings"]["agent"]["limits"] == {"max_steps": maximum}
        assert copied["sdk_settings"]["tool_policies"]["protected"] == [
            "input_transform",
            "output_transform",
            "policy_timeout",
            "needs_approval",
        ]
        with pytest.raises(RunError) as conflicting:
            async with replace(live, limits=RunLimits(max_steps=None)).session(
                state=copied, environment=None
            ):
                pytest.fail("An expanded worker must retain its saved limit")
        assert conflicting.value.code == "session_bindings_required"
        matching = replace(live, limits=RunLimits(max_steps=maximum))
        with pytest.raises(RunError) as weaker:
            async with replace(matching, tools=[tool]).session(state=copied, environment=None):
                pytest.fail("An expanded worker must retain its Python tool controls")
        assert weaker.value.code == "session_bindings_required"
        async with matching.session(state=copied, environment=None) as reopened:
            if maximum == 0:
                with pytest.raises(RunError) as exhausted:
                    await reopened.run("No decision allowance")
                assert exhausted.value.code == "step_limit_exceeded"
                assert exhausted.value.usage.steps == 0
                assert len(mock_model.requests) == 1
            else:
                completed = await reopened.run("Ask for the protected function")
                assert completed.final_output == "Reviewed"
                assert completed.usage.steps == 2
                assert approvals == ["approval-call"]
                assert len(mock_model.requests) == 3
        assert effects == []

    asyncio.run(run())


def test_embedded_root_drains_python_children_before_return(mock_model):
    from openai_agents.codex import function_tool
    from openai_agents.experimental.model_steps import use_model_steps

    async def run():
        entered = asyncio.Event()
        cleaning = asyncio.Event()
        release = asyncio.Event()
        children = []

        async def execute(_request):
            entered.set()
            try:
                await asyncio.Event().wait()
            except asyncio.CancelledError:
                cleaning.set()
                await release.wait()
            return _ownership_reply("child")

        @function_tool
        async def launch() -> str:
            with use_model_steps(execute):
                children.append(asyncio.create_task(Agent(model="child").run("Child")))
            await entered.wait()
            return "Child started"

        mock_model.call("launch", {})
        mock_model.reply("Parent completed")
        parent = asyncio.create_task(
            Agent(model="fixture", tools=[launch], limits=RunLimits(max_steps=4)).run("Start")
        )
        cleanup_started = asyncio.create_task(cleaning.wait())
        try:
            done, _ = await asyncio.wait(
                {parent, cleanup_started}, return_when=asyncio.FIRST_COMPLETED
            )
            assert cleanup_started in done
            assert not parent.done()
            release.set()
            result = await parent
            assert children[0].done()
            assert (await children[0]).final_output == "child receipt"
            assert result.usage.steps == 3
            assert "child" in [receipt.response_id for receipt in result.usage.responses]
            assert len(mock_model.requests) == 2
        finally:
            release.set()
            parent.cancel()
            cleanup_started.cancel()
            for child in children:
                child.cancel()
            await asyncio.gather(parent, cleanup_started, *children, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 20))
