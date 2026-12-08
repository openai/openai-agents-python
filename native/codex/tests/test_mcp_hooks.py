import asyncio
import json
import sys
from dataclasses import replace
from pathlib import Path

import pytest

import openai_agents.codex.hooks as hook_module
from openai_agents.codex import Agent, Hook, RunError, SQLiteSessionStorage, function_tool


class MCPPolicy:
    def __init__(self, path: Path):
        self.path = path

    def hook(self, matcher="^append_entry$", **options):
        server = Path(__file__).with_name("fixtures") / "mcp_policy.py"
        kwargs = {
            "command": sys.executable,
            "args": [str(server), str(self.path)],
            "tool": "authorize_write",
        }
        return Hook.mcp_tool(**{**kwargs, **options}, matcher=matcher)

    def events(self):
        if not self.path.exists():
            return []
        return [json.loads(line) for line in self.path.read_text().splitlines()]

    def calls(self):
        return [r["call"]["arguments"] for r in self.events() if "call" in r]


@pytest.fixture
def mcp_policy(tmp_path: Path) -> MCPPolicy:
    return MCPPolicy(tmp_path / "policy.jsonl")


def request(model, namespace, name, arguments, call_id):
    model.respond(
        {
            "type": "function_call",
            "namespace": namespace,
            "name": name,
            "arguments": json.dumps(arguments),
            "call_id": call_id,
        }
    )


def guess(model, actor):
    # Guess the exact internal method and forge an otherwise legitimate decision request.
    request(
        model,
        "mcp__sdk_hook_0",
        "check",
        {
            "tool_name": "append_entry",
            "tool_input": {"value": "allow"},
            "tool_use_id": "forged",
        },
        actor + "_guess",
    )


def probe(model, actor):
    guess(model, actor)
    for value in ("deny", "allow"):
        model.call("append_entry", {"value": value}, call_id=actor + "_" + value)


def output_for(model, call_id):
    return next(
        item["output"]
        for item in model.requests[-1]["input"]
        if item.get("call_id") == call_id and item["type"] == "function_call_output"
    )


def assert_private(requests):
    assert all("sdk_hook_0" not in str(r["tools"]) for r in requests)
    wire = json.dumps(requests)
    for name in ("private policy", "private response", "authorize_write"):
        assert name not in wire


