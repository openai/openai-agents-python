from __future__ import annotations

import io
import os
import tarfile
import tempfile
import zipfile
from pathlib import Path

import pytest

from agents.sandbox import SandboxArchiveLimits
from agents.sandbox.entries import GCSMount, InContainerMountStrategy, MountpointMountPattern
from agents.sandbox.errors import (
    InvalidCompressionSchemeError,
    InvalidManifestPathError,
    WorkspaceArchiveWriteError,
)
from agents.sandbox.files import EntryKind, FileEntry
from agents.sandbox.manifest import Manifest
from agents.sandbox.sandboxes.unix_local import (
    UnixLocalSandboxClient,
    UnixLocalSandboxSession,
    UnixLocalSandboxSessionState,
)
from agents.sandbox.session.archive_extraction import (
    _open_zip_archive,
    validate_tar_archive_for_extraction,
    validate_zipfile,
    zipfile_compatible_stream,
)
from agents.sandbox.session.archive_ops import extract_archive
from agents.sandbox.session.base_sandbox_session import BaseSandboxSession
from agents.sandbox.snapshot import NoopSnapshot
from agents.sandbox.types import ExecResult, Permissions


def _build_session(tmp_path: Path) -> UnixLocalSandboxSession:
    state = UnixLocalSandboxSessionState(
        manifest=Manifest(root=str(tmp_path / "workspace")),
        snapshot=NoopSnapshot(id="noop"),
    )
    return UnixLocalSandboxSession.from_state(state)


class _CountingExtractSession(BaseSandboxSession):
    def __init__(self, workspace_root: Path) -> None:
        self.state = UnixLocalSandboxSessionState(
            manifest=Manifest(root=str(workspace_root)),
            snapshot=NoopSnapshot(id="noop"),
        )
        self.ls_calls: list[Path] = []

    async def _exec_internal(
        self,
        *command: str | Path,
        timeout: float | None = None,
    ) -> ExecResult:
        _ = (command, timeout)
        raise AssertionError("exec() should not be called in this test")

    async def read(self, path: Path, *, user: object = None) -> io.IOBase:
        _ = user
        return self.normalize_path(path).open("rb")

    async def write(self, path: Path, data: io.IOBase, *, user: object = None) -> None:
        _ = user
        workspace_path = self.normalize_path(path)
        workspace_path.parent.mkdir(parents=True, exist_ok=True)
        payload = data.read()
        if isinstance(payload, str):
            payload = payload.encode("utf-8")
        workspace_path.write_bytes(payload)

    async def running(self) -> bool:
        return True

    async def persist_workspace(self) -> io.IOBase:
        return io.BytesIO()

    async def hydrate_workspace(self, data: io.IOBase) -> None:
        _ = data

    async def shutdown(self) -> None:
        return

    async def mkdir(
        self,
        path: Path | str,
        *,
        parents: bool = False,
        user: object = None,
    ) -> None:
        _ = user
        self.normalize_path(path).mkdir(parents=parents, exist_ok=True)

    async def ls(
        self,
        path: Path | str,
        *,
        user: object = None,
    ) -> list[FileEntry]:
        _ = user
        directory = self.normalize_path(path)
        self.ls_calls.append(directory)
        if not directory.exists():
            raise AssertionError(f"ls() called for missing directory: {directory}")

        entries: list[FileEntry] = []
        for child in directory.iterdir():
            if child.is_symlink():
                kind = EntryKind.SYMLINK
            elif child.is_dir():
                kind = EntryKind.DIRECTORY
            else:
                kind = EntryKind.FILE
            entries.append(
                FileEntry(
                    path=str(child),
                    permissions=Permissions(),
                    owner="root",
                    group="root",
                    size=0,
                    kind=kind,
                )
            )
        return entries


def _tar_bytes(*, members: dict[str, bytes]) -> io.BytesIO:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        for name, payload in members.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(payload)
            archive.addfile(info, io.BytesIO(payload))
    buf.seek(0)
    return buf


def _zip_bytes(*, members: dict[str, bytes]) -> io.BytesIO:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, mode="w") as archive:
        for name, payload in members.items():
            archive.writestr(name, payload)
    buf.seek(0)
    return buf


@pytest.mark.parametrize("tar_format", [tarfile.PAX_FORMAT, tarfile.GNU_FORMAT])
def test_tar_validation_hashes_path_components_linearly(
    monkeypatch: pytest.MonkeyPatch, tar_format: int
) -> None:
    depth = 128
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w", format=tar_format) as archive:
        archive.addfile(tarfile.TarInfo(name="/".join(["dir"] * depth + ["empty.txt"])))
    data.seek(0)

    # Count hashed components instead of relying on timing or stressing the host.
    hashed_components = 0
    original_hash = Path.__hash__

    def counting_hash(path: Path) -> int:
        nonlocal hashed_components
        hashed_components += len(path.parts)
        return original_hash(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "__hash__", counting_hash)
        with tarfile.open(fileobj=data, mode="r|*") as archive:
            validate_tar_archive_for_extraction(
                archive,
                archive_limits=SandboxArchiveLimits(max_members=1, max_extracted_bytes=1),
            )

    assert hashed_components <= 8 * (depth + 1)


