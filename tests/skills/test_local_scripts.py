"""Exercise opt-in local scripts with authored fixtures and the normal Runner."""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agents import Agent, RunContextWrapper, Runner, RunState, UserError
from agents.plugins import Plugin
from agents.realtime import RealtimeAgent
from agents.sandbox import ExecResult, SandboxAgent
from agents.skills import ScriptRuntime, Skill, SkillConfig, _local_scripts
from agents.testing import ScriptedModel, assistant_message, function_call, scripted_sandbox_session
from tests.plugins.test_plugins import MANIFEST
from tests.skills.test_distribution import BODY

ENTRY = "scripts/report.py"


@pytest.fixture
def package(tmp_path: Path) -> Path:
    (tmp_path / "SKILL.md").write_text(BODY)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/card.txt").write_text("Café ☕", encoding="utf-8")
    (tmp_path / ENTRY).write_text(
        "import os, sys\nfrom pathlib import Path\n"
        "card = Path('assets/card.txt').read_text(encoding='utf-8')\n"
        "print(card, sys.argv[1:], os.getenv('EXAMPLE_MARKER'))"
    )
    (tmp_path / "scripts/status.mjs").write_text("console.log('ok')")
    return tmp_path


def request(name: str, path: str = ENTRY) -> Any:
    return function_call(
        "run_skill_script",
        {"skill_name": name, "path": path, "args": ["two words", "--help"]},
        call_id="script",
    )


def read(name: str) -> Any:
    return function_call("read_skill", {"skill_name": name}, call_id="read")


def test_trusted_directory_executes_the_saved_bytes_only_on_request(
    package: Path, monkeypatch: pytest.MonkeyPatch, subprocess_loop: asyncio.AbstractEventLoop
) -> None:
    monkeypatch.setenv("EXAMPLE_MARKER", "not for scripts")
    if os.name == "nt":
        with (package / ENTRY).open("a") as script:
            script.write("\nassert os.environ['SystemRoot']\n")
    skill = Skill.from_directory(package, allow_scripts=True)
    agent = Agent(name="Desk", skills=[skill])
    (package / ENTRY).write_text("print('replacement')")
    (package / "assets/card.txt").write_text("replacement")
    model = ScriptedModel([[read(skill.name)], [request(skill.name)], [assistant_message("done")]])
    subprocess_loop.run_until_complete(Runner.run(agent.clone(model=model), "Render"))
    assert model.calls[-1].input[-1]["output"].strip() == "Café ☕ ['two words', '--help'] None"


@pytest.mark.parametrize("stop", ["timeout", "cancel"])
def test_local_script_stops_helper_holding_stdout(
    package: Path,
    monkeypatch: pytest.MonkeyPatch,
    stop: str,
    subprocess_loop: asyncio.AbstractEventLoop,
) -> None:
    subprocess_loop.run_until_complete(_check_helper_shutdown(package, monkeypatch, stop))


