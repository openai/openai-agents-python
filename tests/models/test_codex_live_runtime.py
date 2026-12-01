"""Exercise live PyO3 sessions against the SDK's loopback Responses peer."""

from __future__ import annotations

import asyncio
import json
import os
from contextlib import aclosing
from functools import partial

import pytest
from pydantic import BaseModel

from agents import Agent, function_tool
from agents.models.codex import CodexProvider

from .test_codex_children import catalog as catalog
from .test_codex_mutable_tool_hooks import (
    codex_fixture,
    final_message,
    model_endpoint as model_endpoint,
    session_ids as session_ids,
)

pytestmark = pytest.mark.allow_call_model_methods


@pytest.fixture
async def provider(tmp_path, monkeypatch, model_endpoint, catalog):
    # Keep the two collaboration profiles and offer direct tools alongside Code Mode.
    path = tmp_path / "catalog.json"
    models = json.loads(path.read_text())
    v2 = next(model for model in models["models"] if model["multi_agent_version"] == "v2")
    direct = dict(v2, slug="direct", tool_mode="direct")
    models["models"].append(direct)
    path.write_text(json.dumps(models))
    options = [entry for entry in catalog if entry.startswith("model_catalog_json=")]
    options.append('sandbox_mode="workspace-write"')
    async with aclosing(codex_fixture(tmp_path, model_endpoint[0], monkeypatch, options)) as p:
        yield p


@pytest.fixture
def open_session(provider):
    from agents.models._codex_session import Session

    return partial(Session, provider=provider)


@pytest.fixture
def workspace(tmp_path):
    return {"workspace": str(tmp_path)}


@pytest.fixture
def file_workspace(provider, workspace):
    from native.codex.verify_installed import supports_file_sandbox

    if not supports_file_sandbox():
        pytest.skip("This kernel cannot start the native file sandbox.")
    return workspace


def call(name, ident, **arguments):
    return {
        "type": "function_call",
        "name": name,
        "call_id": ident,
        "arguments": json.dumps(arguments),
    }


def command(ident, filename):
    return call(
        "exec_command",
        ident,
        cmd=f"touch {filename}",
        sandbox_permissions="require_escalated",
        justification=f"Create {filename}",
    )


def command_hook(event, command, **options):
    return {event: [{**options, "hooks": [{"type": "command", "command": command}]}]}


class Parcel(BaseModel):
    weight: int
    count: int


def _cwd_environment(tmp_path, single_byte):
    import shutil
    import subprocess
    from pathlib import Path

    env = dict(os.environ, LC_ALL="C.UTF-8")
    env.pop("LOCPATH", None)
    if single_byte:
        localedef = shutil.which("localedef")
        if not localedef or not Path("/usr/share/i18n/charmaps/ISO-8859-1.gz").exists():
            pytest.skip("Requires localedef and ISO-8859-1 locale data.")
        locale = "en_US.ISO-8859-1"
        subprocess.run(
            [localedef, "--no-archive", "-i", "en_US", "-f", "ISO-8859-1", str(tmp_path / locale)],
            check=True,
            timeout=30,
        )
        env.update(LOCPATH=str(tmp_path), LC_ALL=locale)
    return env