def test_zip_validation_hashes_path_components_linearly(monkeypatch: pytest.MonkeyPatch) -> None:
    depth = 32
    data = _zip_bytes(members={"/".join(["dir"] * depth + ["empty.txt"]): b""})
    hashed_components = 0
    original_hash = Path.__hash__

    def counting_hash(path: Path) -> int:
        nonlocal hashed_components
        hashed_components += len(path.parts)
        return original_hash(path)

    # Count work on a small valid archive instead of relying on elapsed time.
    with monkeypatch.context() as patch:
        patch.setattr(Path, "__hash__", counting_hash)
        with zipfile.ZipFile(data) as archive:
            validate_zipfile(archive)

    assert hashed_components <= 8 * (depth + 1)


async def _assert_extract_rejects_member(
    tmp_path: Path,
    archive_name: str,
    data: io.IOBase,
    *,
    expected_member: str,
    expected_reason: str,
) -> Path:
    session = _build_session(tmp_path)
    await session.start()
    try:
        workspace = Path(session.state.manifest.root)
        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.extract(archive_name, data)

        assert exc_info.value.context["member"] == expected_member
        assert exc_info.value.context["reason"] == expected_reason
        return workspace
    finally:
        await session.shutdown()


@pytest.mark.asyncio
async def test_extract_tar_writes_archive_and_unpacks_contents(tmp_path: Path) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        await session.extract(
            "bundle.tar",
            _tar_bytes(members={"nested/hello.txt": b"hello from tar"}),
        )
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert (workspace / "bundle.tar").is_file()
    assert (workspace / "nested" / "hello.txt").read_text(encoding="utf-8") == "hello from tar"


@pytest.mark.asyncio
async def test_extract_tar_accepts_repeated_and_late_directory_entries(tmp_path: Path) -> None:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name, payload in [
            ("nested/first.txt", b"first"),
            ("nested", None),
            ("./nested/", None),
            ("nested/second.txt", b"second"),
            ("other/first.txt", b"other"),
        ]:
            member = tarfile.TarInfo(name=name)
            if payload is None:
                member.type = tarfile.DIRTYPE
                archive.addfile(member)
            else:
                member.size = len(payload)
                archive.addfile(member, io.BytesIO(payload))
    data.seek(0)
    session = _build_session(tmp_path)
    await session.start()
    try:
        await session.extract("bundle.tar", data)
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert (workspace / "nested/first.txt").read_bytes() == b"first"
    assert (workspace / "nested/second.txt").read_bytes() == b"second"
    assert (workspace / "other/first.txt").read_bytes() == b"other"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entries", "expected_member", "expected_reason"),
    [
        (
            [("file.txt", tarfile.REGTYPE), ("./file.txt", tarfile.REGTYPE)],
            "./file.txt",
            "duplicate archive path: file.txt",
        ),
        (
            [("nested", tarfile.DIRTYPE), ("nested", tarfile.REGTYPE)],
            "nested",
            "duplicate archive path: nested",
        ),
        (
            [("nested", tarfile.REGTYPE), ("nested", tarfile.DIRTYPE)],
            "nested",
            "duplicate archive path: nested",
        ),
        (
            [("nested", tarfile.REGTYPE), ("nested/child.txt", tarfile.REGTYPE)],
            "nested/child.txt",
            "archive path descends through non-directory: nested",
        ),
        (
            [
                ("nested/first.txt", tarfile.REGTYPE),
                ("nested/second.txt", tarfile.REGTYPE),
                ("nested", tarfile.REGTYPE),
            ],
            "nested/first.txt",
            "archive path descends through non-directory: nested",
        ),
    ],
)
async def test_extract_tar_preserves_path_collision_errors(
    tmp_path: Path,
    entries: list[tuple[str, bytes]],
    expected_member: str,
    expected_reason: str,
) -> None:
    data = io.BytesIO()
    with tarfile.open(fileobj=data, mode="w") as archive:
        for name, member_type in entries:
            member = tarfile.TarInfo(name=name)
            member.type = member_type
            archive.addfile(member)
    data.seek(0)

    workspace = await _assert_extract_rejects_member(
        tmp_path,
        "bundle.tar",
        data,
        expected_member=expected_member,
        expected_reason=expected_reason,
    )
    assert not (workspace / "nested").exists()
    assert not (workspace / "file.txt").exists()


