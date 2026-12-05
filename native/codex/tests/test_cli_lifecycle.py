"""Exercise direct child ownership across subprocess acquisition, stdin and cleanup."""

import asyncio
import json
import sys
from typing import Any

import pytest

from openai_agents.classic.exceptions import UserError
from openai_agents.classic.extensions.experimental.codex import (
    Codex,
    CodexToolOptions,
    TurnOptions,
    codex_tool,
    exec as cli,
)
from openai_agents.classic.tool_context import ToolContext


@pytest.mark.parametrize("handled", [True, False])
def test_tool_failure_waits_for_its_child(monkeypatch: pytest.MonkeyPatch, handled: bool) -> None:
    async def exercise() -> None:
        spawn = asyncio.create_subprocess_exec
        reaped = asyncio.Event()
        children: list[asyncio.subprocess.Process] = []

        async def launch(*_args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            # Keep the child alive after its failure event so EOF cannot clean it up for us.
            failure = (
                {"type": "turn.failed", "error": {"message": "failed"}}
                if handled
                else {"type": "error", "message": "broken"}
            )
            child = await spawn(
                sys.executable,
                "-c",
                "import sys, threading\n"
                "sys.stdin.read()\n"
                """print('{"type":"thread.started","thread_id":"remember"}')\n"""
                "print(sys.argv[1], flush=True)\n"
                "threading.Event().wait()\n",
                json.dumps(failure),
                **kwargs,
            )
            children.append(child)
            wait = child.wait

            async def observe_wait() -> int:
                status = await wait()
                reaped.set()
                return status

            monkeypatch.setattr(child, "wait", observe_wait)
            return child

        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        tool = codex_tool(
            CodexToolOptions(
                codex=Codex(codex_path_override="fixture", env={}),
                failure_error_function=(lambda _ctx, _exc: "handled") if handled else None,
                use_run_context_thread_id=True,
                run_context_thread_id_key="saved",
            )
        )
        payload = '{"inputs":[{"type":"text","text":"Continue","path":""}]}'
        state: dict[str, str] = {}
        context = ToolContext(
            context=state, tool_name=tool.name, tool_call_id="call", tool_arguments=payload
        )
        try:
            invocation = tool.on_invoke_tool(context, payload)
            if handled:
                assert await invocation == "handled"
            else:
                with pytest.raises(UserError, match="Codex stream error: broken"):
                    await invocation
            assert state["saved"] == "remember"
            assert reaped.is_set()
        finally:
            for child in children:
                if child.returncode is None:
                    child.kill()
                await child.wait()

    asyncio.run(asyncio.wait_for(exercise(), 10))


@pytest.mark.parametrize("phase", ["pipe", "launch", "drain", "signal"])
def test_cli_owns_child_until_reaped(monkeypatch: pytest.MonkeyPatch, phase: str) -> None:
    # The child deliberately closes or blocks its pipe and stays alive. A fake pipe
    # cannot show whether a real PID is still running when the public call returns.
    async def exercise() -> None:
        spawn = asyncio.create_subprocess_exec
        entered = asyncio.Event()
        release_launch = asyncio.Event()
        reaping = asyncio.Event()
        release_wait = asyncio.Event()
        reaped = asyncio.Event()
        signal = asyncio.Event()
        child: asyncio.subprocess.Process | None = None
        drained = False

        async def launch(*_args: Any, **kwargs: Any) -> asyncio.subprocess.Process:
            nonlocal child
            child = await spawn(
                sys.executable,
                "-c",
                "import os, signal, sys, threading\n"
                "if sys.argv[1] == 'pipe': os.close(0)\n"
                "if sys.argv[1] == 'signal': signal.signal(signal.SIGTERM, signal.SIG_IGN)\n"
                "print('ready', flush=True)\n"
                "threading.Event().wait()\n",
                phase,
                **kwargs,
            )
            assert child.stdout is not None and child.stdin is not None
            assert await child.stdout.readline() == b"ready\n"
            wait = child.wait
            drain = child.stdin.drain

            async def observe_drain() -> None:
                nonlocal drained
                drained = True
                entered.set()
                await drain()

            async def observe_wait() -> int:
                reaping.set()
                await release_wait.wait()
                result = await wait()
                reaped.set()
                return result

            monkeypatch.setattr(child.stdin, "drain", observe_drain)
            monkeypatch.setattr(child, "wait", observe_wait)
            if phase == "launch":
                entered.set()
                await release_launch.wait()
            return child

        monkeypatch.setattr(asyncio, "create_subprocess_exec", launch)
        monkeypatch.setattr(cli, "_TERMINATE_GRACE_SECONDS", 0, raising=False)
        thread = Codex(codex_path_override="fixture", env={}).start_thread()
        run = asyncio.create_task(thread.run("x" * 2_000_000, TurnOptions(signal=signal)))
        try:
            await asyncio.wait_for(entered.wait(), 5)
            if phase == "signal":
                signal.set()
            elif phase != "pipe":
                run.cancel()
            release_launch.set()
            await asyncio.wait_for(reaping.wait(), 5)
            if phase in ("launch", "drain"):
                run.cancel()
            release_wait.set()
            expected = (
                (BrokenPipeError, ConnectionResetError)
                if phase in ("pipe", "signal")
                else (asyncio.CancelledError,)
            )
            with pytest.raises(expected):
                await asyncio.wait_for(run, 5)
            assert reaped.is_set()
            assert child is not None and child.returncode is not None
            assert drained == (phase != "launch")
        finally:
            release_launch.set()
            release_wait.set()
            if child is not None:
                if child.returncode is None:
                    child.kill()
                await child.wait()
            await asyncio.gather(run, return_exceptions=True)

    asyncio.run(exercise())


def test_previously_cancelled_turn_never_starts_the_cli(monkeypatch: pytest.MonkeyPatch) -> None:
    async def unexpected_launch(*_args: Any, **_kwargs: Any) -> None:
        pytest.fail("A cancelled request must not start a process")

    async def exercise() -> None:
        monkeypatch.setattr(asyncio, "create_subprocess_exec", unexpected_launch)
        signal = asyncio.Event()
        signal.set()
        thread = Codex(codex_path_override="fixture", env={}).start_thread()
        with pytest.raises(asyncio.CancelledError):
            await thread.run("Do not send", TurnOptions(signal=signal))

    asyncio.run(exercise())
