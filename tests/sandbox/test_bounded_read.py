from __future__ import annotations

import asyncio
import base64
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from agents.sandbox.errors import WorkspaceArchiveReadError, WorkspaceReadNotFoundError
from agents.sandbox.session import (
    CallbackSink,
    Instrumentation,
    SandboxSession,
    SandboxSessionEvent,
    SandboxSessionFinishEvent,
)
from agents.sandbox.types import ExecResult


class _Content:
    def __init__(self, data: bytes, *, fail: bool = False) -> None:
        self.data = data
        self.offset = 0
        self.closed = False
        self.fail = fail

    async def chunks(self, chunk_size: int = 3) -> AsyncIterator[bytes]:
        while self.offset < len(self.data):
            if self.fail:
                raise ValueError("synthetic-private-response")
            end = min(self.offset + min(chunk_size, 3), len(self.data))
            chunk = self.data[self.offset : end]
            self.offset = end
            yield chunk

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self.chunks()

    def iter_bytes(self, chunk_size: int) -> AsyncIterator[bytes]:
        return self.chunks(chunk_size)

    def aiter_bytes(self, chunk_size: int) -> AsyncIterator[bytes]:
        return self.chunks(chunk_size)

    def iter_chunked(self, chunk_size: int) -> AsyncIterator[bytes]:
        return self.chunks(chunk_size)

    async def readexactly(self, size: int) -> bytes:
        if self.fail:
            raise ValueError("synthetic-private-response")
        data = self.data[self.offset : self.offset + size]
        self.offset += len(data)
        if len(data) < size:
            raise asyncio.IncompleteReadError(data, size)
        return data

    async def __aenter__(self) -> _Content:
        return self

    async def __aexit__(self, *args: object) -> None:
        self.closed = True

    def close(self) -> None:
        self.closed = True


PROVIDERS = ["e2b", "vercel", "daytona", "blaxel", "cloudflare"]
CLASSES = {
    "e2b": "E2BSandboxSession",
    "vercel": "VercelSandboxSession",
    "daytona": "DaytonaSandboxSession",
    "blaxel": "BlaxelSandboxSession",
    "cloudflare": "CloudflareSandboxSession",
}


def _session(provider: str, content: _Content, *, status: int = 200) -> Any:
    module = pytest.importorskip(f"agents.extensions.sandbox.{provider}.sandbox")
    cls = getattr(module, CLASSES[provider])
    session = object.__new__(cls)
    session._validate_path_access = AsyncMock(return_value=Path("/workspace/out.jsonl"))
    # The same response object supports the documented provider streaming shapes.
    content.content = content  # type: ignore[attr-defined]
    content.status = status  # type: ignore[attr-defined]
    content.status_code = status  # type: ignore[attr-defined]
    if provider == "e2b":
        session._sandbox = SimpleNamespace(
            files=SimpleNamespace(read=AsyncMock(return_value=content))
        )
    elif provider == "vercel":

        @asynccontextmanager
        async def mount() -> AsyncIterator[None]:
            session.mount_active = True
            try:
                yield
            finally:
                session.mount_active = False

        async def chunks() -> AsyncIterator[bytes]:
            try:
                async for chunk in content:
                    assert session.mount_active
                    yield chunk
            finally:
                assert session.mount_active
                content.closed = True

        session._s3_mount_operation = mount
        session._ensure_sandbox = AsyncMock(
            return_value=SimpleNamespace(iter_file=AsyncMock(return_value=chunks()))
        )
    elif provider == "daytona":
        session.state = SimpleNamespace(timeouts=SimpleNamespace(file_download_s=30))
        session._sandbox = SimpleNamespace(
            fs=SimpleNamespace(
                _api_client=SimpleNamespace(
                    download_file_without_preload_content=AsyncMock(return_value=content)
                )
            )
        )
    elif provider == "blaxel":
        session._sandbox = SimpleNamespace(
            fs=SimpleNamespace(
                url="https://example.invalid",
                format_path=lambda p: p,
                get_client=lambda: SimpleNamespace(stream=MagicMock(return_value=content)),
            )
        )
    else:
        session._session = lambda: SimpleNamespace(get=MagicMock(return_value=content))
        session._url = lambda p: "https://example.invalid/" + p
        session._request_timeout = lambda: None
    return session


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("limit", [1, 5, 100])
async def test_bounded_provider_read_closes_at_prefix(provider: str, limit: int) -> None:
    content = _Content(b"\x00\xffabcdefghijk")
    session = _session(provider, content)
    assert await session.read_bounded(Path("out.jsonl"), max_bytes=limit) == content.data[:limit]
    assert content.closed
    assert content.offset <= max(9, limit + 2)
    if provider == "vercel":
        assert not session.mount_active


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", PROVIDERS)
async def test_bounded_provider_read_closes_and_discards_failed_response(provider: str) -> None:
    content = _Content(b"private-response", fail=True)
    session = _session(provider, content)
    with pytest.raises(WorkspaceArchiveReadError) as caught:
        await session.read_bounded(Path("out.jsonl"), max_bytes=5)
    assert content.closed
    assert caught.value.__context__ is None
    assert "synthetic-private-response" not in repr(vars(caught.value))


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["daytona", "blaxel", "cloudflare"])
async def test_bounded_http_read_missing_file_closes_without_body(provider: str) -> None:
    content = _Content(b"private-error-body")
    session = _session(provider, content, status=404)
    with pytest.raises(WorkspaceReadNotFoundError):
        await session.read_bounded(Path("out.jsonl"), max_bytes=5)
    assert content.closed
    assert content.offset == 0


@pytest.mark.asyncio
async def test_cloudflare_bounded_read_decodes_existing_sse_format() -> None:
    expected = b"\x00\xffbinary\n"
    wire = (
        b'data: {"type":"metadata","isBinary":true}\n\n'
        b'data: {"type":"chunk","data":"' + base64.b64encode(expected) + b'"}\n\n'
        b'data: {"type":"complete"}\n\n'
    )
    content = _Content(wire)
    session = _session("cloudflare", content)
    assert await session.read_bounded(Path("out.jsonl"), max_bytes=4) == expected[:4]
    assert content.closed


@pytest.mark.asyncio
async def test_cloudflare_bounded_read_limits_encoded_response() -> None:
    content = _Content(b'data: {"type":"chunk","data":"' + b"x" * 100000)
    session = _session("cloudflare", content)
    with pytest.raises(WorkspaceArchiveReadError) as caught:
        await session.read_bounded(Path("out.jsonl"), max_bytes=4)
    assert caught.value.context["reason"] == "bounded_read_wire_limit"
    assert caught.value.__context__ is None
    assert content.offset < 66000
    assert content.closed


