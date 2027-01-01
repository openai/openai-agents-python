"""Exercise the provider wire boundary, including queued handles and process streams."""

from __future__ import annotations

import asyncio
import io
import sys
import tarfile
from collections.abc import AsyncIterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, NoReturn
from unittest.mock import AsyncMock, MagicMock

import pytest

from agents import RunConfig, Runner
from agents.extensions.sandbox import DaytonaV2SandboxClient
from agents.extensions.sandbox.daytona import (
    DEFAULT_DAYTONA_WORKSPACE_ROOT,
    DaytonaSandboxClientOptions,
    DaytonaSandboxResources,
    DaytonaSandboxSessionState,
    DaytonaV2SandboxClientOptions,
    DaytonaV2SandboxSession,
    DaytonaV2SandboxSessionState,
    v2,
)
from agents.sandbox import Manifest, SandboxAgent, SandboxRunConfig
from agents.sandbox.capabilities import Shell
from agents.sandbox.capabilities.tools import (
    ExecCommandArgs,
    ExecCommandTool,
    WriteStdinArgs,
    WriteStdinTool,
)
from agents.sandbox.entries import LocalFile
from agents.sandbox.errors import (
    ExecTimeoutError,
    ExecTransportError,
    ExposedPortUnavailableError,
    PtySessionNotFoundError,
    WorkspaceArchiveReadError,
    WorkspaceStartError,
)
from agents.sandbox.session import CallbackSink, Instrumentation, SandboxSessionState
from agents.sandbox.snapshot import LocalSnapshot, NoopSnapshot
from agents.sandbox.util.retry import iter_exception_chain
from agents.testing import ScriptedModel, function_call
from tests.test_responses import get_final_output_message

pytestmark = pytest.mark.asyncio


class _CreateTimeout(Exception):
    pass


class _CreateDisconnect(Exception):
    pass


class _RequestTimeout(Exception):
    pass


class _Conflict(Exception):
    pass


class _TerminalError(Exception):
    state = "error"
    sandbox_id = "failed-id"


class _Missing(Exception):
    pass


@pytest.fixture
def cloud(monkeypatch: pytest.MonkeyPatch) -> Any:
    # Scripted sandbox sessions cannot simulate provider acquisition and reconnection.
    sandbox = SimpleNamespace(
        id="sbx-1",
        state="started",
        start_pending=False,
        wait=AsyncMock(),
        start=AsyncMock(),
        resume=AsyncMock(),
        stop=AsyncMock(),
        delete=AsyncMock(),
        refresh_data=AsyncMock(),
        ports=SimpleNamespace(signed_preview_link=AsyncMock()),
        exec=AsyncMock(
            return_value=SimpleNamespace(reason="exited", exit_code=0, stdout="/ok", stderr="")
        ),
        fs=SimpleNamespace(mkdir=AsyncMock(), read_bytes=AsyncMock(), write_bytes=AsyncMock()),
        process=SimpleNamespace(start=AsyncMock()),
        pty=SimpleNamespace(attach=AsyncMock()),
    )
    api = SimpleNamespace(
        create=AsyncMock(return_value=sandbox),
        get=AsyncMock(return_value=sandbox),
        delete=AsyncMock(),
        images=SimpleNamespace(pull=AsyncMock(return_value=SimpleNamespace(id="img_1"))),
    )
    root = SimpleNamespace(v2=api, close=AsyncMock())
    monkeypatch.setitem(
        sys.modules,
        "daytona",
        SimpleNamespace(
            AsyncDaytona=lambda config: root,
            DaytonaConfig=SimpleNamespace,
            DaytonaNotFoundError=_Missing,
            DaytonaTimeoutError=TimeoutError,
        ),
    )
    monkeypatch.setitem(
        sys.modules,
        "daytona.v2",
        SimpleNamespace(
            QueueTimeoutError=TimeoutError,
            RequestTimeoutError=_RequestTimeout,
            ConflictError=_Conflict,
            SandboxTerminalStateError=_TerminalError,
            SandboxCreateConnectionError=_CreateDisconnect,
            SandboxCreateRequestTimeoutError=_CreateTimeout,
            NotFoundError=_Missing,
            Resources=SimpleNamespace,
            TerminalSize=SimpleNamespace,
        ),
    )
    return root


async def test_runner_default_create_and_cleanup(cloud: Any) -> None:
    agent = SandboxAgent(
        name="worker", capabilities=[], model=ScriptedModel([[get_final_output_message("ok")]])
    )
    async with DaytonaV2SandboxClient() as client:
        result = await Runner.run(
            agent,
            "go",
            run_config=RunConfig(
                sandbox=SandboxRunConfig(client=client, snapshot=NoopSnapshot(id="n"))
            ),
        )
    assert result.final_output == "ok"
    assert cloud.v2.create.await_args.args == (None,)
    backend = cloud.v2.create.return_value
    assert backend.exec.await_args_list[0].args == (
        f"mkdir -p -- {DEFAULT_DAYTONA_WORKSPACE_ROOT}",
    )
    backend.delete.assert_awaited_once()
    cloud.close.assert_awaited_once()


