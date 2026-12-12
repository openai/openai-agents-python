from __future__ import annotations

import asyncio
import io
import os
import shutil
from pathlib import Path
from typing import cast

import pytest

from agents.sandbox.errors import ExecNonZeroError
from agents.sandbox.files import EntryKind, FileEntry
from agents.sandbox.manifest import Manifest
from agents.sandbox.sandboxes._docker_directory_listing import parse_directory_listing
from agents.sandbox.sandboxes.docker import DockerSandboxSession
from agents.sandbox.sandboxes.unix_local import UnixLocalSandboxSessionState
from agents.sandbox.snapshot import NoopSnapshot
from agents.sandbox.types import ExecResult, User
from examples.sandbox.tax_prep import _copy_output_dir
from examples.sandbox.tutorials.vision_website_clone.main import copy_site_output_dir

from ._filesystem_test_session import FilesystemTestSandboxSession


class _ProcessListingSession(FilesystemTestSandboxSession):
    """Run actual listing tools locally instead of requiring a Docker daemon."""

    state: UnixLocalSandboxSessionState

    # Cast at the boundary where this structural double reuses Docker methods.
    async def ls(self, path: Path | str, *, user: str | User | None = None) -> list[FileEntry]:
        return await DockerSandboxSession.ls(cast(DockerSandboxSession, self), path, user=user)

    _path_has_nested_skip = staticmethod(DockerSandboxSession._path_has_nested_skip)

    async def _copy_workspace_tree_pruned(
        self,
        *,
        src_dir: Path,
        dst_dir: Path,
        rel_dir: Path,
        skip_rel_paths: set[Path],
    ) -> None:
        await DockerSandboxSession._copy_workspace_tree_pruned(
            cast(DockerSandboxSession, self),
            src_dir=src_dir,
            dst_dir=dst_dir,
            rel_dir=rel_dir,
            skip_rel_paths=skip_rel_paths,
        )

    _exec_checked = DockerSandboxSession._exec_checked

    async def _exec_internal(
        self, *command: str | Path, timeout: float | None = None
    ) -> ExecResult:
        process = await asyncio.create_subprocess_exec(
            *(str(part) for part in command),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        return ExecResult(stdout=stdout, stderr=stderr, exit_code=process.returncode or 0)


def _session(root: Path) -> _ProcessListingSession:
    return _ProcessListingSession(
        UnixLocalSandboxSessionState(
            manifest=Manifest(root=str(root)), snapshot=NoopSnapshot(id="local-test")
        )
    )


@pytest.mark.asyncio
async def test_listing_preserves_exact_child_names_and_metadata(tmp_path: Path) -> None:
    names = ["ordinary.txt", ".hidden", " leading space", "tab\tname", "line\nbreak", "a -> b"]
    for name in names:
        (tmp_path / name).write_bytes(b"data")
        (tmp_path / name).chmod(0o640)
    directory = tmp_path / "directory"
    directory.mkdir()
    link = tmp_path / "link -> name"
    link.symlink_to("ordinary.txt")
    broken = tmp_path / "broken\nlink"
    broken.symlink_to("missing")

    listing = await _session(tmp_path).ls(tmp_path)
    assert [os.fsencode(entry.path) for entry in listing] == sorted(
        os.fsencode(str(path)) for path in tmp_path.iterdir()
    )
    entries = {entry.path: entry for entry in listing}

    assert set(entries) == {str(tmp_path / name) for name in names} | {
        str(directory),
        str(link),
        str(broken),
    }
    for name in names:
        entry = entries[str(tmp_path / name)]
        assert entry.kind == EntryKind.FILE
        assert entry.size == 4
        assert entry.permissions.to_mode() == 0o640
        assert entry.owner
        assert entry.group
    assert entries[str(directory)].is_dir()
    assert entries[str(link)].kind == EntryKind.SYMLINK
    assert entries[str(broken)].kind == EntryKind.SYMLINK


@pytest.mark.asyncio
async def test_listing_empty_directory_file_and_missing_path(tmp_path: Path) -> None:
    session = _session(tmp_path)
    assert await session.ls(tmp_path) == []
    file = tmp_path / "ordinary"
    file.write_bytes(b"content")
    entries = await session.ls(file)
    assert [entry.path for entry in entries] == [str(file)]
    assert entries[0].size == 7
    directory_link = tmp_path / "directory-link"
    directory_link.symlink_to(tmp_path, target_is_directory=True)
    linked = await session.ls(directory_link)
    assert [entry.path for entry in linked] == [str(directory_link)]
    assert linked[0].kind == EntryKind.SYMLINK
    with pytest.raises(ExecNonZeroError):
        await session.ls(tmp_path / "missing")


@pytest.mark.asyncio
@pytest.mark.parametrize("example", ["tax", "website"])
async def test_example_export_preserves_names_and_payloads(tmp_path: Path, example: str) -> None:
    workspace = tmp_path / "workspace"
    remote = workspace / "output" / ("site" if example == "website" else "")
    remote.mkdir(parents=True)
    (remote / "nested").mkdir()
    names = ["ordinary.txt", "line\nbreak", "nested/a -> b"]
    for name in names:
        (remote / name).write_bytes(b"synthetic output")
    destination = tmp_path / "export"
    session = _DockerExecListingSession(_session(workspace).state)
    session.transport_calls = []

    if example == "tax":
        copied = await _copy_output_dir(session=session, destination_root=destination)
    else:
        copied = await copy_site_output_dir(session=session, output_dir=destination)

    assert set(copied) == {destination / name for name in names}
    assert all(file.read_bytes() == b"synthetic output" for file in copied)


@pytest.mark.asyncio
async def test_docker_pruning_uses_exact_names(tmp_path: Path) -> None:
    source = tmp_path / "source"
    destination = tmp_path / "snapshot"
    source.mkdir()
    destination.mkdir()
    (source / "nested").mkdir()
    (source / "nested" / "keep\nname").write_bytes(b"keep")
    (source / "nested" / "skip\nname").write_bytes(b"private")
    (source / "keep -> name").write_bytes(b"sibling")
    session = _DockerExecListingSession(_session(tmp_path).state)
    session.transport_calls = []

    await session._copy_workspace_tree_pruned(
        src_dir=source,
        dst_dir=destination,
        rel_dir=Path(),
        skip_rel_paths={Path("nested/skip\nname")},
    )

    assert (destination / "nested" / "keep\nname").read_bytes() == b"keep"
    assert (destination / "keep -> name").read_bytes() == b"sibling"
    assert not (destination / "nested" / "skip\nname").exists()


@pytest.mark.asyncio
@pytest.mark.parametrize("tools_kind", ["gnu", "busybox"])
async def test_listing_with_only_sh_and_ls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tools_kind: str
) -> None:
    tools = tmp_path / "tools"
    tools.mkdir()
    for name in ("sh", "ls"):
        executable = shutil.which("busybox" if tools_kind == "busybox" else name)
        if executable is None:
            pytest.skip(f"{tools_kind} tool inventory is unavailable")
        (tools / name).symlink_to(executable)
    source = tmp_path / "source"
    source.mkdir()
    names = [
        "z",
        ".hidden",
        "a",
        "..hidden",
        "line\nbreak",
        "a -> b",
        " leading ",
        "文書",
        os.fsdecode(b"raw-\xff"),
    ]
    for name in names:
        (source / name).write_bytes(b"data")
    (source / "broken").symlink_to("missing")
    names.append("broken")
    monkeypatch.setenv("PATH", str(tools))

    entries = await _session(tmp_path).ls(source)

    assert [os.fsencode(entry.path) for entry in entries] == sorted(
        os.fsencode(source / name) for name in names
    )
    assert (
        next(entry for entry in entries if entry.path == str(source / "broken")).kind
        == EntryKind.SYMLINK
    )


