from __future__ import annotations

import asyncio
import errno
import os
import shutil
import sys
from pathlib import Path

import pytest

from agents.sandbox.config import DEFAULT_PYTHON_SANDBOX_IMAGE
from agents.sandbox.errors import ExecNonZeroError
from agents.sandbox.files import EntryKind
from agents.sandbox.manifest import Manifest
from agents.sandbox.sandboxes._docker_directory_listing import parse_directory_listing
from agents.sandbox.sandboxes.docker import DockerSandboxSession, DockerSandboxSessionState
from agents.sandbox.snapshot import NoopSnapshot
from agents.sandbox.types import ExecResult
from examples.sandbox.tax_prep import _copy_output_dir

requires_posix_shell = pytest.mark.skipif(
    os.name != "posix", reason="Runs local POSIX tools with POSIX file names"
)


@pytest.fixture
def supports_raw_filenames(tmp_path: Path) -> bool:
    probe = tmp_path / os.fsdecode(b"probe-\xff")
    try:
        probe.touch()
    except OSError as exc:
        if exc.errno == errno.EILSEQ:
            return False
        # A macOS sandbox can reject the name before the filesystem sees it.
        if sys.platform == "darwin" and exc.errno == errno.EPERM:
            control = tmp_path / "probe"
            control.touch()
            control.unlink()
            return False
        raise
    probe.unlink()
    return True


@pytest.fixture
def requires_raw_filenames(supports_raw_filenames: bool) -> None:
    if not supports_raw_filenames:
        pytest.skip("The temporary directory does not support non-UTF-8 filenames")


class _ListingSession(DockerSandboxSession):
    """Use the real Docker listing, read and exec methods with a local transport."""

    def __init__(self, root: Path) -> None:
        super().__init__(
            docker_client=object(),
            container=object(),
            state=DockerSandboxSessionState(
                manifest=Manifest(root=root.as_posix()),
                snapshot=NoopSnapshot(id="local-test"),
                image=DEFAULT_PYTHON_SANDBOX_IMAGE,
                container_id="container",
                workspace_root_ready=True,
            ),
        )
        self.transport_calls: list[list[str]] = []

    async def _validate_path_access(self, path: Path | str, *, for_write: bool = False) -> Path:
        return self.normalize_path(path, for_write=for_write)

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
        process = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=timeout)
        return ExecResult(stdout=stdout, stderr=stderr, exit_code=process.returncode or 0)


@requires_posix_shell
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

    listing = await _ListingSession(tmp_path).ls(tmp_path)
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


@requires_posix_shell
@pytest.mark.asyncio
@pytest.mark.parametrize("time_style", ["long-iso", "iso"])
async def test_listing_ignores_time_style(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, time_style: str
) -> None:
    monkeypatch.setenv("TIME_STYLE", time_style)
    (tmp_path / "report.txt").write_bytes(b"data")
    (tmp_path / " my link").symlink_to("report.txt")

    entries = await _ListingSession(tmp_path).ls(tmp_path)

    assert [(entry.path, entry.kind) for entry in entries] == [
        (str(tmp_path / " my link"), EntryKind.SYMLINK),
        (str(tmp_path / "report.txt"), EntryKind.FILE),
    ]


@requires_posix_shell
@pytest.mark.asyncio
async def test_listing_empty_directory_file_and_missing_path(tmp_path: Path) -> None:
    session = _ListingSession(tmp_path)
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


@requires_posix_shell
@pytest.mark.asyncio
@pytest.mark.parametrize("example", ["tax", "website"])
async def test_example_export_preserves_names_and_payloads(tmp_path: Path, example: str) -> None:
    workspace = tmp_path / "workspace"
    remote = workspace / "output" / ("site" if example == "website" else "")
    remote.mkdir(parents=True)
    (remote / "nested").mkdir()
    names = ["ordinary.txt", "line\nbreak", "nested/a -> b", "report:14:30"]
    for name in names:
        (remote / name).write_bytes(b"synthetic output")
    destination = tmp_path / "export"
    destination.mkdir()
    (destination / "ordinary.txt").write_bytes(b"previous result")
    session = _ListingSession(workspace)

    if example == "tax":
        copied = await _copy_output_dir(session=session, destination_root=destination)
    else:
        from examples.sandbox.tutorials.vision_website_clone.main import copy_site_output_dir

        copied = await copy_site_output_dir(session=session, output_dir=destination)

    assert set(copied) == {destination / name for name in names}
    assert all(file.read_bytes() == b"synthetic output" for file in copied)


