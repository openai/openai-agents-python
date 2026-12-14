from __future__ import annotations

import io
import tarfile
from typing import Any, cast
from unittest.mock import AsyncMock

import pytest

from agents.sandbox import Manifest
from agents.sandbox.snapshot import NoopSnapshot


async def _hydrate_with_transport_double(
    backend: str, raw: bytes, monkeypatch: pytest.MonkeyPatch
) -> bytes:
    # Provider-wire interception is required: do not restore privilege bits on a real filesystem.
    session: Any
    sandbox: Any
    if backend == "blaxel":
        import test_blaxel as helpers

        sandbox = helpers._FakeSandboxInstance()
        session = helpers._make_session(sandbox)
        await session.hydrate_workspace(io.BytesIO(raw))
        return cast(bytes, sandbox.fs.write_binary_calls[-1][1])
    if backend in {"cloudflare", "cloudflare-snapshot"}:
        import test_cloudflare as cloudflare_helpers

        http = cloudflare_helpers._FakeHttp({"POST /exec": cloudflare_helpers._exec_ok_response()})
        session = cloudflare_helpers._make_session(fake_http=http)
        if backend == "cloudflare-snapshot":
            session.state.snapshot = cloudflare_helpers._RestorableSnapshot(
                id="snapshot", payload=raw
            )
            await session.start()
        else:
            await session.hydrate_workspace(io.BytesIO(raw))
        [upload] = [
            call["data"]
            for call in http.calls
            if call["method"] == "POST" and call["url"].endswith("/hydrate")
        ]
        return cast(bytes, upload)
    if backend == "daytona":
        import test_daytona as daytona_helpers

        module = daytona_helpers._load_daytona_module(monkeypatch)
        sandbox = daytona_helpers._FakeDaytonaSandbox()
        session = module.DaytonaSandboxSession.from_state(
            module.DaytonaSandboxSessionState(
                manifest=Manifest(root="/workspace"),
                snapshot=NoopSnapshot(id="snapshot"),
                sandbox_id=sandbox.id,
            ),
            sandbox=sandbox,
        )
        await session.hydrate_workspace(io.BytesIO(raw))
        return cast(bytes, sandbox.fs.upload_file_calls[-1][0])
    if backend == "e2b":
        import test_e2b as e2b_helpers

        session, sandbox = e2b_helpers._session(workspace_root_ready=True)
        write = AsyncMock()
        monkeypatch.setattr(sandbox.files, "write", write)
        await session.hydrate_workspace(io.BytesIO(raw))
        return cast(bytes, write.call_args.args[1])
    if backend == "modal":
        import test_modal as modal_helpers

        module, _, _ = modal_helpers._load_modal_module(monkeypatch)
        sandbox = modal_helpers._RecordingHydrationSandbox()
        session = modal_helpers._hydration_session(module, monkeypatch, sandbox)
        await session.hydrate_workspace(io.BytesIO(raw))
        return b"".join(sandbox.payloads)
    if backend == "vercel":
        import test_vercel as vercel_helpers

        module = vercel_helpers._load_vercel_module(monkeypatch)
        sandbox = vercel_helpers._FakeAsyncSandbox(sandbox_id="synthetic-hydration")
        session = module.VercelSandboxSession.from_state(
            module.VercelSandboxSessionState(
                manifest=Manifest(root="/workspace"),
                snapshot=NoopSnapshot(id="snapshot"),
                sandbox_id=sandbox.sandbox_id,
                workspace_persistence="tar",
            ),
            sandbox=sandbox,
        )
        await session.hydrate_workspace(io.BytesIO(raw))
        return cast(bytes, sandbox.write_files_calls[-1][0]["content"])
    raise AssertionError(backend)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "backend",
    ["blaxel", "cloudflare", "cloudflare-snapshot", "daytona", "e2b", "modal", "vercel"],
)
@pytest.mark.parametrize(("archived_mode", "expected_mode"), [(0o6755, 0o755), (0o660, 0o660)])
async def test_provider_tar_hydration_preserves_data_without_file_privilege_bits(
    backend: str, archived_mode: int, expected_mode: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = io.BytesIO()
    with tarfile.open(fileobj=source, mode="w") as archive:
        directory = tarfile.TarInfo("shared")
        directory.type = tarfile.DIRTYPE
        directory.mode = 0o3770
        archive.addfile(directory)
        member = tarfile.TarInfo("shared/notes.txt")
        member.mode = archived_mode
        member.uid, member.gid = 12345, 23456
        member.uname, member.gname = "synthetic-worker", "synthetic-team"
        member.size = 5
        archive.addfile(member, io.BytesIO(b"notes"))
    raw = source.getvalue()
    uploaded = await _hydrate_with_transport_double(backend, raw, monkeypatch)
    if archived_mode == 0o660:
        assert uploaded == raw
    with tarfile.open(fileobj=io.BytesIO(uploaded), mode="r:*") as archive:
        assert archive.getmember("shared").mode == 0o3770
        member = archive.getmember("shared/notes.txt")
        assert member.mode == expected_mode
        assert (member.uid, member.gid) == (12345, 23456)
        assert (member.uname, member.gname) == ("synthetic-worker", "synthetic-team")
        payload = archive.extractfile(member)
        assert payload is not None
        assert payload.read() == b"notes"