@pytest.mark.asyncio
async def test_listing_preserves_invalid_utf8_bytes(tmp_path: Path) -> None:
    raw_path = os.fsencode(tmp_path) + b"/item-\xff"
    with open(raw_path, "wb") as stream:
        stream.write(b"payload")
    (tmp_path / "ordinary").write_bytes(b"ordinary")

    entries = await _session(tmp_path).ls(tmp_path)

    assert {os.fsencode(entry.path) for entry in entries} == {
        raw_path,
        os.fsencode(tmp_path / "ordinary"),
    }
    assert Path(os.fsdecode(raw_path)).read_bytes() == b"payload"


@pytest.mark.asyncio
async def test_newline_cannot_forge_an_extra_directory_entry(tmp_path: Path) -> None:
    name = "report\n-rw-r--r-- 1 root root 42 Jan 1 00:00 forged"
    (tmp_path / name).write_bytes(b"payload")

    entries = await _session(tmp_path).ls(tmp_path)

    assert [entry.path for entry in entries] == [str(tmp_path / name)]
    assert entries[0].size == 7


@pytest.mark.parametrize("output", [b"path", b"path\0", b"path\0invalid\0", b"\0invalid\0"])
def test_listing_rejects_incomplete_or_invalid_records(output: bytes) -> None:
    with pytest.raises(ValueError):
        parse_directory_listing(output, base="/workspace")