@requires_posix_shell
@pytest.mark.asyncio
@pytest.mark.parametrize("example", ["tax", "website"])
@pytest.mark.parametrize("link", ["parent", "file", "hardlink"])
async def test_example_export_preserves_linked_host_files(
    tmp_path: Path, example: str, link: str
) -> None:
    workspace = tmp_path / "workspace"
    remote = workspace / "output" / ("site" if example == "website" else "")
    remote.mkdir(parents=True)
    destination = tmp_path / "export"
    destination.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    name = "line\nbreak"
    if link == "parent":
        (destination / name).symlink_to(outside, target_is_directory=True)
        (remote / name).mkdir()
        name = f"{name}/result"
    sentinel = outside / "result"
    sentinel.write_bytes(b"original")
    if link == "file":
        (destination / name).symlink_to(sentinel)
    elif link == "hardlink":
        (destination / name).hardlink_to(sentinel)
    (remote / name).write_bytes(b"new")
    session = _ListingSession(workspace)

    with pytest.raises(ValueError, match="export"):
        if example == "tax":
            await _copy_output_dir(session=session, destination_root=destination)
        else:
            from examples.sandbox.tutorials.vision_website_clone.main import copy_site_output_dir

            await copy_site_output_dir(session=session, output_dir=destination)
    assert sentinel.read_bytes() == b"original"


@requires_posix_shell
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
    session = _ListingSession(tmp_path)

    await session._copy_workspace_tree_pruned(
        src_dir=source,
        dst_dir=destination,
        rel_dir=Path(),
        skip_rel_paths={Path("nested/skip\nname")},
    )

    assert (destination / "nested" / "keep\nname").read_bytes() == b"keep"
    assert (destination / "keep -> name").read_bytes() == b"sibling"
    assert not (destination / "nested" / "skip\nname").exists()


@requires_posix_shell
@pytest.mark.asyncio
@pytest.mark.parametrize("tools_kind", ["gnu", "busybox"])
async def test_listing_with_only_sh_and_ls(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tools_kind: str, supports_raw_filenames: bool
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
    ]
    if supports_raw_filenames:
        names.append(os.fsdecode(b"raw-\xff"))
    for name in names:
        (source / name).write_bytes(b"data")
    (source / "broken").symlink_to("missing")
    names.append("broken")
    monkeypatch.setenv("PATH", str(tools))

    entries = await _ListingSession(tmp_path).ls(source)

    assert [os.fsencode(entry.path) for entry in entries] == sorted(
        os.fsencode(source / name) for name in names
    )
    assert (
        next(entry for entry in entries if entry.path == str(source / "broken")).kind
        == EntryKind.SYMLINK
    )


@requires_posix_shell
@pytest.mark.asyncio
@pytest.mark.usefixtures("requires_raw_filenames")
async def test_listing_preserves_invalid_utf8_bytes(tmp_path: Path) -> None:
    raw_path = os.fsencode(tmp_path) + b"/item-\xff"
    with open(raw_path, "wb") as stream:
        stream.write(b"payload")
    (tmp_path / "ordinary").write_bytes(b"ordinary")

    entries = await _ListingSession(tmp_path).ls(tmp_path)

    assert {os.fsencode(entry.path) for entry in entries} == {
        raw_path,
        os.fsencode(tmp_path / "ordinary"),
    }
    assert Path(os.fsdecode(raw_path)).read_bytes() == b"payload"


@requires_posix_shell
@pytest.mark.asyncio
async def test_newline_cannot_forge_an_extra_directory_entry(tmp_path: Path) -> None:
    name = "report\n-rw-r--r-- 1 root root 42 Jan 1 00:00 forged"
    (tmp_path / name).write_bytes(b"payload")

    entries = await _ListingSession(tmp_path).ls(tmp_path)

    assert [entry.path for entry in entries] == [str(tmp_path / name)]
    assert entries[0].size == 7


@pytest.mark.parametrize(
    "output",
    [
        b"path",
        b"path\0",
        b"path\0invalid\0",
        b"\0invalid\0",
        b"0\0",
        b"129\0",
        b"1\0/workspace/name\0",
        b"1\0/workspace/name\0invalid\0",
        b"1\0/workspace/name\0invalid\n\0",
        b"2\0/workspace/a\0/workspace/b\0-rw-r--r-- 1 x x 1 Jan 1 00:00 x\n\0",
        b"1\0/workspace/a\0-rw-r--r-- 1 x x 1 Jan 1 00:00 x\n-rw-r--r-- 1 x x 2 Jan 1 00:00 y\n\0",
    ],
)
def test_listing_rejects_incomplete_or_invalid_records(output: bytes) -> None:
    with pytest.raises(ValueError):
        parse_directory_listing(output, base="/workspace")


