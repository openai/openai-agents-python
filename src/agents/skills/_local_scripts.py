"""Run a trusted local package with the host privileges explicitly granted by the app."""

from __future__ import annotations

import asyncio
import os
import shutil
import sys
from collections.abc import Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from .._package_sources.archive import path_parts
from ..run_internal.script_sessions import run_to_completion, script_session
from .script_runtime import ScriptRuntime
from .skill import Skill

_MAX_OUTPUT = 64 * 1024


def local_runtime() -> ScriptRuntime:
    return ScriptRuntime(
        runner=_run, runtime_id="sdk-local-v1", extensions=(".py", ".js", ".mjs", ".cjs")
    )


def _stage(skill: Skill, root: Path) -> None:
    # Use only the approved snapshot, even if the original directory has since changed.
    (root / "SKILL.md").write_text(skill.markdown, encoding="utf-8")
    for path, data in skill._files:
        file = root.joinpath(*path_parts(path))
        file.parent.mkdir(parents=True, exist_ok=True)
        with file.open("xb") as stream:
            stream.write(data)


@script_session()
async def _run(skill: Skill, path: str, args: list[str], check_access: Callable[[], None]) -> str:
    if path.endswith(".py"):
        command = [sys.executable, "-E", "-s", "-B"]
    else:
        node = shutil.which("node.exe" if os.name == "nt" else "node")
        if not node:
            return "Node.js is required to run this script."
        command = [await asyncio.to_thread(os.path.abspath, node)]

    with TemporaryDirectory() as directory:
        root = Path(directory)
        await run_to_completion(asyncio.to_thread(_stage, skill, root))
        check_access()
        process = await asyncio.create_subprocess_exec(
            *command,
            path,
            *args,
            cwd=root,
            env={},
            stdin=asyncio.subprocess.DEVNULL,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        try:
            return await asyncio.wait_for(_output(process), timeout=30)
        except asyncio.TimeoutError:
            return "Skill script timed out."
        finally:
            if process.returncode is None:
                await run_to_completion(_stop(process))


async def _stop(process: asyncio.subprocess.Process) -> None:
    try:
        process.kill()
    except ProcessLookupError:
        # The child can exit after the returncode check. We still need to drain its output.
        pass
    await process.communicate()


async def _output(process: asyncio.subprocess.Process) -> str:
    assert process.stdout is not None
    try:
        await process.stdout.readexactly(_MAX_OUTPUT + 1)
    except asyncio.IncompleteReadError as end:
        if await process.wait() != 0:
            return "Skill script failed."
        return end.partial.decode("utf-8", errors="replace")
    return "Skill script output exceeded 64 KiB."
