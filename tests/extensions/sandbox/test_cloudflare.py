from __future__ import annotations

import asyncio
import base64
import io
import json
import tarfile
import uuid
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import aiohttp
import pytest
from yarl import URL

from agents.extensions.sandbox.cloudflare import (
    CloudflareBucketMountStrategy,
    CloudflareSandboxClient,
    CloudflareSandboxClientOptions,
    CloudflareSandboxSession,
    CloudflareSandboxSessionState,
)
from agents.extensions.sandbox.cloudflare.sandbox import (
    _CloudflarePtyProcessEntry,
    _SSEDecoder,
    _SSELineDecoder,
)
from agents.sandbox.entries import Dir, GCSMount, R2Mount, S3Mount
from agents.sandbox.errors import (
    ConfigurationError,
    ErrorCode,
    ExecTimeoutError,
    ExecTransportError,
    InvalidManifestPathError,
    MountConfigError,
    PtySessionNotFoundError,
    SandboxRuntimeError,
    WorkspaceArchiveReadError,
    WorkspaceArchiveWriteError,
    WorkspaceReadNotFoundError,
    WorkspaceStartError,
    WorkspaceStopError,
    WorkspaceWriteTypeError,
)
from agents.sandbox.manifest import Environment, Manifest
from agents.sandbox.session.dependencies import Dependencies
from agents.sandbox.session.pty_types import PTY_PROCESSES_MAX, allocate_pty_process_id
from agents.sandbox.snapshot import LocalSnapshot, NoopSnapshot, SnapshotBase
from agents.sandbox.types import ExecResult
from agents.sandbox.workspace_paths import SandboxPathGrant, WorkspacePathPolicy

_WORKER_URL = "https://sandbox-cf.example.workers.dev"


class _FakeResponse:
    def __init__(self, status: int = 200, json_body: Any = None, raw_body: bytes = b"") -> None:
        self.status = status
        self._json_body = json_body
        self._raw_body = raw_body
        self.read_calls = 0

    async def json(self, *, content_type: str | None = None) -> Any:
        _ = content_type
        if self._json_body is not None:
            return self._json_body
        return json.loads(self._raw_body)

    async def read(self) -> bytes:
        self.read_calls += 1
        if self._json_body is not None:
            return json.dumps(self._json_body).encode()
        return self._raw_body

    async def __aenter__(self) -> _FakeResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        _ = args


class _FakeStreamContent:
    def __init__(self, data: bytes | list[bytes]) -> None:
        self._chunks = [data] if isinstance(data, bytes) else data

    async def iter_any(self) -> Any:
        for chunk in self._chunks:
            yield chunk


class _FakeSSEResponse:
    def __init__(self, status: int, sse_body: bytes, sse_chunks: list[bytes] | None = None) -> None:
        self.status = status
        self.content = _FakeStreamContent(sse_body if sse_chunks is None else sse_chunks)

    async def json(self, *, content_type: str | None = None) -> Any:
        _ = content_type
        return {}

    async def __aenter__(self) -> _FakeSSEResponse:
        return self

    async def __aexit__(self, *args: object) -> None:
        _ = args


class _FakeHttp:
    def __init__(
        self, responses: dict[str, _FakeResponse | _FakeSSEResponse] | None = None
    ) -> None:
        self._responses: dict[tuple[str, str], _FakeResponse | _FakeSSEResponse] = {}
        self.default_response: _FakeResponse | _FakeSSEResponse = _FakeResponse(
            status=200, json_body={"ok": True}
        )
        self.calls: list[dict[str, Any]] = []
        self.closed = False
        self.ws_connect_calls: list[dict[str, Any]] = []
        self.fake_ws: _FakeWebSocket | None = None
        if responses:
            for key, val in responses.items():
                method, _, suffix = key.partition(" ")
                self._responses[(method.upper(), suffix)] = val

    def _match(self, method: str, url: str) -> _FakeResponse | _FakeSSEResponse:
        for (m, suffix), resp in self._responses.items():
            if m == method and suffix in url:
                return resp
        return self.default_response

    def _record(self, method: str, url: str, **kwargs: Any) -> _FakeResponse | _FakeSSEResponse:
        self.calls.append({"method": method, "url": url, **kwargs})
        return self._match(method, url)

    def post(self, url: str, **kwargs: Any) -> _FakeResponse | _FakeSSEResponse:
        return self._record("POST", url, **kwargs)

    def get(self, url: str, **kwargs: Any) -> _FakeResponse | _FakeSSEResponse:
        return self._record("GET", url, **kwargs)

    def put(self, url: str, **kwargs: Any) -> _FakeResponse | _FakeSSEResponse:
        return self._record("PUT", url, **kwargs)

    def delete(self, url: str, **kwargs: Any) -> _FakeResponse | _FakeSSEResponse:
        return self._record("DELETE", url, **kwargs)

    async def ws_connect(self, url: str, **kwargs: Any) -> _FakeWebSocket:
        self.ws_connect_calls.append({"url": url, **kwargs})
        if self.fake_ws is None:
            raise RuntimeError("fake_ws must be set before ws_connect")
        return self.fake_ws

    async def close(self) -> None:
        self.closed = True


class _FakeWebSocket:
    def __init__(self, frames: list[aiohttp.WSMessage] | None = None) -> None:
        self.frames = list(frames or [])
        self.sent_bytes: list[bytes] = []
        self.closed = False

    async def receive(self) -> aiohttp.WSMessage:
        if self.frames:
            return self.frames.pop(0)
        return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)

    async def send_bytes(self, data: bytes) -> None:
        self.sent_bytes.append(data)

    async def close(self) -> None:
        self.closed = True


class _BlockingFakeWebSocket(_FakeWebSocket):
    async def receive(self) -> aiohttp.WSMessage:
        if self.frames:
            return self.frames.pop(0)
        await asyncio.sleep(60.0)
        return aiohttp.WSMessage(aiohttp.WSMsgType.CLOSED, None, None)