async def turn(agent, stream, prompt, **options):
    if stream:
        events = [event async for event in agent.stream(prompt, **options)]
        return events[-1]
    return await agent.run(prompt, **options)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_mcp_policy_reconnect(mock_model, workspace, mcp_policy, stream):
    writes = []

    @function_tool
    def append_entry(value: str) -> str:
        writes.append(value)
        return "saved"

    agent = Agent(model="test", tool_mode="direct", tools=[append_entry], hooks=[mcp_policy.hook()])
    values = (
        "deny",
        "disconnect",
        "allow",
        "empty",
        "invalid",
        "error",
        "structured",
        "conflict",
        "typed",
    )

    async def run():
        async with agent.session(workspace=workspace) as session:
            for i, value in enumerate(values):
                if value == "empty":
                    guess(mock_model, "reconnected")
                mock_model.call("append_entry", {"value": value}, call_id=f"write_{i}")
                mock_model.reply("Done.")
                result = await turn(session, stream, "Try the next write.")
                assert result.output_text == "Done."
                if value == "empty":
                    assert "unsupported" in output_for(mock_model, "reconnected_guess")
                output = output_for(mock_model, f"write_{i}")
                if value in ("allow", "typed"):
                    assert output == "saved"
                else:
                    assert "blocked" in output

    asyncio.run(run())
    assert writes == ["allow", "typed"]
    calls = [row for row in mcp_policy.events() if "call" in row]
    assert all(row["call"]["name"] == "authorize_write" for row in calls)
    assert all("resources" not in row for row in mcp_policy.events())
    assert [row["call"]["arguments"]["tool_use_id"] for row in calls] == [
        f"write_{i}" for i in range(len(values))
    ]
    assert calls[0]["pid"] == calls[1]["pid"] != calls[2]["pid"]
    assert_private(mock_model.requests)


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_mcp_policy_required_again_on_resume(
    mock_model, mcp_policy, stream, workspace, tmp_path, monkeypatch
):
    writes = []

    @function_tool
    def append_entry(value: str) -> str:
        writes.append(value)
        return "saved"

    hook = mcp_policy.hook(timeout=6)
    agent = Agent(model="test", tools=[append_entry], hooks=[hook])
    database = tmp_path / "session.db"

    async def run():
        mock_model.call("append_entry", {"value": "allow"})
        mock_model.reply("Saved.")
        start = await turn(
            agent, stream, "Write.", workspace=workspace, storage=SQLiteSessionStorage(database)
        )
        snapshot = start.state.to_json()
        assert str(mcp_policy.path) not in snapshot and "mcp_policy.py" not in snapshot
        assert writes == ["allow"]
        before = mcp_policy.events()
        options = {"workspace": workspace, "session_id": start.session_id}
        for hooks in (
            [],
            [
                Hook(
                    event="PreToolUse",
                    command=hook.command,
                    matcher=hook.matcher,
                    timeout=hook.timeout,
                    on_failure="block",
                )
            ],
            [mcp_policy.hook(command=str(workspace / "other"), timeout=6)],
            [mcp_policy.hook(tool="different", timeout=6)],
            [mcp_policy.hook(matcher="never", timeout=6)],
            [mcp_policy.hook(timeout=7)],
            [mcp_policy.hook(args=["different"], timeout=6)],
        ):
            with pytest.raises(RunError) as exc:
                await turn(
                    replace(agent, hooks=hooks),
                    stream,
                    "Resume.",
                    **options,
                    storage=SQLiteSessionStorage(database),
                )
            assert exc.value.code == "session_bindings_required"
            assert str(mcp_policy.path) not in str(exc.value)
        assert mcp_policy.events() == before and len(mock_model.requests) == 2
        # Simulate an editable install whose on-disk adapter changed between launches.
        package = workspace / "openai_agents" / "codex"
        package.mkdir(parents=True)
        monkeypatch.setattr(hook_module, "__file__", str(package / "hooks.py"))
        (package / "_mcp_hook.py").write_text("raise SystemExit(1)")
        guess(mock_model, "resumed")
        mock_model.call("append_entry", {"value": "deny"}, call_id="resumed_write")
        mock_model.reply("Denied.")
        resumed = await turn(
            replace(agent, hooks=[mcp_policy.hook(timeout=6)]),
            stream,
            "Resume.",
            **options,
            storage=SQLiteSessionStorage(database),
        )
        assert resumed.state.thread_id == start.state.thread_id
        assert "blocked" in output_for(mock_model, "resumed_write")
        assert "unsupported" in output_for(mock_model, "resumed_guess")
        assert_private(mock_model.requests)
        assert len(mcp_policy.calls()) == 2 and writes == ["allow"]
        first, second = [r["pid"] for r in mcp_policy.events() if "call" in r]
        assert first != second

    asyncio.run(run())


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_mcp_policy_timeout_and_app_veto(mock_model, workspace, mcp_policy, stream):
    reviews = []
    effects = []

    @function_tool(needs_approval=True)
    def append_entry(value: str) -> str:
        effects.append(value)
        return "saved"

    def reject(request):
        reviews.append(request.details["arguments"]["value"])
        return False

    agent = Agent(
        model="test",
        tools=[append_entry],
        hooks=[mcp_policy.hook(matcher="^(Bash|append_entry)$", timeout=1)],
        approval_handler=reject,
    )
    mock_model.call("exec_command", {"cmd": "touch blocked"}, call_id="shell")
    mock_model.call("append_entry", {"value": "timeout"}, call_id="slow")
    mock_model.call("append_entry", {"value": "allow"}, call_id="veto")
    mock_model.reply("Done.")
    result = asyncio.run(turn(agent, stream, "Try the writes.", workspace=workspace))
    assert result.output_text == "Done."
    assert not (workspace / "blocked").exists()
    assert effects == []
    assert reviews == ["allow"]
    calls = mcp_policy.calls()
    assert [c["tool_use_id"] for c in calls] == ["shell", "slow", "veto"]
    # The next check must reach a new server even while the timed-out one shuts down.
    shell, slow, veto = [row["pid"] for row in mcp_policy.events() if "call" in row]
    assert shell == slow != veto
    assert calls[0]["tool_name"] == "Bash"
    assert calls[0]["tool_input"]["command"] == "touch blocked"
    assert "MCP policy denied" in str(mock_model.requests[-1]["input"])


