"""Exercise opt-in local scripts with authored fixtures and the normal Runner."""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, Mock

import pytest

from agents import Agent, RunContextWrapper, Runner, RunState, UserError
from agents.components import Plugin, Skill
from agents.experimental.components import ScriptRuntime, Skills
from agents.realtime import RealtimeAgent
from agents.sandbox import ExecResult, SandboxAgent
from agents.testing import ScriptedModel, assistant_message, function_call, scripted_sandbox_session
from tests.components.test_distribution import BODY
from tests.components.test_plugins import MANIFEST

ENTRY = "scripts/report.py"


@pytest.fixture
def package(tmp_path: Path) -> Path:
    (tmp_path / "SKILL.md").write_text(BODY)
    (tmp_path / "scripts").mkdir()
    (tmp_path / "assets").mkdir()
    (tmp_path / "assets/card.txt").write_text("Admit")
    (tmp_path / ENTRY).write_text(
        "import os, sys\nfrom pathlib import Path\n"
        "print(Path('assets/card.txt').read_text(), sys.argv[1:], os.getenv('EXAMPLE_MARKER'))"
    )
    (tmp_path / "scripts/status.mjs").write_text("console.log('ok')")
    return tmp_path


def request(script_id: str, path: str = ENTRY) -> Any:
    return function_call(
        "run_skill_script",
        {"script_id": script_id, "path": path, "args": ["two words", "--help"]},
        call_id="script",
    )


async def discover(agent: Agent[Any], name: str = "status") -> str:
    model = ScriptedModel(
        [
            [function_call("read_skill", {"skill_name": name}, call_id="read")],
            [assistant_message("ok")],
        ]
    )
    await Runner.run(agent.clone(model=model), "Read the procedure")
    assert "run_skill_script" in [t.name for t in model.calls[0].tools]
    return str(model.calls[1].input).split("Use script_id ")[1].split()[0]


@pytest.mark.asyncio
async def test_trusted_directory_executes_the_saved_bytes_only_on_request(
    package: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("EXAMPLE_MARKER", "not for scripts")
    skill = Skill.from_directory(package, allow_scripts=True)
    agent = Agent(name="Desk", skills=[skill])
    (package / ENTRY).write_text("print('replacement')")
    (package / "assets/card.txt").write_text("replacement")
    script_id = await discover(agent)
    model = ScriptedModel([[request(script_id)], [assistant_message("done")]])
    await Runner.run(agent.clone(model=model), "Render")
    assert "Admit ['two words', '--help'] None" in str(model.calls[1].input)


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
    model = ScriptedModel([[request(target.script_id(skill))], [assistant_message("done")]])
    agent = Agent(
        name="Desk",
        skills=[skill],
        model=model,
        experimental={"components": [Skills(script_runtime=target)]},
    )
    state = (await Runner.run(agent, "run")).to_state()
    state.approve(state.get_interruptions()[0])
    saved = state.to_string()
    with pytest.raises(UserError, match="pinned skill"):
        await RunState.from_string(agent.clone(experimental=None), saved)
    await Runner.run(agent, await RunState.from_string(agent, saved))
    assert "Skill script failed." in str(model.calls[-1].input)
    session.assert_complete()
    spawn.assert_not_called()


@pytest.mark.asyncio
async def test_bulk_directory_and_plugin_grants_are_scoped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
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
        key = await discover(agent, name)
        model = ScriptedModel([[request(key)], [assistant_message("done")]])
        await Runner.run(agent.clone(model=model), "run")
        assert f"ran {name}" in str(model.calls[1].input)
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
    key = await discover(agent, "store:quote")
    model = ScriptedModel([[request(key)], [assistant_message("done")]])
    await Runner.run(narrowed.clone(model=model), "run")
    assert "Unknown script" in str(model.calls[1].input)