def test_local_workspace_and_matching_provider_use_the_same_directory(tmp_path, model_endpoint):
    import subprocess
    import sys
    from importlib.util import find_spec

    if sys.platform != "linux" or find_spec("agents.models._codex_native") is None:
        pytest.skip("Requires Linux and the embedded extension.")
    env = _cwd_environment(tmp_path, single_byte=True)
    intended = tmp_path / os.fsdecode(b"caf\xc3\xa9")
    sibling = tmp_path / os.fsdecode(b"caf\xc3\x83\xc2\xa9")
    for directory, marker in [(intended, "selected-site"), (sibling, "other-site")]:
        directory.mkdir()
        (directory / "AGENTS.md").write_text(marker, encoding="ascii")
    (tmp_path / os.fsdecode(b"alias-\xe9")).symlink_to(intended, target_is_directory=True)
    (tmp_path / os.fsdecode(b"bad-\xe9")).mkdir()
    (tmp_path / os.fsdecode(b"bad-\xc3\xa9")).mkdir()
    port, requests, items = model_endpoint
    items.extend([final_message(), final_message()])
    script = (
        "import asyncio; from tests.models.test_codex_live_runtime import _run_local_cwd; "
        "asyncio.run(_run_local_cwd())"
    )
    subprocess.run(
        [sys.executable, "-X", "utf8=0", "-c", script, str(tmp_path), str(port)],
        env=env,
        check=True,
        timeout=45,
    )
    assert len(requests) == 2
    for request in requests:
        prompt = json.dumps(request["input"])
        assert "selected-site" in prompt
        assert "other-site" not in prompt


async def _run_local_cwd():
    import sys
    from pathlib import Path

    from agents.memory._checkpoint_stores import SQLiteSessionStore
    from agents.models._codex_session import Session

    root = Path(sys.argv[1])
    assert os.fsencode("caf\xc3\xa9") == b"caf\xc3\xa9"
    target = root / "caf\xc3\xa9"
    agent = Agent(name="test")
    store = SQLiteSessionStore(root / "sessions.db")
    with pytest.MonkeyPatch.context() as mp:
        async with aclosing(codex_fixture(target, int(sys.argv[2]), mp)) as provider:
            async with Session(
                agent, provider, environment={"workspace": root / "alias-\xe9"}, store=store
            ) as session:
                await session.run("First turn")
                sid = session.id
                state = session.snapshot()
                assert state is not None
                assert state["sdk_settings"]["workspace_directory"] == str(target)
                context = next(i["payload"] for i in state["items"] if i["type"] == "turn_context")
                assert context["cwd"] == os.fsencode(target).decode("utf-8")
            async with Session(agent, provider, session_id=sid, store=store) as resumed:
                await resumed.run("Second turn")
            with pytest.raises(ValueError, match="UTF-8"):
                async with Session(agent, provider, environment={"workspace": root / "bad-\xe9"}):
                    pytest.fail("Opened an unrepresentable local workspace")


@pytest.mark.parametrize("single_byte", [True, False], ids=["latin-1", "surrogate-escape"])
async def test_executor_uses_native_cwd_bytes(tmp_path, model_endpoint, single_byte):
    import hashlib
    import shutil
    import subprocess
    import sys
    from importlib.util import find_spec
    from xml.etree import ElementTree

    executor = shutil.which("codex-exec-server")
    if sys.platform != "linux" or not executor or find_spec("agents.models._codex_native") is None:
        pytest.skip("Requires Linux, the embedded extension, and a local Codex executor.")
    env = _cwd_environment(tmp_path, single_byte)
    for alias, name in [(b"caf\xe9", "selected"), (b"caf\xc3\xa9", "other")]:
        child = tmp_path / name / "child"
        child.mkdir(parents=True)
        (tmp_path / os.fsdecode(alias)).symlink_to(child, target_is_directory=True)

    port, requests, items = model_endpoint
    items.append(final_message())
    token = "local-fixture"
    process = await asyncio.create_subprocess_exec(
        executor,
        "--listen",
        "ws://127.0.0.1:0",
        "--ws-auth",
        "capability-token",
        "--ws-token-sha256",
        hashlib.sha256(token.encode()).hexdigest(),
        stdout=asyncio.subprocess.PIPE,
        stdin=asyncio.subprocess.DEVNULL,
    )
    try:
        assert process.stdout is not None
        url = (await asyncio.wait_for(process.stdout.readline(), 10)).decode().strip()
        # Python chooses the filesystem encoding at startup.
        script = (
            "import asyncio; from tests.models.test_codex_live_runtime import _run_executor_cwd; "
            "asyncio.run(_run_executor_cwd())"
        )
        await asyncio.to_thread(
            subprocess.run,
            [sys.executable, "-X", "utf8=0", "-c", script, str(tmp_path), str(port), url, token],
            env=env,
            check=True,
            timeout=45,
        )
    finally:
        if process.returncode is None:
            process.terminate()
        await asyncio.wait_for(process.communicate(), 10)

    (request,) = requests
    (context,) = (
        ElementTree.fromstring(content["text"])
        for item in request["input"]
        for content in item.get("content", [])
        if isinstance(content, dict) and content.get("text", "").startswith("<environment_context>")
    )
    expected = str((tmp_path / "selected").resolve())
    assert context.findtext("cwd") == expected
    assert [root.text for root in context.findall("filesystem/workspace_roots/root")] == [expected]