async def test_create_exec_and_reconnect(cloud: Any) -> None:
    api = cloud.v2
    backend = api.create.return_value
    async with DaytonaV2SandboxClient(api_key="test-only") as client:
        config = SandboxRunConfig(
            client=client,
            options={
                "image": "python:3.12",
                "pause_on_exit": True,
                "auto_stop_interval": 2,
                "timeout_seconds": 3600,
                "start_timeout": 20,
                "env_vars": {"FLAG": "1"},
                "resources": DaytonaSandboxResources(cpu=1, memory=2, disk=4),
            },
        )
        assert isinstance(config.options, DaytonaV2SandboxClientOptions)
        session = await client.create(options=config.options)
        assert isinstance(session._inner, DaytonaV2SandboxSession)
        api.images.pull.assert_awaited_once_with("python:3.12", timeout=60)
        assert api.create.await_args.args == ("img_1",)
        params = api.create.await_args.kwargs
        assert params["resources"].memory_mib == 2048
        assert params["resources"].disk_mib == 4096
        assert params["persistent"]
        assert params["lifecycle_policy"] == {
            "timeout_seconds": 3600,
            "on_timeout": "stop",
            "idle_expiry_seconds": 120,
            "on_idle_timeout": "stop",
        }
        await session.start()
        backend.exec.return_value = SimpleNamespace(
            reason="exited", stdout="out", stderr="err", exit_code=3
        )
        result = await session.exec("echo", "$HOME", shell=False, timeout=3)
        assert (result.stdout, result.stderr, result.exit_code) == (b"out", b"err", 3)
        backend.exec.assert_awaited_with(
            argv=["echo", "$HOME"],
            cwd=DEFAULT_DAYTONA_WORKSPACE_ROOT,
            env={"FLAG": "1"},
            timeout=3,
            execution_timeout=3,
        )
        backend.exec.return_value = SimpleNamespace(reason="timed_out", exit_code=None)
        with pytest.raises(ExecTimeoutError):
            await session.exec("sleep 1")
        await session.shutdown()
        backend.stop.assert_awaited_once()
        saved = client.serialize_session_state(session.state)
        assert "test-only" not in str(saved)
        assert isinstance(SandboxSessionState.parse(saved), DaytonaV2SandboxSessionState)
        state = client.deserialize_session_state(saved)
        backend.state = "stopped"
        resumed = await client.resume(state)
        backend.start.assert_awaited_once_with(timeout=20, queue_timeout_seconds=20)
        assert resumed.state.sandbox_id == "sbx-1"
        assert resumed.state.workspace_root_ready
        api.create.assert_awaited_once()


async def test_legacy_and_saved_inputs_fail_before_allocation(cloud: Any) -> None:
    client = DaytonaV2SandboxClient()
    old = DaytonaSandboxSessionState(
        manifest=Manifest(), snapshot=NoopSnapshot(id="n"), sandbox_id="old"
    )
    with pytest.raises(TypeError):
        await client.resume(old)
    with pytest.raises(ValueError):
        SandboxRunConfig(client=client, options=DaytonaSandboxClientOptions().model_dump())
    manifest = Manifest(entries={"input": LocalFile(src=Path("input.txt"), ephemeral=True)})
    session = await client.create(manifest=manifest)
    saved = client.deserialize_session_state(client.serialize_session_state(session.state))
    with pytest.raises(ValueError, match="trusted manifest"):
        await client.resume(saved)
    cloud.v2.get.assert_not_awaited()
    cloud.v2.create.assert_awaited_once()


async def test_recreate_only_after_missing_lookup(cloud: Any) -> None:
    client = DaytonaV2SandboxClient()
    api = cloud.v2
    initial = await client.create(
        options=DaytonaV2SandboxClientOptions(name="same", sandbox_snapshot_name="registered")
    )
    key = api.create.await_args.kwargs["idempotency_key"]
    api.get.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await client.resume(initial.state)
    api.create.assert_awaited_once()
    api.get.side_effect = _Missing()
    api.create.return_value.id = "sbx-2"
    replacement = await client.resume(initial.state)
    assert replacement.state.sandbox_id == "sbx-2"
    assert initial.state.sandbox_id == "sbx-1"
    assert api.create.await_args.args == ("registered",)
    assert api.create.await_args.kwargs["name"] == "same"
    assert api.create.await_args.kwargs["idempotency_key"] != key
    api.images.pull.assert_not_awaited()


