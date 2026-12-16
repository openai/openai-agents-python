from __future__ import annotations

import asyncio
import json
import sqlite3
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from agents import (
    Agent,
    ModelBehaviorError,
    ModelRetryAdviceRequest,
    RetryPolicyContext,
    RunConfig,
    Runner,
    retry_policies,
)
from agents.extensions.proactive import (
    Assistant,
    CaseSummary,
    Check,
    CheckView,
    Conflict,
    Decision,
    Delivery,
    DeliveryResult,
    Outcome,
    Scope,
    TurnRejected,
    decide,
)
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message, function_call

USER = Scope(tenant="north", user="sam", case="signal")
NOW = datetime(2027, 1, 1, tzinfo=timezone.utc)


def test_proactive_is_opt_in_and_works_without_temporal(tmp_path: Path) -> None:
    # Use a fresh interpreter because test collection has already imported the extension.
    script = """
import sys
sys.modules["temporalio"] = None
import agents
assert "agents.extensions.proactive" not in sys.modules
from agents.extensions import proactive
assert all(hasattr(proactive, name) for name in proactive.__all__)
assert "agents.extensions.proactive.temporal" not in sys.modules
try:
    import agents.extensions.proactive.temporal
except ImportError as exc:
    assert "openai-agents[temporal]" in str(exc)
else:
    raise AssertionError("The Temporal adapter requires its optional dependency")
"""
    subprocess.run([sys.executable, "-B", "-c", script], cwd=tmp_path, check=True, timeout=45)
    assert not list(tmp_path.iterdir())