async def _run_executor_cwd():
    import sys
    from pathlib import Path

    from agents.models._codex_executor import Sandbox
    from agents.models._codex_session import Session

    root, port, url, token = sys.argv[1:]
    alias = os.fsdecode(b"caf\xe9")
    assert alias == ("caf\xe9" if "LOCPATH" in os.environ else "caf\udce9")
    path = Path(root) / alias / ".."
    box = Sandbox(id="box", url=url, cwd=path, token=token)
    with pytest.MonkeyPatch.context() as mp:
        async with (
            aclosing(codex_fixture(Path(root), int(port), mp)) as provider,
            Session(Agent(name="test"), provider, environment=box) as session,
        ):
            assert (await session.run("Identify the workspace")).final_output == "done"


async def test_unavailable_executor_is_reported_on_open(open_session, model_endpoint):
    import socket

    from agents.models._codex_executor import Sandbox
    from agents.models._codex_session.events import RunError

    with socket.socket() as endpoint:
        endpoint.bind(("127.0.0.1", 0))
        url = f"ws://127.0.0.1:{endpoint.getsockname()[1]}"
        box = Sandbox(id="box", url=url, cwd="/remote", token="private-token")
        with pytest.raises(RunError) as failed:
            async with open_session(Agent(name="test", model="direct"), environment=box):
                pytest.fail("Opened an unavailable executor")
        assert failed.value.code == "sandbox_unavailable"
        assert box.token not in str(failed.value) and url not in str(failed.value)
        assert failed.value.__context__ is None
        assert model_endpoint[1] == []


async def test_function_schema_and_conversation_only_tools(open_session, model_endpoint):
    @function_tool(strict_mode=False)
    def weigh(parcels: list[Parcel], /, *, packaging: int = 3) -> dict[str, int]:
        """Weigh a shipment.

        Args:
            parcels: Parcels to weigh.
        """
        return {"grams": sum(p.weight * p.count for p in parcels) + packaging}

    @function_tool
    async def label(grams: int) -> str:
        return f"ship-{grams}"

    _, requests, steps = model_endpoint
    steps.extend(
        [
            call("weigh", "weigh-1", parcels=[{"weight": 12, "count": 2}]),
            call("label", "label-1", grams=27),
            final_message(),
        ]
    )
    agent = Agent(name="dispatch", model="direct", tools=[weigh, label])
    async with open_session(agent, environment=None) as session:
        result = await session.run("Weigh and label this shipment.")
        assert result.final_output == "done"

    tools = requests[0]["tools"]
    assert "exec_command" not in str(tools) and "apply_patch" not in str(tools)
    spec = next(t for t in tools if t.get("name") == "weigh")
    assert spec["description"] == "Weigh a shipment."
    params = spec["parameters"]
    assert params["required"] == ["parcels"]
    assert params["properties"]["parcels"]["type"] == "array"
    assert params["properties"]["parcels"]["description"] == "Parcels to weigh."
    assert params["properties"]["packaging"]["type"] == "integer"
    weights = next(
        i
        for i in requests[1]["input"]
        if i.get("call_id") == "weigh-1" and i["type"] == "function_call_output"
    )
    assert json.loads(weights["output"]) == {"grams": 27}
    assert "ship-27" in str(requests[2]["input"])