def _valid_tar_bytes(name: str = "hello.txt") -> bytes:
    """Return a minimal valid tar archive for hydrate tests."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name=name)
        data = b"hello"
        info.size = len(data)
        tar.addfile(info, io.BytesIO(data))
    return buf.getvalue()


class _RestorableSnapshot(SnapshotBase):
    type: str = "test_restorable_snapshot"
    payload: bytes = b""

    def __init__(self, **kwargs: object) -> None:
        if "payload" not in kwargs:
            kwargs["payload"] = _valid_tar_bytes()
        super().__init__(**kwargs)  # type: ignore[arg-type]

    async def persist(self, data: io.IOBase, *, dependencies: Dependencies | None = None) -> None:
        _ = (data, dependencies)
        return None

    async def restore(self, *, dependencies: Dependencies | None = None) -> io.IOBase:
        _ = dependencies
        return io.BytesIO(self.payload)

    async def restorable(self, *, dependencies: Dependencies | None = None) -> bool:
        _ = dependencies
        return True


def _make_state(
    *,
    worker_url: str = _WORKER_URL,
    sandbox_id: str = "abc123",
    manifest: Manifest | None = None,
) -> CloudflareSandboxSessionState:
    return CloudflareSandboxSessionState(
        session_id=uuid.uuid4(),
        manifest=manifest or Manifest(),
        snapshot=NoopSnapshot(id="snapshot"),
        worker_url=worker_url,
        sandbox_id=sandbox_id,
    )


def _make_session(
    *,
    state: CloudflareSandboxSessionState | None = None,
    fake_http: _FakeHttp | None = None,
    exec_timeout_s: float | None = None,
    request_timeout_s: float | None = None,
) -> CloudflareSandboxSession:
    sess = CloudflareSandboxSession(
        state=state or _make_state(),
        http=cast(Any, fake_http),
        exec_timeout_s=exec_timeout_s,
        request_timeout_s=request_timeout_s,
    )

    # Override remote path normalization so tests do not need a live exec endpoint
    # for the runtime helper script.  Dedicated tests verify the override is wired in.
    async def _sync_normalize(path: Path | str, *, for_write: bool = False) -> Path:
        return sess.normalize_path(path, for_write=for_write)

    sess._validate_path_access = _sync_normalize  # type: ignore[method-assign]
    return sess


def _build_sse_body(stdout: str = "", stderr: str = "", exit_code: int = 0) -> bytes:
    parts: list[str] = []
    if stdout:
        parts.append(f"event: stdout\ndata: {base64.b64encode(stdout.encode()).decode()}\n\n")
    if stderr:
        parts.append(f"event: stderr\ndata: {base64.b64encode(stderr.encode()).decode()}\n\n")
    parts.append(f'event: exit\ndata: {{"exit_code": {exit_code}}}\n\n')
    return "".join(parts).encode("utf-8")


def _exec_ok_response(stdout: str = "", stderr: str = "", exit_code: int = 0) -> _FakeSSEResponse:
    return _FakeSSEResponse(
        status=200,
        sse_body=_build_sse_body(stdout=stdout, stderr=stderr, exit_code=exit_code),
    )


def _streamed_payload_response(*, payload: bytes, is_binary: bool) -> _FakeResponse:
    chunk = base64.b64encode(payload).decode() if is_binary else payload.decode()
    body = (
        f'data: {{"type":"metadata","isBinary":{str(is_binary).lower()}}}\n\n'
        f'data: {{"type":"chunk","data":"{chunk}"}}\n\n'
        'data: {"type":"complete"}\n\n'
    ).encode()
    return _FakeResponse(status=200, raw_body=body)


def _truncated_streamed_payload_response(*, payload: bytes, is_binary: bool) -> _FakeResponse:
    chunk = base64.b64encode(payload).decode() if is_binary else payload.decode()
    body = (
        f'data: {{"type":"metadata","isBinary":{str(is_binary).lower()}}}\n\n'
        f'data: {{"type":"chunk","data":"{chunk}"}}\n\n'
    ).encode()
    return _FakeResponse(status=200, raw_body=body)


def _ws_text_frame(payload: dict[str, object]) -> aiohttp.WSMessage:
    return aiohttp.WSMessage(aiohttp.WSMsgType.TEXT, json.dumps(payload), None)


def _ws_binary_frame(payload: bytes) -> aiohttp.WSMessage:
    return aiohttp.WSMessage(aiohttp.WSMsgType.BINARY, payload, None)


async def _register_pty_entry(
    session: CloudflareSandboxSession,
    *,
    ws: _FakeWebSocket,
    tty: bool,
    last_used: float = 0.0,
) -> int:
    pty_entry = _CloudflarePtyProcessEntry(ws=cast(Any, ws), tty=tty, last_used=last_used)
    async with session._pty_lock:
        process_id = allocate_pty_process_id(session._reserved_pty_process_ids)
        session._reserved_pty_process_ids.add(process_id)
        session._pty_processes[process_id] = pty_entry
    return process_id


def test_cloudflare_bucket_mount_strategy_round_trips_through_manifest_parse() -> None:
    manifest = Manifest.model_validate(
        {
            "entries": {
                "remote": {
                    "type": "s3_mount",
                    "bucket": "bucket",
                    "mount_strategy": {"type": "cloudflare_bucket_mount"},
                }
            }
        }
    )

    mount = manifest.entries["remote"]

    assert isinstance(mount, S3Mount)
    assert isinstance(mount.mount_strategy, CloudflareBucketMountStrategy)


def test_cloudflare_bucket_mount_strategy_builds_s3_config() -> None:
    strategy = CloudflareBucketMountStrategy()
    mount = S3Mount(
        bucket="bucket",
        access_key_id="access-key",
        secret_access_key="secret-key",
        prefix="nested/prefix/",
        mount_strategy=strategy,
        read_only=False,
    )

    config = strategy._build_cloudflare_bucket_mount_config(mount)  # noqa: SLF001

    assert config.bucket_name == "bucket"
    assert config.bucket_endpoint_url == "https://s3.amazonaws.com"
    assert config.provider == "s3"
    assert config.key_prefix == "/nested/prefix/"
    assert config.credentials == {
        "access_key_id": "access-key",
        "secret_access_key": "secret-key",
    }
    assert config.read_only is False


def test_cloudflare_bucket_mount_strategy_builds_r2_config() -> None:
    strategy = CloudflareBucketMountStrategy()
    mount = R2Mount(
        bucket="bucket",
        account_id="abc123accountid",
        access_key_id="access-key",
        secret_access_key="secret-key",
        mount_strategy=strategy,
    )

    config = strategy._build_cloudflare_bucket_mount_config(mount)  # noqa: SLF001

    assert config.bucket_name == "bucket"
    assert config.bucket_endpoint_url == "https://abc123accountid.r2.cloudflarestorage.com"
    assert config.provider == "r2"
    assert config.key_prefix is None
    assert config.credentials == {
        "access_key_id": "access-key",
        "secret_access_key": "secret-key",
    }
    assert config.read_only is True


def test_cloudflare_bucket_mount_strategy_builds_gcs_hmac_config() -> None:
    strategy = CloudflareBucketMountStrategy()
    mount = GCSMount(
        bucket="bucket",
        access_id="access-id",
        secret_access_key="secret-key",
        prefix="nested/prefix/",
        mount_strategy=strategy,
        read_only=False,
    )

    config = strategy._build_cloudflare_bucket_mount_config(mount)  # noqa: SLF001

    assert config.bucket_name == "bucket"
    assert config.bucket_endpoint_url == "https://storage.googleapis.com"
    assert config.provider == "gcs"
    assert config.key_prefix == "/nested/prefix/"
    assert config.credentials == {
        "access_key_id": "access-id",
        "secret_access_key": "secret-key",
    }
    assert config.read_only is False


def test_cloudflare_bucket_mount_strategy_rejects_gcs_native_auth() -> None:
    with pytest.raises(
        MountConfigError,
        match="gcs cloudflare bucket mounts require access_id and secret_access_key",
    ):
        GCSMount(
            bucket="bucket",
            service_account_file="/data/config/gcs.json",
            mount_strategy=CloudflareBucketMountStrategy(),
        )


def test_cloudflare_bucket_mount_strategy_rejects_s3_session_token() -> None:
    with pytest.raises(
        MountConfigError,
        match="cloudflare bucket mounts do not support s3 session_token credentials",
    ):
        S3Mount(
            bucket="bucket",
            access_key_id="access-key",
            secret_access_key="secret-key",
            session_token="session-token",
            mount_strategy=CloudflareBucketMountStrategy(),
        )


@pytest.mark.asyncio
async def test_cloudflare_create_uses_client_timeouts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def _fake_request_sandbox_id(
        self: CloudflareSandboxClient, worker_url: str, api_key: str | None, **kwargs: object
    ) -> str:
        return "mfrggzdfmy2tqnrzgezdgnbv"

    monkeypatch.setattr(CloudflareSandboxClient, "_request_sandbox_id", _fake_request_sandbox_id)

    client = CloudflareSandboxClient(exec_timeout_s=10.0, request_timeout_s=60.0)
    session = await client.create(
        options=CloudflareSandboxClientOptions(
            worker_url=_WORKER_URL,
        ),
        snapshot=None,
    )
    state = cast(CloudflareSandboxSessionState, session.state)
    assert state.worker_url == _WORKER_URL
    assert state.sandbox_id == "mfrggzdfmy2tqnrzgezdgnbv"
    # Timeouts should NOT be persisted in state.
    assert not hasattr(state, "exec_timeout_s")
    assert not hasattr(state, "request_timeout_s")
    # But the session instance should have them from the client, not from options.
    inner = cast(CloudflareSandboxSession, session._inner)
    assert inner._exec_timeout_s == 10.0
    assert inner._request_timeout_s == 60.0


@pytest.mark.asyncio
async def test_cloudflare_create_uses_injected_api_key_for_auth_header(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    created_headers: list[dict[str, str]] = []

    async def _fake_request_sandbox_id(
        self: CloudflareSandboxClient, worker_url: str, api_key: str | None, **kwargs: object
    ) -> str:
        return "mfrggzdfmy2tqnrzgezdgnbv"

    monkeypatch.setattr(CloudflareSandboxClient, "_request_sandbox_id", _fake_request_sandbox_id)

    class _RecordingClientSession:
        def __init__(self, *, headers: dict[str, str] | None = None) -> None:
            self.headers = headers or {}
            self.closed = False
            created_headers.append(self.headers)

        async def close(self) -> None:
            self.closed = True

    monkeypatch.setenv("CLOUDFLARE_SANDBOX_API_KEY", "env-token")
    monkeypatch.setattr(aiohttp, "ClientSession", _RecordingClientSession)

    client = CloudflareSandboxClient()
    session = await client.create(
        options=CloudflareSandboxClientOptions(
            worker_url=_WORKER_URL,
            api_key="injected-token",
        ),
        snapshot=None,
    )
    inner = cast(CloudflareSandboxSession, session._inner)
    inner._session()

    assert created_headers == [{"Authorization": "Bearer injected-token"}]
    await inner._close_http()


@pytest.mark.asyncio
async def test_cloudflare_create_rejects_non_workspace_root() -> None:
    client = CloudflareSandboxClient()
    with pytest.raises(ConfigurationError) as exc_info:
        await client.create(
            options=CloudflareSandboxClientOptions(worker_url=_WORKER_URL),
            manifest=Manifest(root="/tmp/app"),
            snapshot=None,
        )
    assert exc_info.value.error_code is ErrorCode.SANDBOX_CONFIG_INVALID
    assert exc_info.value.context["manifest_root"] == "/tmp/app"


@pytest.mark.asyncio
async def test_cloudflare_create_calls_post_sandbox_for_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify that create() calls POST /sandbox and uses the returned ID."""
    requested_urls: list[str] = []

    async def _fake_request_sandbox_id(
        self: CloudflareSandboxClient, worker_url: str, api_key: str | None, **kwargs: object
    ) -> str:
        requested_urls.append(worker_url)
        return "server2generated3id4base32"

    monkeypatch.setattr(CloudflareSandboxClient, "_request_sandbox_id", _fake_request_sandbox_id)

    client = CloudflareSandboxClient()
    session = await client.create(
        options=CloudflareSandboxClientOptions(worker_url=_WORKER_URL),
        snapshot=None,
    )
    state = cast(CloudflareSandboxSessionState, session.state)
    assert state.sandbox_id == "server2generated3id4base32"
    assert requested_urls == [_WORKER_URL]


@pytest.mark.asyncio
async def test_cloudflare_create_raises_on_post_sandbox_failure() -> None:
    """Verify that create() raises ConfigurationError when POST /sandbox fails."""
    client = CloudflareSandboxClient()
    with pytest.raises(ConfigurationError) as exc_info:
        await client.create(
            options=CloudflareSandboxClientOptions(
                worker_url="https://unreachable.invalid",
            ),
            snapshot=None,
        )
    assert exc_info.value.error_code is ErrorCode.SANDBOX_CONFIG_INVALID


@pytest.mark.asyncio
async def test_cloudflare_resume_uses_client_timeouts(monkeypatch: pytest.MonkeyPatch) -> None:
    async def _running(self: CloudflareSandboxSession) -> bool:
        _ = self
        return False

    monkeypatch.setattr(CloudflareSandboxSession, "running", _running)

    client = CloudflareSandboxClient(exec_timeout_s=11.0, request_timeout_s=77.0)
    state = _make_state()
    state = cast(
        CloudflareSandboxSessionState,
        client.deserialize_session_state(client.serialize_session_state(state)),
    )
    session = await client.resume(state)
    inner = cast(CloudflareSandboxSession, session._inner)
    assert session.state is state
    # Timeouts come from the client, not from state.
    assert inner._exec_timeout_s == 11.0
    assert inner._request_timeout_s == 77.0


@pytest.mark.asyncio
@pytest.mark.parametrize("worker_url", ["https://custom.example/worker", "http://localhost:8787"])
@pytest.mark.parametrize("is_running", [True, False])
@pytest.mark.parametrize("bind_worker", [True, False])
async def test_cloudflare_resume_preserves_worker_and_saved_state(
    monkeypatch: pytest.MonkeyPatch, worker_url: str, is_running: bool, bind_worker: bool
) -> None:
    # Provider-wire doubles preserve endpoint selection and cleanup without networking.
    http = _FakeHttp({"GET /running": _FakeResponse(json_body={"running": is_running})})
    monkeypatch.delenv("CLOUDFLARE_SANDBOX_API_KEY", raising=False)
    monkeypatch.setattr(aiohttp, "ClientSession", lambda **kwargs: http)

    async def request_id(*args: object, **kwargs: object) -> str:
        return "ordinary-session"

    monkeypatch.setattr(CloudflareSandboxClient, "_request_sandbox_id", request_id)
    original_client = CloudflareSandboxClient()
    original = await original_client.create(
        options=CloudflareSandboxClientOptions(worker_url=worker_url)
    )
    payload = json.loads(json.dumps(original_client.serialize_session_state(original.state)))
    client = (
        CloudflareSandboxClient(resume_worker_url=worker_url + "/")
        if bind_worker
        else CloudflareSandboxClient()
    )
    state = client.deserialize_session_state(payload)
    saved = client.serialize_session_state(state)

    resumed = await client.resume(state)

    assert resumed.state is state
    assert client.serialize_session_state(state) == saved
    assert http.calls[0]["url"] == worker_url + "/v1/sandbox/ordinary-session/running"
    if bind_worker:
        # Current application configuration remains authoritative for the live session.
        state.worker_url = "https://replacement.example/worker"
    http.fake_ws = _FakeWebSocket(
        frames=[_ws_text_frame({"type": "ready"}), _ws_text_frame({"type": "exit", "code": 0})]
    )
    await resumed.pty_exec_start("printf", "ordinary", shell=False, yield_time_s=0.01)
    assert http.ws_connect_calls == [
        {
            "url": worker_url.replace("http", "ws", 1)
            + "/v1/sandbox/ordinary-session/pty?cols=80&rows=24"
        }
    ]
    await resumed.running()
    await client.delete(resumed)
    assert all(call["url"].startswith(worker_url + "/") for call in http.calls)
    assert http.calls[-1]["method"] == "DELETE"
    assert http.closed


