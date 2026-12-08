"""Restart approval-bound local calls without restoring decisions or replaying transforms."""

import asyncio
import inspect
import json
import os
import subprocess
import sys
from dataclasses import replace
from datetime import date
from pathlib import Path
from threading import Event
from typing import Annotated

import pytest
from pydantic import Field

import openai_agents
from openai_agents.codex import (
    Agent,
    FunctionTool,
    ModelProvider,
    RunError,
    SQLiteSessionStorage,
    ToolError,
    ToolGuardrailFunctionOutput as Decision,
    function_tool,
)

_WORKER = r"""
import asyncio, json, os, sys
from pathlib import Path
from openai_agents.codex import Agent, SQLiteSessionStorage, function_tool
from openai_agents.codex import ToolGuardrailFunctionOutput as Decision
root, mode, phase = Path(sys.argv[1]), sys.argv[2], sys.argv[3]
def transform(args):
    if phase == 'dispatch':
        raise AssertionError('A recovered input transform must not run')
    with (root / 'transforms').open('a') as file:
        file.write('transform\n')
    return {'value': args['value'] + 1}
options = {'needs_approval': True, 'approval_revision': 'reserve-account-a-v1'}
if len(sys.argv) < 5 or sys.argv[4] != 'bare':
    options.update(input_transform=transform, input_guardrail=lambda _: Decision.allow(),
                   output_transform=lambda _: 'Checked receipt.')
@function_tool(**options)
def write(value: int) -> str:
    with (root / 'effects').open('a') as file:
        file.write(str(value) + '\n')
        file.flush()
        os.fsync(file.fileno())
    if phase == 'dispatch':
        os._exit(82)
    return 'Private raw result.'
bindings = {}
if sys.argv[4] == 'child':
    from test_pending_approvals import child_tool
    from openai_agents.codex import ModelProvider
    write = child_tool()
    bindings = dict(codex_home=root / 'home',
                    provider=ModelProvider(base_url=os.environ['OPENAI_BASE_URL'], api_key='test'))
elif sys.argv[4] in ('manual', 'large'):
    from test_pending_approvals import coordinate_tool
    write = coordinate_tool(sys.argv[4])
elif sys.argv[4] == 'date':
    from test_pending_approvals import dated_tool
    write = dated_tool(root)
async def approve(request):
    if phase == 'pending':
        (root / 'reviewed').write_text(json.dumps(request.details['arguments'], default=str))
        os._exit(81)
    return True
async def run():
    storage = SQLiteSessionStorage(root / 'sessions.db', checkpoint_during_turn=True)
    agent = Agent(model='test', tools=[write], tool_mode='direct', subagents=False,
                  approval_handler=approve)
    if phase == 'dispatch':
        session_id = (root / 'session_id').read_text()
        async with storage.lock(session_id) as record:
            turn_id = record.state['sdk_recovery']['turn_id']
        await agent.resume_approval(session_id, storage=storage, turn_id=turn_id, call_id='write')
    else:
        async with agent.session(
            storage=storage, output_guardrail=lambda _: True, **bindings
        ) as session:
            (root / 'session_id').write_text(session.id)
            if mode == 'run':
                await session.run('Reserve one.')
            else:
                async with session.stream('Reserve one.') as events:
                    await events.get_final_result()
asyncio.run(run())
"""