async def test_code_mode_calls_renamed_async_function(open_session, model_endpoint, workspace):
    @function_tool(name_override="lookup_slot")
    async def lookup(zone: str) -> str:
        return f"bay-{zone}-17"

    _, requests, steps = model_endpoint
    steps.extend(
        [
            {
                "type": "custom_tool_call",
                "name": "exec",
                "call_id": "schedule",
                "input": 'text(await tools.lookup_slot({zone: "west"}))',
            },
            final_message(),
        ]
    )
    agent = Agent(name="dispatch", model="v2", tools=[lookup])
    async with open_session(agent, environment=workspace) as session:
        result = await session.run("Find the loading bay.")
    assert any(
        item.type == "tool_call_output" and item.output == "bay-west-17"
        for item in result.new_items
    )
    output = next(
        i
        for i in requests[1]["input"]
        if i["type"] == "custom_tool_call_output" and i["call_id"] == "schedule"
    )
    assert "bay-west-17" in str(output["output"])


async def test_command_hook_denies_before_write(
    open_session, model_endpoint, file_workspace, tmp_path
):
    _, requests, steps = model_endpoint
    steps.extend([call("exec_command", "denied", cmd="touch denied"), final_message()])
    hooks = command_hook("PreToolUse", "echo 'Dispatch paused' >&2; exit 2", matcher="Bash")
    async with open_session(
        Agent(name="dispatch", model="direct"), environment=file_workspace, hooks=hooks
    ) as session:
        assert (await session.run("Write denied.")).final_output == "done"
    assert "Dispatch paused" in str(requests[1]["input"])
    assert not (tmp_path / "denied").exists()


async def test_function_review_precedes_effect(open_session, model_endpoint):
    applied = []
    reviews = []

    @function_tool(needs_approval=True)
    def reserve(slot: str) -> str:
        applied.append(slot)
        return f"reserved-{slot}"

    async def decide(request):
        reviews.append(
            (request.kind, request.call_id, request.details["arguments"]["slot"], list(applied))
        )
        return request.details["arguments"]["slot"] == "late"

    _, requests, steps = model_endpoint
    steps.extend(
        [call("reserve", "a", slot="early"), call("reserve", "b", slot="late"), final_message()]
    )
    agent = Agent(name="dispatch", model="direct", tools=[reserve])
    async with open_session(agent, environment=None, approval_handler=decide) as session:
        await session.run("Reserve available slots.")
    assert reviews == [("function_tool", "a", "early", []), ("function_tool", "b", "late", [])]
    assert applied == ["late"]
    assert "reserved-late" in str(requests[-1]["input"])


async def test_guardian_reviews_instead_of_application(
    open_session, model_endpoint, file_workspace, tmp_path
):
    _, requests, steps = model_endpoint
    assessment = {
        "risk_level": "low",
        "user_authorization": "high",
        "outcome": "allow",
        "rationale": "Requested by the user.",
    }
    review = dict(
        final_message(),
        id="review",
        content=[{"type": "output_text", "text": json.dumps(assessment)}],
    )
    steps.extend([command("permission", "reviewed"), review, final_message()])
    seen = []

    def unexpected(request):
        seen.append(request)
        return False

    async with open_session(
        Agent(name="dispatch", model="direct"),
        environment=file_workspace,
        guardian=True,
        approval_handler=unexpected,
    ) as session:
        events = [event async for event in session.stream("Create reviewed.")]
    assert not seen
    assert len(requests) == 3
    assert requests[1]["client_metadata"]["x-openai-subagent"] == "guardian"
    assert any(
        e.type == "guardian_assessment" and e.assessment["status"] == "approved" for e in events
    )
    assert (tmp_path / "reviewed").is_file()