@pytest.mark.asyncio
async def test_cloudflare_resume_worker_mismatch_has_no_side_effects(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    constructions: list[object] = []

    def unexpected_http(*args: object, **kwargs: object) -> None:
        constructions.append((args, kwargs))
        pytest.fail("Resume must reject before constructing a provider HTTP client")

    monkeypatch.setattr(aiohttp, "ClientSession", unexpected_http)
    client = CloudflareSandboxClient(resume_worker_url="https://current.example/worker")
    state = _make_state(worker_url="https://previous.example/worker")
    state.workspace_root_ready = True
    before = client.serialize_session_state(state)

    with pytest.raises(ConfigurationError, match="does not match") as exc_info:
        await client.resume(state)

    assert exc_info.value.error_code is ErrorCode.SANDBOX_CONFIG_INVALID
    assert exc_info.value.op == "start"
    assert client.serialize_session_state(state) == before
    assert constructions == []


@pytest.mark.asyncio
@pytest.mark.parametrize("sandbox_id", ["", "group/session", "."])
async def test_cloudflare_bound_resume_rejects_ambiguous_saved_identity_before_http(
    monkeypatch: pytest.MonkeyPatch, sandbox_id: str
) -> None:
    # The transport parses URLs after the adapter chooses a route.
    http = _FakeHttp({"GET /running": _FakeResponse(json_body={"running": True})})
    constructions: list[object] = []

    def make_http(**kwargs: object) -> _FakeHttp:
        constructions.append(kwargs)
        return http

    monkeypatch.setattr(aiohttp, "ClientSession", make_http)
    client = CloudflareSandboxClient(resume_worker_url="https://current.example/worker")
    payload = client.serialize_session_state(
        _make_state(worker_url="https://current.example/worker")
    )
    payload["sandbox_id"] = sandbox_id
    state = client.deserialize_session_state(json.loads(json.dumps(payload)))
    before = client.serialize_session_state(state)

    with pytest.raises(ConfigurationError):
        await client.resume(state)

    assert constructions == []
    assert http.calls == []
    assert client.serialize_session_state(state) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "sandbox_id", ["session-1_2.3~4", "session café", "session:name", "session@name"]
)
async def test_cloudflare_bound_resume_uses_effective_worker_route(
    monkeypatch: pytest.MonkeyPatch, sandbox_id: str
) -> None:
    http = _FakeHttp({"GET /running": _FakeResponse(json_body={"running": True})})
    monkeypatch.setattr(aiohttp, "ClientSession", lambda **kwargs: http)
    worker = "https://current.example/team/worker"
    client = CloudflareSandboxClient(resume_worker_url=worker)
    state = _make_state(worker_url=worker, sandbox_id=sandbox_id)
    resumed = await client.resume(state)
    http.fake_ws = _FakeWebSocket(
        frames=[_ws_text_frame({"type": "ready"}), _ws_text_frame({"type": "exit", "code": 0})]
    )
    await resumed.pty_exec_start("printf", "ordinary", shell=False, yield_time_s=0.01)
    await resumed.running()
    await client.delete(resumed)

    expected_id = "session%20caf%C3%A9" if sandbox_id == "session café" else sandbox_id
    assert [URL(call["url"]).raw_path for call in http.calls] == [
        f"/team/worker/v1/sandbox/{expected_id}/running",
        f"/team/worker/v1/sandbox/{expected_id}/running",
        f"/team/worker/v1/sandbox/{expected_id}",
    ]
    websocket = URL(http.ws_connect_calls[0]["url"])
    assert websocket.scheme == "wss"
    assert websocket.host == "current.example"
    assert websocket.raw_path == f"/team/worker/v1/sandbox/{expected_id}/pty"


@pytest.mark.asyncio
async def test_cloudflare_bound_resume_keeps_worker_after_running_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    entered = asyncio.Event()
    release = asyncio.Event()

    class WaitingResponse(_FakeResponse):
        async def json(self, *, content_type: str | None = None) -> Any:
            entered.set()
            await release.wait()
            return {"running": True}

    http = _FakeHttp({"GET /running": WaitingResponse()})
    headers: list[object] = []

    def make_http(**kwargs: object) -> _FakeHttp:
        headers.append(kwargs["headers"])
        return http

    monkeypatch.setenv("CLOUDFLARE_SANDBOX_API_KEY", "test-current-key")
    monkeypatch.setattr(aiohttp, "ClientSession", make_http)
    worker = "https://current.example/team/worker"
    client = CloudflareSandboxClient(resume_worker_url=worker)
    state = _make_state(worker_url=worker)
    task = asyncio.create_task(client.resume(state))
    try:
        await entered.wait()
        state.worker_url = "https://previous.example/old-worker"
        release.set()
        resumed = await task
        http.fake_ws = _FakeWebSocket(
            frames=[_ws_text_frame({"type": "ready"}), _ws_text_frame({"type": "exit", "code": 0})]
        )
        await resumed.pty_exec_start("printf", "ordinary", shell=False, yield_time_s=0.01)
        await client.delete(resumed)
    finally:
        release.set()
        if not task.done():
            task.cancel()
        await asyncio.gather(task, return_exceptions=True)

    assert headers == [{"Authorization": "Bearer test-current-key"}]
    assert all(URL(call["url"]).host == "current.example" for call in http.calls)
    assert all(
        URL(call["url"]).raw_path.startswith("/team/worker/v1/sandbox/") for call in http.calls
    )
    assert URL(http.ws_connect_calls[0]["url"]).host == "current.example"
    assert URL(http.ws_connect_calls[0]["url"]).raw_path.startswith("/team/worker/v1/sandbox/")
    assert http.closed


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "close_failure"),
    [
        ("resume", False),
        ("running", False),
        ("exec", False),
        ("pty", False),
        ("delete", False),
        ("resume", True),
        ("delete", True),
    ],
)
async def test_cloudflare_bound_resume_rejects_redirects_and_releases_response(
    monkeypatch: pytest.MonkeyPatch, operation: str, close_failure: bool
) -> None:
    # Provider-wire doubles invoke aiohttp's redirect hook before any follow-up request.
    traces: list[aiohttp.TraceConfig] = []
    redirect = operation == "resume"
    response_closed = False
    attempts = 0

    class RedirectResponse(_FakeResponse):
        def close(self) -> None:
            nonlocal response_closed
            response_closed = True

        async def __aenter__(self) -> _FakeResponse:
            nonlocal attempts
            if redirect:
                attempts += 1
                params = cast(aiohttp.TraceRequestRedirectParams, SimpleNamespace(response=self))
                await traces[0].on_request_redirect[0](cast(Any, http), object(), params)
            return self

    class RedirectHttp(_FakeHttp):
        async def close(self) -> None:
            await super().close()
            if close_failure:
                raise RuntimeError("Synthetic close failure")

        def _record(self, method: str, url: str, **kwargs: Any) -> _FakeResponse:
            self.calls.append({"method": method, "url": url, **kwargs})
            return RedirectResponse(json_body={"running": True})

        async def ws_connect(self, url: str, **kwargs: Any) -> _FakeWebSocket:
            self.ws_connect_calls.append({"url": url, **kwargs})
            await RedirectResponse().__aenter__()
            raise AssertionError("A bound redirect must stop before WebSocket setup")

    http = RedirectHttp()

    def make_http(**kwargs: Any) -> RedirectHttp:
        traces.extend(kwargs["trace_configs"])
        return http

    monkeypatch.setattr(aiohttp, "ClientSession", make_http)
    worker = "https://current.example/team/worker"
    client = CloudflareSandboxClient(resume_worker_url=worker)
    state = _make_state(worker_url=worker)
    if operation == "resume":
        with pytest.raises(ConfigurationError, match="must not redirect"):
            await client.resume(state)
        assert http.closed
    else:
        resumed = await client.resume(state)
        redirect = True
        expected_error = ExecTransportError if operation in {"exec", "pty"} else ConfigurationError
        try:
            with pytest.raises(expected_error) as exc_info:
                if operation == "running":
                    await resumed.running()
                elif operation == "exec":
                    await resumed.exec("printf", "ordinary", shell=False)
                elif operation == "pty":
                    await resumed.pty_exec_start("printf", "ordinary", shell=False)
                else:
                    await client.delete(resumed)
            if operation == "delete":
                assert "must not redirect" in str(exc_info.value)
                assert http.closed
        finally:
            if not http.closed:
                await resumed._inner._close_http()
    assert attempts == 1
    assert response_closed


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", ["running", "pty", "delete"])
async def test_cloudflare_bound_resume_rechecks_identity_through_lifecycle(
    monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    http = _FakeHttp({"GET /running": _FakeResponse(json_body={"running": True})})
    monkeypatch.setattr(aiohttp, "ClientSession", lambda **kwargs: http)
    worker = "https://current.example/team/worker"
    client = CloudflareSandboxClient(resume_worker_url=worker)
    state = _make_state(worker_url=worker)
    resumed = await client.resume(state)
    state.sandbox_id = "group/session"
    calls_before = list(http.calls)

    if operation == "delete":
        # Deletion already treats provider failures as best-effort cleanup.
        await client.delete(resumed)
        assert http.closed
    else:
        with pytest.raises((ConfigurationError, ExecTransportError)):
            if operation == "running":
                await resumed.running()
            else:
                await resumed.pty_exec_start("printf", "ordinary", shell=False)
        await resumed._inner._close_http()

    assert http.calls == calls_before
    assert http.ws_connect_calls == []


@pytest.mark.parametrize("worker_url", ["", "/", "///"])
def test_cloudflare_rejects_empty_resume_worker_url(worker_url: str) -> None:
    with pytest.raises(ConfigurationError, match="must not be empty") as exc_info:
        CloudflareSandboxClient(resume_worker_url=worker_url)
    assert exc_info.value.op == "start"


@pytest.mark.asyncio
async def test_cloudflare_protected_mount_state_drops_identity_before_resume() -> None:
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="access-key",
                secret_access_key="secret-key",
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    client = CloudflareSandboxClient()
    payload = client.serialize_session_state(_make_state(manifest=manifest))

    assert payload["sandbox_id"] == ""
    assert payload["workspace_root_ready"] is False
    restored = client.deserialize_session_state(payload)
    rebound = restored.rebind_persisted_mount_authority(
        manifest,
        provider_backend_id="cloudflare",
    )

    with pytest.raises(MountConfigError, match="sandbox mount configuration is invalid"):
        await client.resume(rebound)


@pytest.mark.asyncio
async def test_cloudflare_resume_rejects_direct_state_with_configured_authority(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="access-key",
                secret_access_key="secret-key",
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    provider_calls = 0

    async def running(self: CloudflareSandboxSession) -> bool:
        nonlocal provider_calls
        _ = self
        provider_calls += 1
        return True

    monkeypatch.setattr(CloudflareSandboxSession, "running", running)

    with pytest.raises(MountConfigError, match="sandbox mount configuration is invalid"):
        await CloudflareSandboxClient().resume(_make_state(manifest=manifest))

    assert provider_calls == 0


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("is_running", "workspace_root_ready", "workspace_preserved", "workspace_reusable"),
    [
        (False, False, False, False),
        (False, True, False, False),
        (True, False, True, False),
        (True, True, True, True),
    ],
)
async def test_cloudflare_resume_sets_preserved_state_from_running(
    monkeypatch: pytest.MonkeyPatch,
    is_running: bool,
    workspace_root_ready: bool,
    workspace_preserved: bool,
    workspace_reusable: bool,
) -> None:
    running_calls: list[str] = []

    async def _running(self: CloudflareSandboxSession) -> bool:
        running_calls.append(self.state.sandbox_id)
        return is_running

    monkeypatch.setattr(CloudflareSandboxSession, "running", _running)

    client = CloudflareSandboxClient()
    state = _make_state()
    state.workspace_root_ready = workspace_root_ready

    session = await client.resume(state)

    inner = cast(CloudflareSandboxSession, session._inner)
    assert running_calls == ["abc123"]
    assert inner._workspace_state_preserved_on_start() is workspace_preserved  # noqa: SLF001
    assert inner._system_state_preserved_on_start() is workspace_preserved  # noqa: SLF001
    assert inner._can_reuse_preserved_workspace_on_resume() is workspace_reusable  # noqa: SLF001
    assert state.workspace_root_ready is (workspace_root_ready and is_running)


@pytest.mark.asyncio
async def test_cloudflare_exec_decodes_sse_output() -> None:
    sess = _make_session(
        fake_http=_FakeHttp({"POST /exec": _exec_ok_response(stdout="hello\n", stderr="warn")})
    )
    result = await sess._exec_internal("echo", "hello", timeout=5.0)
    assert result.stdout == b"hello\n"
    assert result.stderr == b"warn"
    assert result.exit_code == 0


@pytest.mark.asyncio
async def test_cloudflare_exec_handles_utf8_split_across_sse_chunks() -> None:
    body = 'event: error\ndata: {"error":"失败"}\n\n'.encode()
    split = body.index("失败".encode()) + 1
    sess = _make_session(
        fake_http=_FakeHttp(
            {
                "POST /exec": _FakeSSEResponse(
                    status=200,
                    sse_body=b"",
                    sse_chunks=[body[:split], body[split:]],
                )
            }
        )
    )

    with pytest.raises(ExecTransportError) as exc_info:
        await sess._exec_internal("echo", "hello", timeout=5.0)

    assert str(exc_info.value.__cause__) == "失败"


@pytest.mark.asyncio
async def test_cloudflare_exec_applies_manifest_environment() -> None:
    fake_http = _FakeHttp({"POST /exec": _exec_ok_response(stdout="hello")})
    sess = _make_session(
        state=_make_state(manifest=Manifest(environment=Environment(value={"A": "1", "B": "two"}))),
        fake_http=fake_http,
    )

    result = await sess._exec_internal("printenv", "A", timeout=5.0)

    assert result.exit_code == 0
    exec_calls = [call for call in fake_http.calls if call["method"] == "POST"]
    assert exec_calls[0]["json"]["argv"] == ["env", "A=1", "B=two", "printenv", "A"]


@pytest.mark.asyncio
async def test_cloudflare_exec_timeout_raises_exec_timeout_error() -> None:
    class _TimeoutHttp(_FakeHttp):
        def post(self, url: str, **kwargs: Any) -> Any:
            self._record("POST", url, **kwargs)
            raise asyncio.TimeoutError()

    with pytest.raises(ExecTimeoutError):
        await _make_session(fake_http=_TimeoutHttp())._exec_internal("sleep", "999", timeout=1.0)


@pytest.mark.asyncio
async def test_cloudflare_exec_non_200_includes_provider_error_details() -> None:
    sess = _make_session(
        fake_http=_FakeHttp(
            {
                "POST /exec": _FakeResponse(
                    status=502,
                    json_body={
                        "error": "pool error: Failed to start container",
                        "code": "pool_error",
                    },
                )
            }
        )
    )

    with pytest.raises(ExecTransportError) as exc_info:
        await sess._exec_internal("mkdir", "-p", "--", "/workspace", timeout=5.0)

    assert exc_info.value.context == {
        "command": ("mkdir", "-p", "--", "/workspace"),
        "command_str": "mkdir -p -- /workspace",
        "backend": "cloudflare",
        "http_status": 502,
        "provider_error": "pool_error: pool error: Failed to start container",
    }
    assert (
        str(exc_info.value.__cause__)
        == "POST /exec failed: HTTP 502: pool_error: pool error: Failed to start container"
    )
    assert (
        str(exc_info.value)
        == "POST /exec failed: HTTP 502: pool_error: pool error: Failed to start container"
    )
    assert exc_info.value.retryable is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "expected_retryable"),
    [
        (400, False),
        (500, False),
        (503, True),
    ],
)
async def test_cloudflare_exec_retryability_follows_documented_status_semantics(
    status: int,
    expected_retryable: bool,
) -> None:
    sess = _make_session(
        fake_http=_FakeHttp(
            {
                "POST /exec": _FakeResponse(
                    status=status,
                    json_body={
                        "error": "cloudflare sandbox error",
                        "code": "cloudflare_error",
                    },
                )
            }
        )
    )

    with pytest.raises(ExecTransportError) as exc_info:
        await sess._exec_internal("mkdir", "-p", "--", "/workspace", timeout=5.0)

    assert exc_info.value.context["backend"] == "cloudflare"
    assert exc_info.value.context["http_status"] == status
    assert exc_info.value.context["provider_error"] == "cloudflare_error: cloudflare sandbox error"
    assert exc_info.value.retryable is expected_retryable