@pytest.mark.parametrize(
    ("transition", "settled"),
    [("stopping", "stopped"), ("pausing", "paused"), ("pausing", "started")],
)
async def test_resume_waits_for_transition_before_deciding_to_wake(
    cloud: Any, transition: str, settled: str
) -> None:
    client = DaytonaV2SandboxClient()
    original = await client.create(options=DaytonaV2SandboxClientOptions(pause_on_exit=True))
    assert cloud.v2.create.await_args.kwargs["lifecycle_policy"] == {"on_timeout": "stop"}
    backend = cloud.v2.get.return_value
    backend.state = transition
    backend.pause = AsyncMock()

    async def settle(*, until: tuple[str, ...], timeout: int) -> None:
        assert settled in until
        backend.state = settled

    backend.wait.side_effect = settle
    resumed = await client.resume(original.state)
    assert resumed.state.sandbox_id == original.state.sandbox_id
    backend.wait.assert_awaited_once()
    assert backend.start.await_count == int(settled == "stopped")
    assert backend.resume.await_count == int(settled == "paused")
    backend.stop.assert_not_awaited()
    backend.pause.assert_not_awaited()
    backend.delete.assert_not_awaited()
    cloud.v2.create.assert_awaited_once()


@pytest.mark.parametrize("cancel", [False, True])
async def test_resume_abandons_accepted_start_on_wait_timeout(cloud: Any, cancel: bool) -> None:
    client = DaytonaV2SandboxClient()
    original = await client.create(options=DaytonaV2SandboxClientOptions(pause_on_exit=True))
    backend = cloud.v2.get.return_value
    backend.state = "stopped"
    accepted = asyncio.Event()
    timeout = asyncio.Event()

    async def start(**kwargs: Any) -> None:
        backend.start_pending = True
        accepted.set()
        await timeout.wait()
        raise _RequestTimeout()

    backend.start.side_effect = start
    if cancel:
        backend.stop.side_effect = TimeoutError()
    pending = asyncio.create_task(client.resume(original.state))
    await accepted.wait()
    if cancel:
        pending.cancel()
    timeout.set()
    with pytest.raises(asyncio.CancelledError if cancel else _RequestTimeout):
        await pending
    backend.stop.assert_awaited_once_with(timeout=original.state.timeouts.cleanup_s)
    backend.delete.assert_not_awaited()
    cloud.v2.create.assert_awaited_once()


async def test_conflicting_resume_does_not_release_the_winning_start(cloud: Any) -> None:
    client = DaytonaV2SandboxClient()
    original = await client.create(options=DaytonaV2SandboxClientOptions(pause_on_exit=True))
    backend = cloud.v2.get.return_value
    backend.state = "stopped"
    accepted = asyncio.Event()
    finish = asyncio.Event()

    async def start(**kwargs: Any) -> None:
        if accepted.is_set():
            raise _Conflict()
        accepted.set()
        await finish.wait()
        backend.state = "started"

    backend.start.side_effect = start
    winner = asyncio.create_task(client.resume(original.state))
    await accepted.wait()
    try:
        with pytest.raises(_Conflict):
            await DaytonaV2SandboxClient().resume(original.state)
    finally:
        finish.set()
        session = await winner
    assert session.state.sandbox_id == original.state.sandbox_id
    backend.stop.assert_not_awaited()
    backend.delete.assert_not_awaited()
    cloud.v2.create.assert_awaited_once()
    await client.delete(session)
    backend.stop.assert_awaited_once()


async def test_start_timeout_does_not_replace_or_resubmit_pending_start(cloud: Any) -> None:
    client = DaytonaV2SandboxClient()
    session = await client.create(options=DaytonaV2SandboxClientOptions(pause_on_exit=True))
    backend = cloud.v2.get.return_value
    backend.state = "stopped"
    backend.start.side_effect = _RequestTimeout()
    with pytest.raises(_RequestTimeout):
        await client.resume(session.state)
    backend.start_pending = True
    backend.wait.side_effect = _RequestTimeout()
    with pytest.raises(_RequestTimeout):
        await client.resume(session.state)
    backend.start.assert_awaited_once()
    backend.wait.assert_awaited_once_with(timeout=60)
    backend.stop.assert_not_awaited()
    cloud.v2.create.assert_awaited_once()
    backend.delete.assert_not_awaited()


async def test_queue_wait_failure_deletes_owned_handle(cloud: Any) -> None:
    backend = cloud.v2.create.return_value
    backend.state = "queued"
    backend.wait.side_effect = TimeoutError("waiting")
    backend.delete.side_effect = RuntimeError("cleanup")
    with pytest.raises(TimeoutError, match="waiting"):
        await DaytonaV2SandboxClient().create(
            options=DaytonaV2SandboxClientOptions(create_timeout=7)
        )
    assert cloud.v2.create.await_args.kwargs["create_timeout_seconds"] == 7
    backend.wait.assert_awaited_once_with(timeout=7)
    backend.delete.assert_awaited_once()


async def test_cancel_before_handle_arrives(cloud: Any) -> None:
    accepted = asyncio.Event()
    release = asyncio.Event()
    backend = cloud.v2.create.return_value

    async def delayed(*args: object, **kwargs: object) -> Any:
        accepted.set()
        await release.wait()
        return backend

    cloud.v2.create.side_effect = delayed
    task = asyncio.create_task(DaytonaV2SandboxClient().create())
    await accepted.wait()
    task.cancel()
    release.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    backend.delete.assert_awaited_once()