async def test_patch_denied_and_permission_granted_for_one_turn(
    open_session, model_endpoint, file_workspace, tmp_path
):
    _, requests, steps = model_endpoint
    edit = "*** Begin Patch\n*** Add File: docket\n+queued\n*** End Patch"
    steps.extend(
        [
            call("exec_command", "write", cmd=f"apply_patch <<'END'\n{edit}\nEND"),
            call(
                "request_permissions",
                "access",
                reason="Permit network for this turn",
                permissions={"network": {"enabled": True}},
            ),
            final_message(),
        ]
    )
    seen = []

    def decide(request):
        seen.append((request.kind, request.call_id))
        return request.kind == "permissions"

    async with open_session(
        Agent(name="dispatch", model="direct"),
        environment=file_workspace,
        approval_policy="untrusted",
        approval_handler=decide,
    ) as session:
        await session.run("Prepare the docket and ask for access.")
    assert seen == [("patch", "write"), ("permissions", "access")]
    assert not (tmp_path / "docket").exists()
    output = next(
        i
        for i in requests[-1]["input"]
        if i.get("call_id") == "access" and i["type"] == "function_call_output"
    )
    grant = json.loads(output["output"])
    assert grant["permissions"]["network"]["enabled"] is True
    assert grant["scope"] == "turn"


async def test_interrupt_cancels_only_the_pending_review(
    open_session, model_endpoint, file_workspace, tmp_path
):
    from agents.models._codex_session.events import RunError

    _, _, steps = model_endpoint
    steps.extend([command("old", "abandoned"), command("new", "accepted"), final_message()])
    waiting = asyncio.Event()
    cancelled = asyncio.Event()
    decisions = []

    async def decide(request):
        decisions.append((request.thread_id, request.turn_id, request.call_id))
        if request.call_id == "old":
            waiting.set()
            try:
                await asyncio.Future()
            finally:
                cancelled.set()
        return True

    async def exercise():
        async with open_session(
            Agent(name="dispatch", model="direct"),
            environment=file_workspace,
            approval_handler=decide,
        ) as session:
            task = asyncio.create_task(session.run("Create abandoned."))
            try:
                await waiting.wait()
                await session.interrupt()
                with pytest.raises(RunError) as caught:
                    await task
                assert caught.value.code == "turn_aborted"
                assert cancelled.is_set()
                assert (await session.run("Create accepted.")).final_output == "done"
            finally:
                if not task.done():
                    task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    await asyncio.wait_for(exercise(), timeout=20)
    assert [d[2] for d in decisions] == ["old", "new"]
    assert decisions[0][0] == decisions[1][0]
    assert decisions[0][1] != decisions[1][1]
    assert not (tmp_path / "abandoned").exists()
    assert (tmp_path / "accepted").is_file()


async def test_child_and_parent_approve_same_call_id_independently(
    open_session, model_endpoint, file_workspace, tmp_path
):
    _, requests, steps = model_endpoint
    parent = [
        dict(
            call(
                "spawn_agent",
                "spawn",
                message="Arrange pickup.",
                task_name="pickup",
                fork_turns="none",
            ),
            namespace="collaboration",
        ),
        command("write", "parent-slip"),
        dict(call("wait_agent", "join"), namespace="collaboration"),
        final_message(),
    ]
    child = [
        command("write", "child-slip"),
        call("dispatch", "send", slip="child-slip"),
        dict(
            final_message(),
            id="receipt",
            content=[{"type": "output_text", "text": "Pickup arranged."}],
        ),
    ]

    def choose(request):
        # Parent and child can issue model requests in either order.
        nested = request.get("client_metadata", {}).get("x-openai-subagent")
        return (child if nested else parent).pop(0)

    steps.extend([choose] * (len(parent) + len(child)))
    owners = {}
    reviews = []
    dispatched = []
    both = asyncio.Event()

    @function_tool(needs_approval=True)
    def dispatch(slip: str) -> str:
        dispatched.append(slip)
        return "sent"

    async def decide(request):
        reviews.append((request.kind, request.thread_id, request.call_id))
        if request.kind == "function_tool":
            return request.thread_id == owners["touch child-slip"]
        assert request.kind == "command" and request.call_id == "write"
        cmd = request.details["command"][-1]
        owners[cmd] = request.thread_id
        if len(owners) == 2:
            both.set()
        await both.wait()
        return cmd == "touch child-slip"

    async def exercise():
        agent = Agent(name="coordinator", model="direct", tools=[dispatch])
        async with open_session(
            agent,
            environment=file_workspace,
            subagents=True,
            approval_handler=decide,
            hooks=command_hook("SubagentStart", "cat > child-start.json"),
        ) as session:
            return [event async for event in session.stream("Delegate pickup.")]

    events = await asyncio.wait_for(exercise(), timeout=30)
    assert events[-1].type == "result"
    root = events[-1].state["thread_id"]
    assert root == owners["touch parent-slip"]
    leaf = owners["touch child-slip"]
    assert leaf != root
    assert any(e.type == "hook_completed" and e.thread_id == leaf for e in events)
    assert ("function_tool", leaf, "send") in reviews
    assert (
        json.loads((tmp_path / "child-start.json").read_text())["hook_event_name"]
        == "SubagentStart"
    )
    assert (tmp_path / "child-slip").is_file()
    assert not (tmp_path / "parent-slip").exists()
    assert dispatched == ["child-slip"]
    assert not parent and not child
    assert "Pickup arranged." in str(requests[-1]["input"])