@requires_posix_shell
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
            await _ListingSession(tmp_path).ls(source)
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
    entries = parse_directory_listing(b"1\0/dev/device\0" + metadata + b"\0", base="/dev")
    assert len(entries) == 1
    assert entries[0].path == "/dev/device"
    assert entries[0].kind == EntryKind.OTHER
    assert entries[0].size == 0
    assert entries[0].permissions.to_mode() == 0o666


@requires_posix_shell
@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["file", "symlink"])
@pytest.mark.usefixtures("requires_raw_filenames")
async def test_docker_exec_rejects_raw_byte_filename_before_transport(
    tmp_path: Path, kind: str
) -> None:
    session = _ListingSession(tmp_path)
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
    return b"1\0" + path + b"\0" + mode + b" 1 root root 7 Jan 1 00:00 ignored\n\0"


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


@requires_posix_shell
@pytest.mark.asyncio
async def test_listing_does_not_follow_child_symlink_metadata(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    external = tmp_path / "external"
    external.write_bytes(b"synthetic external content")
    link = workspace / "link -> name\nline"
    link.symlink_to(external)

    entries = await _ListingSession(workspace).ls(workspace)

    assert [entry.path for entry in entries] == [str(link)]
    assert entries[0].kind == EntryKind.SYMLINK
    assert external.read_bytes() == b"synthetic external content"


class _RecordedListingSession(_ListingSession):
    """Feed the Docker transport a synthetic response on any host."""

    def __init__(self, listing: bytes) -> None:
        super().__init__(Path("/workspace"))
        self.listing = listing
        self.payloads: dict[str, bytes] = {}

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
        if cmd[0] == "sh":
            return ExecResult(stdout=self.listing, stderr=b"", exit_code=0)
        if cmd[0] == "cat":
            return ExecResult(
                stdout=self.payloads.get(cmd[-1], b"payload"), stderr=b"", exit_code=0
            )
        raise AssertionError(f"Unexpected command: {cmd[0]}")


@pytest.mark.asyncio
@pytest.mark.parametrize("example", ["tax", "website"])
async def test_export_preserves_distinct_files_or_stops_before_overwriting_an_alias(
    tmp_path: Path, example: str
) -> None:
    from examples.sandbox.tutorials.vision_website_clone.main import copy_site_output_dir

    root = "/workspace/output" if example == "tax" else "/workspace/output/site"
    first, second = "report\u2028A.txt", "report\u2028a.txt"
    session = _RecordedListingSession(
        _record(f"{root}/{first}".encode()) + _record(f"{root}/{second}".encode())
    )
    session.payloads = {f"{root}/{first}": b"first", f"{root}/{second}": b"second"}
    # Probe the destination volume. Windows supports case-sensitive directories, too.
    (tmp_path / first).write_bytes(b"previous export")
    aliases = (tmp_path / second).exists()

    async def export() -> list[Path]:
        if example == "tax":
            return await _copy_output_dir(session=session, destination_root=tmp_path)
        return await copy_site_output_dir(session=session, output_dir=tmp_path)

    if aliases:
        with pytest.raises(ValueError, match="same file"):
            await export()
    else:
        assert await export() == [tmp_path / first, tmp_path / second]
        assert (tmp_path / second).read_bytes() == b"second"
    assert (tmp_path / first).read_bytes() == b"first"


@requires_posix_shell
@pytest.mark.asyncio
async def test_export_cannot_overwrite_a_previous_copy_through_a_directory_link(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    source = workspace / "output"
    for name in ("first", "second"):
        (source / name).mkdir(parents=True)
        (source / name / "result.txt").write_text(name, encoding="utf-8")
    output = tmp_path / "host"
    (output / "first").mkdir(parents=True)
    (output / "second").symlink_to("first", target_is_directory=True)

    with pytest.raises(ValueError, match="same file"):
        await _copy_output_dir(session=_ListingSession(workspace), destination_root=output)
    # Directories are visited in reverse listing order.
    assert (output / "first/result.txt").read_text(encoding="utf-8") == "second"


@pytest.mark.asyncio
async def test_review_artifact_cannot_replace_an_exported_site_file(tmp_path: Path) -> None:
    from examples.sandbox.tutorials.vision_website_clone.main import (
        copy_review_artifacts,
        copy_site_output_dir,
    )

    site_file = "/workspace/output/site/visual-notes.md"
    session = _RecordedListingSession(_record(site_file.encode()))
    session.payloads = {site_file: b"site", "/workspace/output/visual-notes.md": b"review"}
    written: set[tuple[int, int]] = set()
    await copy_site_output_dir(session=session, output_dir=tmp_path, written=written)

    with pytest.raises(ValueError, match="same file"):
        await copy_review_artifacts(
            session=session,
            output_dir=tmp_path,
            written=written,
            remote_artifacts=(Path("output/visual-notes.md"),),
        )
    assert (tmp_path / "visual-notes.md").read_bytes() == b"site"


@pytest.mark.asyncio
@pytest.mark.parametrize("suffix", ["::$DATA", ":stream", ".", " "])
async def test_host_export_preserves_literal_names_or_refuses_windows_aliases(
    tmp_path: Path, suffix: str
) -> None:
    original = tmp_path / "report\u2028"
    original.write_bytes(b"original")
    name = original.name + suffix
    session = _RecordedListingSession(_record(f"/workspace/output/{name}".encode()))
    if os.name == "nt":
        with pytest.raises(ValueError, match="export"):
            await _copy_output_dir(session=session, destination_root=tmp_path)
    else:
        copied = await _copy_output_dir(session=session, destination_root=tmp_path)
        assert copied == [tmp_path / name]
        assert copied[0].read_bytes() == b"payload"
    assert original.read_bytes() == b"original"


@pytest.mark.asyncio
async def test_export_uses_posix_child_path_on_every_host(tmp_path: Path) -> None:
    session = _RecordedListingSession(_record("/workspace/output/文書.txt".encode()))

    copied = await _copy_output_dir(session=session, destination_root=tmp_path)

    assert copied == [tmp_path / "文書.txt"]
    assert copied[0].read_bytes() == b"payload"
    assert session.transport_calls[0][-1] == "/workspace/output"
    assert session.transport_calls[1] == ["cat", "--", "/workspace/output/文書.txt"]


@pytest.mark.asyncio
async def test_export_rejects_nonchild_record_before_overwriting_sibling(tmp_path: Path) -> None:
    destination = tmp_path / "export"
    destination.mkdir()
    sibling = destination / "ordinary"
    sibling.write_bytes(b"old sibling")
    outside = tmp_path / "outside"
    outside.write_bytes(b"outside sentinel")
    session = _RecordedListingSession(_record(b"/workspace/output/ordinary") + _record(b"/outside"))

    with pytest.raises(ValueError, match="not a direct child"):
        await _copy_output_dir(session=session, destination_root=destination)

    assert len(session.transport_calls) == 1
    assert sibling.read_bytes() == b"old sibling"
    assert outside.read_bytes() == b"outside sentinel"


@pytest.mark.asyncio
async def test_raw_name_cannot_reach_docker_transport_on_any_host() -> None:
    session = _RecordedListingSession(_record(b"/workspace/raw-\xff"))
    [entry] = await session.ls("/workspace")
    assert entry.path.encode("utf-8", errors="surrogateescape") == b"/workspace/raw-\xff"

    with pytest.raises(ValueError, match="non-UTF-8"):
        await session.exec("cat", "--", entry.path, shell=False)
    assert len(session.transport_calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "name", [b"a\\b", b"head\n\\..\\..\\victim", b"C:\\dir", b"\\\\host\\share"]
)
async def test_listing_never_reinterprets_a_backslash_as_a_separator(name: bytes) -> None:
    output = _record(b"/workspace/output/ordinary") + _record(b"/workspace/output/" + name)
    session = _RecordedListingSession(output)
    if os.name == "nt":
        with pytest.raises(ValueError, match="backslash"):
            await session._clear_workspace_dir_on_resume_pruned(
                current_dir=Path("/workspace/output"),
                skip_rel_paths={Path("victim"), Path("output/keep")},
            )
        assert len(session.transport_calls) == 1
    else:
        entries = await session.ls("/workspace/output")
        assert {Path(entry.path).name for entry in entries} == {"ordinary", name.decode()}


@pytest.mark.asyncio
@pytest.mark.parametrize("name", [b"D:other.txt", b"d:", b"C:..", b"D:\nchild"])
async def test_listing_never_reinterprets_a_name_as_a_drive(name: bytes, tmp_path: Path) -> None:
    output = _record(b"/workspace/output/ordinary") + _record(b"/workspace/output/" + name)
    session = _RecordedListingSession(output)
    if os.name == "nt":
        with pytest.raises(ValueError, match="drive"):
            await session._copy_workspace_tree_pruned(
                src_dir=Path("/workspace/output"),
                dst_dir=Path("/stage"),
                rel_dir=Path("output"),
                skip_rel_paths={Path("output/keep")},
            )
        assert [cmd[0] for cmd in session.transport_calls] == ["sh"]
    else:
        copied = await _copy_output_dir(session=session, destination_root=tmp_path)
        assert set(copied) == {tmp_path / "ordinary", tmp_path / name.decode()}
        assert all(path.read_bytes() == b"payload" for path in copied)


@pytest.mark.asyncio
async def test_listing_checks_drive_components_without_rejecting_timestamps() -> None:
    base = "/workspace/output/d:folder"
    entry = f"{base}/data"
    session = _RecordedListingSession(_record(entry.encode()))
    if os.name == "nt":
        with pytest.raises(ValueError, match="drive"):
            await session.ls(base)
    else:
        assert [item.path for item in await session.ls(base)] == [entry]

    timestamp = "/workspace/output/report-14:30"
    session = _RecordedListingSession(_record(timestamp.encode()))
    assert [item.path for item in await session.ls("/workspace/output")] == [timestamp]


@requires_posix_shell
@pytest.mark.asyncio
@pytest.mark.usefixtures("requires_raw_filenames")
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
    session = _ListingSession(workspace)

    with pytest.raises(ValueError, match="Docker exec cannot address non-UTF-8 filenames"):
        await _copy_output_dir(session=session, destination_root=destination)

    assert sibling.read_bytes() == b"new sibling"
    assert untouched.read_bytes() == b"keep me"
    assert replacement.read_bytes() == b"existing replacement filename"
    with open(raw_path, "rb") as stream:
        assert stream.read() == b"raw payload"


@requires_posix_shell
@pytest.mark.asyncio
async def test_prune_excludes_exact_hidden_and_raw_byte_names_without_alias(
    tmp_path: Path, supports_raw_filenames: bool
) -> None:
    source = tmp_path / "source"
    nested = source / "nested"
    nested.mkdir(parents=True)
    (nested / ".keep\nname").write_bytes(b"keep")
    (nested / ".skip\nname").write_bytes(b"secret")
    if supports_raw_filenames:
        raw = os.fsencode(nested) + b"/raw-\xff"
        with open(raw, "wb") as stream:
            stream.write(b"raw secret")
    replacement = nested / "raw-\ufffd"
    replacement.write_bytes(b"literal replacement name")
    destination = tmp_path / "copy"
    destination.mkdir()
    session = _ListingSession(tmp_path)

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


@requires_posix_shell
@pytest.mark.asyncio
@pytest.mark.parametrize("tools_kind", ["gnu", "busybox"])
async def test_listing_batches_metadata_without_using_display_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, tools_kind: str, supports_raw_filenames: bool
) -> None:
    # BusyBox sh can bypass PATH and call its own ls applet directly. Use a
    # shell that invokes the counting wrapper for both versions of ls.
    shell = shutil.which("dash") or shutil.which("bash")
    ls = shutil.which("busybox" if tools_kind == "busybox" else "ls")
    if not shell or not ls:
        pytest.skip(f"{tools_kind} tool inventory is unavailable")
    tools = tmp_path / "tools"
    tools.mkdir()
    (tools / "sh").symlink_to(shell)
    real = tools / "real"
    real.mkdir()
    (real / "ls").symlink_to(ls)
    log = tmp_path / "invocations"
    wrapper = tools / "ls"
    wrapper.write_text(
        '#!/bin/sh\nprintf "call\\n" >> "$LOG"\nexec "$REAL_LS" "$@"\n',
        encoding="utf-8",
    )
    wrapper.chmod(0o755)
    monkeypatch.setenv("LOG", str(log))
    monkeypatch.setenv("REAL_LS", str(real / "ls"))
    monkeypatch.setenv("PATH", str(tools))

    source = tmp_path / "long directory"
    source.mkdir()
    names = [f"file-{n:04d}" for n in range(300)]
    names += ["a\nb", "a\tb", "a?b", ".hidden", "..secret", "-l", "文書"]
    if supports_raw_filenames:
        names.append(os.fsdecode(b"\xff"))
    for number, name in enumerate(names):
        (source / name).write_bytes(b"x" * number)
    link = source / "a\rlink"
    link.symlink_to("missing\n-rw-r--r-- 1 x x 99 Jan 1 00:00 extra")

    entries = await _ListingSession(tmp_path).ls(source)

    assert [(entry.path, entry.size) for entry in entries] == sorted(
        [(str(p), p.lstat().st_size) for p in source.iterdir()],
        key=lambda pair: os.fsencode(pair[0]),
    )
    assert next(e for e in entries if e.path == str(link)).kind == EntryKind.SYMLINK
    assert len(log.read_text().splitlines()) <= 10