@pytest.mark.asyncio
async def test_extract_zip_accepts_repeated_and_late_directory_entries(tmp_path: Path) -> None:
    data = io.BytesIO()
    with zipfile.ZipFile(data, mode="w") as archive:
        for name, payload in [
            ("nested/first.txt", b"first"),
            ("nested/", b""),
            ("./nested/", b""),
            ("nested/second.txt", b"second"),
        ]:
            archive.writestr(name, payload)
    data.seek(0)
    session = _build_session(tmp_path)
    await session.start()
    try:
        await session.extract("bundle.zip", data)
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert (workspace / "nested/first.txt").read_bytes() == b"first"
    assert (workspace / "nested/second.txt").read_bytes() == b"second"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("entries", "expected_member", "expected_reason"),
    [
        (
            {"a/b/child.txt": b"", "a": b"", "a/b": b""},
            "a/b/child.txt",
            "archive path descends through non-directory: a/b",
        ),
        (
            {"a/child.txt": b"", "a": b"", "same.txt": b"", "./same.txt": b""},
            "./same.txt",
            "duplicate archive path: same.txt",
        ),
    ],
)
async def test_extract_zip_preserves_validation_error_order(
    tmp_path: Path, entries: dict[str, bytes], expected_member: str, expected_reason: str
) -> None:
    workspace = await _assert_extract_rejects_member(
        tmp_path,
        "bundle.zip",
        _zip_bytes(members=entries),
        expected_member=expected_member,
        expected_reason=expected_reason,
    )
    assert not (workspace / "a").exists()
    assert not (workspace / "same.txt").exists()


@pytest.mark.asyncio
async def test_extract_zip_writes_archive_and_unpacks_contents(tmp_path: Path) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        await session.extract(
            "bundle.zip",
            _zip_bytes(members={"nested/hello.txt": b"hello from zip"}),
        )
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert (workspace / "bundle.zip").is_file()
    assert (workspace / "nested" / "hello.txt").read_text(encoding="utf-8") == "hello from zip"


def _deflated_zip(*, bad_crc: bool = False) -> io.BytesIO:
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("member.txt", b"zip payload")
    if bad_crc:
        # Flip one bit of the central directory CRC without changing the compressed payload.
        damaged = bytearray(data.getvalue())
        damaged[damaged.index(b"PK\x01\x02") + 16] ^= 1
        return io.BytesIO(damaged)
    data.seek(0)
    return data


@pytest.mark.asyncio
async def test_extract_deflated_zip_reports_bad_crc(tmp_path: Path) -> None:
    # Use the client wrapper so both event metadata and the backend see the real member stream.
    session = await UnixLocalSandboxClient().create(manifest=Manifest(root=str(tmp_path)))
    async with session:
        await session.extract("valid.zip", _deflated_zip())
        assert (tmp_path / "member.txt").read_bytes() == b"zip payload"

        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.extract("damaged.zip", _deflated_zip(bad_crc=True))
        assert isinstance(exc_info.value.cause, zipfile.BadZipFile)


@pytest.mark.asyncio
async def test_write_deflated_zip_member_preserves_reads_and_crc_errors(tmp_path: Path) -> None:
    def open_member(archive: zipfile.ZipFile) -> zipfile.ZipExtFile:
        member = archive.open("member.txt")
        assert isinstance(member, zipfile.ZipExtFile)
        return member

    session = await UnixLocalSandboxClient().create(manifest=Manifest(root=str(tmp_path)))
    async with session:
        with (
            zipfile.ZipFile(_deflated_zip()) as archive,
            io.BufferedReader(open_member(archive)) as buffered,
        ):
            assert buffered.read(4) == b"zip "
            await session.write(Path("remaining.txt"), buffered)
            assert (tmp_path / "remaining.txt").read_bytes() == b"payload"

        with zipfile.ZipFile(_deflated_zip(bad_crc=True)) as archive:
            with open_member(archive) as member:
                with pytest.raises(zipfile.BadZipFile):
                    await session.write(Path("direct.txt"), member)
            with io.BufferedReader(open_member(archive)) as buffered:
                with pytest.raises(zipfile.BadZipFile):
                    await session.write(Path("buffered.txt"), buffered)


@pytest.mark.asyncio
async def test_extract_default_archive_limits_none_preserves_no_resource_limit_behavior(
    tmp_path: Path,
) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        await session.extract(
            "bundle.tar",
            _tar_bytes(members={"one.txt": b"1", "two.txt": b"2"}),
        )
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert (workspace / "one.txt").read_text(encoding="utf-8") == "1"
    assert (workspace / "two.txt").read_text(encoding="utf-8") == "2"


def test_sandbox_archive_limits_defaults_enable_sdk_thresholds() -> None:
    limits = SandboxArchiveLimits()

    assert limits.max_input_bytes == 1024 * 1024 * 1024
    assert limits.max_extracted_bytes == 4 * 1024 * 1024 * 1024
    assert limits.max_members == 100_000


