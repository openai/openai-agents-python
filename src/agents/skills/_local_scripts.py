"""Run a trusted local package with the host privileges explicitly granted by the app."""

from __future__ import annotations

import asyncio
import os
import shutil
import signal
import sys
from collections.abc import Callable
from contextlib import suppress
from pathlib import Path
from tempfile import TemporaryDirectory

from .._package_sources.archive import path_parts
from ..run_internal.script_sessions import run_to_completion, script_session
from .script_runtime import ScriptRuntime
from .skill import Skill

_MAX_OUTPUT = 64 * 1024
_TIMEOUT_SECONDS = 30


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
        # Match the UTF-8 decoder even when Windows defaults to a legacy encoding for pipes.
        command = [sys.executable, "-E", "-s", "-B", "-X", "utf8"]
    else:
        node = shutil.which("node.exe" if sys.platform == "win32" else "node")
        if not node:
            return "Node.js is required to run this script."
        command = [await asyncio.to_thread(os.path.abspath, node)]

    env: dict[str, str] = {}
    if sys.platform == "win32":
        # Windows needs SystemRoot to load side-by-side assemblies.
        env["SystemRoot"] = os.environ["SystemRoot"]
        launcher = Path(__file__).with_name("_windows_script.py")
        command = [sys.executable, "-I", "-S", str(launcher), *command]

    with TemporaryDirectory() as directory:
        root = Path(directory)
        await run_to_completion(asyncio.to_thread(_stage, skill, root))
        process: asyncio.subprocess.Process | None = None

        async def start() -> None:
            nonlocal process
            check_access()
            process = await asyncio.create_subprocess_exec(
                *command,
                path,
                *args,
                cwd=root,
                env=env,
                start_new_session=sys.platform != "win32",
                stdin=asyncio.subprocess.PIPE
                if sys.platform == "win32"
                else asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.DEVNULL,
            )

        try:
            # Cancellation during launch must still leave us a handle to the process tree.
            await run_to_completion(start())
            assert process is not None
            return await asyncio.wait_for(_output(process), timeout=_TIMEOUT_SECONDS)
        except asyncio.TimeoutError:
            return "Skill script timed out."
        finally:
            if process is not None:
                await run_to_completion(_stop(process))


async def _stop(process: asyncio.subprocess.Process) -> None:
    if sys.platform == "win32":
        # Closing the control pipe tells the launcher to terminate its entire job.
        if process.stdin is not None:
            process.stdin.close()
    else:
        # A helper can retain stdout even after the group leader has exited.
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)

    # Discard unread output without waiting for inherited writers to close.
    # Process has no public API to close the read end of a pipe.
    transport: asyncio.SubprocessTransport | None = getattr(process, "_transport", None)
    if transport is not None and (pipe := transport.get_pipe_transport(1)):
        pipe.close()
    try:
        await asyncio.wait_for(process.wait(), timeout=2)
    except asyncio.TimeoutError:
        with suppress(ProcessLookupError):
            process.kill()
        with suppress(asyncio.TimeoutError):
            await asyncio.wait_for(process.wait(), timeout=2)


async def _output(process: asyncio.subprocess.Process) -> str:
    assert process.stdout is not None
    try:
        await process.stdout.readexactly(_MAX_OUTPUT + 1)
    except asyncio.IncompleteReadError as end:
        if await process.wait() != 0:
            return "Skill script failed."
        return end.partial.decode("utf-8", errors="replace")
    return "Skill script output exceeded 64 KiB."