@pytest.mark.asyncio
async def test_docker_bounded_read_uses_trusted_utilities_without_encoding() -> None:
    pytest.importorskip("docker")
    from agents.sandbox.sandboxes.docker import DockerSandboxSession

    session = object.__new__(DockerSandboxSession)
    session._validate_path_access = AsyncMock(return_value=Path("/workspace/out.jsonl"))
    session.exec = AsyncMock(
        return_value=ExecResult(stdout=b"\x00\xffabc", stderr=b"", exit_code=0)
    )
    assert await session.read_bounded(Path("out.jsonl"), max_bytes=5) == b"\x00\xffabc"
    args = session.exec.call_args.args
    assert args[0] == "/bin/sh"
    assert "PATH=/usr/bin:/bin; export PATH" in args[2]
    assert "base64" not in args[2]
    assert args[-2:] == ("/workspace/out.jsonl", "5")
    assert session.exec.call_args.kwargs == {"shell": False, "timeout": 30.0}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "close_error", [None, RuntimeError("Close failed"), asyncio.TimeoutError()]
)
async def test_modal_bounded_read_closes_provider_descriptor(close_error: Exception | None) -> None:
    pytest.importorskip("modal")
    from agents.extensions.sandbox.modal.sandbox import ModalSandboxSession

    session = object.__new__(ModalSandboxSession)
    session._validate_path_access = AsyncMock(return_value=Path("/workspace/out.jsonl"))
    session._ensure_sandbox = AsyncMock()
    stream = SimpleNamespace(
        read=SimpleNamespace(aio=AsyncMock(return_value=b"abc")),
        close=SimpleNamespace(aio=AsyncMock(side_effect=close_error)),
    )
    session._sandbox = SimpleNamespace(open=SimpleNamespace(aio=AsyncMock(return_value=stream)))
    if close_error is None:
        assert await session.read_bounded(Path("out.jsonl"), max_bytes=3) == b"abc"
    else:
        with pytest.raises(WorkspaceArchiveReadError) as caught:
            await session.read_bounded(Path("out.jsonl"), max_bytes=3)
        assert caught.value.context["reason"] == "bounded_read_failed"
        assert caught.value.__context__ is None
    stream.read.aio.assert_awaited_once_with(3)
    stream.close.aio.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "limit,expected_requests",
    [
        (4 * 1024 * 1024, [4 * 1024 * 1024]),
        (8 * 1024 * 1024 + 1, [8 * 1024 * 1024 + 1, 4 * 1024 * 1024 + 1]),
        (101 * 1024 * 1024, [100 * 1024 * 1024, 97 * 1024 * 1024]),
    ],
)
async def test_modal_bounded_read_uses_large_bounded_requests(
    limit: int, expected_requests: list[int]
) -> None:
    pytest.importorskip("modal")
    from agents.extensions.sandbox.modal.sandbox import ModalSandboxSession

    session = object.__new__(ModalSandboxSession)
    session._validate_path_access = AsyncMock(return_value=Path("/workspace/out.jsonl"))
    session._ensure_sandbox = AsyncMock()
    history = b"x" * (4 * 1024 * 1024)
    remaining = history

    async def read(size: int) -> bytes:
        nonlocal remaining
        chunk, remaining = remaining[:size], remaining[size:]
        return chunk

    stream = SimpleNamespace(
        read=SimpleNamespace(aio=AsyncMock(side_effect=read)),
        close=SimpleNamespace(aio=AsyncMock()),
    )
    session._sandbox = SimpleNamespace(open=SimpleNamespace(aio=AsyncMock(return_value=stream)))
    assert await session.read_bounded(Path("out.jsonl"), max_bytes=limit) == history
    requests = [call.args[0] for call in stream.read.aio.await_args_list]
    assert requests == expected_requests
    assert all(size <= 100 * 1024 * 1024 for size in requests)
    stream.close.aio.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("phase", ["acquisition", "body"])
async def test_daytona_bounded_read_timeout_preserves_retryability(phase: str) -> None:
    pytest.importorskip("daytona")
    from agents.extensions.sandbox.daytona.sandbox import DaytonaSandboxSessionState
    from agents.sandbox.manifest import Manifest
    from agents.sandbox.snapshot import NoopSnapshot

    class TimeoutContent(_Content):
        async def chunks(self, chunk_size: int = 3) -> AsyncIterator[bytes]:
            yield b"x"
            raise asyncio.TimeoutError("synthetic-private-response")

    content = TimeoutContent(b"fixture")
    inner = _session("daytona", content)
    inner.state = DaytonaSandboxSessionState(
        sandbox_id="test", manifest=Manifest(), snapshot=NoopSnapshot(id="test")
    )
    if phase == "acquisition":
        inner._sandbox.fs._api_client.download_file_without_preload_content.side_effect = (
            asyncio.TimeoutError("synthetic-private-response")
        )
    events: list[SandboxSessionEvent] = []
    wrapper = SandboxSession(
        inner,
        instrumentation=Instrumentation(
            sinks=[CallbackSink(lambda event, _: events.append(event), mode="sync")]
        ),
    )
    with pytest.raises(WorkspaceArchiveReadError) as caught:
        await wrapper.read_bounded(Path("out.jsonl"), max_bytes=5)
    assert caught.value.retryable is True
    assert caught.value.cause is caught.value.__cause__ is caught.value.__context__ is None
    assert "synthetic-private-response" not in str(caught.value)
    assert content.closed is (phase == "body")
    finish = next(event for event in events if event.op == "read" and event.phase == "finish")
    assert isinstance(finish, SandboxSessionFinishEvent)
    assert finish.error_retryable is True
    assert "synthetic-private-response" not in finish.model_dump_json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,retryable",
    [
        (provider, retryable)
        for provider in ["cloudflare", "vercel", "modal", "daytona", "e2b"]
        for retryable in [True, False]
    ]
    + [("blaxel", True), ("blaxel", None)],
)
async def test_bounded_provider_read_preserves_retry_policy(
    provider: str, retryable: bool | None
) -> None:
    import httpx

    from agents.sandbox.manifest import Manifest
    from agents.sandbox.session.sandbox_session_state import SandboxSessionState
    from agents.sandbox.snapshot import NoopSnapshot

    content = _Content(b"synthetic-private-response")
    close = AsyncMock()
    inner: Any
    if provider == "modal":
        modal = pytest.importorskip("modal")
        from agents.extensions.sandbox.modal.sandbox import ModalSandboxSession

        inner = object.__new__(ModalSandboxSession)
        inner._validate_path_access = AsyncMock(return_value=Path("/workspace/out.jsonl"))
        inner._ensure_sandbox = AsyncMock()
        error_cls = (
            modal.exception.InternalError if retryable else modal.exception.PermissionDeniedError
        )
        stream = SimpleNamespace(
            read=SimpleNamespace(
                aio=AsyncMock(side_effect=error_cls("synthetic-private-response"))
            ),
            close=SimpleNamespace(aio=close),
        )
        inner._sandbox = SimpleNamespace(open=SimpleNamespace(aio=AsyncMock(return_value=stream)))
    else:
        inner = _session(provider, content, status=503 if retryable else 403)
    inner.state = SandboxSessionState(
        type="test", manifest=Manifest(), snapshot=NoopSnapshot(id="test")
    )
    if provider == "e2b":
        from e2b import exceptions as sdk_errors

        error_cls = (
            sdk_errors.RateLimitException if retryable else sdk_errors.AuthenticationException
        )
        inner._sandbox.files.read.side_effect = error_cls("synthetic-private-response")
    elif provider == "daytona":
        from agents.extensions.sandbox.daytona.sandbox import DaytonaSandboxSessionState

        inner.state = DaytonaSandboxSessionState(
            sandbox_id="test", manifest=Manifest(), snapshot=NoopSnapshot(id="test")
        )
    elif provider == "vercel":
        from vercel import sandbox as sdk

        error_cls = sdk.SandboxApiError
        inner._ensure_sandbox.return_value.iter_file.side_effect = error_cls(
            httpx.Response(429 if retryable else 403), "synthetic-private-response"
        )
    events: list[SandboxSessionEvent] = []
    wrapper = SandboxSession(
        inner,
        instrumentation=Instrumentation(
            sinks=[CallbackSink(lambda event, _: events.append(event), mode="sync")]
        ),
    )
    with pytest.raises(WorkspaceArchiveReadError) as caught:
        await wrapper.read_bounded(Path("out.jsonl"), max_bytes=5)
    assert caught.value.retryable is retryable
    assert caught.value.cause is caught.value.__cause__ is caught.value.__context__ is None
    finish = next(event for event in events if event.op == "read" and event.phase == "finish")
    assert isinstance(finish, SandboxSessionFinishEvent)
    assert finish.error_retryable is retryable
    assert "synthetic-private-response" not in finish.model_dump_json()
    if provider in {"cloudflare", "daytona", "blaxel"}:
        assert content.closed
        assert content.offset == 0
    elif provider == "modal":
        close.assert_awaited_once()