@pytest.mark.asyncio
async def test_extract_archive_rejects_missing_compression_scheme(tmp_path: Path) -> None:
    session = _CountingExtractSession(tmp_path / "workspace")

    with pytest.raises(InvalidCompressionSchemeError) as exc_info:
        await extract_archive(session, "bundle", io.BytesIO(b"not an archive"))

    assert exc_info.value.context["path"] == "bundle"
    assert exc_info.value.context["scheme"] is None


@pytest.mark.parametrize(
    ("kwargs", "message"),
    [
        ({"max_input_bytes": 0}, "archive_limits.max_input_bytes must be at least 1"),
        ({"max_extracted_bytes": 0}, "archive_limits.max_extracted_bytes must be at least 1"),
        ({"max_members": 0}, "archive_limits.max_members must be at least 1"),
    ],
)
def test_sandbox_archive_limits_rejects_non_positive_values(
    kwargs: dict[str, int],
    message: str,
) -> None:
    with pytest.raises(ValueError) as exc_info:
        SandboxArchiveLimits(**kwargs)

    assert str(exc_info.value) == message


@pytest.mark.asyncio
async def test_extract_rejects_archive_input_over_limit(tmp_path: Path) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.extract(
                "bundle.zip",
                _ChunkedBinaryStream([b"123", b"45"]),
                archive_limits=SandboxArchiveLimits(
                    max_input_bytes=4,
                    max_extracted_bytes=None,
                    max_members=None,
                ),
            )

        assert exc_info.value.context["reason"] == "archive input size exceeds limit"
        assert exc_info.value.context["limit"] == 4
        assert exc_info.value.context["actual"] == 5
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert not (workspace / "bundle.zip").exists()


@pytest.mark.asyncio
async def test_extract_tar_rejects_extracted_bytes_over_limit(
    tmp_path: Path,
) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.extract(
                "bundle.tar",
                _tar_bytes(members={"large.txt": b"12345"}),
                archive_limits=SandboxArchiveLimits(
                    max_input_bytes=None,
                    max_extracted_bytes=4,
                    max_members=None,
                ),
            )

        assert exc_info.value.context["member"] == "large.txt"
        assert exc_info.value.context["reason"] == "archive extracted size exceeds limit"
        assert exc_info.value.context["limit"] == 4
        assert exc_info.value.context["actual"] == 5
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert not (workspace / "large.txt").exists()


@pytest.mark.asyncio
async def test_extract_zip_rejects_extracted_bytes_over_limit(
    tmp_path: Path,
) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.extract(
                "bundle.zip",
                _zip_bytes(members={"large.txt": b"12345"}),
                archive_limits=SandboxArchiveLimits(
                    max_input_bytes=None,
                    max_extracted_bytes=4,
                    max_members=None,
                ),
            )

        assert exc_info.value.context["member"] == "large.txt"
        assert exc_info.value.context["reason"] == "archive extracted size exceeds limit"
        assert exc_info.value.context["limit"] == 4
        assert exc_info.value.context["actual"] == 5
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert not (workspace / "large.txt").exists()


@pytest.mark.asyncio
async def test_extract_tar_rejects_member_count_over_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data = _tar_bytes(members={"one.txt": b"1", "two.txt": b"2"})

    def fail_getmembers(_self: tarfile.TarFile) -> list[tarfile.TarInfo]:
        raise AssertionError("tar extraction should not materialize all members")

    monkeypatch.setattr(tarfile.TarFile, "getmembers", fail_getmembers)

    session = _build_session(tmp_path)
    await session.start()
    try:
        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.extract(
                "bundle.tar",
                data,
                archive_limits=SandboxArchiveLimits(
                    max_input_bytes=None,
                    max_extracted_bytes=None,
                    max_members=1,
                ),
            )

        assert exc_info.value.context["member"] == "two.txt"
        assert exc_info.value.context["reason"] == "archive member count exceeds limit"
        assert exc_info.value.context["limit"] == 1
        assert exc_info.value.context["actual"] == 2
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert not (workspace / "one.txt").exists()
    assert not (workspace / "two.txt").exists()