@pytest.mark.parametrize(
    ("status", "expected_retryable"),
    [
        (400, False),
        (500, False),
        (503, True),
        (418, None),
    ],
)
def test_cloudflare_retryability_status_table(status: int, expected_retryable: bool | None) -> None:
    from agents.extensions.sandbox.cloudflare import sandbox as mod

    assert mod._cloudflare_retryability_for_status(status) is expected_retryable


@pytest.mark.asyncio
async def test_cloudflare_exec_non_sse_json_body_includes_provider_error_details() -> None:
    sess = _make_session(
        fake_http=_FakeHttp(
            {
                "POST /exec": _FakeSSEResponse(
                    status=200,
                    sse_body=(
                        b'{"error":"pool error: Failed to start container","code":"pool_error"}'
                    ),
                )
            }
        )
    )

    with pytest.raises(ExecTransportError) as exc_info:
        await sess._exec_internal("mkdir", "-p", "--", "/workspace", timeout=5.0)

    assert exc_info.value.context["http_status"] == 200
    assert (
        exc_info.value.context["provider_error"]
        == "pool_error: pool error: Failed to start container"
    )
    assert str(exc_info.value.__cause__) == (
        "POST /exec returned non-SSE error body: pool_error: pool error: Failed to start container"
    )
    assert str(exc_info.value) == (
        "POST /exec returned non-SSE error body: pool_error: pool error: Failed to start container"
    )


@pytest.mark.asyncio
async def test_cloudflare_prepare_workspace_preserves_exec_error_context() -> None:
    sess = _make_session(
        fake_http=_FakeHttp(
            {
                "POST /exec": _FakeResponse(
                    status=502,
                    json_body={
                        "error": "pool error: Failed to start container",
                        "code": "pool_error",
                    },
                )
            }
        )
    )

    with pytest.raises(WorkspaceStartError) as exc_info:
        await sess._prepare_backend_workspace()

    assert exc_info.value.context["backend"] == "cloudflare"
    assert exc_info.value.context["reason"] == "prepare_workspace_exec_failed"
    exec_context = exc_info.value.context["exec_error_context"]
    assert isinstance(exec_context, dict)
    assert exec_context["http_status"] == 502
    assert exec_context["provider_error"] == "pool_error: pool error: Failed to start container"
    assert str(exc_info.value) == (
        "failed to start session: "
        "POST /exec failed: HTTP 502: pool_error: pool error: Failed to start container"
    )


@pytest.mark.asyncio
async def test_cloudflare_exec_client_error_includes_provider_context() -> None:
    class _FailingHttp(_FakeHttp):
        def post(self, url: str, **kwargs: Any) -> Any:
            self._record("POST", url, **kwargs)
            raise aiohttp.ClientError("connection reset")

    with pytest.raises(ExecTransportError) as exc_info:
        await _make_session(fake_http=_FailingHttp())._exec_internal("echo", "hello", timeout=1.0)

    assert str(exc_info.value) == (
        "Cloudflare exec transport failed: ClientError: connection reset"
    )
    assert exc_info.value.context["backend"] == "cloudflare"
    assert exc_info.value.context["operation"] == "exec"
    assert exc_info.value.context["provider_error"] == "ClientError: connection reset"


@pytest.mark.asyncio
async def test_cloudflare_exec_stream_without_exit_raises_transport_error() -> None:
    sess = _make_session(
        fake_http=_FakeHttp(
            {
                "POST /exec": _FakeSSEResponse(
                    status=200, sse_body=b"event: stdout\ndata: aGVsbG8=\n\n"
                )
            }
        )
    )
    with pytest.raises(ExecTransportError):
        await sess._exec_internal("echo", "hello", timeout=5.0)


@pytest.mark.asyncio
async def test_cloudflare_read_and_write_use_file_endpoints() -> None:
    fake_http = _FakeHttp(
        {
            "GET /file/": _FakeResponse(status=200, raw_body=b"file-content"),
            "PUT /file/": _FakeResponse(status=200, json_body={"ok": True}),
        }
    )
    sess = _make_session(fake_http=fake_http)
    result = await sess.read(Path("/workspace/test.txt"))
    assert result.read() == b"file-content"
    await sess.write(Path("/workspace/out.txt"), io.BytesIO(b"data"))
    get_calls = [c for c in fake_http.calls if c["method"] == "GET"]
    put_calls = [c for c in fake_http.calls if c["method"] == "PUT"]
    assert "/file/workspace/test.txt" in get_calls[0]["url"]
    assert "/file/workspace/out.txt" in put_calls[0]["url"]


@pytest.mark.asyncio
async def test_cloudflare_mount_and_unmount_bucket_use_http_endpoints() -> None:
    fake_http = _FakeHttp(
        {
            "POST /mount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /unmount": _FakeResponse(status=200, json_body={"ok": True}),
        }
    )
    sess = _make_session(fake_http=fake_http)

    await sess.mount_bucket(
        bucket="my-bucket",
        mount_path=Path("/workspace/data"),
        options={
            "endpoint": "https://s3.amazonaws.com",
            "readOnly": True,
        },
    )
    await sess.unmount_bucket(Path("/workspace/data"))

    mount_call = next(c for c in fake_http.calls if "/mount" in c["url"])
    unmount_call = next(c for c in fake_http.calls if "/unmount" in c["url"])
    assert mount_call["json"] == {
        "bucket": "my-bucket",
        "mountPath": "/workspace/data",
        "options": {
            "endpoint": "https://s3.amazonaws.com",
            "readOnly": True,
        },
    }
    assert unmount_call["json"] == {"mountPath": "/workspace/data"}


@pytest.mark.asyncio
async def test_cloudflare_mount_and_unmount_validate_path_access_for_write() -> None:
    fake_http = _FakeHttp(
        {
            "POST /mount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /unmount": _FakeResponse(status=200, json_body={"ok": True}),
        }
    )
    sess = _make_session(fake_http=fake_http)
    calls: list[tuple[str, bool]] = []

    async def _tracking_normalize(path: Path | str, *, for_write: bool = False) -> Path:
        calls.append((Path(path).as_posix(), for_write))
        return sess.normalize_path(path, for_write=for_write)

    sess._validate_path_access = _tracking_normalize  # type: ignore[method-assign]

    await sess.mount_bucket(
        bucket="my-bucket",
        mount_path=Path("/workspace/data"),
        options={
            "endpoint": "https://s3.amazonaws.com",
            "readOnly": True,
        },
    )
    await sess.unmount_bucket(Path("/workspace/data"))

    assert calls == [
        ("/workspace/data", True),
        ("/workspace/data", True),
    ]