async def test_failed_context_entry_deletes_new_backend_only(cloud: Any) -> None:
    client = DaytonaV2SandboxClient()
    session = await client.create(options=DaytonaV2SandboxClientOptions(pause_on_exit=True))
    backend = cloud.v2.create.return_value
    backend.exec.side_effect = RuntimeError("startup")
    with pytest.raises(WorkspaceStartError):
        async with session:
            pytest.fail("unexpected startup")
    backend.delete.assert_awaited_once()
    backend.stop.assert_not_awaited()


async def test_files_and_private_port(cloud: Any) -> None:
    session = await DaytonaV2SandboxClient().create(
        options=DaytonaV2SandboxClientOptions(exposed_ports=(8080,))
    )
    backend = cloud.v2.create.return_value
    await session.write(Path("file"), io.BytesIO(b"hello"))
    backend.fs.write_bytes.assert_awaited_once_with(
        f"{DEFAULT_DAYTONA_WORKSPACE_ROOT}/file", b"hello"
    )
    backend.fs.read_bytes.return_value = b"hello"
    assert (await session.read(Path("file"))).read() == b"hello"
    backend.exec.return_value.stdout = "!aGU=\n"
    assert await session.read_bounded(Path("file"), max_bytes=2) == b"he"
    backend.fs.read_bytes.assert_awaited_once()
    # The oldest frames were evicted, leaving a decodable tail.
    backend.exec.return_value.stdout = "aGU=\n"
    with pytest.raises(WorkspaceArchiveReadError) as read_error:
        await session.read_bounded(Path("file"), max_bytes=4096)
    assert read_error.value.context["reason"] == "bounded_read_wire_limit"
    backend.fs.write_bytes.assert_awaited_once()
    backend.ports.signed_preview_link.return_value.url = "https://private.example/"
    assert (await session.resolve_exposed_port(8080)).host == "private.example"
    backend.ports.signed_preview_link.side_effect = RuntimeError("sensitive")
    with pytest.raises(ExposedPortUnavailableError) as exc:
        await session.resolve_exposed_port(8080)
    assert exc.value.__context__ is None


@pytest.mark.parametrize(("tty", "exit_code"), [(False, 2), (True, 2), (False, None)])
async def test_process_output_and_cleanup(cloud: Any, tty: bool, exit_code: int | None) -> None:
    session = await DaytonaV2SandboxClient().create()
    backend = cloud.v2.create.return_value

    async def logs(*, encoding: str) -> AsyncIterator[Any]:
        assert encoding == "base64"
        yield SimpleNamespace(type="log", frame=SimpleNamespace(data="b2s="))

    process = SimpleNamespace(
        stream_logs=logs,
        wait=AsyncMock(return_value=SimpleNamespace(exit_code=exit_code)),
        delete=AsyncMock(),
    )
    backend.process.start.return_value = process
    connection = MagicMock(handle=process, close=AsyncMock())
    connection.__aiter__.return_value = [b"ok"]
    backend.pty.attach.return_value = connection
    update = await session.pty_exec_start("cmd", tty=tty)
    assert (update.output, update.exit_code, update.process_id) == (b"ok", exit_code, None)
    process.wait.assert_awaited_once()
    process.delete.assert_awaited_once()
    if tty:
        connection.close.assert_awaited_once()


@pytest.mark.parametrize("during_wait", [False, True])
async def test_process_transport_failure_does_not_replay_command(
    cloud: Any, during_wait: bool
) -> None:
    session = await DaytonaV2SandboxClient().create()
    backend = cloud.v2.create.return_value

    async def logs(*, encoding: str) -> AsyncIterator[Any]:
        yield SimpleNamespace(type="log", frame=SimpleNamespace(data="b2s="))
        if not during_wait:
            raise ConnectionError("private provider details")

    process = SimpleNamespace(
        stream_logs=logs,
        wait=AsyncMock(side_effect=ConnectionError("private provider details")),
        delete=AsyncMock(),
    )
    backend.process.start.return_value = process
    with pytest.raises(ExecTransportError) as exc:
        await ExecCommandTool(session=session).run(ExecCommandArgs(cmd="perform-work"))
    assert exc.value.retryable is False
    assert exc.value.__context__ is exc.value.__cause__ is exc.value.cause is None
    assert "private provider details" not in repr(exc.value)
    backend.process.start.assert_awaited_once()
    backend.exec.assert_not_awaited()
    assert process.wait.await_count == int(during_wait)
    await session.pty_terminate_all()
    process.delete.assert_awaited_once()