@pytest.mark.asyncio
async def test_extract_zip_rejects_member_count_over_limit(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    data = _zip_bytes(members={"one.txt": b"1", "two.txt": b"2"})

    # Observe indexing with a tiny fixture instead of allocating a large directory.
    original_index = zipfile.ZipFile._RealGetContents

    def bounded_index(archive: zipfile.ZipFile) -> None:
        original_index(archive)
        assert len(archive.infolist()) <= 1, "ZIP indexing must use bounded directory records"

    monkeypatch.setattr(zipfile.ZipFile, "_RealGetContents", bounded_index)
    session = _build_session(tmp_path)
    await session.start()
    try:
        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.extract(
                "bundle.zip",
                data,
                archive_limits=SandboxArchiveLimits(
                    max_input_bytes=None,
                    max_extracted_bytes=None,
                    max_members=1,
                ),
            )

        assert exc_info.value.context["member"] == "two.txt"
        assert exc_info.value.context["reason"] == "archive member count exceeds limit"
        assert exc_info.value.context["limit"] == 1
        assert exc_info.value.context["actual"] == 2
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert not (workspace / "one.txt").exists()
    assert not (workspace / "two.txt").exists()


@pytest.mark.asyncio
async def test_extract_seekable_zip_with_member_limit_without_temporary_storage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The public seekable-stream contract does not require writable temporary storage.
    def temporary_storage_unavailable(*args: object, **kwargs: object) -> None:
        raise PermissionError("Temporary storage is unavailable")

    monkeypatch.setattr(tempfile, "TemporaryFile", temporary_storage_unavailable)
    session = _CountingExtractSession(tmp_path / "workspace")
    await session.extract(
        "bundle.zip",
        _zip_bytes(members={"docs/readme.txt": b"ordinary valid content"}),
        archive_limits=SandboxArchiveLimits(max_members=2),
    )
    assert (tmp_path / "workspace/docs/readme.txt").read_bytes() == b"ordinary valid content"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "variant",
    [
        "ordinary",
        "comment",
        "prefixed",
        "zip64",
        "prefixed_zip64",
        "root",
        "root_zip64",
        "root_prefixed_zip64",
    ],
)
async def test_extract_zip_member_limit_preserves_valid_variants(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, variant: str
) -> None:
    data = io.BytesIO()
    if "zip64" in variant:
        # Emit real ZIP64 metadata with two small files instead of large fixtures.
        monkeypatch.setattr(zipfile, "ZIP64_LIMIT", 0)
    with zipfile.ZipFile(data, "w") as archive:
        if "root" in variant:
            archive.writestr("./", b"")
        archive.writestr("one.txt", b"1")
        archive.writestr("two.txt", b"2")
        if variant == "comment":
            archive.comment = b"ordinary archive comment"
    payload = data.getvalue()
    if "prefixed" in variant:
        payload = b"fixture prefix" + payload

    session = _CountingExtractSession(tmp_path / "workspace")
    await session.extract(
        "bundle.zip",
        io.BytesIO(payload),
        archive_limits=SandboxArchiveLimits(max_members=2),
    )
    workspace = Path(session.state.manifest.root)
    assert (workspace / "one.txt").read_bytes() == b"1"
    assert (workspace / "two.txt").read_bytes() == b"2"


@pytest.mark.asyncio
@pytest.mark.parametrize("streaming", [False, True])
async def test_extract_zip_limit_counts_only_extractable_members(
    tmp_path: Path, streaming: bool
) -> None:
    payload = _zip_bytes(members={"./": b"", "one.txt": b"hello"}).getvalue()
    data = _SeekableFalseZipStream(payload) if streaming else io.BytesIO(payload)
    session = _build_session(tmp_path)
    await session.start()
    try:
        await session.extract(
            "bundle.zip",
            data,
            archive_limits=SandboxArchiveLimits(
                max_input_bytes=len(payload), max_extracted_bytes=5, max_members=1
            ),
        )
        assert (Path(session.state.manifest.root) / "one.txt").read_bytes() == b"hello"
    finally:
        await session.shutdown()


@pytest.mark.parametrize("root_position", [0, 1, 2])
def test_limited_zip_index_preserves_stdlib_successor_offsets(root_position: int) -> None:
    entries = [("one.txt", b"hello"), ("two.txt", b"world")]
    entries.insert(root_position, ("./", b""))
    payload = _zip_bytes(members=dict(entries)).getvalue()
    with zipfile.ZipFile(io.BytesIO(payload)) as original:
        expected = {
            member.filename: (member.header_offset, member._end_offset)
            for member in original.infolist()
            if member.filename != "./"
        }
    with _open_zip_archive(
        io.BytesIO(payload), archive_limits=SandboxArchiveLimits(max_members=2)
    ) as limited:
        actual = {
            member.filename: (member.header_offset, member._end_offset)
            for member in limited.infolist()
        }
    assert actual == expected


@pytest.mark.asyncio
async def test_extract_zip_limit_accepts_only_skipped_roots(tmp_path: Path) -> None:
    session = _CountingExtractSession(tmp_path / "workspace")
    await session.extract(
        "bundle.zip",
        _zip_bytes(members={".": b"", "./": b""}),
        archive_limits=SandboxArchiveLimits(max_members=1),
    )
    assert session.ls_calls == []


@pytest.mark.asyncio
async def test_extract_zip_member_limit_accepts_empty_archive(tmp_path: Path) -> None:
    session = _CountingExtractSession(tmp_path / "workspace")
    await session.extract(
        "bundle.zip", _zip_bytes(members={}), archive_limits=SandboxArchiveLimits(max_members=1)
    )
    assert session.ls_calls == []