@pytest.mark.asyncio
async def test_read_bounded_wrapper_forwards_limit() -> None:
    content = _Content(b"abcdefgh")
    inner = _session("daytona", content)
    # The public wrapper's instrumentation needs a real session state.
    from agents.sandbox.manifest import Manifest
    from agents.sandbox.session.sandbox_session_state import SandboxSessionState
    from agents.sandbox.snapshot import NoopSnapshot

    inner.state = SandboxSessionState(
        type="test", manifest=Manifest(), snapshot=NoopSnapshot(id="test")
    )
    inner.read_bounded = AsyncMock(return_value=b"abc")
    wrapper = SandboxSession(inner)
    assert await wrapper.read_bounded(Path("out.jsonl"), max_bytes=3) == b"abc"
    inner.read_bounded.assert_awaited_once_with(Path("out.jsonl"), max_bytes=3)


@pytest.mark.asyncio
@pytest.mark.skipif(sys.platform == "win32", reason="UnixLocal is not available on Windows")
async def test_native_bounded_read_needs_no_process(tmp_path: Path) -> None:
    from agents.sandbox.manifest import Manifest
    from agents.sandbox.sandboxes.unix_local import (
        UnixLocalSandboxSession,
        UnixLocalSandboxSessionState,
    )
    from agents.sandbox.snapshot import NoopSnapshot

    (tmp_path / "out.jsonl").write_bytes(b"\x00\xffbinary data")
    session = UnixLocalSandboxSession(
        state=UnixLocalSandboxSessionState(
            manifest=Manifest(root=str(tmp_path)), snapshot=NoopSnapshot(id="test")
        )
    )
    session.exec = AsyncMock(side_effect=AssertionError("No process required"))
    assert await session.read_bounded(Path("out.jsonl"), max_bytes=4) == b"\x00\xffbi"
    with pytest.raises(WorkspaceReadNotFoundError):
        await session.read_bounded(Path("missing"), max_bytes=4)
    with pytest.raises(ValueError):
        await session.read_bounded(Path("out.jsonl"), max_bytes=0)


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", PROVIDERS)
async def test_bounded_provider_read_cancellation_closes_response(provider: str) -> None:
    entered = asyncio.Event()

    class PausedContent(_Content):
        async def chunks(self, chunk_size: int = 3) -> AsyncIterator[bytes]:
            entered.set()
            await asyncio.Event().wait()
            yield b"unreachable"

        async def readexactly(self, size: int) -> bytes:
            entered.set()
            await asyncio.Event().wait()
            return b"unreachable"

    content = PausedContent(b"fixture")
    session = _session(provider, content)
    task = asyncio.create_task(session.read_bounded(Path("out.jsonl"), max_bytes=5))
    await asyncio.wait_for(entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert content.closed
    if provider == "vercel":
        assert not session.mount_active


@pytest.mark.asyncio
@pytest.mark.parametrize("read_mode", ["bounded", "availability"])
async def test_e2b_bounded_read_closes_real_sdk_stream(read_mode: str) -> None:
    import httpx

    pytest.importorskip("e2b")
    from e2b.sandbox.filesystem.filesystem import AsyncFileStreamReader

    consumed = 0
    closed = False

    class Body(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            nonlocal consumed
            for _ in range(10):
                consumed += 1
                yield b"x" * 65536

        async def aclose(self) -> None:
            nonlocal closed
            closed = True

    stream = AsyncFileStreamReader(httpx.Response(200, stream=Body()))
    session = _session("e2b", _Content(b"unused"))
    session._sandbox.files.read = AsyncMock(return_value=stream)
    if read_mode == "availability":
        with await session._read_for_availability(Path("out.jsonl")) as handle:
            assert handle.read(1) == b"x"
    else:
        assert await session.read_bounded(Path("out.jsonl"), max_bytes=5) == b"xxxxx"
    assert consumed == 1
    assert closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "close_error", [None, RuntimeError("Close failed"), asyncio.TimeoutError()]
)
async def test_modal_bounded_read_cancellation_closes_descriptor(
    close_error: Exception | None,
) -> None:
    pytest.importorskip("modal")
    from agents.extensions.sandbox.modal.sandbox import ModalSandboxSession

    entered = asyncio.Event()

    async def read(size: int) -> bytes:
        entered.set()
        await asyncio.Event().wait()
        return b"unreachable"

    session: Any = object.__new__(ModalSandboxSession)
    session._validate_path_access = AsyncMock(return_value=Path("/workspace/out.jsonl"))
    session._ensure_sandbox = AsyncMock()
    close = AsyncMock(side_effect=close_error)
    stream = SimpleNamespace(read=SimpleNamespace(aio=read), close=SimpleNamespace(aio=close))
    session._sandbox = SimpleNamespace(open=SimpleNamespace(aio=AsyncMock(return_value=stream)))
    task = asyncio.create_task(session.read_bounded(Path("out.jsonl"), max_bytes=5))
    await asyncio.wait_for(entered.wait(), timeout=1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    close.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("status,retryable", [(400, False), (429, True), (500, True), (418, None)])
async def test_daytona_bounded_read_classifies_http_status(
    status: int, retryable: bool | None
) -> None:
    content = _Content(b"synthetic-private-response")
    session = _session("daytona", content, status=status)
    with pytest.raises(WorkspaceArchiveReadError) as caught:
        await session.read_bounded(Path("out.jsonl"), max_bytes=5)
    assert caught.value.retryable is retryable
    assert content.closed
    assert content.offset == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("outcome", ["success", "failure", "cancellation"])
async def test_vercel_bounded_read_preserves_primary_failure_during_close(outcome: str) -> None:
    import httpx

    pytest.importorskip("vercel.sandbox")
    from vercel import sandbox as sdk

    session = _session("vercel", _Content(b"fixture"))
    entered = asyncio.Event()
    closed = False

    class Stream:
        def __aiter__(self) -> Stream:
            return self

        async def __anext__(self) -> bytes:
            entered.set()
            if outcome == "failure":
                raise sdk.SandboxApiError(httpx.Response(403), "synthetic-private-read")
            if outcome == "cancellation":
                await asyncio.Event().wait()
            return b"fixture"

        async def aclose(self) -> None:
            nonlocal closed
            assert session.mount_active
            closed = True
            raise sdk.SandboxApiError(httpx.Response(429), "synthetic-private-close")

    session._ensure_sandbox.return_value.iter_file.return_value = Stream()
    task = asyncio.create_task(session.read_bounded(Path("out.jsonl"), max_bytes=5))
    await asyncio.wait_for(entered.wait(), timeout=1)
    if outcome == "cancellation":
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(WorkspaceArchiveReadError) as caught:
            await task
        assert caught.value.retryable is (outcome == "success")
        assert caught.value.__cause__ is caught.value.__context__ is None
        assert "synthetic-private" not in repr(vars(caught.value))
    assert closed
    assert not session.mount_active


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "error_name,retryable",
    [("RateLimitException", True), ("TimeoutException", True), ("AuthenticationException", False)],
)
async def test_e2b_bounded_stream_failure_preserves_retryability(
    error_name: str, retryable: bool
) -> None:
    pytest.importorskip("e2b")
    from e2b import exceptions as sdk_errors

    error_cls = getattr(sdk_errors, error_name)

    class FailedContent(_Content):
        async def chunks(self, chunk_size: int = 3) -> AsyncIterator[bytes]:
            yield b"x"
            raise error_cls("synthetic-private-response")

    content = FailedContent(b"fixture")
    session = _session("e2b", content)
    with pytest.raises(WorkspaceArchiveReadError) as caught:
        await session.read_bounded(Path("out.jsonl"), max_bytes=5)
    assert caught.value.retryable is retryable
    assert caught.value.__cause__ is caught.value.__context__ is None
    assert "synthetic-private-response" not in repr(vars(caught.value))
    assert content.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("status,retryable", [(429, None), (500, True), (502, True), (504, True)])
async def test_blaxel_bounded_read_preserves_existing_status_policy(
    status: int, retryable: bool | None
) -> None:
    content = _Content(b"synthetic-private-response")
    session = _session("blaxel", content, status=status)
    with pytest.raises(WorkspaceArchiveReadError) as caught:
        await session.read_bounded(Path("out.jsonl"), max_bytes=5)
    assert caught.value.retryable is retryable
    assert content.closed
    assert content.offset == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["e2b", "vercel"])