@pytest.mark.parametrize(
    ("chars", "during_write"), [("", False), ("input", False), ("input", True)]
)
async def test_pty_disconnect_after_first_update_releases_process(
    cloud: Any, chars: str, during_write: bool
) -> None:
    session = await DaytonaV2SandboxClient().create()
    disconnect = asyncio.Event()
    disconnected = asyncio.Event()

    async def chunks() -> AsyncIterator[bytes]:
        yield b"ready"
        await disconnect.wait()
        disconnected.set()
        raise ConnectionError("private provider details")

    async def write(data: str) -> None:
        disconnect.set()
        await disconnected.wait()
        raise ConnectionError("private write details")

    process = SimpleNamespace(wait=AsyncMock(), delete=AsyncMock())
    connection = MagicMock(handle=process, close=AsyncMock(), write=AsyncMock(side_effect=write))
    connection.__aiter__.side_effect = chunks
    cloud.v2.create.return_value.pty.attach.return_value = connection
    first = await session.pty_exec_start("run", tty=True, yield_time_s=0)
    assert first.process_id is not None
    assert first.output == b"ready"
    if not during_write:
        disconnect.set()
        await disconnected.wait()
    with pytest.raises(ExecTransportError, match="Daytona") as exc:
        await session.pty_write_stdin(session_id=first.process_id, chars=chars)
    assert exc.value.__context__ is None
    assert connection.write.await_count == int(during_write)
    process.wait.assert_not_awaited()
    connection.close.assert_awaited_once()
    process.delete.assert_awaited_once()
    with pytest.raises(PtySessionNotFoundError):
        await session.pty_write_stdin(session_id=first.process_id, chars="")
    await session.pty_terminate_all()
    process.delete.assert_awaited_once()


@pytest.mark.parametrize("frames", [("YWJj", "ZGU="), ("YWJjZGVmZw==",)])
async def test_process_log_overflow_stops_reading_before_wait_or_retry(
    cloud: Any, monkeypatch: pytest.MonkeyPatch, frames: tuple[str, ...]
) -> None:
    monkeypatch.setattr(v2, "_PTY_OUTPUT_LIMIT_BYTES", 4)
    session = await DaytonaV2SandboxClient().create()
    backend = cloud.v2.create.return_value

    async def logs(*, encoding: str) -> AsyncIterator[Any]:
        for data in frames:
            yield SimpleNamespace(type="log", frame=SimpleNamespace(data=data))
        pytest.fail("The reader should stop at the first excess byte.")

    process = SimpleNamespace(stream_logs=logs, wait=AsyncMock(), delete=AsyncMock())
    backend.process.start.return_value = process
    with pytest.raises(ExecTransportError, match="output limit") as exc:
        await session.pty_exec_start("run", max_output_tokens=1)
    assert exc.value.context["reason"] == "output_limit_exceeded"
    assert exc.value.retryable is False
    assert exc.value.__context__ is None
    backend.exec.assert_not_awaited()
    process.wait.assert_not_awaited()
    process.delete.assert_awaited_once()