@pytest.mark.asyncio
async def test_extract_zip_member_limit_wraps_invalid_archive(tmp_path: Path) -> None:
    session = _CountingExtractSession(tmp_path / "workspace")
    with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
        await session.extract(
            "bundle.zip", io.BytesIO(b"invalid archive"), archive_limits=SandboxArchiveLimits()
        )
    assert isinstance(exc_info.value.cause, zipfile.BadZipFile)
    assert session.ls_calls == []


@pytest.mark.asyncio
async def test_extract_archive_limits_none_disables_only_selected_limits(
    tmp_path: Path,
) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        await session.extract(
            "bundle.tar",
            _tar_bytes(members={"large.txt": b"12345"}),
            archive_limits=SandboxArchiveLimits(
                max_input_bytes=None,
                max_extracted_bytes=None,
                max_members=1,
            ),
        )
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert (workspace / "large.txt").read_text(encoding="utf-8") == "12345"


@pytest.mark.asyncio
async def test_extract_archive_limits_per_call_override_session_default(
    tmp_path: Path,
) -> None:
    session = _build_session(tmp_path)
    session._set_archive_limits(
        SandboxArchiveLimits(max_input_bytes=None, max_extracted_bytes=None, max_members=1)
    )
    await session.start()
    try:
        await session.extract(
            "bundle.tar",
            _tar_bytes(members={"one.txt": b"1", "two.txt": b"2"}),
            archive_limits=SandboxArchiveLimits(
                max_input_bytes=None,
                max_extracted_bytes=None,
                max_members=2,
            ),
        )
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert (workspace / "one.txt").read_text(encoding="utf-8") == "1"
    assert (workspace / "two.txt").read_text(encoding="utf-8") == "2"


@pytest.mark.asyncio
async def test_extract_uses_session_default_archive_limits(
    tmp_path: Path,
) -> None:
    session = _build_session(tmp_path)
    session._set_archive_limits(
        SandboxArchiveLimits(max_input_bytes=None, max_extracted_bytes=None, max_members=1)
    )
    await session.start()
    try:
        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.extract(
                "bundle.tar",
                _tar_bytes(members={"one.txt": b"1", "two.txt": b"2"}),
            )

        assert exc_info.value.context["member"] == "two.txt"
        assert exc_info.value.context["reason"] == "archive member count exceeds limit"
        assert exc_info.value.context["limit"] == 1
        assert exc_info.value.context["actual"] == 2
    finally:
        await session.shutdown()


@pytest.mark.asyncio
async def test_extract_archive_limits_object_with_all_none_overrides_session_default(
    tmp_path: Path,
) -> None:
    session = _build_session(tmp_path)
    session._set_archive_limits(
        SandboxArchiveLimits(max_input_bytes=None, max_extracted_bytes=None, max_members=1)
    )
    await session.start()
    try:
        await session.extract(
            "bundle.tar",
            _tar_bytes(members={"one.txt": b"1", "two.txt": b"2"}),
            archive_limits=SandboxArchiveLimits(
                max_input_bytes=None,
                max_extracted_bytes=None,
                max_members=None,
            ),
        )
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert (workspace / "one.txt").read_text(encoding="utf-8") == "1"
    assert (workspace / "two.txt").read_text(encoding="utf-8") == "2"


@pytest.mark.asyncio
async def test_extract_rejects_invalid_per_call_archive_limits(
    tmp_path: Path,
) -> None:
    limits = SandboxArchiveLimits(max_input_bytes=1)
    limits.max_input_bytes = 0
    session = _build_session(tmp_path)
    await session.start()
    try:
        with pytest.raises(ValueError) as exc_info:
            await session.extract(
                "bundle.tar",
                _tar_bytes(members={"one.txt": b"1"}),
                archive_limits=limits,
            )

        assert str(exc_info.value) == "archive_limits.max_input_bytes must be at least 1"
    finally:
        await session.shutdown()


class _NoSeekableZipStream(io.IOBase):
    def __init__(self, payload: bytes) -> None:
        self._buffer = io.BytesIO(payload)

    def tell(self) -> int:
        return self._buffer.tell()

    def seek(self, offset: int, whence: int = io.SEEK_SET) -> int:
        return self._buffer.seek(offset, whence)

    def read(self, size: int = -1) -> bytes:
        return self._buffer.read(size)


class _ChunkedBinaryStream(io.IOBase):
    def __init__(self, chunks: list[bytes]) -> None:
        self._chunks = list(chunks)
        self.headers = {"Content-Length": str(sum(len(chunk) for chunk in chunks))}

    def read(self, size: int = -1) -> bytes:
        if not self._chunks:
            return b""
        if size < 0:
            data = b"".join(self._chunks)
            self._chunks.clear()
            return data

        remaining = size
        out = bytearray()
        while remaining > 0 and self._chunks:
            chunk = self._chunks[0]
            if len(chunk) <= remaining:
                out.extend(self._chunks.pop(0))
                remaining -= len(chunk)
                continue
            out.extend(chunk[:remaining])
            self._chunks[0] = chunk[remaining:]
            remaining = 0
        return bytes(out)