@pytest.mark.asyncio
async def test_cloudflare_mount_rejects_read_only_extra_path_grant(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The Cloudflare workspace exists only on the remote worker.
    monkeypatch.setattr(WorkspacePathPolicy, "_path_exists", staticmethod(lambda path: False))
    fake_http = _FakeHttp({"POST /mount": _FakeResponse(status=200, json_body={"ok": True})})
    sess = _make_session(
        state=_make_state(
            manifest=Manifest(
                extra_path_grants=(SandboxPathGrant(path="/tmp/protected", read_only=True),)
            )
        ),
        fake_http=fake_http,
    )

    with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
        await sess.mount_bucket(
            bucket="my-bucket",
            mount_path=Path("/tmp/protected/data"),
            options={
                "endpoint": "https://s3.amazonaws.com",
                "readOnly": True,
            },
        )

    assert fake_http.calls == []
    assert str(exc_info.value) == "failed to write archive for path: /tmp/protected/data"
    assert exc_info.value.context == {
        "path": "/tmp/protected/data",
        "reason": "read_only_extra_path_grant",
        "grant_path": "/tmp/protected",
    }


async def test_cloudflare_read_decodes_streamed_file_payload() -> None:
    sess = _make_session(
        fake_http=_FakeHttp(
            {"GET /file/": _streamed_payload_response(payload=b"file-content", is_binary=False)}
        )
    )
    result = await sess.read(Path("/workspace/test.txt"))
    assert result.read() == b"file-content"


@pytest.mark.asyncio
async def test_cloudflare_read_leaves_raw_data_prefix_payload_unchanged() -> None:
    raw_payload = b'data: this is a normal file, not an SSE payload\n{"ok": false}\n'
    sess = _make_session(
        fake_http=_FakeHttp({"GET /file/": _FakeResponse(status=200, raw_body=raw_payload)})
    )
    result = await sess.read(Path("/workspace/test.txt"))
    assert result.read() == raw_payload


@pytest.mark.asyncio
async def test_cloudflare_read_rejects_truncated_streamed_file_payload() -> None:
    sess = _make_session(
        fake_http=_FakeHttp(
            {
                "GET /file/": _truncated_streamed_payload_response(
                    payload=b"file-content",
                    is_binary=False,
                )
            }
        )
    )
    with pytest.raises(WorkspaceArchiveReadError):
        await sess.read(Path("/workspace/test.txt"))


@pytest.mark.asyncio
async def test_cloudflare_read_404_and_write_non_bytes_raise_structured_errors() -> None:
    fake_http = _FakeHttp(
        {"GET /file/": _FakeResponse(status=404, json_body={"error": "not found"})}
    )
    sess = _make_session(fake_http=fake_http)
    with pytest.raises(WorkspaceReadNotFoundError):
        await sess.read(Path("/workspace/missing.txt"))

    class _BadIO(io.IOBase):
        def read(self, *args: Any) -> int:
            _ = args
            return 42

    with pytest.raises(WorkspaceWriteTypeError):
        await sess.write(Path("/workspace/out.txt"), _BadIO())


@pytest.mark.asyncio
async def test_cloudflare_read_and_write_normalize_workspace_paths() -> None:
    fake_http = _FakeHttp()
    sess = _make_session(fake_http=fake_http)

    with pytest.raises(InvalidManifestPathError):
        await sess.read(Path("../secret.txt"))
    with pytest.raises(InvalidManifestPathError):
        await sess.write(Path("/workspace/../secret.txt"), io.BytesIO(b"data"))

    assert fake_http.calls == []


@pytest.mark.asyncio
async def test_cloudflare_persist_and_hydrate_use_http_endpoints() -> None:
    fake_http = _FakeHttp(
        {
            "POST /persist": _FakeResponse(status=200, raw_body=b"fake-tar"),
            "POST /hydrate": _FakeResponse(status=200, json_body={"ok": True}),
        }
    )
    manifest = Manifest(entries={Path("cache"): Dir(ephemeral=True)})
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=fake_http)
    sess.register_persist_workspace_skip_path("generated/runtime")
    persisted = await sess.persist_workspace()
    assert persisted.read() == b"fake-tar"
    await sess.hydrate_workspace(io.BytesIO(_valid_tar_bytes()))
    persist_calls = [c for c in fake_http.calls if c["method"] == "POST" and "/persist" in c["url"]]
    hydrate_calls = [c for c in fake_http.calls if c["method"] == "POST" and "/hydrate" in c["url"]]
    assert "root" not in persist_calls[0]["params"]
    assert "cache" in persist_calls[0]["params"]["excludes"]
    assert "generated/runtime" in persist_calls[0]["params"]["excludes"]
    assert "root" not in hydrate_calls[0].get("params", {})


@pytest.mark.asyncio
async def test_cloudflare_hydrate_resends_same_archive_after_transient_503(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The HTTP fake captures the bytes sent on each attempt while the SDK handles retries.
    class _OnePassArchive(io.BytesIO):
        def seekable(self) -> bool:
            return False

        def seek(self, offset: int, whence: int = 0) -> int:
            raise io.UnsupportedOperation("one-pass archive")

    archive = _valid_tar_bytes()
    fake_http = _FakeHttp()
    outcomes = [_FakeResponse(status=503), _FakeResponse(status=200)]

    def post(url: str, **kwargs: Any) -> _FakeResponse:
        fake_http._record("POST", url, **kwargs)
        return outcomes.pop(0)

    async def skip_retry_delay(delay: float) -> None:
        pass

    monkeypatch.setattr(fake_http, "post", post)
    monkeypatch.setattr("agents.sandbox.util.retry.asyncio.sleep", skip_retry_delay)
    with _OnePassArchive(archive) as source:
        await _make_session(fake_http=fake_http).hydrate_workspace(source)
        assert [call["data"] for call in fake_http.calls] == [archive, archive]
        assert not source.closed
        assert not fake_http.closed


@pytest.mark.asyncio
async def test_cloudflare_persist_retries_only_documented_503_status() -> None:
    fake_http = _FakeHttp(
        {
            "POST /persist": _FakeResponse(
                status=503,
                json_body={"error": "container starting"},
            )
        }
    )
    sess = _make_session(fake_http=fake_http)

    with pytest.raises(WorkspaceArchiveReadError) as exc_info:
        await sess.persist_workspace()

    persist_calls = [c for c in fake_http.calls if c["method"] == "POST" and "/persist" in c["url"]]
    assert len(persist_calls) == 3
    assert exc_info.value.context["http_status"] == 503
    assert exc_info.value.retryable is True


@pytest.mark.asyncio
async def test_cloudflare_persist_does_not_retry_documented_fail_fast_500() -> None:
    fake_http = _FakeHttp(
        {
            "POST /persist": _FakeResponse(
                status=500,
                json_body={"error": "configuration error"},
            )
        }
    )
    sess = _make_session(fake_http=fake_http)

    with pytest.raises(WorkspaceArchiveReadError) as exc_info:
        await sess.persist_workspace()

    persist_calls = [c for c in fake_http.calls if c["method"] == "POST" and "/persist" in c["url"]]
    assert len(persist_calls) == 1
    assert exc_info.value.context["http_status"] == 500
    assert exc_info.value.retryable is False


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["data", "data,logs"])
async def test_cloudflare_persist_unmounts_and_remounts_ephemeral_bucket_mounts(key: str) -> None:
    archive = _valid_tar_bytes()
    fake_http = _FakeHttp(
        {
            "POST /mount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /unmount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /persist": _FakeResponse(status=200, raw_body=archive),
        }
    )
    manifest = Manifest(
        entries={
            key: S3Mount(
                ephemeral=key == "data",
                bucket="bucket",
                prefix="nested/prefix/",
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=fake_http)

    sess.register_persist_workspace_skip_path("scratch")
    persisted = await sess.persist_workspace()
    if key == "data,logs":
        assert fake_http.calls[1]["params"]["excludes"] == "scratch"

    assert persisted.read() == archive
    assert [call["url"].split("/")[-1] for call in fake_http.calls] == [
        "unmount",
        "persist",
        "mount",
    ]


@pytest.mark.asyncio
async def test_cloudflare_round_trip_omits_empty_detached_mountpoint() -> None:
    # The worker cannot express a comma in its exclusions and can return an empty mountpoint.
    raw = io.BytesIO()
    with tarfile.open(fileobj=raw, mode="w:gz") as tar:
        directory = tarfile.TarInfo("./data,logs")
        directory.type = tarfile.DIRTYPE
        directory.pax_headers = {"mtime": "42.5"}
        tar.addfile(directory)
        local = tarfile.TarInfo("./local")
        local.mode = 0o4755
        local.size = 4
        tar.addfile(local, io.BytesIO(b"keep"))

    http = _FakeHttp(
        {
            "POST /mount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /unmount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /persist": _FakeResponse(status=200, raw_body=raw.getvalue()),
            "POST /hydrate": _FakeResponse(status=200, json_body={"ok": True}),
        }
    )
    manifest = Manifest(
        entries={
            "data,logs": S3Mount(
                bucket="bucket", ephemeral=False, mount_strategy=CloudflareBucketMountStrategy()
            )
        }
    )
    session = _make_session(state=_make_state(manifest=manifest), fake_http=http)
    with await session.persist_workspace() as archive:
        await session.hydrate_workspace(archive)
    [payload] = [call["data"] for call in http.calls if call["url"].endswith("/hydrate")]
    with tarfile.open(fileobj=io.BytesIO(payload), mode="r:gz") as sent:
        assert sent.getnames() == ["./local"]
        assert sent.getmember("./local").mode == 0o755
        content = sent.extractfile("./local")
        assert content is not None and content.read() == b"keep"


@pytest.mark.asyncio
async def test_cloudflare_capture_preserves_last_good_snapshot_on_mount_overlap(
    tmp_path: Path,
) -> None:
    # The worker can reveal an old file while a comma-named mount is detached.
    http = _FakeHttp(
        {
            "POST /mount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /unmount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /persist": _FakeResponse(status=200, raw_body=_valid_tar_bytes("data,logs/old")),
        }
    )
    manifest = Manifest(
        entries={
            "data,logs": S3Mount(
                bucket="bucket", ephemeral=False, mount_strategy=CloudflareBucketMountStrategy()
            )
        }
    )
    session = _make_session(state=_make_state(manifest=manifest), fake_http=http)
    snapshot = LocalSnapshot(id="previous", base_path=tmp_path)
    session.state.snapshot = snapshot
    previous = _valid_tar_bytes("keep")
    await snapshot.persist(io.BytesIO(previous))

    with pytest.raises(WorkspaceArchiveReadError):
        await session.stop()

    with await snapshot.restore() as archive:
        assert archive.read() == previous
    assert [call["url"].split("/")[-1] for call in http.calls][-3:] == [
        "unmount",
        "persist",
        "mount",
    ]


@pytest.mark.asyncio
async def test_cloudflare_hydrate_rejects_archive_under_detached_mount() -> None:
    http = _FakeHttp(
        {
            "POST /mount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /unmount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /hydrate": _FakeResponse(status=200, json_body={"ok": True}),
        }
    )
    manifest = Manifest(
        entries={
            "data,logs": S3Mount(
                bucket="bucket", ephemeral=False, mount_strategy=CloudflareBucketMountStrategy()
            )
        }
    )
    session = _make_session(state=_make_state(manifest=manifest), fake_http=http)
    with pytest.raises(WorkspaceArchiveWriteError) as error:
        await session.hydrate_workspace(io.BytesIO(_valid_tar_bytes("data,logs/old")))
    assert error.value.context["member"] == "data,logs/old"
    assert [call["url"].split("/")[-1] for call in http.calls] == ["unmount", "mount"]


@pytest.mark.asyncio
async def test_cloudflare_hydrate_unmounts_and_remounts_ephemeral_bucket_mounts() -> None:
    fake_http = _FakeHttp(
        {
            "POST /mount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /unmount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /hydrate": _FakeResponse(status=200, json_body={"ok": True}),
        }
    )
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                prefix="nested/prefix/",
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=fake_http)

    await sess.hydrate_workspace(io.BytesIO(_valid_tar_bytes()))

    assert [call["url"].split("/")[-1] for call in fake_http.calls] == [
        "unmount",
        "hydrate",
        "mount",
    ]


@pytest.mark.asyncio
async def test_cloudflare_resume_start_hydrates_without_preemptive_unmount() -> None:
    fake_http = _FakeHttp({"POST /hydrate": _FakeResponse(status=200, json_body={"ok": True})})
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                prefix="nested/prefix/",
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=fake_http)
    sess.state.snapshot = _RestorableSnapshot(id="snapshot")
    sess.state.workspace_root_ready = True
    sess._start_workspace_root_ready = True  # noqa: SLF001
    sess._set_start_state_preserved(True)  # noqa: SLF001

    async def _exec_internal(*command: str | Path, timeout: float | None = None) -> ExecResult:
        _ = (command, timeout)
        return ExecResult(stdout=b"", stderr=b"", exit_code=0)

    sess._exec_internal = _exec_internal  # type: ignore[method-assign]

    await sess.start()

    assert [call["url"].split("/")[-1] for call in fake_http.calls] == [
        "running",
        "hydrate",
        "mount",
    ]


