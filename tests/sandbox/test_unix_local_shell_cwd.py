from __future__ import annotations

import subprocess
import sys
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from agents import RunConfig, Runner
from agents.items import ToolCallOutputItem
from agents.sandbox import Manifest, SandboxAgent, SandboxRunConfig
from agents.sandbox.capabilities import Shell
from agents.sandbox.entries import File
from agents.sandbox.session import SandboxSession
from agents.testing import ScriptedModel, assistant_message, function_call

if TYPE_CHECKING or sys.platform != "win32":
    from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxClient, UnixLocalSandboxSession

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="Unix local sandbox is unavailable on Windows"
)


@pytest.fixture
async def shell_session(tmp_path: Path) -> AsyncIterator[SandboxSession]:
    client = UnixLocalSandboxClient(inherit_host_environment=False)
    session = await client.create(
        manifest=Manifest(
            root=str(tmp_path / "workspace with 'quotes'"),
            entries={"data.txt": File(content=b"fixture data\n")},
        )
    )
    async with session:
        yield session


@pytest.mark.asyncio
@pytest.mark.requires_native_macos_sandbox
async def test_session_shell_list_stays_in_workspace(shell_session: SandboxSession) -> None:
    result = await shell_session.exec("pwd & wait; pwd; cat data.txt", timeout=10)

    root = shell_session.state.manifest.root
    assert result.exit_code == 0
    assert result.stdout.decode() == f"{root}\n{root}\nfixture data\n"
    assert result.stderr == b""


@pytest.mark.asyncio
@pytest.mark.requires_native_macos_sandbox
async def test_runner_shell_list_stays_in_workspace(shell_session: SandboxSession) -> None:
    command = "pwd &\nwait\npwd\ncat data.txt"
    model = ScriptedModel(
        [
            [function_call("exec_command", {"cmd": command}, call_id="shell")],
            [assistant_message("done")],
        ]
    )

    result = await Runner.run(
        SandboxAgent(name="shell-cwd", model=model, capabilities=[Shell()]),
        "Read the fixture from the workspace.",
        run_config=RunConfig(
            tracing_disabled=True, sandbox=SandboxRunConfig(session=shell_session)
        ),
    )

    output = next(item.output for item in result.new_items if isinstance(item, ToolCallOutputItem))
    assert isinstance(output, str)
    assert "Process exited with code 0\n" in output
    root = shell_session.state.manifest.root
    assert output.split("Output:\n", 1)[1] == f"{root}\n{root}\nfixture data\n"
    model.assert_complete()


def test_shell_workspace_cd_failure_stops_caller(tmp_path: Path) -> None:
    cwd, command = UnixLocalSandboxSession._shell_workspace_process_context(
        command_parts=["sh", "-c", "pwd\npwd"],
        workspace_root=tmp_path / "missing workspace",
        cwd=str(tmp_path),
    )
    result = subprocess.run(command, cwd=cwd, capture_output=True, timeout=10, check=False, env={})

    assert result.returncode != 0
    assert result.stdout == b""
    assert result.stderr