class _SeekableFalseZipStream(io.IOBase):
    def __init__(self, payload: bytes) -> None:
        self._buffer = io.BytesIO(payload)

    def seekable(self) -> bool:
        return False

    def read(self, size: int = -1) -> bytes:
        return self._buffer.read(size)


def test_zipfile_compatible_stream_supports_streams_without_seekable() -> None:
    raw_stream = _NoSeekableZipStream(_zip_bytes(members={"file.txt": b"hello"}).getvalue())

    with zipfile_compatible_stream(raw_stream) as compatible:
        assert compatible.seekable() is True
        with zipfile.ZipFile(compatible) as archive:
            assert archive.read("file.txt") == b"hello"


def test_zipfile_compatible_stream_buffers_streams_with_seekable_false() -> None:
    raw_stream = _SeekableFalseZipStream(_zip_bytes(members={"file.txt": b"hello"}).getvalue())

    with zipfile_compatible_stream(raw_stream) as compatible:
        assert compatible.seekable() is True
        with zipfile.ZipFile(compatible) as archive:
            assert archive.read("file.txt") == b"hello"


@pytest.mark.asyncio
async def test_unix_local_write_accepts_chunked_non_seekable_binary_stream(tmp_path: Path) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        await session.write(
            Path("streamed.bin"),
            _ChunkedBinaryStream([b"hello ", b"from ", b"stream"]),
        )
    finally:
        await session.shutdown()

    workspace = Path(session.state.manifest.root)
    assert (workspace / "streamed.bin").read_bytes() == b"hello from stream"


@pytest.mark.asyncio
async def test_extract_tar_rejects_symlinked_parent_paths(tmp_path: Path) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        workspace = Path(session.state.manifest.root)
        outside = tmp_path / "outside"
        outside.mkdir()
        os.symlink(outside, workspace / "link", target_is_directory=True)

        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.extract(
                "bundle.tar",
                _tar_bytes(members={"link/hello.txt": b"hello from tar"}),
            )

        assert exc_info.value.context["member"] == "link/hello.txt"
        assert exc_info.value.context["reason"] == "symlink in parent path: link"
        assert not (outside / "hello.txt").exists()
    finally:
        await session.shutdown()


@pytest.mark.asyncio
async def test_extract_zip_rejects_symlinked_parent_paths(tmp_path: Path) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        workspace = Path(session.state.manifest.root)
        outside = tmp_path / "outside"
        outside.mkdir()
        os.symlink(outside, workspace / "link", target_is_directory=True)

        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.extract(
                "bundle.zip",
                _zip_bytes(members={"link/hello.txt": b"hello from zip"}),
            )

        assert exc_info.value.context["member"] == "link/hello.txt"
        assert exc_info.value.context["reason"] == "symlink in parent path: link"
        assert not (outside / "hello.txt").exists()
    finally:
        await session.shutdown()


@pytest.mark.asyncio
async def test_unix_local_hydrate_workspace_rejects_external_symlink_targets(
    tmp_path: Path,
) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        archive = io.BytesIO()
        with tarfile.open(fileobj=archive, mode="w") as tar:
            info = tarfile.TarInfo(name="leak")
            info.type = tarfile.SYMTYPE
            info.linkname = "/etc/passwd"
            tar.addfile(info)
        archive.seek(0)

        with pytest.raises(WorkspaceArchiveWriteError) as exc_info:
            await session.hydrate_workspace(archive)

        assert exc_info.value.context["member"] == "leak"
        assert (
            exc_info.value.context["reason"] == "absolute symlink target not allowed: /etc/passwd"
        )
        assert not (Path(session.state.manifest.root) / "leak").exists()
    finally:
        await session.shutdown()


@pytest.mark.asyncio
async def test_extract_tar_rejects_windows_drive_member_paths(tmp_path: Path) -> None:
    await _assert_extract_rejects_member(
        tmp_path,
        "bundle.tar",
        _tar_bytes(members={"C:/tmp/evil.txt": b"evil"}),
        expected_member="C:/tmp/evil.txt",
        expected_reason="windows drive path",
    )


@pytest.mark.asyncio
async def test_extract_zip_rejects_windows_drive_member_paths(tmp_path: Path) -> None:
    await _assert_extract_rejects_member(
        tmp_path,
        "bundle.zip",
        _zip_bytes(members={r"C:\tmp\evil.txt": b"evil"}),
        expected_member=r"C:\tmp\evil.txt",
        expected_reason="windows drive path",
    )