def worker(root, mode, phase, *, variant="policies"):
    path = root / "worker.py"
    path.write_text(_WORKER)
    child = subprocess.run(
        [sys.executable, str(path), str(root), mode, phase, variant],
        env={
            **os.environ,
            "PYTHONPATH": os.pathsep.join(
                (str(Path(openai_agents.__file__).resolve().parents[1]), str(Path(__file__).parent))
            ),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert child.returncode == (81 if phase == "pending" else 82), child.stderr


def script_pending(model):
    model.respond(
        {
            "type": "message",
            "role": "assistant",
            "content": [{"type": "output_text", "text": "Unchecked answer."}],
        },
        {"type": "function_call", "name": "write", "call_id": "write", "arguments": '{"value":1}'},
    )


def live_agent(root, approve, **tool_changes):
    def no_transform(_args):
        raise AssertionError("The input transform must not repeat")

    @function_tool(
        needs_approval=True,
        approval_revision="reserve-account-a-v1",
        input_transform=no_transform,
        input_guardrail=lambda _: Decision.allow(),
        output_transform=lambda _: "Checked receipt.",
    )
    def write(value: int) -> str:
        with (root / "effects").open("a") as file:
            file.write(str(value) + "\n")
        return "Private raw result."

    return Agent(
        model="test",
        tools=[replace(write, **tool_changes)],
        tool_mode="direct",
        subagents=False,
        approval_handler=approve,
    )


async def pending(root):
    storage = SQLiteSessionStorage(root / "sessions.db", checkpoint_during_turn=True)
    session_id = (root / "session_id").read_text()
    async with storage.lock(session_id) as record:
        assert record.state is not None
        assert "Unchecked answer." not in record.state.to_json()
        turn_id = record.state["sdk_recovery"]["turn_id"]
    return storage, session_id, turn_id


def child_tool():
    child = Agent(model="test", load_user_instructions=True)
    tool = child.as_tool("write", "Ask the specialist.", needs_approval=True)
    tool.approval_revision = "specialist-v1"
    return tool


def test_recovered_agent_tool_requires_current_home_and_provider(mock_model, tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    (home / "AGENTS.md").write_text("Selected specialist guidance.")
    (Path(os.environ["CODEX_HOME"]) / "AGENTS.md").write_text("Ambient specialist guidance.")
    mock_model.call("write", {"input": "Read guidance."}, call_id="write")
    worker(tmp_path, "run", "pending", variant="child")
    mock_model.reply("Checked.")
    approvals = []
    agent = Agent(
        model="test",
        tools=[child_tool()],
        tool_mode="direct",
        subagents=False,
        approval_handler=lambda request: approvals.append(request) or True,
    )

    async def run():
        storage, sid, tid = await pending(tmp_path)
        provider = ModelProvider(base_url=os.environ["OPENAI_BASE_URL"], api_key="current")
        for kwargs in ({}, {"provider": provider}, {"codex_home": home}):
            with pytest.raises(RunError) as error:
                await agent.resume_approval(
                    sid, storage=storage, turn_id=tid, call_id="write", **kwargs
                )
            assert error.value.code == "session_bindings_required"
        assert not approvals
        with monkeypatch.context() as env:
            env.setenv("OPENAI_BASE_URL", provider.base_url + "/wrong")
            assert await agent.resume_approval(
                sid,
                storage=storage,
                turn_id=tid,
                call_id="write",
                provider=provider,
                codex_home=home,
            )

    asyncio.run(run())
    assert len(approvals) == 1
    assert len(mock_model.requests) == 2
    child_input = json.dumps(mock_model.requests[1]["input"])
    assert "Selected specialist guidance." in child_input
    assert "Ambient specialist guidance." not in child_input


def coordinate_tool(variant):
    # At this size the catalog preserves the original tuple to avoid losing the description.
    length = 4805 if variant == "large" else 10

    @function_tool(needs_approval=True, approval_revision="coordinates-v1")
    def write(point: tuple[int, int], note: Annotated[str, Field(description="d" * length)]) -> str:
        return f"{note} {point}"

    if variant == "manual":
        return FunctionTool(
            name=write.name,
            description=write.description,
            parameters=write.parameters,
            needs_approval=True,
            approval_revision=write.approval_revision,
            handler=lambda args: str(args["point"]),
        )
    return write


@pytest.mark.parametrize("variant", ["manual", "large"])
def test_approval_recovers_the_tuple_schema_used_by_the_tool_catalog(mock_model, tmp_path, variant):
    arguments = {"point": [2, 3], "note": "center"}
    mock_model.call("write", arguments, call_id="write")
    worker(tmp_path, "run", "pending", variant=variant)
    seen = []
    agent = Agent(
        model="test",
        tools=[coordinate_tool(variant)],
        tool_mode="direct",
        subagents=False,
        approval_handler=lambda request: seen.append(request.details["arguments"]) or True,
    )

    async def run():
        storage, sid, tid = await pending(tmp_path)
        assert await agent.resume_approval(sid, storage=storage, turn_id=tid, call_id="write")

    asyncio.run(run())
    assert seen == [arguments]
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("mode", ["run", "stream"])
@pytest.mark.parametrize("allow", [True, False])
def test_restart_asks_fresh_approval_for_exact_transformed_call(mock_model, tmp_path, mode, allow):
    script_pending(mock_model)
    mock_model.reply("Continued.")
    worker(tmp_path, mode, "pending")
    assert json.loads((tmp_path / "reviewed").read_text()) == {"value": 2}
    assert not (tmp_path / "effects").exists()
    seen = []

    async def approve(request):
        seen.append(request)
        assert request.call_id == "write" and request.details["arguments"] == {"value": 2}
        return allow

    agent = live_agent(tmp_path, approve)

    async def run():
        storage, session_id, turn_id = await pending(tmp_path)
        with pytest.raises(RunError) as blocked:
            await agent.run(
                "Continue.", storage=storage, session_id=session_id, output_guardrail=lambda _: True
            )
        assert blocked.value.code == "approval_pending"
        assert len(mock_model.requests) == 1
        result = await agent.resume_approval(
            session_id, storage=storage, turn_id=turn_id, call_id="write"
        )
        assert result is allow
        assert len(mock_model.requests) == 1
        with pytest.raises(RunError) as duplicate:
            await agent.resume_approval(
                session_id, storage=storage, turn_id=turn_id, call_id="write"
            )
        assert duplicate.value.code == "approval_recovery_stale"
        async with storage.lock(session_id) as record:
            assert record.state is not None
            saved = record.state.to_json()
            assert "approval" not in record.state["sdk_recovery"]["calls"]["write"]
            assert "Private raw result." not in saved
        options = {"storage": storage, "session_id": session_id, "output_guardrail": lambda _: True}
        if mode == "run":
            return await agent.run("Use the checked outcome.", **options)
        async with agent.stream("Use the checked outcome.", **options) as events:
            return await events.get_final_result()

    result = asyncio.run(run())
    assert result.final_output == "Continued."
    assert len(seen) == 1
    assert (tmp_path / "transforms").read_text() == "transform\n"
    if allow:
        assert (tmp_path / "effects").read_text() == "2\n"
    else:
        assert not (tmp_path / "effects").exists()
    outputs = [r for r in mock_model.requests[-1]["input"] if r["type"] == "function_call_output"]
    assert len(outputs) == 1 and outputs[0]["call_id"] == "write"
    assert ("Checked receipt." if allow else "Rejected by application") in str(outputs[0]["output"])


@pytest.mark.parametrize(
    "change",
    ["revision", "parameters", "policy", "output_policy", "handler", "approval", "reviewer"],
)
def test_changed_live_bindings_block_before_fresh_decision(mock_model, tmp_path, change):
    script_pending(mock_model)
    worker(tmp_path, "run", "pending")
    seen = []
    changes = {
        "revision": {"approval_revision": "reserve-account-b-v2"},
        "parameters": {"parameters": {"type": "object", "properties": {}}},
        "policy": {"input_guardrail": None},
        "output_policy": {"output_transform": None},
        "reviewer": {},
        "handler": {"handler": None},
        "approval": {"approval_revision": None, "needs_approval": False},
    }
    agent = live_agent(tmp_path, lambda request: seen.append(request) or True, **changes[change])
    if change == "reviewer":
        agent.approval_handler = None

    async def run():
        storage, session_id, turn_id = await pending(tmp_path)
        with pytest.raises((RunError, ValueError)):
            await agent.resume_approval(
                session_id, storage=storage, turn_id=turn_id, call_id="write"
            )

    asyncio.run(run())
    assert not seen and not (tmp_path / "effects").exists()
    assert len(mock_model.requests) == 1


def dated_tool(root):
    @function_tool(
        needs_approval=True,
        approval_revision="dated-v1",
        input_transform=lambda args: {"day": date.fromisoformat(args["day"])},
    )
    def write(day: date) -> str:
        with (root / "effects").open("a") as file:
            file.write(f"{day}\n")
        return "Saved"

    return write


def test_only_live_approval_can_dispatch_transformed_python_dates(mock_model, tmp_path):
    mock_model.call("write", {"day": "2030-07-01"}, call_id="write")
    worker(tmp_path, "stream", "pending", variant="date")
    decisions = []
    agent = Agent(
        model="test",
        tool_mode="direct",
        subagents=False,
        tools=[dated_tool(tmp_path)],
        approval_handler=lambda req: decisions.append(req.details["arguments"]["day"]) or True,
    )

    async def run():
        storage, sid, tid = await pending(tmp_path)
        with pytest.raises(RunError, match="deny_approval"):
            await agent.resume_approval(sid, storage=storage, turn_id=tid, call_id="write")
        await storage.deny_approval(sid, tid, "write")
        assert not decisions and not (tmp_path / "effects").exists()
        mock_model.call("write", {"day": "2030-07-02"}, call_id="new")
        mock_model.reply("Done.")
        return await agent.run(
            "Use July 2.", storage=storage, session_id=sid, output_guardrail=lambda _: True
        )

    assert asyncio.run(run()).output_text == "Done."
    assert decisions == [date(2030, 7, 2)]
    assert (tmp_path / "effects").read_text() == "2030-07-02\n"


@pytest.mark.parametrize("mode", ["run", "stream"])
def test_app_can_deny_a_pending_call_after_the_tool_revision_changes(mock_model, tmp_path, mode):
    script_pending(mock_model)
    worker(tmp_path, mode, "pending")
    seen = []
    agent = live_agent(
        tmp_path, lambda request: seen.append(request) or True, approval_revision="v2"
    )

    async def run():
        storage, sid, tid = await pending(tmp_path)
        with pytest.raises(RunError) as changed:
            await agent.resume_approval(sid, storage=storage, turn_id=tid, call_id="write")
        assert changed.value.code == "approval_bindings_changed"
        # A fresh worker needs only the store and the IDs to refuse an old call.
        await SQLiteSessionStorage(tmp_path / "sessions.db").deny_approval(sid, tid, "write")
        with pytest.raises(RunError) as duplicate:
            await storage.deny_approval(sid, tid, "write")
        assert duplicate.value.code == "approval_recovery_stale"
        with pytest.raises(RunError) as replay:
            await agent.resume_approval(sid, storage=storage, turn_id=tid, call_id="write")
        assert replay.value.code == "approval_recovery_stale"
        assert len(mock_model.requests) == 1
        mock_model.reply("Cancelled.")
        opts = {"storage": storage, "session_id": sid, "output_guardrail": lambda _: True}
        if mode == "run":
            return await agent.run("Continue.", **opts)
        return await agent.stream("Continue.", **opts).get_final_result()

    result = asyncio.run(run())
    assert result.output_text == "Cancelled."
    assert not seen and not (tmp_path / "effects").exists()
    assert (tmp_path / "transforms").read_text() == "transform\n"
    outputs = [i for i in mock_model.requests[-1]["input"] if i["type"] == "function_call_output"]
    assert len(outputs) == 1 and outputs[0]["call_id"] == "write"
    assert "Rejected by application" in str(outputs[0]["output"])


@pytest.mark.parametrize("mode", ["run", "stream"])
def test_crash_after_approved_dispatch_remains_unknown(mock_model, tmp_path, mode):
    script_pending(mock_model)
    worker(tmp_path, mode, "pending")
    worker(tmp_path, mode, "dispatch")
    assert (tmp_path / "effects").read_text() == "2\n"
    agent = live_agent(tmp_path, lambda _: True)

    async def run():
        storage, session_id, turn_id = await pending(tmp_path)
        with pytest.raises(RunError):
            await storage.deny_approval(session_id, turn_id, "write")
        with pytest.raises(RunError) as blocked:
            await agent.resume_approval(
                session_id, storage=storage, turn_id=turn_id, call_id="write"
            )
        assert blocked.value.code == "tool_outcome_unknown"
        async with storage.lock(session_id) as record:
            assert record.state is not None
            call = record.state["sdk_recovery"]["calls"]["write"]
            assert "approval" not in call and "output" not in call

    asyncio.run(run())
    assert len(mock_model.requests) == 1


@pytest.mark.parametrize("field", ["turn", "call"])
def test_wrong_ids_cannot_resolve_pending_or_unknown_state(mock_model, tmp_path, field):
    script_pending(mock_model)
    worker(tmp_path, "run", "pending")
    seen = []
    agent = live_agent(tmp_path, lambda request: seen.append(request) or True)

    async def run():
        storage, session_id, turn_id = await pending(tmp_path)
        with pytest.raises(RunError) as stale:
            await agent.resume_approval(
                session_id,
                storage=storage,
                turn_id="old-turn" if field == "turn" else turn_id,
                call_id="old-call" if field == "call" else "write",
            )
        assert stale.value.code == "approval_recovery_stale"
        with pytest.raises(RunError) as wrong:
            await storage.deny_approval(
                session_id,
                "old-turn" if field == "turn" else turn_id,
                "old-call" if field == "call" else "write",
            )
        assert wrong.value.code == "approval_recovery_stale"
        with pytest.raises(RunError):
            await storage.resolve_tool(session_id, turn_id, "write", output="Not an approval.")

    asyncio.run(run())
    assert not seen and not (tmp_path / "effects").exists()


@pytest.mark.parametrize(
    "tamper", ["ghost", "raw", "effective", "reviewed", "schema", "version", "declaration"]
)
def test_pending_request_must_match_real_history_and_original_review(mock_model, tmp_path, tamper):
    script_pending(mock_model)
    worker(tmp_path, "run", "pending")
    seen = []
    agent = live_agent(tmp_path, lambda request: seen.append(request) or True)

    async def run():
        storage, session_id, turn_id = await pending(tmp_path)
        call_id = "write"
        async with storage.lock(session_id) as record:
            assert record.state is not None
            calls = record.state["sdk_recovery"]["calls"]
            call = calls["write"]
            if tamper == "ghost":
                call_id = "ghost"
                calls[call_id] = calls.pop("write")
                call["approval"]["request"]["callId"] = call_id
            elif tamper == "raw":
                call["approval"]["original_arguments"] = {"value": 999}
            elif tamper == "effective":
                call["arguments"] = {"value": 999}
            elif tamper == "reviewed":
                call["approval"]["request"]["arguments"] = {"value": 999}
            elif tamper == "version":
                record.state["version"] = 9
            elif tamper == "declaration":
                del call["approval"]["declaration"]
            else:
                for row in record.state["items"]:
                    if row["type"] == "session_meta":
                        row["payload"]["dynamic_tools"][0]["inputSchema"] = {"type": "string"}
        with pytest.raises((RunError, ValueError)):
            await storage.deny_approval(session_id, turn_id, call_id)
        with pytest.raises((RunError, ValueError)):
            await agent.resume_approval(
                session_id, storage=storage, turn_id=turn_id, call_id=call_id
            )

    asyncio.run(run())
    assert not seen and not (tmp_path / "effects").exists()
    assert len(mock_model.requests) == 1


def test_cancelled_decision_cannot_authorize_a_later_recovery(mock_model, tmp_path):
    script_pending(mock_model)
    worker(tmp_path, "run", "pending")

    async def run():
        storage, session_id, turn_id = await pending(tmp_path)
        entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()
        decisions = []

        async def approve(request):
            decisions.append(request.details["arguments"])
            if len(decisions) == 1:
                entered.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    await release.wait()
                finally:
                    finished.set()
                return True
            return False

        agent = live_agent(tmp_path, approve)
        task = asyncio.create_task(
            agent.resume_approval(session_id, storage=storage, turn_id=turn_id, call_id="write")
        )
        await entered.wait()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # A new explicit recovery must ask again even if old Python code returns True later.
        result = await agent.resume_approval(
            session_id, storage=storage, turn_id=turn_id, call_id="write"
        )
        release.set()
        await finished.wait()
        assert result is False and decisions == [{"value": 2}, {"value": 2}]

    asyncio.run(asyncio.wait_for(run(), 15))
    assert not (tmp_path / "effects").exists()


def test_policy_changed_during_approval_blocks_dispatch(mock_model, tmp_path):
    script_pending(mock_model)
    worker(tmp_path, "run", "pending")
    agent = live_agent(tmp_path, None)

    def approve(_request):
        tool = agent.tools[0]
        assert isinstance(tool, FunctionTool)
        tool.input_guardrail = None
        return True

    agent.approval_handler = approve

    async def run():
        storage, session_id, turn_id = await pending(tmp_path)
        with pytest.raises(RunError):
            await agent.resume_approval(
                session_id, storage=storage, turn_id=turn_id, call_id="write"
            )
        async with storage.lock(session_id) as record:
            assert record.state is not None
            assert "approval" in record.state["sdk_recovery"]["calls"]["write"]

    asyncio.run(run())
    assert not (tmp_path / "effects").exists()


def test_recovered_input_guardrail_can_veto_an_approved_call(mock_model, tmp_path):
    script_pending(mock_model)
    worker(tmp_path, "run", "pending")
    seen = []
    agent = live_agent(
        tmp_path,
        lambda request: seen.append(request) or True,
        input_guardrail=lambda _: Decision.reject_content("Current policy blocks this call."),
    )

    async def run():
        storage, session_id, turn_id = await pending(tmp_path)
        assert (
            await agent.resume_approval(
                session_id, storage=storage, turn_id=turn_id, call_id="write"
            )
            is False
        )
        async with storage.lock(session_id) as record:
            assert record.state is not None
            saved = record.state.to_json()
            assert "Current policy blocks this call." in saved
            assert "approval" not in record.state["sdk_recovery"]["calls"]["write"]

    asyncio.run(run())
    assert len(seen) == 1 and not (tmp_path / "effects").exists()


def test_recovered_output_policy_errors_do_not_expose_private_values(mock_model, tmp_path):
    script_pending(mock_model)
    worker(tmp_path, "run", "pending")

    def fail_output(text):
        raise ValueError("Private policy error: " + text)

    agent = live_agent(tmp_path, lambda _: True, output_transform=fail_output)

    async def run():
        storage, session_id, turn_id = await pending(tmp_path)
        with pytest.raises(RunError) as failed:
            await agent.resume_approval(
                session_id, storage=storage, turn_id=turn_id, call_id="write"
            )
        assert "Private" not in repr(failed.value)
        assert failed.value.__cause__ is None and failed.value.__context__ is None
        async with storage.lock(session_id) as record:
            assert record.state is not None
            assert "Private raw result." not in record.state.to_json()
            call = record.state["sdk_recovery"]["calls"]["write"]
            assert "approval" not in call and "output" not in call

    asyncio.run(run())
    assert (tmp_path / "effects").read_text() == "2\n"


@pytest.mark.parametrize(
    "checkpoint,revision", [(False, None), (True, None), (False, "operation-v1")]
)
def test_existing_approval_calls_do_not_create_pending_records_without_both_opt_ins(
    mock_model, tmp_path, checkpoint, revision
):
    seen = []

    @function_tool(needs_approval=True, approval_revision=revision)
    def write(value: int) -> str:
        seen.append(value)
        return "Receipt."

    mock_model.call("write", {"value": 1}, call_id="write")
    mock_model.reply("Done.")
    storage = SQLiteSessionStorage(tmp_path / "sessions.db", checkpoint_during_turn=checkpoint)
    agent = Agent(
        model="test",
        tools=[write],
        tool_mode="direct",
        subagents=False,
        approval_handler=lambda _: True,
    )
    result = asyncio.run(agent.run("Write.", storage=storage))
    assert result.final_output == "Done." and seen == [1]
    assert "sdk_recovery" not in result.state


@pytest.mark.parametrize("revision,approved", [("", True), ("  ", True), ("operation-v1", False)])
def test_approval_revision_requires_a_nonblank_version_and_approval(revision, approved):
    with pytest.raises(ValueError, match="approval_revision"):
        function_tool(lambda: "Done.", needs_approval=approved, approval_revision=revision)


@pytest.mark.parametrize("change", ["tool", "handler", "guardrail", "approver"])
def test_approval_cannot_dispatch_a_replaced_live_binding(mock_model, tmp_path, change):
    script_pending(mock_model)
    worker(tmp_path, "run", "pending")
    agent = live_agent(tmp_path, None)

    def approve(_request):
        tool = agent.tools[0]
        assert isinstance(tool, FunctionTool)
        if change == "tool":
            agent.tools = [replace(tool)]
        elif change == "handler":
            tool.handler = lambda _: "A replacement operation."
        elif change == "guardrail":
            tool.input_guardrail = lambda _: Decision.reject_content("The policy changed.")
        else:
            agent.approval_handler = lambda _: False
        return True

    agent.approval_handler = approve

    async def run():
        storage, session_id, turn_id = await pending(tmp_path)
        with pytest.raises(RunError) as blocked:
            await agent.resume_approval(
                session_id, storage=storage, turn_id=turn_id, call_id="write"
            )
        assert blocked.value.code == "approval_bindings_changed"

    asyncio.run(run())
    assert not (tmp_path / "effects").exists()


@pytest.mark.parametrize("when", ["checkpoint", "worker"])
def test_revoking_after_dispatch_record_blocks_effect_and_never_retries(
    mock_model, tmp_path, monkeypatch, when
):
    from openai_agents.codex.sqlite import _Checkpoint

    script_pending(mock_model)
    worker(tmp_path, "run", "pending")
    agent = live_agent(tmp_path, lambda _: True)

    if when == "checkpoint":
        save = _Checkpoint.checkpoint

        async def revoke_after_save(self, state):
            await save(self, state)
            agent.approval_handler = None

        monkeypatch.setattr(_Checkpoint, "checkpoint", revoke_after_save)
    else:
        from openai_agents.codex.tool import run_sync

        async def revoke_before_worker(invoke, **kwargs):
            agent.tools = []
            return await run_sync(invoke, **kwargs)

        monkeypatch.setattr("openai_agents.codex.tool.run_sync", revoke_before_worker)

    async def run():
        storage, sid, tid = await pending(tmp_path)
        with pytest.raises(RunError) as changed:
            await agent.resume_approval(sid, storage=storage, turn_id=tid, call_id="write")
        assert changed.value.code == "approval_bindings_changed"
        with pytest.raises(RunError) as blocked:
            await live_agent(tmp_path, lambda _: True).resume_approval(
                sid, storage=storage, turn_id=tid, call_id="write"
            )
        assert blocked.value.code == "tool_outcome_unknown"

    asyncio.run(run())
    assert not (tmp_path / "effects").exists()
    assert len(mock_model.requests) == 1


def test_approved_output_policy_remains_bound_while_handler_waits(mock_model, tmp_path):
    script_pending(mock_model)
    worker(tmp_path, "run", "pending")

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        agent = live_agent(tmp_path, lambda _: True)
        tool = agent.tools[0]
        assert isinstance(tool, FunctionTool)
        original = tool.handler
        assert original is not None

        async def wait(arguments):
            entered.set()
            await release.wait()
            value = original(arguments)
            return await value if inspect.isawaitable(value) else value

        tool.handler = wait
        storage, session_id, turn_id = await pending(tmp_path)
        task = asyncio.create_task(
            agent.resume_approval(session_id, storage=storage, turn_id=turn_id, call_id="write")
        )
        await entered.wait()
        tool.output_transform = None
        release.set()
        assert await task is True
        async with storage.lock(session_id) as record:
            assert record.state is not None
            text = record.state.to_json()
            assert "Checked receipt." in text and "Private raw result." not in text

    asyncio.run(asyncio.wait_for(run(), 15))
    assert (tmp_path / "effects").read_text() == "2\n"


def test_bare_recoverable_approval_cannot_swallow_cancellation_and_dispatch(mock_model, tmp_path):
    script_pending(mock_model)
    worker(tmp_path, "run", "pending", variant="bare")
    effects = []

    @function_tool(needs_approval=True, approval_revision="reserve-account-a-v1")
    def write(value: int) -> str:
        effects.append(value)
        return "Receipt."

    async def run():
        entered, release = asyncio.Event(), asyncio.Event()
        seen = []

        async def approve(request):
            seen.append(request.details["arguments"])
            if len(seen) == 1:
                entered.set()
                try:
                    await release.wait()
                except asyncio.CancelledError:
                    return True
                return True
            return False

        storage, session_id, turn_id = await pending(tmp_path)
        agent = Agent(
            model="test",
            tools=[write],
            tool_mode="direct",
            subagents=False,
            approval_handler=approve,
        )
        task = asyncio.create_task(
            agent.resume_approval(session_id, storage=storage, turn_id=turn_id, call_id="write")
        )
        await entered.wait()
        task.cancel()
        try:
            with pytest.raises(asyncio.CancelledError):
                await task
        finally:
            release.set()
        assert not effects
        assert (
            await agent.resume_approval(
                session_id, storage=storage, turn_id=turn_id, call_id="write"
            )
            is False
        )
        assert seen == [{"value": 1}, {"value": 1}]

    asyncio.run(asyncio.wait_for(run(), 15))
    assert not effects and len(mock_model.requests) == 1


@pytest.mark.parametrize("mode", ["run", "stream"])
def test_waiting_approvals_leave_capacity_for_guardrails(mock_model, tmp_path, mode):
    script_pending(mock_model)
    worker(tmp_path, mode, "pending", variant="bare")
    seen = []

    @function_tool(needs_approval=True, approval_revision="reserve-account-a-v1")
    def write(value: int) -> str:
        seen.append(f"write {value}")
        return "Written."

    @function_tool(input_guardrail=lambda _: Decision.allow())
    def read() -> str:
        seen.append("read")
        return "Value."

    async def run():
        storage, sid, tid = await pending(tmp_path)
        loop = asyncio.get_running_loop()
        entered: asyncio.Queue[str] = asyncio.Queue()
        release = Event()

        def wait_for_review(request):
            loop.call_soon_threadsafe(entered.put_nowait, request.call_id)
            release.wait()
            return False

        agent = Agent(
            model="test",
            tool_mode="direct",
            subagents=False,
            tools=[write],
            approval_handler=wait_for_review,
            max_function_tool_concurrency=32,
        )
        mock_model.respond(
            *[
                {
                    "type": "function_call",
                    "name": "write",
                    "call_id": f"write-{i}",
                    "arguments": json.dumps({"value": i}),
                }
                for i in range(32)
            ]
        )
        async with agent.session(storage=storage) as current:
            if mode == "run":
                task = asyncio.create_task(current.run("Write."))
            else:
                task = asyncio.create_task(current.stream("Write.").get_final_result())
            try:
                assert len({await entered.get() for _ in range(32)}) == 32
                mock_model.call("read", {}, call_id="read")
                mock_model.reply("Checked.")
                reader = Agent(model="test", tool_mode="direct", subagents=False, tools=[read])
                assert (await reader.run("Read.")).output_text == "Checked."
                mock_model.reply("Refused.")
                # Resuming cannot bypass the full approval limit. Refusing needs no slot.
                resumed = replace(agent, approval_handler=lambda _: True)
                with pytest.raises(ToolError, match="capacity exhausted"):
                    await resumed.resume_approval(
                        sid, storage=storage, turn_id=tid, call_id="write"
                    )
                await storage.deny_approval(sid, tid, "write")
            finally:
                release.set()
                await task

    asyncio.run(asyncio.wait_for(run(), 30))
    assert seen == ["read"]