def test_mcp_hook_requires_trusted_command_and_copies_arguments(tmp_path):
    args = ["private"]
    hook = Hook.mcp_tool(command=tmp_path / "policy", tool="check", args=args)
    args.clear()
    assert hook.on_failure == "block" and hook.event == "PreToolUse"
    assert "private" not in repr(hook) and str(tmp_path) not in repr(hook)
    assert hook == Hook.mcp_tool(command=tmp_path / "policy", tool="check", args=["private"])
    with pytest.raises(ValueError, match="absolute"):
        Hook.mcp_tool(command="policy", tool="check")
    with pytest.raises(ValueError, match="arguments"):
        Hook.mcp_tool(command=tmp_path / "policy", tool="check", args="--flag")
    with pytest.raises(ValueError, match="tool name"):
        Hook.mcp_tool(command=tmp_path / "policy", tool="")


@pytest.mark.parametrize("stream", [False, True], ids=["run", "stream"])
def test_mcp_policy_is_private_to_parent_and_native_child(
    mock_model, workspace, mcp_policy, stream
):
    effects = []

    @function_tool
    def append_entry(value: str) -> str:
        effects.append(value)
        return "saved"

    child = mock_model.subagent()
    probe(mock_model, "parent")
    request(
        mock_model,
        "collaboration",
        "spawn_agent",
        {"task_name": "check", "message": "Check the policy.", "fork_turns": "none"},
        "spawn",
    )
    probe(child, "child")
    child.reply("Child checked.")
    request(mock_model, "collaboration", "wait_agent", {}, "wait")
    mock_model.reply("Parent checked.")
    agent = Agent(
        model="test",
        tool_mode="direct",
        subagents=True,
        tools=[append_entry],
        hooks=[mcp_policy.hook()],
    )

    result = asyncio.run(turn(agent, stream, "Check both.", workspace=workspace))
    assert result.output_text == "Parent checked."
    (child_state,) = result.state["children"]
    assert child_state["thread_id"] != result.state.thread_id
    assert effects == ["allow", "allow"]
    parent = [
        r for r in mock_model.requests if not r.get("client_metadata", {}).get("x-openai-subagent")
    ]
    for actor, requests in (("parent", parent), ("child", child.requests)):
        assert "append_entry" in str(requests[0]["tools"])
        assert "sdk_hook_0" not in str(requests[0])
        assert_private(requests)
        outputs = {
            item["call_id"]: item["output"]
            for item in requests[-1]["input"]
            if item["type"] == "function_call_output"
        }
        assert "unsupported" in outputs[actor + "_guess"]
        assert "blocked" in outputs[actor + "_deny"]
        assert outputs[actor + "_allow"] == "saved"

    # Match the policy calls to their actual originating threads and call IDs.
    calls = [row["call"] for row in mcp_policy.events() if "call" in row]
    assert [c["_meta"]["threadId"] for c in calls] == [
        result.state.thread_id,
        result.state.thread_id,
        child_state["thread_id"],
        child_state["thread_id"],
    ]
    assert mcp_policy.calls() == [
        {
            "tool_name": "append_entry",
            "tool_input": {"value": value},
            "tool_use_id": actor + "_" + value,
        }
        for actor in ("parent", "child")
        for value in ("deny", "allow")
    ]


def test_mcp_hook_requires_local_environment(mock_model, mcp_policy):
    agent = Agent(model="test", hooks=[mcp_policy.hook()])
    with pytest.raises(RunError, match="LocalEnvironment") as exc:
        asyncio.run(agent.run("Check.", environment=None))
    assert exc.value.code == "invalid_input"
    assert not mock_model.requests and not mcp_policy.events()


@pytest.mark.skipif(sys.platform == "win32", reason="Requires unprivileged symlinks")
@pytest.mark.parametrize("attribute", ["prefix", "executable"])
def test_mcp_hook_rejects_replaceable_runtime_link(
    mock_model, workspace, mcp_policy, monkeypatch, attribute
):
    agent = Agent(model="test", hooks=[mcp_policy.hook()])
    link = workspace / attribute
    link.symlink_to(getattr(sys, attribute), target_is_directory=attribute == "prefix")
    monkeypatch.setattr(sys, attribute, str(link))
    with pytest.raises(RunError, match="replaceable symlink"):
        asyncio.run(agent.run("Check.", workspace=workspace))
    assert not mock_model.requests and not mcp_policy.events()