@pytest.mark.parametrize("move_home", [False, True], ids=["same-home", "new-home"])
async def test_cancel_running_function_and_restore_interrupted_history(
    open_session, provider, model_endpoint, tmp_path, monkeypatch, workspace, move_home
):
    from agents.models._codex_session import Session
    from agents.models._codex_session.events import EngineError, RunError

    def write_skill(home, name):
        skill = home / "skills" / name / "SKILL.md"
        skill.parent.mkdir(parents=True)
        skill.write_text(
            f"---\nname: {name}\ndescription: Handle parcels.\n---\nDispatch parcels.\n"
        )

    if move_home:
        write_skill(tmp_path / "codex", "first-depot")

    pending = asyncio.Event()
    stopped = asyncio.Event()

    @function_tool
    async def locate() -> str:
        pending.set()
        try:
            await asyncio.Future()
        finally:
            stopped.set()
        return "unreachable"

    _, requests, steps = model_endpoint
    steps.extend([call("locate", "pending"), final_message(), final_message()])
    agent = Agent(name="dispatch", model="direct", tools=[locate])
    async with open_session(agent, environment=workspace) as session:
        turn = asyncio.create_task(session.run("Locate the package."))
        try:
            await asyncio.wait_for(pending.wait(), 10)
            with pytest.raises(EngineError, match="active turn"):
                await session.run("Overlapping request")
            await asyncio.wait_for(session.cancel(), 10)
            assert stopped.is_set()
            with pytest.raises(RunError) as caught:
                await turn
            assert caught.value.code == "turn_aborted"
            assert caught.value.turn_id
            assert any(item.type == "tool_call" for item in caught.value.new_items)
            saved = json.loads(json.dumps(session.snapshot()))
            await session.interrupt()
            continued = await session.run("Return to dispatch.")
        finally:
            if not turn.done():
                turn.cancel()
            await asyncio.gather(turn, return_exceptions=True)

    fresh = tmp_path / "fresh" / "codex"
    if move_home:
        write_skill(fresh, "second-depot")
        monkeypatch.setenv("CODEX_HOME", str(fresh))
    # A new manager reopens the snapshot with the same model endpoint and workspace.
    other = CodexProvider(
        cwd=tmp_path,
        api_key="synthetic-fixture-key",
        config_overrides=list(provider._config_overrides),
    )
    async with (
        aclosing(other),
        Session(agent, other, environment=workspace, state=saved) as restored,
    ):
        resumed = await restored.run("Return to dispatch.")
    assert continued.state.thread_id == resumed.state.thread_id == saved["thread_id"]
    live, restored_input = (r["input"] for r in requests[1:])
    end = next(i for i, item in enumerate(live) if "<turn_aborted>" in str(item))
    assert "Locate the package." in str(live[:end])
    assert any(i["type"] == "function_call_output" for i in live[:end])
    assert restored_input[: end + 1] == live[: end + 1]
    if move_home:
        # Historical instructions stay in the prefix. The next catalog describes the new home.
        assert "first-depot" in str(live[:end])
        catalogs = [
            part["text"]
            for message in restored_input[end + 1 : -1]
            if message.get("role") == "developer"
            for part in message["content"]
            if part.get("text", "").startswith("<skills_instructions>")
        ]
        assert catalogs
        assert "second-depot" in catalogs[-1]
        assert str(fresh / "skills") in catalogs[-1]
        assert "first-depot" not in catalogs[-1]