@pytest.mark.asyncio
async def test_listing_unreadable_directory_fails(tmp_path: Path) -> None:
    source = tmp_path / "unreadable"
    source.mkdir()
    (source / "data").write_bytes(b"data")
    source.chmod(0)
    try:
        if os.access(source, os.R_OK):
            pytest.skip("The current user can read directories without read permission")
        with pytest.raises(ExecNonZeroError):
            await _session(tmp_path).ls(source)
    finally:
        source.chmod(0o700)


@pytest.mark.parametrize(
    "metadata",
    [
        b"crw-rw-rw- 1 root root 1, 3 Jan 1 00:00 ignored\n",
        b"crw-rw-rw- 1 root root 0x3000002 Jan 1 00:00 ignored\n",
    ],
)
def test_listing_preserves_device_metadata(metadata: bytes) -> None:
    entries = parse_directory_listing(b"/dev/device\0" + metadata + b"\0", base="/dev")
    assert len(entries) == 1
    assert entries[0].path == "/dev/device"
    assert entries[0].kind == EntryKind.OTHER
    assert entries[0].size == 0
    assert entries[0].permissions.to_mode() == 0o666


class _DockerExecListingSession(_ProcessListingSession):
    """Exercise Docker's exec boundary with a local process transport, without a daemon."""

    async def read(self, path: Path, *, user: str | User | None = None) -> io.IOBase:
        return await DockerSandboxSession.read(cast(DockerSandboxSession, self), path, user=user)

    async def _exec_internal(
        self, *command: str | Path, timeout: float | None = None
    ) -> ExecResult:
        return await DockerSandboxSession._exec_internal(
            cast(DockerSandboxSession, self), *command, timeout=timeout
        )

    _exec_internal_for_user = DockerSandboxSession._exec_internal_for_user
    _workspace_root_ready = True
    transport_calls: list[list[str]]

    async def _recover_workspace_root_ready(self, *, timeout: float | None) -> None:
        pass

    async def _exec_run(
        self,
        *,
        cmd: list[str],
        workdir: str | None,
        user: str | None,
        timeout: float | None,
        command_for_errors: tuple[str | Path, ...],
        kill_on_timeout: bool,
    ) -> ExecResult:
        self.transport_calls.append(cmd)
        return await _ProcessListingSession._exec_internal(self, *cmd, timeout=timeout)


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file", "symlink"])
async def test_docker_exec_rejects_raw_byte_filename_before_transport(
    tmp_path: Path, kind: str
) -> None:
    session = _DockerExecListingSession(_session(tmp_path).state)
    session.transport_calls = []
    raw_path = os.fsencode(tmp_path) + b"/item-\xff"
    replacement = tmp_path / "item-\ufffd"
    replacement.write_bytes(b"replacement name")
    if kind == "symlink":
        os.symlink(os.fsencode(replacement.name), raw_path)
    else:
        with open(raw_path, "wb") as stream:
            stream.write(b"raw byte name")
    destination = tmp_path / "destination"
    destination.write_bytes(b"existing data")

    listing = await session.ls(tmp_path)
    assert {os.fsencode(entry.path) for entry in listing} == {
        raw_path,
        os.fsencode(replacement),
        os.fsencode(destination),
    }
    session.transport_calls.clear()
    with pytest.raises(ValueError, match="Docker exec cannot address non-UTF-8 filenames"):
        await session.exec("cp", "--", os.fsdecode(raw_path), destination, shell=False)

    assert session.transport_calls == []
    assert destination.read_bytes() == b"existing data"
    assert replacement.read_bytes() == b"replacement name"
    await session.exec("cp", "--", replacement, destination, shell=False)
    assert destination.read_bytes() == b"replacement name"


