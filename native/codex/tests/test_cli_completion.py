"""Require a terminal event from the Classic CLI client."""

from __future__ import annotations

import asyncio
import json
import sys
from collections.abc import AsyncGenerator
from pathlib import Path

import pytest

from openai_agents.classic.extensions.experimental.codex import Codex
from openai_agents.classic.extensions.experimental.codex.events import TurnCompletedEvent


@pytest.fixture
def cli(tmp_path: Path) -> Path:
    # A real subprocess reproduces clean transport EOF without a turn terminal.
    if sys.platform == "win32":
        pytest.skip("The subprocess fixture requires POSIX shebang execution.")
    executable = tmp_path / "cli"
    executable.write_text(
        f"#!{sys.executable}\n"
        "import json, sys\n"
        "terminal = sys.stdin.read()\n"
        "events = [\n"
        "    {'type': 'thread.started', 'thread_id': 'retained-thread'},\n"
        "    {'type': 'item.completed', 'item': {'id': 'answer',\n"
        "     'type': 'agent_message', 'text': 'private-partial-answer'}},\n"
        "]\n"
        "if terminal != 'missing':\n"
        "    tail = json.loads(terminal)\n"
        "    events.extend(tail if isinstance(tail, list) else [tail])\n"
        "for event in events:\n"
        "    print(json.dumps(event), flush=True)\n",
        encoding="utf-8",
    )
    executable.chmod(0o700)
    return executable


@pytest.mark.parametrize("streamed", [False, True])
def test_cli_clean_exit_without_terminal_is_incomplete(cli: Path, streamed: bool) -> None:
    async def run() -> None:
        thread = Codex(codex_path_override=str(cli)).start_thread()
        observed = []
        with pytest.raises(
            RuntimeError, match="Codex stream ended before turn completion"
        ) as caught:
            if streamed:
                turn = await thread.run_streamed("missing")
                async for event in turn.events:
                    observed.append(event)
            else:
                await thread.run("missing")
        assert str(caught.value) == "Codex stream ended before turn completion."
        assert caught.value.__cause__ is None and caught.value.__context__ is None
        assert thread.id == "retained-thread"
        if streamed:
            assert [event.type for event in observed] == ["thread.started", "item.completed"]

    asyncio.run(run())


@pytest.mark.parametrize("streamed", [False, True])
def test_cli_explicit_completion_preserves_unknown_usage(cli: Path, streamed: bool) -> None:
    async def run() -> None:
        thread = Codex(codex_path_override=str(cli)).start_thread()
        prompt = json.dumps({"type": "turn.completed"})
        if streamed:
            turn = await thread.run_streamed(prompt)
            observed = [event async for event in turn.events]
            assert isinstance(observed[-1], TurnCompletedEvent)
            assert observed[-1].usage is None
        else:
            result = await thread.run(prompt)
            assert result.final_response == "private-partial-answer"
            assert result.usage is None

    asyncio.run(run())


@pytest.mark.parametrize("streamed", [False, True])
@pytest.mark.parametrize("terminal", ["turn.failed", "error"])
def test_cli_explicit_failure_keeps_existing_behavior(
    cli: Path, streamed: bool, terminal: str
) -> None:
    async def run() -> None:
        thread = Codex(codex_path_override=str(cli)).start_thread()
        payload: dict[str, object] = {"type": terminal, "message": "explicit failure"}
        if terminal == "turn.failed":
            payload = {"type": terminal, "error": {"message": "explicit failure"}}
        prompt = json.dumps(payload)
        if streamed:
            turn = await thread.run_streamed(prompt)
            observed = []
            if terminal == "error":
                with pytest.raises(RuntimeError, match="Codex stream ended before turn completion"):
                    async for event in turn.events:
                        observed.append(event)
            else:
                observed = [event async for event in turn.events]
            assert observed[-1].type == terminal
        else:
            with pytest.raises(RuntimeError, match="explicit failure"):
                await thread.run(prompt)

    asyncio.run(run())


@pytest.mark.parametrize("streamed", [False, True], ids=["collected", "streamed"])
@pytest.mark.parametrize("terminal", [None, "turn.completed", "turn.failed"])
def test_cli_retry_error_requires_a_turn_terminal(
    cli: Path, streamed: bool, terminal: str | None
) -> None:
    async def run() -> None:
        thread = Codex(codex_path_override=str(cli), env={}).start_thread()
        retry: dict[str, object] = {"type": "error", "message": "retrying synthetic response"}
        events = [retry]
        if terminal == "turn.completed":
            events.append({"type": terminal})
        elif terminal == "turn.failed":
            events.append({"type": terminal, "error": {"message": "synthetic failure"}})
        prompt = json.dumps(events)
        if not streamed:
            # Collected turns still stop at the first error, even if retry could succeed.
            with pytest.raises(
                RuntimeError, match="^Codex stream error: retrying synthetic response$"
            ):
                await thread.run(prompt)
            assert thread.id == "retained-thread"
            return

        turn = await thread.run_streamed(prompt)
        try:
            observed = [await anext(turn.events) for _ in range(3)]
            assert [event.type for event in observed] == [
                "thread.started",
                "item.completed",
                "error",
            ]
            assert observed[-1].message == "retrying synthetic response"
            assert thread.id == "retained-thread"
            if terminal is None:
                with pytest.raises(
                    RuntimeError, match=r"^Codex stream ended before turn completion\.$"
                ):
                    await anext(turn.events)
            else:
                event = await anext(turn.events)
                assert event.type == terminal
                if terminal == "turn.failed":
                    assert event.error.message == "synthetic failure"
                with pytest.raises(StopAsyncIteration):
                    await anext(turn.events)
        finally:
            await turn.events.aclose()

    asyncio.run(asyncio.wait_for(run(), 10))


@pytest.mark.parametrize("streamed", [False, True])
def test_cli_cancellation_preserves_cancellation_and_closes_source(
    monkeypatch: pytest.MonkeyPatch, streamed: bool
) -> None:
    async def run() -> None:
        entered = asyncio.Event()
        closed = asyncio.Event()
        thread = Codex(codex_path_override="unused-controlled-transport").start_thread()

        # Suspend the transport after a partial event to control cancellation precisely.
        async def source(_args: object) -> AsyncGenerator[str, None]:
            try:
                yield json.dumps({"type": "thread.started", "thread_id": "retained-thread"})
                entered.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        monkeypatch.setattr(thread._exec, "run", source)

        async def consume() -> None:
            if streamed:
                turn = await thread.run_streamed("Continue")
                async for _ in turn.events:
                    pass
            else:
                await thread.run("Continue")

        task = asyncio.create_task(consume())
        try:
            await asyncio.wait_for(entered.wait(), 2)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(task, 2)
            assert closed.is_set()
            assert thread.id == "retained-thread"
        finally:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)

    asyncio.run(run())