@pytest.mark.parametrize("payload", [b"", b"x" * (1024 * 1024)], ids=["empty", "large"])
async def test_declared_skill_availability_bounds_provider_read_and_caches(
    provider: str, payload: bytes
) -> None:
    from agents.sandbox.capabilities import Skills
    from agents.sandbox.entries import Dir, File
    from agents.sandbox.manifest import Manifest
    from agents.sandbox.session.sandbox_session_state import SandboxSessionState
    from agents.sandbox.snapshot import NoopSnapshot

    content = _Content(payload)
    inner = _session(provider, content)
    capability = Skills(
        from_=Dir(
            children={"demo": Dir(description="A demo", children={"SKILL.md": File(content=b"")})}
        )
    )
    manifest = capability.process_manifest(Manifest(root="/workspace"))
    inner.state = SandboxSessionState(
        type="test", manifest=manifest, snapshot=NoopSnapshot(id="availability")
    )
    inner.ls = AsyncMock(return_value=[])
    inner._validate_path_access = AsyncMock(side_effect=lambda path: path)
    inner.exec = AsyncMock(side_effect=AssertionError("Availability must not add an exec"))
    wrapper = SandboxSession(inner)
    capability.bind(wrapper)

    instructions = await capability.instructions(manifest)
    assert instructions is not None
    assert "- demo: A demo (file: .agents/demo)" in instructions
    inner._validate_path_access.assert_awaited_once_with(Path("/workspace/.agents/demo/SKILL.md"))
    assert content.offset <= 3
    assert content.closed
    assert await capability.instructions(manifest) == instructions
    assert inner._validate_path_access.await_count == 1
    inner.exec.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["e2b", "vercel"])
@pytest.mark.parametrize("customization", ["instance", "subclass"])
async def test_skill_availability_keeps_customized_ordinary_read(
    provider: str, customization: str
) -> None:
    import io

    content = _Content(b"provider data")
    session = _session(provider, content)
    read = AsyncMock(return_value=io.BytesIO(b"custom data"))
    if customization == "instance":
        session.read = read
    else:

        async def customized_read(self: object, path: Path, *, user: object = None) -> object:
            return await read(path, user=user)

        session.__class__ = type("CustomizedSession", (type(session),), {"read": customized_read})
    with await session._read_for_availability(Path("custom/SKILL.md")) as handle:
        assert handle.read(1) == b"c"
    read.assert_awaited_once_with(Path("custom/SKILL.md"), user=None)
    assert content.offset == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["e2b", "vercel"])
async def test_skill_availability_explicit_user_keeps_released_read_route(provider: str) -> None:
    from agents.sandbox.errors import ConfigurationError

    content = _Content(b"provider data")
    session = _session(provider, content)
    session._check_read_with_exec = AsyncMock(side_effect=PermissionError("read denied"))
    expected = ConfigurationError if provider == "vercel" else PermissionError
    with pytest.raises(expected):
        await session._read_for_availability(Path("demo/SKILL.md"), user="sandbox-user")
    if provider != "vercel":
        session._check_read_with_exec.assert_awaited_once_with(
            Path("demo/SKILL.md"), user="sandbox-user"
        )
    assert content.offset == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", PROVIDERS)
@pytest.mark.parametrize("size", [32, 33, 100])
async def test_view_image_bounds_provider_acquisition(
    provider: str, size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Provider-wire doubles preserve streaming and cleanup that scripted sessions do not model.
    import agents.sandbox.capabilities.tools.view_image as image_module
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest
    from agents.sandbox.session.sandbox_session_state import SandboxSessionState
    from agents.sandbox.snapshot import NoopSnapshot
    from agents.tool import ToolOutputImage

    monkeypatch.setattr(image_module, "_MAX_IMAGE_BYTES", 32)
    data = b"\x89PNG\r\n\x1a\n" + b"x" * (size - 8)
    content = _Content(data)
    inner = _session(provider, content)
    inner.state = SandboxSessionState(
        type="test", manifest=Manifest(), snapshot=NoopSnapshot(id="test")
    )
    if provider == "daytona":
        from agents.extensions.sandbox.daytona.sandbox import DaytonaSandboxSessionState

        inner.state = DaytonaSandboxSessionState(
            sandbox_id="test", manifest=Manifest(), snapshot=NoopSnapshot(id="test")
        )

    async def eager(*args: object, **kwargs: object) -> bytes:
        content.offset = len(data)
        return data

    if provider == "e2b":

        async def read_file(*args: object, **kwargs: object) -> object:
            return content if kwargs.get("format") == "stream" else await eager()

        inner._sandbox.files.read = AsyncMock(side_effect=read_file)
    elif provider == "vercel":
        inner._ensure_sandbox.return_value.read_file = AsyncMock(side_effect=eager)
    elif provider == "daytona":
        inner._sandbox.fs.download_file = AsyncMock(side_effect=eager)
    elif provider == "blaxel":
        inner._sandbox.fs.read_binary = AsyncMock(side_effect=eager)
    else:
        content.read = eager  # type: ignore[attr-defined]
    output = await ViewImageTool(session=SandboxSession(inner)).run(ViewImageArgs(path="image.png"))
    if size == 32:
        assert isinstance(output, ToolOutputImage)
        assert output.image_url == "data:image/png;base64," + base64.b64encode(data).decode()
    else:
        assert output == (
            "image path `image.png` exceeded the allowed size of 10MB; "
            "resize or compress the image and try again"
        )
    assert 0 < content.offset <= 35
    assert content.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", [p for p in PROVIDERS if p != "vercel"])
@pytest.mark.parametrize("denied", [False, True])
async def test_view_image_preserves_provider_user_check(provider: str, denied: bool) -> None:
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest
    from agents.sandbox.types import User
    from agents.tool import ToolOutputImage

    data = b"\x89PNG\r\n\x1a\nimage"
    content = _Content(data)
    inner = _session(provider, content)
    if provider == "daytona":
        inner.state.manifest = Manifest()
    else:
        inner.state = SimpleNamespace(manifest=Manifest())
    user = User(name="image-reader")
    inner._check_read_with_exec = AsyncMock(
        side_effect=WorkspaceArchiveReadError(path=Path("image.png")) if denied else None
    )
    output = await ViewImageTool(session=inner, user=user).run(ViewImageArgs(path="image.png"))
    inner._check_read_with_exec.assert_awaited_once_with(Path("/workspace/image.png"), user=user)
    if denied:
        assert output == "unable to read image at `image.png`: WorkspaceArchiveReadError"
        assert content.offset == 0
    else:
        assert isinstance(output, ToolOutputImage)
        assert output.image_url == "data:image/png;base64," + base64.b64encode(data).decode()
        assert content.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [32, 33, 65536])