async def test_closing_stream_before_function_dispatch_prevents_effect(
    open_session, model_endpoint
):
    invoked = []

    @function_tool
    def book() -> str:
        invoked.append("booked")
        return "booked"

    _, _, steps = model_endpoint
    steps.extend([call("book", "pending"), final_message()])
    agent = Agent(name="dispatch", model="direct", tools=[book])
    async with open_session(agent, environment=None) as session:
        stream = session.stream("Book a slot.")
        try:
            async for event in stream:
                if event.type == "item_completed" and event.item.type == "tool_call":
                    break
            else:
                pytest.fail("The stream never announced the call.")
        finally:
            await asyncio.wait_for(stream.aclose(), 10)
        assert (await session.run("Cancel the booking.")).final_output == "done"
    assert invoked == []


async def _wait_for_unread_terminal(thread):
    # Unknown replies are inert. Once the producer drops its command channel, the reader
    # still owns the queued terminal. Wait for that boundary without consuming the result.
    while True:
        try:
            await thread._respond_live("no-such-callback", "null")
        except RuntimeError as error:
            assert "session is closed" in str(error)
            return
        await asyncio.sleep(0.01)


async def _pause_after_assistant(events, thread):
    async for event in events:
        if event.type == "item_completed" and getattr(event.item, "role", None) == "assistant":
            await asyncio.wait_for(_wait_for_unread_terminal(thread), 10)
            return
    pytest.fail("Missing assistant item")


async def test_late_close_commits_settled_explicit_turn(open_session, model_endpoint):
    from .test_codex_live_session import Store

    _, _, steps = model_endpoint
    steps.extend([final_message(), final_message()])
    store = Store()
    agent = Agent(name="dispatch")
    async with open_session(agent, store=store) as session:
        original = session.snapshot()
        async with session.stream("keep this turn") as first:
            await _pause_after_assistant(first, session._thread)
        settled = session.snapshot()
        assert settled != original
        async with open_session(agent, store=store, session_id=session.id) as resumed:
            assert resumed.snapshot() == settled
        async with session.stream("next turn") as second:
            await anext(second)
            await first.aclose()
            assert (await second.get_final_result()).final_output == "done"


async def test_late_close_keeps_previous_keyed_turn(provider, model_endpoint, monkeypatch):
    from agents.memory._checkpoint_stores import InMemorySessionStore
    from agents.models._codex_session import session as live

    _, requests, steps = model_endpoint
    steps.extend([final_message(), final_message(), final_message()])
    store = InMemorySessionStore()
    agent = Agent(name="dispatch")
    opened = []
    session_type = live.Session

    def track(*args, **kwargs):
        session = session_type(*args, **kwargs)
        opened.append(session)
        return session

    monkeypatch.setattr(live, "Session", track)

    def run(text):
        return live.stream_conversation(agent, provider, text, store=store, conversation_id="key")

    async with aclosing(run("keep this turn")) as first:
        async for _ in first:
            pass
    async with store.lock("key") as row:
        original = row.value
    async with aclosing(run("discard this turn")) as stopped:
        await anext(stopped)
        await _pause_after_assistant(stopped, opened[-1]._thread)
    async with store.lock("key") as row:
        assert row.value == original
    async with aclosing(run("next turn")) as resumed:
        async for _ in resumed:
            pass
    assert "keep this turn" in str(requests[-1]["input"])
    assert "discard this turn" not in str(requests[-1]["input"])