@pytest.mark.asyncio
async def test_cloudflare_resume_start_skips_hydrate_when_shared_resume_gate_matches() -> None:
    fake_http = _FakeHttp({"GET /running": _FakeResponse(status=200, json_body={"running": True})})
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                prefix="nested/prefix/",
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=fake_http)
    sess.state.snapshot = _RestorableSnapshot(id="snapshot")
    sess.state.workspace_root_ready = True
    sess._start_workspace_root_ready = True  # noqa: SLF001
    sess._set_start_state_preserved(True)  # noqa: SLF001

    async def _exec_internal(*command: str | Path, timeout: float | None = None) -> ExecResult:
        _ = (command, timeout)
        return ExecResult(stdout=b"", stderr=b"", exit_code=0)

    async def _gate(*, is_running: bool) -> bool:
        assert is_running is True
        return True

    sess._exec_internal = _exec_internal  # type: ignore[method-assign]
    sess._can_skip_snapshot_restore_on_resume = _gate  # type: ignore[method-assign]

    await sess.start()

    assert [call["url"].split("/")[-1] for call in fake_http.calls] == [
        "running",
        "mount",
    ]


@pytest.mark.asyncio
async def test_cloudflare_resume_start_settles_skipped_hydrate_reapply_cancellation() -> None:
    mount_started = asyncio.Event()
    release_mount = asyncio.Event()

    class _BlockingMountResponse(_FakeResponse):
        async def __aenter__(self) -> _FakeResponse:
            mount_started.set()
            await release_mount.wait()
            return self

    fake_http = _FakeHttp(
        {
            "GET /running": _FakeResponse(status=200, json_body={"running": True}),
            "POST /mount": _BlockingMountResponse(status=200, json_body={"ok": True}),
        }
    )
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=fake_http)
    sess.state.snapshot = _RestorableSnapshot(id="snapshot")
    sess.state.workspace_root_ready = True
    sess._start_workspace_root_ready = True  # noqa: SLF001
    sess._set_start_state_preserved(True)  # noqa: SLF001

    async def _exec_internal(*command: str | Path, timeout: float | None = None) -> ExecResult:
        _ = (command, timeout)
        return ExecResult(stdout=b"", stderr=b"", exit_code=0)

    async def _gate(*, is_running: bool) -> bool:
        assert is_running is True
        return True

    sess._exec_internal = _exec_internal  # type: ignore[method-assign]
    sess._can_skip_snapshot_restore_on_resume = _gate  # type: ignore[method-assign]
    task = asyncio.create_task(sess.start())
    await mount_started.wait()
    task.cancel()
    release_mount.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert [call["url"].split("/")[-1] for call in fake_http.calls] == [
        "running",
        "mount",
    ]
    assert cast(Any, sess._session()) is fake_http


@pytest.mark.asyncio
async def test_cloudflare_resume_start_unmounts_before_hydrate_when_sandbox_is_running() -> None:
    fake_http = _FakeHttp(
        {
            "GET /running": _FakeResponse(status=200, json_body={"running": True}),
            "POST /unmount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /hydrate": _FakeResponse(status=200, json_body={"ok": True}),
        }
    )
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                prefix="nested/prefix/",
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=fake_http)
    sess.state.snapshot = _RestorableSnapshot(id="snapshot")
    sess.state.workspace_root_ready = True
    sess._start_workspace_root_ready = True  # noqa: SLF001
    sess._set_start_state_preserved(True)  # noqa: SLF001

    async def _exec_internal(*command: str | Path, timeout: float | None = None) -> ExecResult:
        _ = (command, timeout)
        return ExecResult(stdout=b"", stderr=b"", exit_code=0)

    sess._exec_internal = _exec_internal  # type: ignore[method-assign]

    await sess.start()

    assert [call["url"].split("/")[-1] for call in fake_http.calls] == [
        "running",
        "unmount",
        "hydrate",
        "mount",
    ]


@pytest.mark.asyncio
async def test_cloudflare_resume_start_restores_mount_after_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_http = _FakeHttp(
        {
            "GET /running": _FakeResponse(status=200, json_body={"running": True}),
            "POST /unmount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /mount": _FakeResponse(status=200, json_body={"ok": True}),
        }
    )
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                prefix="nested/prefix/",
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=fake_http)
    sess.state.snapshot = _RestorableSnapshot(id="snapshot")
    sess.state.workspace_root_ready = True
    sess._start_workspace_root_ready = True  # noqa: SLF001
    sess._set_start_state_preserved(True)  # noqa: SLF001
    restore_started = asyncio.Event()
    release_restore = asyncio.Event()

    async def blocking_restore(
        self: _RestorableSnapshot,
        *,
        dependencies: Dependencies | None = None,
    ) -> io.IOBase:
        _ = (self, dependencies)
        restore_started.set()
        await release_restore.wait()
        return io.BytesIO(self.payload)

    async def _exec_internal(*command: str | Path, timeout: float | None = None) -> ExecResult:
        _ = (command, timeout)
        return ExecResult(stdout=b"", stderr=b"", exit_code=0)

    monkeypatch.setattr(_RestorableSnapshot, "restore", blocking_restore)
    sess._exec_internal = _exec_internal  # type: ignore[method-assign]
    task = asyncio.create_task(sess.start())
    await restore_started.wait()
    task.cancel()
    release_restore.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert [call["url"].split("/")[-1] for call in fake_http.calls] == [
        "running",
        "unmount",
        "hydrate",
        "mount",
    ]


@pytest.mark.asyncio
async def test_cloudflare_resume_start_settles_reapply_after_cancellation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    mount_started = asyncio.Event()
    release_mount = asyncio.Event()

    class _BlockingMountResponse(_FakeResponse):
        async def __aenter__(self) -> _FakeResponse:
            mount_started.set()
            await release_mount.wait()
            return self

    fake_http = _FakeHttp(
        {
            "GET /running": _FakeResponse(status=200, json_body={"running": True}),
            "POST /unmount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /hydrate": _FakeResponse(status=200, json_body={"ok": True}),
        }
    )
    original_post = fake_http.post
    mount_responses = [_BlockingMountResponse(status=200, json_body={"ok": True})]

    def sequenced_post(url: str, **kwargs: Any) -> _FakeResponse | _FakeSSEResponse:
        if "/mount" not in url:
            return original_post(url, **kwargs)
        fake_http.calls.append({"method": "POST", "url": url, **kwargs})
        return mount_responses.pop(0)

    monkeypatch.setattr(fake_http, "post", sequenced_post)
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=fake_http)
    sess.state.snapshot = _RestorableSnapshot(id="snapshot")
    sess.state.workspace_root_ready = True
    sess._start_workspace_root_ready = True  # noqa: SLF001
    sess._set_start_state_preserved(True)  # noqa: SLF001

    async def _exec_internal(*command: str | Path, timeout: float | None = None) -> ExecResult:
        _ = (command, timeout)
        return ExecResult(stdout=b"", stderr=b"", exit_code=0)

    sess._exec_internal = _exec_internal  # type: ignore[method-assign]
    task = asyncio.create_task(sess.start())
    await mount_started.wait()
    task.cancel()
    release_mount.set()

    with pytest.raises(asyncio.CancelledError):
        await task

    assert [(call["method"], call["url"].split("/")[-1]) for call in fake_http.calls] == [
        ("GET", "running"),
        ("POST", "unmount"),
        ("POST", "hydrate"),
        ("POST", "mount"),
    ]
    assert cast(Any, sess._session()) is fake_http


@pytest.mark.asyncio
async def test_cloudflare_resume_start_does_not_restore_after_terminal_reapply_failure() -> None:
    fake_http = _FakeHttp(
        {
            "GET /running": _FakeResponse(status=200, json_body={"running": True}),
            "POST /unmount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /hydrate": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /mount": _FakeResponse(status=502, json_body={"error": "mount failed"}),
            "DELETE /v1/sandbox/": _FakeResponse(status=200, json_body={"ok": True}),
        }
    )
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=fake_http)
    sess.state.snapshot = _RestorableSnapshot(id="snapshot")
    sess.state.workspace_root_ready = True
    sess._start_workspace_root_ready = True  # noqa: SLF001
    sess._set_start_state_preserved(True)  # noqa: SLF001

    async def _exec_internal(*command: str | Path, timeout: float | None = None) -> ExecResult:
        _ = (command, timeout)
        return ExecResult(stdout=b"", stderr=b"", exit_code=0)

    sess._exec_internal = _exec_internal  # type: ignore[method-assign]

    with pytest.raises(MountConfigError, match="cloudflare bucket mount failed"):
        await sess.start()

    assert [(call["method"], call["url"].split("/")[-1]) for call in fake_http.calls] == [
        ("GET", "running"),
        ("POST", "unmount"),
        ("POST", "hydrate"),
        ("POST", "mount"),
        ("DELETE", "abc123"),
    ]
    assert fake_http.closed is True
    with pytest.raises(SandboxRuntimeError, match="ambiguous mount transition"):
        sess._session()