async def test_view_image_cloudflare_encoded_size(
    size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    import agents.sandbox.capabilities.tools.view_image as image_module
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest
    from agents.tool import ToolOutputImage

    monkeypatch.setattr(image_module, "_MAX_IMAGE_BYTES", 32)
    data = b"\x89PNG\r\n\x1a\n" + b"x" * (size - 8)
    chunks = [
        b'data: {"type":"chunk","data":"' + base64.b64encode(data[i : i + 64]) + b'"}\n\n'
        for i in range(0, len(data), 64)
    ]
    metadata = b'data: {"type":"metadata","isBinary":true}\n\n'
    wire = metadata + b"".join(chunks) + b'data: {"type":"complete"}\n\n'
    content = _Content(wire)
    session = _session("cloudflare", content)
    session.state = SimpleNamespace(manifest=Manifest())
    output = await ViewImageTool(session=session).run(ViewImageArgs(path="image.png"))
    assert content.closed
    if size == 32:
        assert isinstance(output, ToolOutputImage)
        assert output.image_url == "data:image/png;base64," + base64.b64encode(data).decode()
    else:
        assert output == (
            "image path `image.png` exceeded the allowed size of 10MB; "
            "resize or compress the image and try again"
        )
        # The first event proves overflow. The transport returns up to three bytes at once.
        assert content.offset <= len(metadata) + len(chunks[0]) + 2


@pytest.mark.asyncio
@pytest.mark.parametrize("complete", [True, False])
async def test_view_image_cloudflare_waits_for_complete_text(
    complete: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool, view_image
    from agents.sandbox.manifest import Manifest
    from agents.tool import ToolOutputImage

    data = "<svg>🌊</svg>".encode()
    monkeypatch.setattr(view_image, "_MAX_IMAGE_BYTES", len(data))
    wire = (
        b'data: {"type":"metadata","isBinary":false}\r\n\r\n'
        b'data: {"type":"chunk",\r\ndata: "data":"' + data + b'"}\r\n\r\n'
    )
    if complete:
        wire += b'data: {"type":"complete"}\r\n\r\n'
    content = _Content(wire)
    session = _session("cloudflare", content)
    session.state = SimpleNamespace(manifest=Manifest())
    output = await ViewImageTool(session=session).run(ViewImageArgs(path="image.svg"))
    if complete:
        assert isinstance(output, ToolOutputImage)
        assert output.image_url == "data:image/svg+xml;base64," + base64.b64encode(data).decode()
    else:
        assert output == "unable to read image at `image.svg`: WorkspaceArchiveReadError"
    assert content.closed


@pytest.mark.asyncio
async def test_view_image_cloudflare_keeps_raw_file_with_event_prefix() -> None:
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest

    content = _Content(b"data: {ordinary text}\n\nmore bytes")
    session = _session("cloudflare", content)
    session.state = SimpleNamespace(manifest=Manifest())
    output = await ViewImageTool(session=session).run(ViewImageArgs(path="image.png"))
    assert output == "image path `image.png` is not a supported image file"
    assert content.closed


@pytest.mark.asyncio
async def test_view_image_cloudflare_stops_before_malformed_suffix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool, view_image
    from agents.sandbox.manifest import Manifest

    class SingleChunk(_Content):
        async def chunks(self, chunk_size: int = 65536) -> AsyncIterator[bytes]:
            yield self.data[self.offset :]
            raise AssertionError("image already exceeded the limit")

    monkeypatch.setattr(view_image, "_MAX_IMAGE_BYTES", 8)
    content = SingleChunk(
        b'data: {"type":"metadata","isBinary":false}\n\n'
        b'data: {"type":"chunk","data":"123456789"}\n\n\xff\n'
    )
    session = _session("cloudflare", content)
    session.state = SimpleNamespace(manifest=Manifest())
    output = await ViewImageTool(session=session).run(ViewImageArgs(path="image.png"))
    assert isinstance(output, str) and "exceeded the allowed size" in output
    assert content.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("status, retryable", [(403, False), (503, True)])
async def test_view_image_cloudflare_retains_error_policy(status: int, retryable: bool) -> None:
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest
    from agents.sandbox.session.sandbox_session_state import SandboxSessionState
    from agents.sandbox.snapshot import NoopSnapshot

    content = _Content(b"synthetic-private-response")
    inner = _session("cloudflare", content, status=status)
    inner.state = SandboxSessionState(
        type="test", manifest=Manifest(), snapshot=NoopSnapshot(id="test")
    )
    events: list[SandboxSessionEvent] = []
    wrapper = SandboxSession(
        inner,
        instrumentation=Instrumentation(
            sinks=[CallbackSink(lambda event, _: events.append(event), mode="sync")]
        ),
    )
    output = await ViewImageTool(session=wrapper).run(ViewImageArgs(path="image.png"))
    assert output == "unable to read image at `image.png`: WorkspaceArchiveReadError"
    finish = next(event for event in events if event.op == "read" and event.phase == "finish")
    assert isinstance(finish, SandboxSessionFinishEvent)
    assert finish.error_retryable is retryable
    assert "synthetic-private-response" not in finish.model_dump_json()
    assert content.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("spacing", [100, 70000])
async def test_view_image_does_not_count_framing_as_image_data(
    spacing: int,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import agents.sandbox.capabilities.tools.view_image as image_module
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest

    monkeypatch.setattr(image_module, "_MAX_IMAGE_BYTES", 32)
    wire = b'data: {"type":"metadata","isBinary":true}\n\n' + b":" + b" " * spacing
    content = _Content(wire)
    session = _session("cloudflare", content)
    session.state = SimpleNamespace(manifest=Manifest())
    output = await ViewImageTool(session=session).run(ViewImageArgs(path="image.png"))
    assert output == "unable to read image at `image.png`: WorkspaceArchiveReadError"
    assert content.closed
    if spacing == 70000:
        assert content.offset < len(wire)


@pytest.mark.asyncio
async def test_view_image_preserves_vercel_user_rejection() -> None:
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest

    content = _Content(b"image")
    inner = _session("vercel", content)
    inner.state = SimpleNamespace(manifest=Manifest())
    output = await ViewImageTool(session=inner, user="reader").run(ViewImageArgs(path="image.png"))
    assert output == "unable to read image at `image.png`: ConfigurationError"
    assert content.offset == 0


@pytest.mark.asyncio
async def test_view_image_docker_bounds_exec_as_user() -> None:
    pytest.importorskip("docker")
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest
    from agents.sandbox.sandboxes.docker import DockerSandboxSession
    from agents.sandbox.types import User
    from agents.tool import ToolOutputImage

    inner = object.__new__(DockerSandboxSession)
    inner.state = SimpleNamespace(manifest=Manifest())
    inner._validate_path_access = AsyncMock(return_value=Path("/workspace/image.png"))
    inner.exec = AsyncMock(
        return_value=ExecResult(stdout=b"\x89PNG\r\n\x1a\n", stderr=b"", exit_code=0)
    )
    user = User(name="reader")
    output = await ViewImageTool(session=inner, user=user).run(ViewImageArgs(path="image.png"))
    assert isinstance(output, ToolOutputImage)
    inner.exec.assert_awaited_once()
    assert inner.exec.call_args.kwargs["user"] == user
    # Slow mounts must retain the normal read policy, even for small images.
    assert inner.exec.call_args.kwargs.get("timeout") is None
    assert inner.exec.call_args.args[-1] == str(10 * 1024 * 1024 + 1)


@pytest.mark.skipif(sys.platform == "win32", reason="Runs the Docker shell command locally")
@pytest.mark.asyncio
@pytest.mark.parametrize("size", [31, 32, 33, 100])
async def test_view_image_docker_without_byte_head(
    size: int, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import subprocess

    pytest.importorskip("docker")
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool, view_image
    from agents.sandbox.manifest import Manifest
    from agents.sandbox.sandboxes.docker import DockerSandboxSession
    from agents.tool import ToolOutputImage

    monkeypatch.setattr(view_image, "_MAX_IMAGE_BYTES", 32)
    data = b"\x89PNG\r\n\x1a\n" + bytes(range(size - 8))
    path = tmp_path / "image with spaces.png"
    path.write_bytes(data)
    inner = object.__new__(DockerSandboxSession)
    inner.state = SimpleNamespace(manifest=Manifest())
    inner._validate_path_access = AsyncMock(return_value=path)

    async def run(program: str, flag: str, script: str, *args: str, **kwargs: object) -> ExecResult:
        # Simulate a read-only container whose head rejects the non-POSIX -c option.
        result = await asyncio.to_thread(
            subprocess.run,
            [program, flag, "head() { return 2; }\n" + script, *args],
            capture_output=True,
            timeout=5,
        )
        assert len(result.stdout) <= 33
        return ExecResult(stdout=result.stdout, stderr=result.stderr, exit_code=result.returncode)

    inner.exec = AsyncMock(side_effect=run)
    output = await ViewImageTool(session=inner).run(ViewImageArgs(path="image.png"))
    if size <= 32:
        assert isinstance(output, ToolOutputImage)
        assert output.image_url == "data:image/png;base64," + base64.b64encode(data).decode()
    else:
        assert isinstance(output, str) and "exceeded the allowed size" in output


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", PROVIDERS)
async def test_view_image_keeps_custom_provider_read(provider: str) -> None:
    import io

    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest
    from agents.tool import ToolOutputImage

    content = _Content(b"unused")
    inner = _session(provider, content)
    inner.state = SimpleNamespace(manifest=Manifest())
    stream = io.BytesIO(b"\x89PNG\r\n\x1a\ncustom")
    inner.read = AsyncMock(return_value=stream)
    output = await ViewImageTool(session=inner, user="custom-reader").run(
        ViewImageArgs(path="image.png")
    )
    assert isinstance(output, ToolOutputImage)
    assert (
        output.image_url
        == "data:image/png;base64," + base64.b64encode(b"\x89PNG\r\n\x1a\ncustom").decode()
    )
    inner.read.assert_awaited_once_with(Path("/workspace/image.png"), user="custom-reader")
    assert stream.closed
    assert content.offset == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", ["small", "exact", "large", "read_error", "cancel", "start_error", "failed", "timeout"]
)
async def test_view_image_modal_stream_lifecycle(
    case: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    pytest.importorskip("modal")
    from agents.extensions.sandbox.modal.sandbox import ModalSandboxSession
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool, view_image
    from agents.sandbox.manifest import Manifest
    from agents.tool import ToolOutputImage

    monkeypatch.setattr(view_image, "_MAX_IMAGE_BYTES", 32)
    inner = object.__new__(ModalSandboxSession)
    inner.state = SimpleNamespace(manifest=Manifest(), timeout=300)
    path = Path("/workspace/image.png")
    inner._validate_path_access = AsyncMock(return_value=path)
    inner._check_read_with_exec = AsyncMock(return_value=path)
    inner._ensure_sandbox = AsyncMock()
    data = b"\x89PNG\r\n\x1a\n" + bytes(range({"small": 3, "large": 92}.get(case, 24)))
    content = _Content(data)

    async def output_stream() -> AsyncIterator[bytes]:
        try:
            async for chunk in content:
                yield chunk
                if case == "cancel":
                    raise asyncio.CancelledError
                if case == "read_error":
                    raise OSError("private response")
        finally:
            content.close()

    status = {"failed": 2, "timeout": -1}.get(case, 0)
    proc = SimpleNamespace(
        stdout=output_stream(), wait=SimpleNamespace(aio=AsyncMock(return_value=status))
    )
    sandbox = MagicMock()
    sandbox.open.aio = AsyncMock(side_effect=AssertionError("unexpected persistent handle"))
    sandbox.exec.aio = AsyncMock(return_value=proc)
    if case == "start_error":
        sandbox.exec.aio.side_effect = OSError("lost start acknowledgement")
    inner._sandbox = sandbox
    run = ViewImageTool(session=inner, user="reader").run(ViewImageArgs(path="image.png"))
    if case == "cancel":
        with pytest.raises(asyncio.CancelledError):
            await run
    else:
        output = await run
        if case in ("small", "exact"):
            assert isinstance(output, ToolOutputImage)
            assert output.image_url == "data:image/png;base64," + base64.b64encode(data).decode()
        elif case == "large":
            assert isinstance(output, str) and "exceeded the allowed size" in output
            assert content.offset == 33
            proc.wait.aio.assert_not_awaited()
        else:
            assert output == "unable to read image at `image.png`: WorkspaceArchiveReadError"
    inner._check_read_with_exec.assert_awaited_once_with(path, user="reader")
    sandbox.open.aio.assert_not_awaited()
    sandbox.terminate.assert_not_called()
    # Modal can report a download deadline as EOF even when the command exited 0.
    call = sandbox.exec.aio.await_args
    assert call is not None and call.kwargs.get("timeout") is None
    if case != "start_error":
        assert content.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("method", ["exec", "_exec_internal"])
async def test_view_image_preserves_modal_execution_override(method: str) -> None:
    pytest.importorskip("modal")
    from agents.extensions.sandbox.modal.sandbox import ModalSandboxSession
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest
    from agents.tool import ToolOutputImage

    inner = object.__new__(ModalSandboxSession)
    inner.state = SimpleNamespace(manifest=Manifest())
    inner._validate_path_access = AsyncMock(return_value=Path("/workspace/image.png"))
    data = b"\x89PNG\r\n\x1a\ncustom"
    override = AsyncMock(return_value=ExecResult(stdout=data, stderr=b"", exit_code=0))
    setattr(inner, method, override)
    output = await ViewImageTool(session=inner).run(ViewImageArgs(path="image.png"))
    assert isinstance(output, ToolOutputImage)
    assert output.image_url == "data:image/png;base64," + base64.b64encode(data).decode()
    override.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("probe_exit", [1, 2])
async def test_view_image_docker_preserves_missing_and_denied_errors(probe_exit: int) -> None:
    pytest.importorskip("docker")
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest
    from agents.sandbox.sandboxes.docker import DockerSandboxSession

    inner = object.__new__(DockerSandboxSession)
    inner.state = SimpleNamespace(manifest=Manifest())
    inner._validate_path_access = AsyncMock(return_value=Path("/workspace/image.png"))
    inner.exec = AsyncMock(
        side_effect=[
            ExecResult(stdout=b"", stderr=b"synthetic read failure", exit_code=1),
            ExecResult(stdout=b"", stderr=b"", exit_code=probe_exit),
        ]
    )
    output = await ViewImageTool(session=inner, user="reader").run(ViewImageArgs(path="image.png"))
    assert output == (
        "image path `image.png` was not found"
        if probe_exit == 1
        else "unable to read image at `image.png`: WorkspaceArchiveReadError"
    )
    assert all(call.kwargs["user"] == "reader" for call in inner.exec.await_args_list)


@pytest.mark.asyncio
async def test_view_image_wrapper_preserves_user_and_instrumentation() -> None:
    import io

    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.testing import scripted_sandbox_session
    from agents.tool import ToolOutputImage

    stream = io.BytesIO(b"\x89PNG\r\n\x1a\n")
    inner = scripted_sandbox_session([{"method": "read", "responder": lambda _: stream}])
    events: list[SandboxSessionEvent] = []
    wrapper = SandboxSession(
        inner,
        instrumentation=Instrumentation(
            sinks=[CallbackSink(lambda event, _: events.append(event), mode="sync")],
        ),
    )
    output = await ViewImageTool(session=wrapper, user="reader").run(
        ViewImageArgs(path="image.png")
    )
    assert isinstance(output, ToolOutputImage)
    assert inner.calls[0].kwargs["user"] == "reader"
    assert [(event.op, event.phase) for event in events] == [("read", "start"), ("read", "finish")]
    assert stream.closed
    inner.assert_complete()


@pytest.mark.asyncio
@pytest.mark.parametrize("provider", ["e2b", "blaxel"])
async def test_view_image_cancellation_closes_provider_stream(provider: str) -> None:
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest

    started = asyncio.Event()

    class SuspendedContent(_Content):
        async def chunks(self, chunk_size: int = 3) -> AsyncIterator[bytes]:
            yield b"\x89PNG\r\n\x1a\n"
            started.set()
            await asyncio.Future()

    content = SuspendedContent(b"unused")
    inner = _session(provider, content)
    inner.state = SimpleNamespace(manifest=Manifest())
    task = asyncio.create_task(ViewImageTool(session=inner).run(ViewImageArgs(path="image.png")))
    try:
        await asyncio.wait_for(started.wait(), timeout=5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert content.closed
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
@pytest.mark.parametrize("size", [32, 100000])
async def test_view_image_blaxel_retries_partial_download_without_duplicate_bytes(
    size: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool, view_image
    from agents.sandbox.manifest import Manifest
    from agents.tool import ToolOutputImage

    pytest.importorskip("blaxel.core.sandbox.transient_retry")
    monkeypatch.setenv("BL_SANDBOX_READ_RETRIES", "1")
    monkeypatch.setattr(view_image, "_MAX_IMAGE_BYTES", 32)

    class ResetContent(_Content):
        async def chunks(self, chunk_size: int = 3) -> AsyncIterator[bytes]:
            yield b"failed attempt bytes"
            raise httpx.ReadError("Connection reset by peer")

    failed = ResetContent(b"unused")
    successful = _Content(b"\x89PNG\r\n\x1a\n" + b"x" * (size - 8))
    session = _session("blaxel", failed)
    successful.status_code = 200  # type: ignore[attr-defined]
    stream = MagicMock(side_effect=[failed, successful])
    session._sandbox.fs.get_client = lambda: SimpleNamespace(stream=stream)
    session.state = SimpleNamespace(manifest=Manifest())
    output = await ViewImageTool(session=session).run(ViewImageArgs(path="image.png"))
    if size == 32:
        assert isinstance(output, ToolOutputImage)
        assert output.image_url == (
            "data:image/png;base64," + base64.b64encode(successful.data).decode()
        )
    else:
        assert output == (
            "image path `image.png` exceeded the allowed size of 10MB; "
            "resize or compress the image and try again"
        )
        assert successful.offset <= 35
    assert stream.call_count == 2
    assert failed.closed and successful.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("retries,attempts", [(0, 1), (1, 2)])
async def test_blaxel_image_read_honors_provider_retry_budget(
    retries: int, attempts: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    pytest.importorskip("blaxel.core.sandbox.transient_retry")
    monkeypatch.setenv("BL_SANDBOX_READ_RETRIES", str(retries))

    class ResetContent(_Content):
        async def chunks(self, chunk_size: int = 3) -> AsyncIterator[bytes]:
            yield b"partial"
            raise httpx.ReadError("synthetic-private-response")

    responses = [ResetContent(b"unused") for _ in range(attempts)]
    session = _session("blaxel", responses[0])
    for response in responses[1:]:
        response.status_code = 200  # type: ignore[attr-defined]
    stream = MagicMock(side_effect=responses)
    session._sandbox.fs.get_client = lambda: SimpleNamespace(stream=stream)
    with pytest.raises(WorkspaceArchiveReadError) as caught:
        await session._read_for_image(Path("image.png"), max_bytes=32)
    assert stream.call_count == attempts
    assert all(response.closed for response in responses)
    assert caught.value.__context__ is None
    assert "synthetic-private-response" not in repr(vars(caught.value))


@pytest.mark.asyncio
async def test_blaxel_image_read_without_optional_retry_helper(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "blaxel.core.sandbox.transient_retry", None)
    content = _Content(b"exact bytes")
    session = _session("blaxel", content)
    with await session._read_for_image(Path("image.png"), max_bytes=5) as stream:
        assert stream.read() == b"exact"
    assert content.closed


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", ["normal", "explicit", "environment"])
@pytest.mark.parametrize("custom_auth", [False, True])
async def test_blaxel_image_read_refreshes_warm_client_headers(
    destination: str, custom_auth: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from agents.extensions.sandbox.blaxel.sandbox import BlaxelSandboxSession

    fs_module = pytest.importorskip("blaxel.core.sandbox.default.filesystem")
    action = pytest.importorskip("blaxel.core.sandbox.default.action")
    settings_module = pytest.importorskip("blaxel.core.common.settings")
    from blaxel.core.client.models import Metadata, Sandbox, SandboxSpec
    from blaxel.core.sandbox.types import SandboxConfiguration

    # Synthetic headers only. All requests stay inside the mock transport.
    global_settings = SimpleNamespace(
        headers={"Authorization": "synthetic-old-global", "X-Global": "old"},
        workspace="test",
        run_url="https://example.invalid",
        env="test",
    )
    for module in (settings_module, fs_module, action):
        monkeypatch.setattr(module, "settings", global_settings)
    if destination == "environment":
        monkeypatch.setenv("BL_SANDBOXES_TEST_URL", "https://environment.invalid")
    config = SandboxConfiguration(
        sandbox=Sandbox(
            metadata=Metadata(name="test", url="https://example.invalid"), spec=SandboxSpec()
        ),
        force_url="https://preview.invalid" if destination == "explicit" else None,
        headers={"X-Session": "old"},
    )
    fs = fs_module.SandboxFileSystem(config)
    client = fs.get_client()
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        return httpx.Response(200, content=b"exact bytes")

    client._transport = httpx.MockTransport(respond)
    client._mounts = {}
    global_settings.headers = {"Authorization": "synthetic-new-global", "X-Global": "new"}
    config.headers = {"X-Session": "new", "X-Blaxel-Preview-Token": "synthetic-preview"}
    if custom_auth:
        config.headers["Authorization"] = "synthetic-custom"
    session = object.__new__(BlaxelSandboxSession)
    session._sandbox = SimpleNamespace(fs=fs)
    session._validate_path_access = AsyncMock(return_value=Path("/workspace/image.png"))
    try:
        # Public bounded reads keep the released cached-client header policy.
        assert await session.read_bounded(Path("image.png"), max_bytes=5) == b"exact"
        assert len(requests) == 1
        assert requests[0].headers["X-Session"] == "old"
        if destination == "explicit":
            assert "Authorization" not in requests[0].headers
        else:
            assert requests[0].headers["Authorization"] == "synthetic-old-global"
        requests.clear()
        with await session._read_for_image(Path("image.png"), max_bytes=5) as stream:
            assert stream.read() == b"exact"
        assert len(requests) == 1
        request = requests[0]
        expected_host = {
            "normal": "example.invalid",
            "explicit": "preview.invalid",
            "environment": "environment.invalid",
        }[destination]
        assert request.url.host == expected_host
        assert request.url.path == "/filesystem//workspace/image.png"
        assert request.headers["X-Session"] == "new"
        assert request.headers["X-Blaxel-Preview-Token"] == "synthetic-preview"
        assert request.headers["Accept"] == "application/octet-stream"
        if custom_auth:
            assert request.headers["Authorization"] == "synthetic-custom"
        elif destination == "explicit":
            assert "Authorization" not in request.headers
        else:
            assert request.headers["Authorization"] == "synthetic-new-global"
        if destination == "explicit":
            assert "X-Global" not in request.headers
        else:
            assert request.headers["X-Global"] == "new"
    finally:
        await client.aclose()


@pytest.mark.asyncio
async def test_blaxel_public_bounded_read_keeps_single_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import httpx

    monkeypatch.setenv("BL_SANDBOX_READ_RETRIES", "1")

    class ResetContent(_Content):
        async def chunks(self, chunk_size: int = 3) -> AsyncIterator[bytes]:
            yield b"partial"
            raise httpx.ReadError("synthetic-private-response")

    failed = ResetContent(b"unused")
    successful = _Content(b"second attempt")
    session = _session("blaxel", failed)
    successful.status_code = 200  # type: ignore[attr-defined]
    stream = MagicMock(side_effect=[failed, successful])
    session._sandbox.fs.get_client = lambda: SimpleNamespace(stream=stream)
    with pytest.raises(WorkspaceArchiveReadError) as caught:
        await session.read_bounded(Path("out.jsonl"), max_bytes=32)
    assert stream.call_count == 1
    assert failed.closed
    assert caught.value.__context__ is None
    assert "synthetic-private-response" not in repr(vars(caught.value))


@pytest.mark.asyncio
@pytest.mark.parametrize("destination", ["normal", "explicit", "environment"])
async def test_blaxel_image_retry_pins_request_snapshot(
    destination: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    import httpx

    from agents.extensions.sandbox.blaxel.sandbox import BlaxelSandboxSession
    from agents.sandbox.capabilities.tools import ViewImageArgs, ViewImageTool
    from agents.sandbox.manifest import Manifest
    from agents.tool import ToolOutputImage

    fs_module = pytest.importorskip("blaxel.core.sandbox.default.filesystem")
    action = pytest.importorskip("blaxel.core.sandbox.default.action")
    settings_module = pytest.importorskip("blaxel.core.common.settings")
    pytest.importorskip("blaxel.core.sandbox.transient_retry")
    from blaxel.core.client.models import Metadata, Sandbox, SandboxSpec
    from blaxel.core.sandbox.types import SandboxConfiguration

    monkeypatch.setenv("BL_SANDBOX_READ_RETRIES", "1")
    settings = SimpleNamespace(headers={"X-Global": "warm"})
    for module in (settings_module, fs_module, action):
        monkeypatch.setattr(module, "settings", settings)
    if destination == "environment":
        monkeypatch.setenv("BL_SANDBOXES_TEST_URL", "https://environment.invalid")
    config = SandboxConfiguration(
        sandbox=Sandbox(
            metadata=Metadata(name="test", url="https://example.invalid"), spec=SandboxSpec()
        ),
        force_url="https://preview.invalid" if destination == "explicit" else None,
        headers={"X-Session": "warm"},
    )
    filesystem = fs_module.SandboxFileSystem(config)
    client = filesystem.get_client()
    settings.headers = {"X-Global": "image-start"}
    config.headers = {"X-Session": "image-start"}
    requests: list[httpx.Request] = []
    payload = b"\x89PNG\r\n\x1a\nexact-image"

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if len(requests) == 1:
            settings.headers = {"X-Global": "later"}
            config.headers = {"X-Session": "later"}
            if destination == "explicit":
                config.force_url = "https://changed.invalid"
            elif destination == "environment":
                monkeypatch.setenv("BL_SANDBOXES_TEST_URL", "https://changed.invalid")
            else:
                config.sandbox.metadata.url = "https://changed.invalid"
            raise httpx.ReadError("Connection reset by peer")
        return httpx.Response(200, content=payload)

    client._transport = httpx.MockTransport(respond)
    client._mounts = {}
    session = object.__new__(BlaxelSandboxSession)
    session._sandbox = SimpleNamespace(fs=filesystem)
    session._validate_path_access = AsyncMock(return_value=Path("/workspace/image.png"))
    session.state = SimpleNamespace(manifest=Manifest())
    try:
        output = await ViewImageTool(session=session).run(ViewImageArgs(path="image.png"))
        assert isinstance(output, ToolOutputImage)
        assert output.image_url == "data:image/png;base64," + base64.b64encode(payload).decode()
        assert len(requests) == 2
        for request in requests:
            assert (
                request.url.host
                == {
                    "normal": "example.invalid",
                    "explicit": "preview.invalid",
                    "environment": "environment.invalid",
                }[destination]
            )
            assert request.headers["X-Session"] == "image-start"
            if destination == "explicit":
                assert "X-Global" not in request.headers
            else:
                assert request.headers["X-Global"] == "image-start"
    finally:
        await client.aclose()