@pytest.mark.skipif(
    os.environ.get("CODEX_MANAGED_NETWORK_TEST") != "1",
    reason="Set CODEX_MANAGED_NETWORK_TEST=1 on a test host with managed network reviews enabled.",
)
async def test_disconnect_cancels_only_the_waiting_network_review(
    tmp_path, monkeypatch, model_endpoint, catalog
):
    import shlex

    from agents.models._codex_session import Session
    from native.codex.verify_installed import supports_file_sandbox

    if not supports_file_sandbox():
        pytest.skip("This kernel cannot start the native file sandbox.")
    port, requests, steps = model_endpoint
    options = [entry for entry in catalog if entry.startswith("model_catalog_json=")]
    models = json.loads((tmp_path / "catalog.json").read_text())
    models["models"][0]["tool_mode"] = "direct"
    (tmp_path / "catalog.json").write_text(json.dumps(models))
    provider = codex_fixture(tmp_path, port, monkeypatch, options)
    (tmp_path / "codex" / "config.toml").write_text(
        'default_permissions = "workspace"\n'
        '[permissions.workspace.filesystem]\n":root" = "read"\n":workspace_roots" = "write"\n'
        '[permissions.workspace.network]\nenabled = true\nmode = "limited"\n'
        "allow_local_binding = true\n"
    )
    # Both clients must be waiting before the first disconnects. The second holds the turn open.
    client = r"""
import os, pathlib, socket, sys, time, urllib.parse
host = sys.argv[1]
proxy = urllib.parse.urlparse(os.environ["HTTP_PROXY"])
assert proxy.hostname in ("127.0.0.1", "::1", "localhost")
with socket.create_connection((proxy.hostname, proxy.port), timeout=10) as sock:
    request = f"GET http://{host}/ HTTP/1.1\r\nHost: {host}\r\nConnection: close\r\n\r\n"
    sock.sendall(request.encode())
    if host == "first.invalid":
        while not pathlib.Path("disconnect").exists():
            time.sleep(.01)
    else:
        sock.recv(128)
"""
    started, cancelled, deny = asyncio.Event(), asyncio.Event(), asyncio.Event()
    seen = set()

    async def review(request):
        host = request.details["network_approval_context"]["host"]
        seen.add(host)
        if seen == {"first.invalid", "second.invalid"}:
            started.set()
        if host == "first.invalid":
            try:
                await asyncio.Future()
            except asyncio.CancelledError:
                cancelled.set()
                raise
        await deny.wait()
        return False

    steps.extend(
        [
            [
                call(
                    "exec_command",
                    host,
                    cmd=shlex.join(["python3", "-c", client, host]),
                    login=False,
                    yield_time_ms=10000,
                )
                for host in ("first.invalid", "second.invalid")
            ],
            final_message(),
        ]
    )
    async with (
        aclosing(provider),
        Session(
            Agent(name="dispatch", model="v1"),
            provider,
            environment={"workspace": str(tmp_path)},
            approval_policy="on-request",
            approval_handler=review,
        ) as session,
    ):
        run = asyncio.create_task(session.run("Check the network reviews."))
        try:
            await asyncio.wait_for(started.wait(), 15)
            (tmp_path / "disconnect").touch()
            await asyncio.wait_for(cancelled.wait(), 3)
            deny.set()
            assert (await asyncio.wait_for(asyncio.shield(run), 15)).final_output == "done"
        finally:
            deny.set()
            if not run.done():
                run.cancel()
            await asyncio.gather(run, return_exceptions=True)
    outputs = {
        item["call_id"]: str(item["output"]).lower()
        for item in requests[1]["input"]
        if item.get("type") == "function_call_output"
    }
    assert "disconnect" in outputs["first.invalid"]
    assert "rejected by application" in outputs["second.invalid"]