@pytest.mark.asyncio
async def test_cloudflare_resume_reapply_surfaces_terminal_delete_failure() -> None:
    delete_response = _FakeResponse(status=502, raw_body=b"provider response must not be read")
    fake_http = _FakeHttp(
        {
            "POST /mount": _FakeResponse(status=502, json_body={"error": "mount failed"}),
            "DELETE /v1/sandbox/": delete_response,
        }
    )
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=fake_http)

    async def _exec_internal(*command: str | Path, timeout: float | None = None) -> ExecResult:
        _ = (command, timeout)
        return ExecResult(stdout=b"", stderr=b"", exit_code=0)

    sess._exec_internal = _exec_internal  # type: ignore[method-assign]

    with pytest.raises(WorkspaceStopError) as exc_info:
        await sess._reapply_ephemeral_manifest_on_resume()

    assert exc_info.value.context["backend"] == "cloudflare"
    assert exc_info.value.context["reason"] == "terminal_delete_failed"
    assert exc_info.value.context["http_status"] == 502
    assert [(call["method"], call["url"].split("/")[-1]) for call in fake_http.calls] == [
        ("POST", "mount"),
        ("DELETE", "abc123"),
    ]
    assert delete_response.read_calls == 0
    assert fake_http.closed is True
    with pytest.raises(SandboxRuntimeError, match="ambiguous mount transition"):
        sess._session()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("operation", "expected_type"),
    [
        ("persist", WorkspaceArchiveReadError),
        ("hydrate", WorkspaceArchiveWriteError),
    ],
)
async def test_cloudflare_direct_persistence_redacts_protected_remount_failure(
    operation: str,
    expected_type: type[WorkspaceArchiveReadError | WorkspaceArchiveWriteError],
) -> None:
    sentinel = "cloudflare-direct-persistence-secret"
    fake_http = _FakeHttp(
        {
            "POST /unmount": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /persist": _FakeResponse(status=200, raw_body=_valid_tar_bytes()),
            "POST /hydrate": _FakeResponse(status=200, json_body={"ok": True}),
            "POST /mount": _FakeResponse(
                status=500,
                json_body={"error": f"provider echoed {sentinel}"},
            ),
        }
    )
    manifest = Manifest(
        entries={
            "data": S3Mount(
                bucket="bucket",
                access_key_id="access-key",
                secret_access_key=sentinel,
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=fake_http)

    with pytest.raises(expected_type, match="protected mount configuration") as exc_info:
        if operation == "persist":
            await sess.persist_workspace()
        else:
            await sess.hydrate_workspace(io.BytesIO(_valid_tar_bytes()))

    assert sentinel not in str(exc_info.value)
    assert sentinel not in repr(exc_info.value)
    assert exc_info.value.context == {}
    assert exc_info.value.__cause__ is None
    assert exc_info.value.__context__ is None
    traceback = exc_info.value.__traceback__
    while traceback is not None:
        module_name = traceback.tb_frame.f_globals.get("__name__", "")
        if isinstance(module_name, str) and module_name.startswith("agents."):
            assert sentinel not in repr(traceback.tb_frame.f_locals)
        traceback = traceback.tb_next


@pytest.mark.asyncio
async def test_cloudflare_persist_preserves_hidden_exclude_paths() -> None:
    fake_http = _FakeHttp({"POST /persist": _FakeResponse(status=200, raw_body=b"fake-tar")})
    sess = _make_session(fake_http=fake_http)
    sess.register_persist_workspace_skip_path(".sandbox-blobfuse-config/session")
    sess.register_persist_workspace_skip_path("./generated/runtime")

    await sess.persist_workspace()

    persist_calls = [c for c in fake_http.calls if c["method"] == "POST" and "/persist" in c["url"]]
    assert persist_calls[0]["params"]["excludes"].split(",") == [
        ".sandbox-blobfuse-config/session",
        "generated/runtime",
    ]


@pytest.mark.asyncio
async def test_cloudflare_persist_decodes_streamed_archive_payload() -> None:
    fake_http = _FakeHttp(
        {"POST /persist": _streamed_payload_response(payload=b"fake-tar", is_binary=True)}
    )
    sess = _make_session(fake_http=fake_http)
    persisted = await sess.persist_workspace()
    assert persisted.read() == b"fake-tar"


@pytest.mark.asyncio
async def test_cloudflare_persist_leaves_raw_data_prefix_archive_unchanged() -> None:
    raw_payload = b"data: raw tar bytes that happen to share the prefix"
    fake_http = _FakeHttp({"POST /persist": _FakeResponse(status=200, raw_body=raw_payload)})
    sess = _make_session(fake_http=fake_http)
    persisted = await sess.persist_workspace()
    assert persisted.read() == raw_payload


@pytest.mark.asyncio
async def test_cloudflare_persist_rejects_truncated_streamed_archive_payload() -> None:
    fake_http = _FakeHttp(
        {"POST /persist": _truncated_streamed_payload_response(payload=b"fake-tar", is_binary=True)}
    )
    sess = _make_session(fake_http=fake_http)
    with pytest.raises(WorkspaceArchiveReadError):
        await sess.persist_workspace()


@pytest.mark.asyncio
async def test_cloudflare_delete_calls_shutdown() -> None:
    fake_http = _FakeHttp()
    inner = _make_session(state=_make_state(), fake_http=fake_http)
    client = CloudflareSandboxClient()
    session = client._wrap_session(inner)
    await client.delete(session)
    delete_calls = [c for c in fake_http.calls if c["method"] == "DELETE"]
    assert len(delete_calls) == 1


@pytest.mark.asyncio
async def test_cloudflare_supports_pty() -> None:
    sess = _make_session()
    assert sess.supports_pty() is True


@pytest.mark.asyncio
async def test_cloudflare_pty_exec_start_opens_websocket_and_sends_command() -> None:
    fake_http = _FakeHttp()
    fake_http.fake_ws = _FakeWebSocket(
        frames=[
            _ws_text_frame({"type": "ready"}),
            _ws_binary_frame(b">>> "),
            _ws_text_frame({"type": "exit", "code": 0}),
        ]
    )
    sess = _make_session(fake_http=fake_http)

    started = await sess.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0.05)

    assert started.process_id is None
    assert started.exit_code == 0
    assert started.output == b">>> "
    assert fake_http.ws_connect_calls == [
        {"url": "wss://sandbox-cf.example.workers.dev/v1/sandbox/abc123/pty?cols=80&rows=24"}
    ]
    assert fake_http.fake_ws.sent_bytes == [b"python3\n"]
    assert fake_http.fake_ws.closed is True


@pytest.mark.asyncio
async def test_cloudflare_pty_write_stdin_sends_input_and_collects_output() -> None:
    fake_ws = _FakeWebSocket()
    sess = _make_session(fake_http=_FakeHttp())
    process_id = await _register_pty_entry(sess, ws=fake_ws, tty=True)
    entry = sess._pty_processes[process_id]

    async with entry.output_lock:
        entry.output_chunks.append(b"10\n")
    entry.output_notify.set()

    updated = await sess.pty_write_stdin(
        session_id=process_id,
        chars="5 + 5\n",
        yield_time_s=0.05,
    )

    assert updated.process_id == process_id
    assert updated.exit_code is None
    assert updated.output == b"10\n"
    assert fake_ws.sent_bytes == [b"5 + 5\n"]


@pytest.mark.asyncio
async def test_cloudflare_pty_write_stdin_rejects_unknown_session() -> None:
    sess = _make_session(fake_http=_FakeHttp())

    with pytest.raises(PtySessionNotFoundError):
        await sess.pty_write_stdin(session_id=999_999, chars="")


@pytest.mark.asyncio
async def test_cloudflare_pty_write_stdin_rejects_non_tty_input() -> None:
    fake_ws = _FakeWebSocket()
    sess = _make_session(fake_http=_FakeHttp())
    process_id = await _register_pty_entry(sess, ws=fake_ws, tty=False)

    with pytest.raises(RuntimeError, match="stdin is not available for this process"):
        await sess.pty_write_stdin(session_id=process_id, chars="hello")


@pytest.mark.asyncio
async def test_cloudflare_pty_terminate_all_closes_websockets() -> None:
    sess = _make_session(fake_http=_FakeHttp())
    fake_ws_1 = _FakeWebSocket()
    fake_ws_2 = _FakeWebSocket()
    await _register_pty_entry(sess, ws=fake_ws_1, tty=True)
    await _register_pty_entry(sess, ws=fake_ws_2, tty=True)

    await sess.pty_terminate_all()

    assert sess._pty_processes == {}
    assert sess._reserved_pty_process_ids == set()
    assert fake_ws_1.closed is True
    assert fake_ws_2.closed is True


@pytest.mark.asyncio
async def test_cloudflare_pty_exec_start_prunes_oldest_session() -> None:
    fake_http = _FakeHttp()
    sess = _make_session(fake_http=fake_http)
    oldest_ws = _FakeWebSocket()
    await _register_pty_entry(sess, ws=oldest_ws, tty=True, last_used=0.0)
    for index in range(1, PTY_PROCESSES_MAX):
        await _register_pty_entry(
            sess,
            ws=_FakeWebSocket(),
            tty=True,
            last_used=float(index),
        )

    fake_http.fake_ws = _BlockingFakeWebSocket(frames=[_ws_text_frame({"type": "ready"})])

    started = await sess.pty_exec_start("python3", shell=False, tty=True, yield_time_s=0.05)

    assert started.process_id is not None
    assert oldest_ws.closed is True
    assert len(sess._pty_processes) == PTY_PROCESSES_MAX


@pytest.mark.asyncio
async def test_cloudflare_pty_exec_start_wraps_websocket_connect_failures() -> None:
    class _FailingHttp(_FakeHttp):
        async def ws_connect(self, url: str, **kwargs: Any) -> _FakeWebSocket:
            _ = (url, kwargs)
            raise aiohttp.ClientError("connect failed")

    sess = _make_session(fake_http=_FailingHttp())

    with pytest.raises(ExecTransportError) as exc_info:
        await sess.pty_exec_start("python3", shell=False, tty=True)

    assert isinstance(exc_info.value.__cause__, aiohttp.ClientError)
    assert str(exc_info.value.__cause__) == "connect failed"
    assert str(exc_info.value) == (
        "Cloudflare pty exec transport failed: ClientError: connect failed"
    )
    assert exc_info.value.context["backend"] == "cloudflare"
    assert exc_info.value.context["operation"] == "pty exec"
    assert exc_info.value.context["provider_error"] == "ClientError: connect failed"


@pytest.mark.asyncio
async def test_cloudflare_pty_exec_start_wraps_ready_timeout() -> None:
    class _NeverReadyWebSocket(_FakeWebSocket):
        async def receive(self) -> aiohttp.WSMessage:
            raise asyncio.TimeoutError()

    fake_http = _FakeHttp()
    fake_http.fake_ws = _NeverReadyWebSocket()
    sess = _make_session(fake_http=fake_http)

    with pytest.raises(ExecTimeoutError):
        await sess.pty_exec_start("python3", shell=False, tty=True)

    assert fake_http.fake_ws.closed is True


@pytest.mark.asyncio
async def test_cloudflare_stop_terminates_active_pty_sessions() -> None:
    fake_http = _FakeHttp({"POST /persist": _FakeResponse(status=200, raw_body=b"fake-tar")})
    sess = _make_session(fake_http=fake_http)
    fake_ws = _FakeWebSocket()
    process_id = await _register_pty_entry(sess, ws=fake_ws, tty=True)

    await sess.stop()

    assert fake_ws.closed is True
    with pytest.raises(PtySessionNotFoundError):
        await sess.pty_write_stdin(session_id=process_id, chars="")


@pytest.mark.asyncio
async def test_cloudflare_hydrate_rejects_unsafe_tar() -> None:
    """Verify that _hydrate_workspace_via_http rejects archives with path-traversal members."""

    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as tar:
        info = tarfile.TarInfo(name="../../etc/passwd")
        info.size = 5
        tar.addfile(info, io.BytesIO(b"evil\n"))
    buf.seek(0)

    fake_http = _FakeHttp({"POST /hydrate": _FakeResponse(status=200, json_body={"ok": True})})
    sess = _make_session(fake_http=fake_http)

    from agents.sandbox.errors import WorkspaceArchiveWriteError

    with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
        await sess._hydrate_workspace_via_http(buf)

    assert exc_info.value.context.get("reason") == "unsafe_or_invalid_tar"
    assert exc_info.value.context.get("member") is not None
    # The HTTP POST should never have been made.
    assert not any(c["method"] == "POST" and "/hydrate" in c["url"] for c in fake_http.calls)


def test_cloudflare_runtime_helper_cache_key_matches_sandbox_id() -> None:
    sess = _make_session()
    assert sess._current_runtime_helper_cache_key() == sess.state.sandbox_id


@pytest.mark.asyncio
async def test_cloudflare_read_validates_path_access() -> None:
    """Verify that read() routes through _validate_path_access for symlink safety."""
    fake_http = _FakeHttp({"GET /file/": _FakeResponse(status=200, raw_body=b"file-content")})
    sess = _make_session(fake_http=fake_http)

    calls: list[tuple[str, bool]] = []

    async def _tracking_normalize(path: Path | str, *, for_write: bool = False) -> Path:
        calls.append((Path(path).as_posix(), for_write))
        # Fall back to synchronous normalize_path to avoid needing a real remote.
        return sess.normalize_path(path, for_write=for_write)

    sess._validate_path_access = _tracking_normalize  # type: ignore[method-assign]

    await sess.read(Path("/workspace/test.txt"))
    assert calls == [("/workspace/test.txt", False)]


@pytest.mark.asyncio
async def test_cloudflare_write_validates_path_access_for_write() -> None:
    """Verify that write() routes through _validate_path_access(for_write=True)."""
    fake_http = _FakeHttp({"PUT /file/": _FakeResponse(status=200, json_body={"ok": True})})
    sess = _make_session(fake_http=fake_http)

    calls: list[tuple[str, bool]] = []

    async def _tracking_normalize(path: Path | str, *, for_write: bool = False) -> Path:
        calls.append((Path(path).as_posix(), for_write))
        return sess.normalize_path(path, for_write=for_write)

    sess._validate_path_access = _tracking_normalize  # type: ignore[method-assign]

    await sess.write(Path("/workspace/out.txt"), io.BytesIO(b"data"))
    assert calls == [("/workspace/out.txt", True)]


@pytest.mark.asyncio
async def test_cloudflare_shutdown_logs_on_failure(caplog: pytest.LogCaptureFixture) -> None:
    """Verify that _shutdown_backend logs at DEBUG when the DELETE request fails."""
    import logging

    class _FailingDeleteHttp(_FakeHttp):
        def delete(self, url: str, **kwargs: Any) -> Any:
            raise aiohttp.ClientError("delete failed")

    sess = _make_session(fake_http=_FailingDeleteHttp())
    with caplog.at_level(logging.DEBUG, logger="agents.extensions.sandbox.cloudflare.sandbox"):
        await sess._shutdown_backend()

    assert any("Failed to delete Cloudflare sandbox" in r.message for r in caplog.records)


@pytest.mark.asyncio
@pytest.mark.parametrize("redacted", [True, False])
async def test_cloudflare_shutdown_logs_respect_tool_data_policy(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
    redacted: bool,
) -> None:
    """Verify that DELETE response bodies follow the tool-data logging policy."""
    import logging

    monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", redacted)

    response = _FakeResponse(
        status=502,
        json_body={
            "error": "pool error: Failed to start container",
            "code": "pool_error",
        },
    )
    sess = _make_session(fake_http=_FakeHttp({"DELETE /v1/sandbox/": response}))

    with caplog.at_level(logging.DEBUG, logger="agents.extensions.sandbox.cloudflare.sandbox"):
        await sess._shutdown_backend()

    has_detail = any(
        "DELETE /sandbox failed: HTTP 502: pool_error: pool error: Failed to start container"
        in r.message
        for r in caplog.records
    )
    assert has_detail is not redacted
    assert response.read_calls == (0 if redacted else 1)


@pytest.mark.asyncio
async def test_cloudflare_shutdown_does_not_log_protected_mount_authority(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify that protected mount authority disables DELETE response detail logging."""
    import logging

    sentinel = "cloudflare-secret-access-key"
    monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", False)
    response = _FakeResponse(status=502, raw_body=f"provider echoed {sentinel}".encode())
    manifest = Manifest(
        entries={
            "remote": R2Mount(
                bucket="bucket",
                account_id="account-id",
                access_key_id="access-key",
                secret_access_key=sentinel,
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(
        state=_make_state(manifest=manifest),
        fake_http=_FakeHttp({"DELETE /v1/sandbox/": response}),
    )

    with caplog.at_level(logging.DEBUG, logger="agents.extensions.sandbox.cloudflare.sandbox"):
        await sess._shutdown_backend()

    assert sentinel not in caplog.text
    assert response.read_calls == 0


@pytest.mark.asyncio
async def test_cloudflare_shutdown_does_not_log_protected_mount_exception(
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Verify that protected mount authority disables DELETE exception detail logging."""
    import logging

    sentinel = "cloudflare-secret-access-key"
    monkeypatch.setattr("agents._debug.DONT_LOG_TOOL_DATA", False)

    class _FailingDeleteHttp(_FakeHttp):
        def delete(self, url: str, **kwargs: Any) -> Any:
            raise aiohttp.ClientError(f"provider echoed {sentinel}")

    manifest = Manifest(
        entries={
            "remote": R2Mount(
                bucket="bucket",
                account_id="account-id",
                access_key_id="access-key",
                secret_access_key=sentinel,
                mount_strategy=CloudflareBucketMountStrategy(),
            )
        }
    )
    sess = _make_session(state=_make_state(manifest=manifest), fake_http=_FailingDeleteHttp())

    with caplog.at_level(logging.DEBUG, logger="agents.extensions.sandbox.cloudflare.sandbox"):
        await sess._shutdown_backend()

    assert sentinel not in caplog.text


@pytest.mark.asyncio
async def test_cloudflare_ambiguous_mount_terminal_delete_failure_is_observable() -> None:
    response = _FakeResponse(status=502, raw_body=b"provider response must not be read")
    sess = _make_session(fake_http=_FakeHttp({"DELETE /v1/sandbox/": response}))

    with pytest.raises(WorkspaceStopError) as exc_info:
        await sess._terminate_ambiguous_mount_transition()

    assert exc_info.value.context["backend"] == "cloudflare"
    assert exc_info.value.context["reason"] == "terminal_delete_failed"
    assert exc_info.value.context["http_status"] == 502
    assert response.read_calls == 0
    with pytest.raises(SandboxRuntimeError, match="ambiguous mount transition"):
        sess._session()


@pytest.mark.asyncio
async def test_cloudflare_ambiguous_mount_terminalizes_before_cleanup_failure() -> None:
    fake_http = _FakeHttp(
        {"DELETE /v1/sandbox/": _FakeResponse(status=200, json_body={"ok": True})}
    )
    sess = _make_session(fake_http=fake_http)

    async def fail_before_shutdown() -> None:
        raise asyncio.CancelledError()

    sess._before_shutdown = fail_before_shutdown  # type: ignore[method-assign]

    with pytest.raises(asyncio.CancelledError):
        await sess._terminate_ambiguous_mount_transition()

    assert [call["method"] for call in fake_http.calls] == ["DELETE"]
    assert fake_http.closed is True
    with pytest.raises(SandboxRuntimeError, match="ambiguous mount transition"):
        sess._session()


def _decode_in_chunks(stream: str, size: int) -> list[str]:
    decoder = _SSELineDecoder()
    lines: list[str] = []
    for index in range(0, len(stream), size):
        lines.extend(decoder.decode(stream[index : index + size]))
    lines.extend(decoder.flush())
    return lines


def _events(lines: list[str]) -> list[tuple[str, str]]:
    decoder = _SSEDecoder()
    collected: list[tuple[str, str]] = []
    for line in lines:
        event = decoder.decode(line)
        if event is not None:
            collected.append((event.event, event.data))
    return collected


@pytest.mark.parametrize(
    "stream",
    [
        "data: a\ndata: b\n\n",
        "data: a\r\ndata: b\r\n\r\n",
        "data: a\rdata: b\r\r",
        "data: a\r\ndata: b\n\r\n",
        "data:\r\n\r\n",
        "data: a\r",
        "\r\n",
    ],
    ids=["lf", "crlf", "cr", "mixed", "empty_data", "trailing_cr", "bare_crlf"],
)
def test_sse_line_decoder_matches_splitlines_for_every_chunk_boundary(stream: str) -> None:
    """Line splitting must not depend on how the transport chunks the stream.

    A chunk that ends on a CR cannot be classified yet: the next chunk may start with LF,
    and CRLF is a single terminator. Emitting the line early left that LF to be read as a
    blank line, and a blank line dispatches an SSE event.
    """
    expected = stream.splitlines()
    for size in range(1, len(stream) + 1):
        assert _decode_in_chunks(stream, size) == expected, f"chunk size {size}"


def test_sse_event_is_not_split_when_crlf_straddles_a_chunk_boundary() -> None:
    """One multi-line event must stay one event regardless of chunking."""
    stream = "data: a\r\ndata: b\r\n\r\n"

    whole = _events(_decode_in_chunks(stream, len(stream)))
    assert whole == [("message", "a\nb")]

    for size in range(1, len(stream) + 1):
        assert _events(_decode_in_chunks(stream, size)) == whole, f"chunk size {size}"


def test_sse_line_decoder_delivers_a_cr_terminated_line_immediately() -> None:
    """A CR is a complete line ending, so the line must not wait for the next chunk.

    Holding it back to learn whether a LF follows would delay every CR-terminated line
    until more bytes arrive or the stream ends.
    """
    decoder = _SSELineDecoder()

    assert decoder.decode("data: a\r") == ["data: a"]
    # The LF is the second half of that CRLF, not a blank line, so it yields nothing.
    assert decoder.decode("\n") == []
    assert decoder.flush() == []


def test_sse_line_decoder_handles_utf8_split_across_byte_chunks() -> None:
    decoder = _SSELineDecoder()
    stream = "data: 失败\n\n".encode()
    split = stream.index("失败".encode()) + 1

    assert decoder.decode(stream[:split]) == []
    assert decoder.decode(stream[split:]) == ["data: 失败", ""]
    assert decoder.flush() == []


def test_sse_line_decoder_dispatches_a_cr_only_blank_line_without_more_input() -> None:
    """A CR-only blank line must dispatch its event without another chunk or EOF."""
    decoder = _SSELineDecoder()
    sse = _SSEDecoder()

    lines = decoder.decode("data: a\r\r")

    assert lines == ["data: a", ""]
    events = [event for event in (sse.decode(line) for line in lines) if event is not None]
    assert [(event.event, event.data) for event in events] == [("message", "a")]


def test_sse_line_decoder_flush_emits_only_an_unterminated_line() -> None:
    """A stream ending on a lone CR already delivered its line, so flush adds nothing."""
    decoder = _SSELineDecoder()

    assert decoder.decode("data: a\r") == ["data: a"]
    assert decoder.flush() == []

    partial = _SSELineDecoder()
    assert partial.decode("data: b") == []
    assert partial.flush() == ["data: b"]