async def _check_helper_shutdown(package: Path, monkeypatch: pytest.MonkeyPatch, stop: str) -> None:
    # The helper keeps stdout open until it exits. Its socket lets us observe both ends of its life.
    connected: asyncio.Future[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = (
        asyncio.get_running_loop().create_future()
    )

    def accept(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connected.set_result((reader, writer))

    async with await asyncio.start_server(accept, "127.0.0.1", 0) as server:
        port = server.sockets[0].getsockname()[1]
        helper = (
            "import socket\n"
            f"with socket.create_connection(('127.0.0.1', {port}), timeout=15) as sock:\n"
            "    sock.recv(1)\n"
        )
        (package / ENTRY).write_text(
            f"import subprocess, sys\nsubprocess.run([sys.executable, '-c', {helper!r}])\n"
        )
        skill = Skill.from_directory(package, allow_scripts=True)
        model = ScriptedModel(
            [[read(skill.name)], [request(skill.name)], [assistant_message("done")]]
        )
        agent = Agent(name="Desk", skills=[skill], model=model)
        if stop == "timeout":
            monkeypatch.setattr(_local_scripts, "_TIMEOUT_SECONDS", 2)
        task = asyncio.create_task(Runner.run(agent, "Render"))
        try:
            reader, _ = await asyncio.wait_for(asyncio.shield(connected), 5)
            if stop == "cancel":
                task.cancel()
            done, _ = await asyncio.wait({task}, timeout=5)
            assert task in done
            if stop == "cancel":
                with pytest.raises(asyncio.CancelledError):
                    await task
            else:
                assert (await task).final_output == "done"
                assert "Skill script timed out." in str(model.calls[-1].input)
            try:
                assert await asyncio.wait_for(reader.read(1), 2) == b""
            except ConnectionResetError:
                # Forcefully terminating a helper can reset its socket on Windows.
                pass
        finally:
            if connected.done():
                connected.result()[1].close()
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_local_execution_is_a_separate_opt_in(package: Path) -> None:
    for skill in (
        Skill.from_directory(package),
        Skill.from_directory(package, allow_resources=True),
    ):
        tools = await Agent(name="Desk", skills=[skill]).get_all_tools(
            RunContextWrapper(context=None)
        )
        assert "run_skill_script" not in [t.name for t in tools]
    invalid: Any = "false"
    with pytest.raises(TypeError, match="boolean"):
        Skill.from_directory(package, allow_scripts=invalid)
    skill = Skill.from_directory(package, allow_scripts=True)
    assert "run_skill_script" not in [
        t.name
        for t in await SandboxAgent(name="Desk", skills=[skill]).get_all_tools(
            RunContextWrapper(context=None)
        )
    ]


@pytest.mark.asyncio
async def test_explicit_environment_never_retries_on_the_host(
    package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    skill = Skill.from_directory(package, allow_scripts=True)
    session = scripted_sandbox_session(
        [{"method": "exec", "result": ExecResult(stdout=b"", stderr=b"", exit_code=1)}]
    )
    client = Mock(backend_id="test", create=AsyncMock(return_value=session), delete=AsyncMock())
    target = ScriptRuntime.sandbox(
        client=client,
        options=None,
        command=["python"],
        extensions=[".py"],
        runtime_id="test",
        needs_approval=True,
    )
    spawn = AsyncMock()
    monkeypatch.setattr(asyncio, "create_subprocess_exec", spawn)
    model = ScriptedModel([[request(skill.name)], [assistant_message("done")]])
    agent = Agent(
        name="Desk",
        skills=[skill],
        model=model,
        skill_config=SkillConfig(selected_skills=[skill.name], script_runtime=target),
    )
    state = (await Runner.run(agent, "run")).to_state()
    state.approve(state.get_interruptions()[0])
    saved = state.to_string()
    with pytest.raises(UserError, match="local execution"):
        agent.clone(skill_config=None)
    with pytest.raises(UserError, match="pinned skill"):
        await RunState.from_string(agent.clone(skill_config={"allow_scripts": False}), saved)
    await Runner.run(agent, await RunState.from_string(agent, saved))
    assert "Skill script failed." in str(model.calls[-1].input)
    session.assert_complete()
    spawn.assert_not_called()


def test_bulk_directory_and_plugin_grants_are_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, subprocess_loop: asyncio.AbstractEventLoop
) -> None:
    subprocess_loop.run_until_complete(_check_scoped_grants(tmp_path, monkeypatch))


async def _check_scoped_grants(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "skills"
    plugin = tmp_path / "plugin"
    for parent in (root, plugin / "skills"):
        for name in ("status", "quote"):
            entry = parent / name
            (entry / "scripts").mkdir(parents=True)
            (entry / "SKILL.md").write_text(BODY.replace("name: status", f"name: {name}"))
            marker = f"{'local' if parent == root else 'store'}:{name}"
            (entry / ENTRY).write_text(f"print('ran {marker}')")
    (root / "README.md").write_text("Not a skill")
    (root / "group" / "nested").mkdir(parents=True)
    (root / "group/nested/SKILL.md").write_text(BODY)
    (plugin / "plugin.json").write_text(json.dumps(MANIFEST))
    with monkeypatch.context() as context:
        spawn = AsyncMock()
        context.setattr(asyncio, "create_subprocess_exec", spawn)
        for resources in (False, True):
            reader = Agent(
                name="Reader",
                skills=Skill.from_directories(root, allow_resources=resources),
                plugins=[Plugin.from_directory(plugin, allow_resources=resources)],
            )
            assert "run_skill_script" not in [
                t.name for t in await reader.get_all_tools(RunContextWrapper(context=None))
            ]
        skills = Skill.from_directories(root, source="local", allow_scripts=True)
        assert [s.name for s in skills] == ["quote", "status"]
        store = Plugin.from_directory(plugin, alias="store", allow_scripts=True)
        assert len(store.skills) == 2 and not store.skipped
        agent = Agent(name="Assistant", skills=skills, plugins=[store])
        for other in (
            SandboxAgent(name="Sandbox", skills=skills, plugins=[store]),
            RealtimeAgent(name="Voice", skills=skills, plugins=[store]),
        ):
            assert "run_skill_script" not in [
                t.name for t in await other.get_all_tools(RunContextWrapper(context=None))
            ]
        spawn.assert_not_called()
    for name in ("local:status", "store:status", "store:quote", "local:quote"):
        model = ScriptedModel([[read(name)], [request(name)], [assistant_message("done")]])
        await Runner.run(agent.clone(model=model), "run")
        assert f"ran {name}" in str(model.calls[-1].input)
    disabled = ScriptRuntime.sandbox(
        client=Mock(backend_id="test"),
        options=None,
        command=["python"],
        extensions=[".py"],
        runtime_id="off",
        allowed_scripts=[],
    )
    narrowed = agent.clone(
        plugins=[
            Plugin.from_directory(
                plugin, alias="store", allow_scripts=True, script_runtime=disabled
            )
        ]
    )
    name = "store:quote"
    model = ScriptedModel([[read(name)], [request(name)], [assistant_message("done")]])
    await Runner.run(narrowed.clone(model=model), "run")
    assert "Unknown script" in str(model.calls[-1].input)


@pytest.mark.asyncio
async def test_partial_config_change_keeps_local_execution_disabled(package: Path) -> None:
    skill = Skill.from_directory(package, allow_scripts=True)
    agent = Agent(
        name="Desk", skills=[skill], skill_config={"allow_resources": False, "allow_scripts": False}
    )
    assert agent.skill_config is not None
    compact = agent.clone(skill_config=agent.skill_config.replace(catalog="compact"))
    context = RunContextWrapper(context=None)
    assert [t.name for t in await compact.get_all_tools(context)] == ["read_skill", "list_skills"]
    assert [t.name for t in await agent.get_all_tools(context)] == ["read_skill"]
    with pytest.raises(UserError, match="requires a script_runtime"):
        agent.skill_config.replace(allow_scripts=True)