def _record(path: bytes, *, mode: bytes = b"-rw-r--r--") -> bytes:
    return path + b"\0" + mode + b" 1 root root 7 Jan 1 00:00 ignored\n\0"


@pytest.mark.parametrize(
    "path",
    [
        b"/outside/file",
        b"/workspace-other/file",
        b"relative",
        b"/workspace/",
        b"/workspace/.",
        b"/workspace/..",
        b"/workspace/../outside",
        b"/workspace/child/../outside",
        b"/workspace/child/nested",
        b"/workspace//child",
        b"//workspace/child",
        b"/workspace/line\n/../../outside",
    ],
)
def test_listing_rejects_paths_that_are_not_one_exact_child(path: bytes) -> None:
    with pytest.raises(ValueError, match="not a direct child"):
        parse_directory_listing(_record(path), base="/workspace")


@pytest.mark.parametrize("name", [b".hidden", b"..hidden", b"line\nbreak", b"raw-\xff", b"a -> b"])
def test_listing_accepts_exact_unusual_children(name: bytes) -> None:
    path = b"/workspace/" + name
    entries = parse_directory_listing(_record(path), base="/workspace")
    assert [entry.path.encode("utf-8", errors="surrogateescape") for entry in entries] == [path]


def test_listing_rejects_duplicate_and_mixed_exact_paths() -> None:
    with pytest.raises(ValueError, match="Duplicate"):
        parse_directory_listing(_record(b"/workspace/a") * 2, base="/workspace")
    with pytest.raises(ValueError, match="instead of its children"):
        parse_directory_listing(_record(b"/workspace", mode=b"drwxr-xr-x"), base="/workspace")
    with pytest.raises(ValueError, match="instead of its children"):
        parse_directory_listing(
            _record(b"/workspace") + _record(b"/workspace/a"), base="/workspace"
        )


@pytest.mark.parametrize("mode", [b"-rw-r--r--", b"lrwxrwxrwx"])
def test_listing_accepts_one_exact_requested_file_or_symlink(mode: bytes) -> None:
    entries = parse_directory_listing(
        _record(b"/workspace/file", mode=mode), base="/workspace/file"
    )
    assert [entry.path for entry in entries] == ["/workspace/file"]
    assert not entries[0].is_dir()


def test_listing_root_children_and_byte_aliases_remain_distinct() -> None:
    paths = [b"/raw-\xff", b"/raw-\xef\xbf\xbd", b"/.hidden"]
    entries = parse_directory_listing(b"".join(_record(path) for path in paths), base="/")
    assert [entry.path.encode("utf-8", errors="surrogateescape") for entry in entries] == sorted(
        paths
    )