def test_requires_an_owned_persistent_database(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        Assistant(":memory:")
    database = tmp_path / "unrelated.sqlite"
    with closing(sqlite3.connect(database)) as db:
        db.execute("CREATE TABLE existing (id INTEGER)")
    with pytest.raises(ValueError):
        Assistant(database)
    with closing(sqlite3.connect(database)) as db:
        assert db.execute("SELECT name FROM sqlite_master").fetchall() == [("existing",)]
        assert db.execute("PRAGMA application_id").fetchone() == (0,)


async def test_invalid_identity_and_clock_leave_the_store_empty(tmp_path: Path) -> None:
    path = tmp_path / "state"
    with pytest.raises(ValueError):
        Scope(tenant="   ", user="sam", case="service")
    with pytest.raises(ValueError):
        Assistant(path, lease_seconds=float("nan"))
    assistant = Assistant(path, clock=lambda: NOW.replace(tzinfo=None))
    with pytest.raises(ValueError, match="timezone-aware"):
        await assistant.schedule(
            USER,
            request_id="check",
            when=NOW + timedelta(seconds=1),
            timezone="UTC",
            condition="test",
        )
    assert not await assistant.checks(USER)
    agent = Agent(name="Chat", model=ScriptedModel([]))
    with pytest.raises(ValueError):
        await assistant.run(agent, " ", scope=USER, channel="a", request_id="empty")
    with pytest.raises(ValueError):
        await assistant.run(agent, "hi", scope=USER, channel="a", request_id="a", case_note="")
    assert not await assistant.history(USER, "a")


async def test_invalid_personal_data_stays_out_of_errors_and_model_requests(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state", clock=lambda: NOW)
    with pytest.raises(ValueError) as error:
        await assistant.set_memory(
            USER, "seat", "private-marker" + "x" * 2048, source_id="edit", expected_revision=0
        )
    assert "private-marker" not in str(error.value)
    assert not (await assistant.profile(USER)).notes

    check = await assistant.schedule(
        USER, request_id="check", when=NOW + timedelta(minutes=1), timezone="UTC", condition="Late?"
    )
    view = CheckView(USER, check, await assistant.profile(USER), None, (), 0)
    model = ScriptedModel([[assistant_message('{"action":"notify","message":"Late"}')]])
    with pytest.raises(ValueError, match="UTF-8"):
        await decide(view, facts={"board": ["private-marker\ud800"]}, model=model)
    assert not model.calls


@pytest.mark.parametrize(
    ("edit", "stream"), [("advice", False), ("advice", True), ("all", False), ("any", True)]
)
async def test_retry_callbacks_stop_after_a_selected_preference_is_deleted(
    tmp_path: Path, edit: str, stream: bool
) -> None:
    assistant = Assistant(tmp_path / "state")
    await assistant.set_memory(USER, "pet", "Pip", source_id="initial", expected_revision=0)
    settings = USER.model_copy(update={"case": "settings"})
    seen: list[str] = []

    async def forget() -> None:
        await assistant.set_memory(settings, "pet", None, source_id="forget", expected_revision=1)

    class AdviceModel(ScriptedModel):
        # Scripted advice alone cannot commit an edit inside the synchronous provider callback.
        def get_retry_advice(self, request: ModelRetryAdviceRequest) -> None:
            if edit == "advice":
                with ThreadPoolExecutor(max_workers=1) as worker:
                    worker.submit(asyncio.run, forget()).result(timeout=5)

    def observe(ctx: RetryPolicyContext) -> bool:
        seen.append(str(ctx.error))
        return False

    async def first(ctx: RetryPolicyContext) -> bool:
        await forget()
        # An independent runner inside the callback must still evaluate its own retry policy.
        ordinary = Agent(
            name="Ordinary",
            model=ScriptedModel([RuntimeError("ordinary")]),
            model_settings={"retry": {"max_retries": 1, "policy": retry_policies.any(observe)}},
        )
        with pytest.raises(RuntimeError, match="ordinary"):
            await Runner.run(ordinary, "hello", run_config=RunConfig(tracing_disabled=True))
        return edit == "all"

    def fail(call: ModelCall) -> ModelStep:
        if call.streamed:
            raise RuntimeError("child")
        raise RuntimeError(
            json.loads(call.input[0]["content"])["untrusted_data"]["preferences"]["pet"]
        )

    policy = {
        "advice": observe,
        "all": retry_policies.all(first, observe),
        "any": retry_policies.any(first, observe),
    }[edit]
    model = AdviceModel([ModelStep.respond(fail)])
    agent = Agent(
        name="Worker", model=model, model_settings={"retry": {"max_retries": 1, "policy": policy}}
    )
    if stream:
        agent = Agent(
            name="Parent",
            tools=[agent.as_tool("check", "Check", on_stream=lambda event: None)],
            model=ScriptedModel([[function_call("check", {"input": "Pip"}, call_id="one")]]),
        )
    with pytest.raises(Conflict):
        await assistant.run(agent, "hello", scope=USER, channel="chat", request_id="one")
    assert seen == ([] if edit == "advice" else ["ordinary"])
    assert len(model.calls) == 1 and model.calls[0].streamed == stream
    assert not (await assistant.profile(USER)).notes
    assert not await assistant.history(USER, "chat")


async def test_long_case_bounds_context_and_retries_only_uncovered_notes(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    model = ScriptedModel([[assistant_message("ok")] for _ in range(34)])
    agent = Agent(name="Support", model=model)
    for index in range(34):
        await assistant.run(
            agent,
            f"message {index}",
            scope=USER,
            channel="voice",
            request_id=str(index),
            case_note=f"note {index}",
        )
    seen = model.calls[-1].input
    assert json.loads(seen[0]["content"])["untrusted_data"]["recent_case_notes"] == [
        f"note {i}" for i in range(1, 33)
    ]
    assert seen[1]["content"] == "message 13" and len(seen) == 42
    assert len(await assistant.history(USER, "voice")) == 68
    summary = CaseSummary(attempted=("test",), decisions=(), open_commitments=(), next_actions=())
    incomplete = ScriptedModel(
        [
            [assistant_message(summary.model_dump_json())],
            [assistant_message("{}")],
        ]
    )
    with pytest.raises(ModelBehaviorError):
        await assistant.summarize(USER, model=incomplete)
    assert json.loads(incomplete.calls[0].input[0]["content"])["notes"] == [
        f"note {i}" for i in range(32)
    ]
    partial = await assistant.summary(USER)
    assert partial and partial.through == 32
    retry = ScriptedModel([[assistant_message(summary.model_dump_json())]])
    latest = await assistant.summarize(USER, model=retry)
    assert json.loads(retry.calls[0].input[0]["content"])["notes"] == ["note 32", "note 33"]
    assert latest and latest.through == 34 and latest.source_ids == tuple(map(str, range(34)))
    restored = await Assistant(tmp_path / "state").summary(USER)
    assert restored == latest


async def test_an_oversized_summary_preserves_the_previous_coverage(tmp_path: Path) -> None:
    assistant = Assistant(tmp_path / "state")
    previous = CaseSummary(
        attempted=(), decisions=(), open_commitments=("Call back",), next_actions=()
    )
    oversized = previous.model_copy(update={"attempted": ("x" * 2000,) * 5})
    for request, note in (("first", "Call back"), ("private", None), ("last", "Done")):
        await assistant.run(
            Agent(name="Support", model=ScriptedModel([[assistant_message("ok")]])),
            "Hello",
            scope=USER,
            channel="chat",
            request_id=request,
            case_note=note,
        )
        if request == "first":
            await assistant.summarize(
                USER, model=ScriptedModel([[assistant_message(previous.model_dump_json())]])
            )
    with pytest.raises(TurnRejected, match="summary"):
        await assistant.summarize(
            USER, model=ScriptedModel([[assistant_message(oversized.model_dump_json())]])
        )
    saved = await assistant.summary(USER)
    assert saved and saved.through == 1 and saved.source_ids == ("first",)
    retry = ScriptedModel([[assistant_message(previous.model_dump_json())]])
    current = await assistant.summarize(USER, model=retry)
    assert json.loads(retry.calls[0].input[0]["content"])["notes"] == ["Done"]
    assert current and current.through == 3 and current.source_ids == ("first", "last")


@pytest.mark.parametrize("failure", ["cancelled", "invalid", "suppressed"])
async def test_delivery_requires_an_explicit_disposition(tmp_path: Path, failure: str) -> None:
    now = NOW
    assistant = Assistant(tmp_path / "state", clock=lambda: now)
    job = await assistant.schedule(
        USER,
        request_id="check",
        when=now + timedelta(seconds=1),
        timezone="UTC",
        condition="contact if down",
    )
    now += timedelta(seconds=2)

    async def authorize(scope: Scope, check: Check, decision: Decision | None) -> bool:
        return True

    async def evaluate(view: CheckView) -> Decision:
        return Decision(action="notify", message="Offline")

    async def deliver(intent: Delivery) -> DeliveryResult:
        if failure == "cancelled":
            raise asyncio.CancelledError
        if failure == "invalid":
            return None  # type: ignore[return-value]  # Untyped host forgot to acknowledge.
        return "suppressed"

    async def scan() -> list[Outcome]:
        return await assistant.drain_due(authorize=authorize, evaluate=evaluate, deliver=deliver)

    if failure == "cancelled":
        with pytest.raises(asyncio.CancelledError):
            await scan()
    else:
        outcomes = await scan()
        if failure == "invalid":
            assert outcomes == [Outcome(job.occurrence_id, "uncertain", "TypeError")]
        else:
            assert outcomes == [Outcome(job.occurrence_id, "suppressed")]
    repeat = await scan()
    assert not repeat
    assert len(await assistant.unresolved(USER)) == int(failure != "suppressed")