async def test_shell_reports_overflow_and_continues_run(
    cloud: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(v2, "_PTY_OUTPUT_LIMIT_BYTES", 4)
    model = ScriptedModel(
        [
            [
                function_call(
                    "exec_command", {"cmd": "run", "max_output_tokens": 1}, call_id="large"
                )
            ],
            [get_final_output_message("recovered")],
        ]
    )
    agent = SandboxAgent(name="worker", capabilities=[Shell()], model=model)

    async def logs(*, encoding: str) -> AsyncIterator[Any]:
        yield SimpleNamespace(type="log", frame=SimpleNamespace(data="YWJjZGU="))

    process = SimpleNamespace(stream_logs=logs, delete=AsyncMock())
    backend = cloud.v2.create.return_value
    backend.process.start.return_value = process
    async with DaytonaV2SandboxClient() as client:
        result = await Runner.run(
            agent,
            "go",
            run_config=RunConfig(
                sandbox=SandboxRunConfig(client=client, snapshot=NoopSnapshot(id="n"))
            ),
        )
    assert result.final_output == "recovered"
    output = model.calls[1].input[-1]["output"]
    assert "output limit" in output and "file" in output
    assert "abcde" not in output
    backend.process.start.assert_awaited_once()
    process.delete.assert_awaited_once()


@pytest.mark.parametrize("use_tool", [False, True])
async def test_pty_overflow_cleans_up_without_polling(
    cloud: Any, monkeypatch: pytest.MonkeyPatch, use_tool: bool
) -> None:
    monkeypatch.setattr(v2, "_PTY_OUTPUT_LIMIT_BYTES", 4)
    session = await DaytonaV2SandboxClient().create()
    resume = asyncio.Event()
    deleted = asyncio.Event()

    async def chunks() -> AsyncIterator[bytes]:
        yield b"abcd"
        await resume.wait()
        yield b"1234"
        yield b"5"

    process = SimpleNamespace(wait=AsyncMock(), delete=AsyncMock(side_effect=deleted.set))
    connection = MagicMock(handle=process, close=AsyncMock(), write=AsyncMock())
    connection.__aiter__.side_effect = chunks
    cloud.v2.create.return_value.pty.attach.return_value = connection
    first = await session.pty_exec_start("run", tty=True, yield_time_s=0)
    assert first.output == b"abcd"
    assert first.process_id is not None
    resume.set()
    await asyncio.wait_for(deleted.wait(), timeout=3)
    if use_tool:
        output = await WriteStdinTool(session=session).run(
            WriteStdinArgs(session_id=first.process_id, chars="input")
        )
        assert "output limit" in output and "file" in output
        assert "Process running" not in output
    else:
        with pytest.raises(ExecTransportError, match="output limit"):
            await session.pty_write_stdin(session_id=first.process_id, chars="input")
    connection.write.assert_not_awaited()
    process.wait.assert_not_awaited()
    with pytest.raises(PtySessionNotFoundError):
        await session.pty_write_stdin(session_id=first.process_id, chars="")
    await session.pty_terminate_all()
    connection.close.assert_awaited_once()
    process.delete.assert_awaited_once()


async def test_pty_drain_joins_inflight_overflow_cleanup(
    cloud: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(v2, "_PTY_OUTPUT_LIMIT_BYTES", 4)
    session = await DaytonaV2SandboxClient().create()
    deleting = asyncio.Event()
    release = asyncio.Event()

    async def delete() -> None:
        deleting.set()
        await release.wait()

    process = SimpleNamespace(delete=AsyncMock(side_effect=delete))
    connection = MagicMock(handle=process, close=AsyncMock())
    connection.__aiter__.return_value = [b"12345"]
    cloud.v2.create.return_value.pty.attach.return_value = connection
    start = asyncio.create_task(session.pty_exec_start("run", tty=True))
    await asyncio.wait_for(deleting.wait(), timeout=3)
    drain = asyncio.create_task(session.pty_terminate_all())
    await asyncio.sleep(0)
    assert not drain.done()
    release.set()
    await drain
    with pytest.raises(ExecTransportError, match="output limit"):
        await start
    connection.close.assert_awaited_once()
    process.delete.assert_awaited_once()


async def test_pty_output_budget_resets_after_delivery_and_preserves_utf8(
    cloud: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(v2, "_PTY_OUTPUT_LIMIT_BYTES", 4)
    session = await DaytonaV2SandboxClient().create()
    resume = asyncio.Event()

    async def chunks() -> AsyncIterator[bytes]:
        yield b"abc\xe2"
        await resume.wait()
        yield b"\x82\xac!"

    process = SimpleNamespace(
        wait=AsyncMock(return_value=SimpleNamespace(exit_code=0)), delete=AsyncMock()
    )
    connection = MagicMock(handle=process, close=AsyncMock())
    connection.__aiter__.side_effect = chunks
    cloud.v2.create.return_value.pty.attach.return_value = connection
    first = await session.pty_exec_start("run", tty=True, yield_time_s=0)
    assert first.output == b"abc"
    assert first.process_id is not None
    resume.set()
    final = await session.pty_write_stdin(session_id=first.process_id, chars="")
    assert final.output == "€!".encode()
    assert final.exit_code == 0
    process.delete.assert_awaited_once()


async def test_paused_memory_restored_after_failed_reentry(cloud: Any) -> None:
    client = DaytonaV2SandboxClient()
    original = await client.create(options=DaytonaV2SandboxClientOptions(pause_on_exit=True))
    backend = cloud.v2.get.return_value
    backend.state = "paused"
    backend.pause = AsyncMock()
    resumed = await client.resume(original.state)
    backend.resume.assert_awaited_once()
    backend.exec.side_effect = RuntimeError("setup failure")
    with pytest.raises(WorkspaceStartError):
        await resumed.start()
    await client.delete(resumed)
    backend.pause.assert_awaited_once()
    backend.stop.assert_not_awaited()
    backend.delete.assert_not_awaited()


@pytest.mark.parametrize("deleted_state", ["destroying", "destroyed"])
async def test_snapshot_round_trip_after_deleted_lookup(
    cloud: Any, tmp_path: Path, deleted_state: str
) -> None:
    archive = io.BytesIO()
    with tarfile.open(fileobj=archive, mode="w") as output:
        entry = tarfile.TarInfo("file")
        entry.size = 2
        output.addfile(entry, io.BytesIO(b"ok"))
    backend = cloud.v2.create.return_value
    backend.fs.read_bytes.return_value = archive.getvalue()
    client = DaytonaV2SandboxClient()
    session = await client.create(snapshot=LocalSnapshot(id="saved", base_path=tmp_path))
    await session.start()
    await session.stop()
    await client.delete(session)
    backend.delete.assert_awaited_once()
    cloud.v2.get.return_value = SimpleNamespace(id=backend.id, state=deleted_state)
    backend.id = "sbx-new"
    resumed = await client.resume(session.state)
    assert resumed.state.sandbox_id == "sbx-new"
    await resumed.start()
    with tarfile.open(fileobj=io.BytesIO(backend.fs.write_bytes.await_args.args[1])) as restored:
        stream = restored.extractfile("file")
        assert stream is not None and stream.read() == b"ok"


async def test_v2_renamed_error_aliases_do_not_mask_transport_failure(
    cloud: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    class Root:
        @property
        def DaytonaAuthorizationError(self) -> NoReturn:
            raise ImportError("DaytonaAuthorizationError")

        @property
        def DaytonaValidationError(self) -> NoReturn:
            raise ImportError("DaytonaValidationError")

    session = await DaytonaV2SandboxClient().create()
    monkeypatch.setitem(sys.modules, "daytona", Root())
    cloud.v2.create.return_value.exec.side_effect = RuntimeError("unavailable")
    with pytest.raises(ExecTransportError):
        await session.exec("echo ok")


@pytest.mark.parametrize("retry", [False, True])
async def test_cancel_during_restart_rolls_back_only_the_started_sandbox(
    cloud: Any, retry: bool
) -> None:
    client = DaytonaV2SandboxClient()
    session = await client.create(options=DaytonaV2SandboxClientOptions(pause_on_exit=True))
    backend = cloud.v2.get.return_value
    backend.state = "stopped"
    started = asyncio.Event()
    finish = asyncio.Event()

    async def start(**kwargs: object) -> None:
        started.set()
        await finish.wait()

    if retry:
        resumed = await client.resume(session.state)
        backend.exec.side_effect = RuntimeError("setup failure")
        with pytest.raises(WorkspaceStartError):
            await resumed.start()
        backend.stop.assert_awaited_once()
        backend.stop.reset_mock()
        backend.exec.side_effect = None
    backend.start.side_effect = start
    task = asyncio.create_task(resumed.start() if retry else client.resume(session.state))
    await started.wait()
    task.cancel()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await task
    backend.stop.assert_awaited_once()
    backend.delete.assert_not_awaited()
    cloud.v2.create.assert_awaited_once()


@pytest.mark.parametrize("tty", [True, False])
async def test_drain_waits_for_inflight_launch(cloud: Any, tty: bool) -> None:
    session = await DaytonaV2SandboxClient().create()
    backend = cloud.v2.create.return_value
    accepted = asyncio.Event()
    release = asyncio.Event()
    process = MagicMock(delete=AsyncMock(), wait=AsyncMock())
    connection = MagicMock(handle=process, close=AsyncMock())

    async def launch(*args: Any, **kwargs: Any) -> Any:
        accepted.set()
        await release.wait()
        return connection if tty else process

    (backend.pty.attach if tty else backend.process.start).side_effect = launch
    starting = asyncio.create_task(session.pty_exec_start("run", tty=tty, yield_time_s=0))
    await accepted.wait()
    drain = asyncio.create_task(session.pty_terminate_all())
    await asyncio.sleep(0)
    assert not drain.done()
    release.set()
    await drain
    process.delete.assert_awaited_once()
    assert (await starting).process_id is None
    if tty:
        connection.close.assert_awaited_once()


async def test_cancelled_drain_finishes_all_processes(cloud: Any) -> None:
    session = await DaytonaV2SandboxClient().create()
    closing = asyncio.Event()
    finish = asyncio.Event()

    async def close() -> None:
        closing.set()
        await finish.wait()

    async def live() -> AsyncIterator[bytes]:
        await asyncio.Event().wait()
        yield b""

    terminals = [
        MagicMock(handle=SimpleNamespace(delete=AsyncMock()), close=AsyncMock(side_effect=close))
        for _ in range(2)
    ]
    cloud.v2.create.return_value.pty.attach.side_effect = terminals
    for terminal in terminals:
        terminal.__aiter__.side_effect = live
        assert (
            await session.pty_exec_start("run", tty=True, yield_time_s=0)
        ).process_id is not None
    drain = asyncio.create_task(session.pty_terminate_all())
    await closing.wait()
    drain.cancel()
    second = asyncio.create_task(session.pty_terminate_all())
    await asyncio.sleep(0)
    assert not second.done()
    finish.set()
    with pytest.raises(asyncio.CancelledError):
        await drain
    await second
    for terminal in terminals:
        terminal.close.assert_awaited_once()
        terminal.handle.delete.assert_awaited_once()


async def test_failed_create_without_handle_releases_id(cloud: Any) -> None:
    api = cloud.v2
    failure = _TerminalError()
    api.create.side_effect = failure
    api.delete.side_effect = TimeoutError()
    with pytest.raises(_TerminalError) as error:
        await DaytonaV2SandboxClient().create()
    assert error.value is failure
    api.delete.assert_awaited_once()
    assert api.delete.await_args.args == ("failed-id",)


async def test_cancel_initial_output_preserves_other_processes(cloud: Any) -> None:
    session = await DaytonaV2SandboxClient().create()
    reading = asyncio.Event()

    async def logs(*, encoding: str) -> AsyncIterator[Any]:
        reading.set()
        await asyncio.Event().wait()
        yield None

    survivor = SimpleNamespace(stream_logs=logs, delete=AsyncMock())
    abandoned = SimpleNamespace(stream_logs=logs, delete=AsyncMock())
    cloud.v2.create.return_value.process.start.side_effect = [survivor, abandoned]
    first = await session.pty_exec_start("first", yield_time_s=0)
    assert first.process_id is not None
    reading.clear()
    pending = asyncio.create_task(session.pty_exec_start("second"))
    await reading.wait()
    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending
    abandoned.delete.assert_awaited_once()
    survivor.delete.assert_not_awaited()
    await session.pty_terminate_all()
    survivor.delete.assert_awaited_once()
    abandoned.delete.assert_awaited_once()


@pytest.mark.parametrize("phase", ["start", "finish"])
async def test_failed_instrumented_entry_releases_only_new_backend(cloud: Any, phase: str) -> None:
    def fail(event: Any, session: Any) -> None:
        if event.op == "start" and event.phase == phase:
            raise ValueError("callback failed")

    client = DaytonaV2SandboxClient(
        instrumentation=Instrumentation(sinks=[CallbackSink(fail, on_error="raise")])
    )
    original = await client.create(options=DaytonaV2SandboxClientOptions(pause_on_exit=True))
    backend = cloud.v2.get.return_value
    survivor = await client.resume(original.state)
    with pytest.raises(RuntimeError, match="sandbox event sink failed"):
        async with survivor:
            pytest.fail("unexpected startup")
    backend.delete.assert_not_awaited()
    backend.stop.assert_not_awaited()
    with pytest.raises(RuntimeError, match="sandbox event sink failed"):
        async with original:
            pytest.fail("unexpected startup")
    await client.delete(original)
    backend.delete.assert_awaited_once()
    backend.stop.assert_not_awaited()


async def test_retry_joins_accepted_start_after_timeout(cloud: Any) -> None:
    client = DaytonaV2SandboxClient()
    original = await client.create(options=DaytonaV2SandboxClientOptions(pause_on_exit=True))
    backend = cloud.v2.get.return_value
    backend.state = "stopped"
    session = await client.resume(original.state)
    backend.exec.side_effect = RuntimeError("workspace")
    with pytest.raises(WorkspaceStartError):
        await session.start()
    backend.stop.assert_awaited_once()
    backend.exec.side_effect = None
    backend.start.reset_mock()
    backend.start.side_effect = TimeoutError()
    with pytest.raises(TimeoutError):
        await session.start()

    async def refresh() -> None:
        backend.start_pending = True

    backend.refresh_data.side_effect = refresh
    await session.start()
    backend.start.assert_awaited_once()
    backend.wait.assert_awaited_once_with(timeout=60)
    await client.delete(session)
    assert backend.stop.await_count == 2
    cloud.v2.create.assert_awaited_once()


async def test_lost_create_response_recovers_same_allocation(cloud: Any) -> None:
    api = cloud.v2
    backend = api.create.return_value
    api.create.side_effect = [_CreateTimeout(), backend]
    session = await DaytonaV2SandboxClient().create(
        options=DaytonaV2SandboxClientOptions(image="python:3.12", name="worker")
    )
    assert session.state.sandbox_id == backend.id
    api.images.pull.assert_awaited_once()
    first, second = api.create.await_args_list
    assert first == second
    assert first.args == ("img_1",)
    assert first.kwargs["idempotency_key"]
    backend.delete.assert_not_awaited()


@pytest.mark.parametrize("recovered", [True, False])
async def test_cancelled_create_reconciles_before_cleanup(cloud: Any, recovered: bool) -> None:
    api = cloud.v2
    accepted = asyncio.Event()
    disconnect = asyncio.Event()
    recovery_timeout = _CreateTimeout()
    backend = api.create.return_value
    backend.state = "queued"

    async def create(*args: Any, **kwargs: Any) -> Any:
        if not accepted.is_set():
            accepted.set()
            await disconnect.wait()
            raise _CreateDisconnect()
        if not recovered:
            raise recovery_timeout
        return backend

    api.create.side_effect = create
    pending = asyncio.create_task(DaytonaV2SandboxClient().create())
    await accepted.wait()
    pending.cancel()
    disconnect.set()
    with pytest.raises(asyncio.CancelledError) as cancelled:
        await pending
    first, second = api.create.await_args_list
    assert first == second
    backend.wait.assert_not_awaited()
    if recovered:
        backend.delete.assert_awaited_once()
    else:
        # Python 3.10 adds another CancelledError when awaiting the cancelled task.
        assert recovery_timeout in iter_exception_chain(cancelled.value)
        backend.delete.assert_not_awaited()


async def test_create_recovery_stops_after_one_retry(cloud: Any) -> None:
    final = _CreateTimeout()
    cloud.v2.create.side_effect = [_CreateDisconnect(), final]
    with pytest.raises(_CreateTimeout) as error:
        await DaytonaV2SandboxClient().create()
    assert error.value is final
    assert cloud.v2.create.await_count == 2


@pytest.mark.parametrize("persistent", [True, False])
async def test_failed_reentry_keeps_release_obligation(cloud: Any, persistent: bool) -> None:
    client = DaytonaV2SandboxClient()
    session = await client.create(options=DaytonaV2SandboxClientOptions(pause_on_exit=persistent))
    backend = cloud.v2.create.return_value
    await session.start()
    backend.refresh_data.side_effect = TimeoutError()
    assert not await session.running()
    backend.exec.side_effect = RuntimeError("outage")
    with pytest.raises(WorkspaceStartError):
        await session.start()
    backend.exec.side_effect = None
    await session.stop()
    backend.fs.read_bytes.assert_not_awaited()
    await session.shutdown()
    await client.delete(session)
    assert backend.stop.await_count == int(persistent)
    assert backend.delete.await_count == int(not persistent)
