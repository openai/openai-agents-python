from __future__ import annotations

import asyncio
import contextlib
import os
import sys
from pathlib import Path
from typing import Any

import pytest

from agents.extensions.experimental.codex import Codex, ThreadStartedEvent, TurnOptions
from agents.extensions.experimental.codex.exec import find_codex_path

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Requires a Windows batch launcher")

# Only the test can release this child early if stopping the turn leaves it alive.
_FAKE_CODEX = """
import json, os, socket
with socket.create_connection(("127.0.0.1", {port}), timeout=60) as connection:
    print(json.dumps(dict(type="thread.started", thread_id=str(os.getpid()))), flush=True)
    connection.sendall(str(os.getpid()).encode() + b"\\n")
    connection.recv(1)
"""

# Hold the helper until this same event loop answers, then invoke the real Windows utility.
_WAIT_FOR_LOOP = """
import socket, subprocess, sys
with socket.create_connection(("127.0.0.1", int(sys.argv[1])), timeout=10) as connection:
    if connection.recv(1) != b"x":
        sys.exit(1)
sys.exit(subprocess.call(sys.argv[2:]))
"""


@pytest.mark.parametrize(
    "stop", ["prompt", "signal", "idle-timeout", "cancellation", "aclose", "responsive"]
)
def test_stopping_run_stops_codex_started_by_batch_launcher(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    # Importing Modal installs a selector event loop policy, which cannot start subprocesses.
    loop = asyncio.ProactorEventLoop()
    try:
        loop.run_until_complete(_assert_stop_ends_codex(tmp_path, monkeypatch, stop))
    finally:
        loop.run_until_complete(loop.shutdown_asyncgens())
        loop.run_until_complete(loop.shutdown_default_executor())
        loop.close()


async def _assert_stop_ends_codex(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stop: str
) -> None:
    connections: list[asyncio.StreamWriter] = []
    connected: asyncio.Future[asyncio.StreamReader] = asyncio.get_running_loop().create_future()
    loop_answered = asyncio.Event()
    helper_started = asyncio.Event()

    def connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        connections.append(writer)
        if not connected.done():
            connected.set_result(reader)

    async def answer(_reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        try:
            await helper_started.wait()
            loop_answered.set()
            writer.write(b"x")
            await writer.drain()
        finally:
            writer.close()

    async with contextlib.AsyncExitStack() as stack:
        server = await stack.enter_async_context(
            await asyncio.start_server(connect, "127.0.0.1", 0)
        )
        port = server.sockets[0].getsockname()[1]
        (tmp_path / "fake_codex.py").write_text(_FAKE_CODEX.format(port=port), encoding="utf-8")
        launcher = tmp_path / "codex.cmd"
        launcher.write_text(f'@"{sys.executable}" "%~dp0fake_codex.py" %*\n', encoding="utf-8")
        monkeypatch.delenv("CODEX_PATH", raising=False)
        monkeypatch.setenv("PATH", str(tmp_path), prepend=os.pathsep)
        assert Path(find_codex_path()).samefile(launcher)

        if stop == "responsive":
            heartbeat = await stack.enter_async_context(
                await asyncio.start_server(answer, "127.0.0.1", 0)
            )
            heartbeat_port = str(heartbeat.sockets[0].getsockname()[1])
            create = asyncio.create_subprocess_exec

            async def start(program: str, *args: str, **kwargs: Any) -> asyncio.subprocess.Process:
                if Path(program).name.lower() == "taskkill.exe":
                    process = await create(
                        sys.executable,
                        "-c",
                        _WAIT_FOR_LOOP,
                        heartbeat_port,
                        program,
                        *args,
                        **kwargs,
                    )
                    helper_started.set()
                    return process
                return await create(program, *args, **kwargs)

            monkeypatch.setattr(asyncio, "create_subprocess_exec", start)

        task = asyncio.create_task(_stop_turn(stop, connected))
        try:
            done, _ = await asyncio.wait({task}, timeout=20)
            assert task in done, "Stopping the turn waited for the child to exit on its own."
            await task
            if stop == "responsive":
                assert loop_answered.is_set(), "The loop did not progress during tree cleanup."
        finally:
            server.close()
            helper_started.set()
            for writer in connections:
                writer.close()
            if not task.done():
                task.cancel()
            done, _ = await asyncio.wait({task}, timeout=10)
            assert task in done, "The turn failed to finish even after releasing the child."
            await asyncio.gather(task, return_exceptions=True)


async def _stop_turn(stop: str, connected: asyncio.Future[asyncio.StreamReader]) -> None:
    import _winapi

    signal = asyncio.Event()
    options = TurnOptions(
        signal=signal if stop == "signal" else None,
        idle_timeout_seconds=5 if stop == "idle-timeout" else None,
    )
    prompt = "x" * (4 * 1024 * 1024) if stop == "prompt" else "hello"
    turn = await Codex().start_thread().run_streamed(prompt, options)
    async with contextlib.aclosing(turn.events) as stream:
        if stop == "prompt":
            # The child never reads stdin. Get its PID without waiting for a stream event.
            read = asyncio.ensure_future(anext(stream))
            reader = await connected
            child_pid = int(await reader.readline())
            assert not read.done()
        else:
            first = await anext(stream)
            assert isinstance(first, ThreadStartedEvent)
            child_pid = int(first.thread_id)
        child = _winapi.OpenProcess(_winapi.SYNCHRONIZE, False, child_pid)
        try:
            assert _winapi.WaitForSingleObject(child, 0) == _winapi.WAIT_TIMEOUT
            if stop == "signal":
                signal.set()
                with pytest.raises(RuntimeError, match="Codex exec exited with code"):
                    await anext(stream)
            elif stop == "idle-timeout":
                with pytest.raises(RuntimeError, match="Codex stream idle"):
                    await anext(stream)
            elif stop in ("cancellation", "prompt"):
                if stop == "cancellation":
                    read = asyncio.ensure_future(anext(stream))
                # Run the pending read up to its first suspension before cancelling it.
                asyncio.get_running_loop().call_soon(read.cancel)
                with pytest.raises(asyncio.CancelledError):
                    await read
            else:
                await stream.aclose()

            # Poll the stable handle under the outer deadline, so cancellation can close it safely.
            while (status := _winapi.WaitForSingleObject(child, 0)) == _winapi.WAIT_TIMEOUT:
                await asyncio.sleep(0.01)
            assert status == _winapi.WAIT_OBJECT_0
        finally:
            _winapi.CloseHandle(child)