@pytest.mark.asyncio
async def test_extract_tar_rejects_windows_separator_member_paths(tmp_path: Path) -> None:
    await _assert_extract_rejects_member(
        tmp_path,
        "bundle.tar",
        _tar_bytes(members={r"..\evil.txt": b"evil"}),
        expected_member=r"..\evil.txt",
        expected_reason="windows path separator",
    )


@pytest.mark.asyncio
async def test_extract_zip_rejects_windows_separator_member_paths(tmp_path: Path) -> None:
    await _assert_extract_rejects_member(
        tmp_path,
        "bundle.zip",
        _zip_bytes(members={r"\evil.txt": b"evil"}),
        expected_member=r"\evil.txt",
        expected_reason="windows path separator",
    )


@pytest.mark.asyncio
async def test_extract_tar_rejects_member_under_non_directory_member(tmp_path: Path) -> None:
    workspace = await _assert_extract_rejects_member(
        tmp_path,
        "bundle.tar",
        _tar_bytes(
            members={
                "nested/hello.txt": b"hello from tar",
                "nested": b"not a directory",
            }
        ),
        expected_member="nested/hello.txt",
        expected_reason="archive path descends through non-directory: nested",
    )

    assert not (workspace / "nested").exists()


@pytest.mark.asyncio
async def test_extract_zip_rejects_member_under_non_directory_member(tmp_path: Path) -> None:
    workspace = await _assert_extract_rejects_member(
        tmp_path,
        "bundle.zip",
        _zip_bytes(
            members={
                "nested/hello.txt": b"hello from zip",
                "nested": b"not a directory",
            }
        ),
        expected_member="nested/hello.txt",
        expected_reason="archive path descends through non-directory: nested",
    )

    assert not (workspace / "nested").exists()


@pytest.mark.asyncio
async def test_unix_local_persist_workspace_excludes_resolved_mount_path(tmp_path: Path) -> None:
    workspace_root = tmp_path / "workspace"
    actual_mount_path = workspace_root / "actual"
    actual_mount_path.mkdir(parents=True)
    (actual_mount_path / "remote.txt").write_text("remote", encoding="utf-8")
    (workspace_root / "keep.txt").write_text("keep", encoding="utf-8")

    state = UnixLocalSandboxSessionState(
        manifest=Manifest(
            root=str(workspace_root),
            entries={
                "logical": GCSMount(
                    bucket="bucket",
                    mount_path=Path("actual"),
                    mount_strategy=InContainerMountStrategy(pattern=MountpointMountPattern()),
                )
            },
        ),
        snapshot=NoopSnapshot(id="noop"),
    )
    session = UnixLocalSandboxSession.from_state(state)

    archive = await session.persist_workspace()

    with tarfile.open(fileobj=archive, mode="r:*") as tar:
        names = set(tar.getnames())

    assert "./keep.txt" in names
    assert "./actual" not in names
    assert "./actual/remote.txt" not in names


@pytest.mark.asyncio
async def test_extract_tar_reuses_directory_listings_during_symlink_checks(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    session = _CountingExtractSession(workspace)

    await session.extract(
        "bundle.tar",
        _tar_bytes(
            members={
                "nested/one.txt": b"one",
                "nested/two.txt": b"two",
            }
        ),
    )

    assert (workspace / "nested" / "one.txt").read_text(encoding="utf-8") == "one"
    assert (workspace / "nested" / "two.txt").read_text(encoding="utf-8") == "two"
    assert session.ls_calls == [
        workspace,
        workspace / "nested",
    ]


@pytest.mark.asyncio
async def test_unix_local_helpers_reject_paths_outside_workspace_root(tmp_path: Path) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        with pytest.raises(InvalidManifestPathError, match="must not escape root"):
            await session.ls("../outside")
        with pytest.raises(InvalidManifestPathError, match="must not escape root"):
            await session.mkdir("../outside", parents=True)
        with pytest.raises(InvalidManifestPathError, match="must not escape root"):
            await session.rm("../outside")
        with pytest.raises(InvalidManifestPathError, match="must be relative"):
            await session.extract("/tmp/bundle.tar", _tar_bytes(members={"a.txt": b"a"}))
    finally:
        await session.shutdown()


@pytest.mark.asyncio
async def test_unix_local_helpers_reject_symlink_escape_paths(tmp_path: Path) -> None:
    session = _build_session(tmp_path)
    await session.start()
    try:
        workspace = Path(session.state.manifest.root)
        outside = tmp_path / "outside"
        outside.mkdir()
        os.symlink(outside, workspace / "link", target_is_directory=True)

        with pytest.raises(InvalidManifestPathError, match="must not escape root"):
            await session.mkdir("link/nested", parents=True)
        with pytest.raises(InvalidManifestPathError, match="must not escape root"):
            await session.ls("link")
    finally:
        await session.shutdown()