@pytest.mark.asyncio
async def test_listing_does_not_follow_child_symlink_metadata(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external = tmp_path / "external"
    external.write_bytes(b"synthetic external content")
    link = workspace / "link -> name\nline"
    link.symlink_to(external)

    entries = await _session(workspace).ls(workspace)

    assert [entry.path for entry in entries] == [str(link)]
    assert entries[0].kind == EntryKind.SYMLINK
    assert external.read_bytes() == b"synthetic external content"


@pytest.mark.asyncio
async def test_export_rejects_nonchild_record_before_overwriting_sibling(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    output = workspace / "output"
    output.mkdir(parents=True)
    destination = tmp_path / "export"
    destination.mkdir()
    sibling = destination / "ordinary"
    sibling.write_bytes(b"old sibling")
    outside = tmp_path / "outside"
    outside.write_bytes(b"outside sentinel")

    class ResponseSession(_ProcessListingSession):
        async def _exec_internal(
            self, *command: str | Path, timeout: float | None = None
        ) -> ExecResult:
            return ExecResult(
                stdout=_record(os.fsencode(output / "ordinary")) + _record(os.fsencode(outside)),
                stderr=b"",
                exit_code=0,
            )

    session = ResponseSession(_session(workspace).state)
    with pytest.raises(ValueError, match="not a direct child"):
        await _copy_output_dir(session=session, destination_root=destination)

    assert sibling.read_bytes() == b"old sibling"
    assert outside.read_bytes() == b"outside sentinel"


@pytest.mark.asyncio
async def test_failed_raw_byte_export_reports_error_with_partial_sibling_update(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    output = workspace / "output"
    output.mkdir(parents=True)
    (output / "a-ordinary").write_bytes(b"new sibling")
    raw_path = os.fsencode(output) + b"/z-raw-\xff"
    with open(raw_path, "wb") as stream:
        stream.write(b"raw payload")
    destination = tmp_path / "export"
    destination.mkdir()
    sibling = destination / "a-ordinary"
    sibling.write_bytes(b"old sibling")
    untouched = destination / "unrelated"
    untouched.write_bytes(b"keep me")
    replacement = destination / "z-raw-\ufffd"
    replacement.write_bytes(b"existing replacement filename")
    session = _DockerExecListingSession(_session(workspace).state)
    session.transport_calls = []

    with pytest.raises(ValueError, match="Docker exec cannot address non-UTF-8 filenames"):
        await _copy_output_dir(session=session, destination_root=destination)

    assert sibling.read_bytes() == b"new sibling"
    assert untouched.read_bytes() == b"keep me"
    assert replacement.read_bytes() == b"existing replacement filename"
    with open(raw_path, "rb") as stream:
        assert stream.read() == b"raw payload"


@pytest.mark.asyncio
async def test_prune_excludes_exact_hidden_and_raw_byte_names_without_alias(tmp_path: Path) -> None:
    source = tmp_path / "source"
    nested = source / "nested"
    nested.mkdir(parents=True)
    (nested / ".keep\nname").write_bytes(b"keep")
    (nested / ".skip\nname").write_bytes(b"secret")
    raw = os.fsencode(nested) + b"/raw-\xff"
    with open(raw, "wb") as stream:
        stream.write(b"raw secret")
    replacement = nested / "raw-\ufffd"
    replacement.write_bytes(b"literal replacement name")
    destination = tmp_path / "copy"
    destination.mkdir()
    session = _DockerExecListingSession(_session(tmp_path).state)
    session.transport_calls = []

    await session._copy_workspace_tree_pruned(
        src_dir=source,
        dst_dir=destination,
        rel_dir=Path(),
        skip_rel_paths={Path("nested/.skip\nname"), Path("nested") / os.fsdecode(b"raw-\xff")},
    )

    assert sorted(
        os.fsencode(path.relative_to(destination)) for path in destination.rglob("*")
    ) == [b"nested", b"nested/.keep\nname", b"nested/raw-\xef\xbf\xbd"]
    assert (destination / "nested" / ".keep\nname").read_bytes() == b"keep"
    assert (destination / "nested" / replacement.name).read_bytes() == b"literal replacement name"
