from __future__ import annotations

import asyncio
import io
import os
import sys
import threading
from collections.abc import Callable
from pathlib import Path
from typing import TYPE_CHECKING

import pytest

from agents.editor import ApplyPatchOperation
from agents.run_config import SandboxRunConfig
from agents.sandbox.apply_patch import WorkspaceEditor
from agents.sandbox.capabilities import Capability
from agents.sandbox.errors import (
    ApplyPatchDiffError,
    ApplyPatchFileNotFoundError,
    ExecNonZeroError,
    InvalidManifestPathError,
    WorkspaceArchiveReadError,
    WorkspaceArchiveWriteError,
)
from agents.sandbox.manifest import Manifest, SandboxPathGrant
from agents.sandbox.runtime_session_manager import SandboxRuntimeSessionManager
from agents.sandbox.sandbox_agent import SandboxAgent
from agents.sandbox.session.sandbox_session import SandboxSession
from agents.sandbox.snapshot import NoopSnapshot

if TYPE_CHECKING or sys.platform != "win32":
    from agents.sandbox.sandboxes._unix_local_file_ops import _FileOps
    from agents.sandbox.sandboxes.unix_local import (
        UnixLocalSandboxSession,
        UnixLocalSandboxSessionState,
    )

pytestmark = [pytest.mark.asyncio, pytest.mark.skipif(sys.platform == "win32", reason="Unix only")]


def _session(root: Path, *, grants: tuple[SandboxPathGrant, ...] = ()) -> UnixLocalSandboxSession:
    return UnixLocalSandboxSession(
        state=UnixLocalSandboxSessionState(
            manifest=Manifest(root=str(root), extra_path_grants=grants),
            snapshot=NoopSnapshot(id="file-io"),
        )
    )


@pytest.mark.parametrize("replace_source", [False, True])
async def test_apply_patch_preserves_diverged_alias_source(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace_source: bool
) -> None:
    source = tmp_path / "source.txt"
    destination = tmp_path / "destination.txt"
    source.write_bytes(b"original\n")
    destination.hardlink_to(source)
    session = _session(tmp_path)
    committed = asyncio.Event()
    resume = asyncio.Event()
    move = session.mv

    async def pause_after_commit(*args, **kwargs):
        await move(*args, **kwargs)
        committed.set()
        await resume.wait()

    monkeypatch.setattr(session, "mv", pause_after_commit)
    operation = asyncio.create_task(
        session.apply_patch(
            ApplyPatchOperation(
                type="update_file",
                path="source.txt",
                move_to="destination.txt",
                diff="@@\n-original\n+updated\n",
            )
        )
    )
    try:
        await asyncio.wait_for(committed.wait(), timeout=5)
        assert destination.read_bytes() == b"updated\n"
        if replace_source:
            source.unlink()
            source.write_bytes(b"other writer\n")
        resume.set()
        with pytest.raises(ApplyPatchDiffError, match="source was left untouched"):
            await operation
        assert source.read_bytes() == (b"other writer\n" if replace_source else b"original\n")
        assert destination.read_bytes() == b"updated\n"
        assert sorted(path.name for path in tmp_path.iterdir()) == [
            "destination.txt",
            "source.txt",
        ]
    finally:
        operation.cancel()
        await asyncio.gather(operation, return_exceptions=True)


async def _operate(session: UnixLocalSandboxSession, operation: str, path: Path) -> object:
    if operation == "read":
        with await session.read(path) as stream:
            return stream.read()
    if operation == "write":
        await session.write(path, io.BytesIO(b"new"))
    elif operation == "mkdir":
        await session.mkdir(path, parents=True)
    elif operation == "ls":
        return await session.ls(path)
    elif operation == "patch":
        return await WorkspaceEditor(session).apply_operation(
            ApplyPatchOperation(type="create_file", path=str(path), diff="+new\n")
        )
    elif operation in {"rm", "rmtree"}:
        await session.rm(path, recursive=operation == "rmtree")
    elif operation == "mv":
        await session.mv(path, path.with_name("moved"))
    elif operation == "same_file":
        return await session.same_file(path, path, follow_symlinks=False)
    return None


@pytest.mark.parametrize(
    "operation", ["read", "write", "mkdir", "ls", "rm", "rmtree", "patch", "mv", "same_file"]
)
async def test_parent_swap_after_validation_cannot_access_outside(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    workspace = tmp_path / "workspace"
    outside = tmp_path / "outside"
    parent = workspace / "parent"
    parent.mkdir(parents=True)
    outside.mkdir()
    directory = operation in {"mkdir", "ls", "rmtree"}
    for root in (parent, outside):
        if directory:
            (root / "target").mkdir()
            (root / "target" / "sentinel").write_bytes(b"original content")
        else:
            (root / "target").write_bytes(b"original content")
    session = _session(workspace)
    boundary = (
        "_normalize_entry_path"
        if operation in {"rm", "rmtree", "mv", "same_file"}
        else "normalize_path"
    )
    normalize = getattr(session, boundary)
    swapped = False

    def swap(path: Path | str, *, for_write: bool = False) -> Path:
        nonlocal swapped
        result = normalize(path, for_write=for_write)
        if not swapped and (operation != "patch" or (for_write and result.name == "target")):
            swapped = True
            parent.rename(workspace / "original")
            parent.symlink_to(outside, target_is_directory=True)
        return result

    # Suspend at the check/use boundary without replacing the actual OS file operations.
    monkeypatch.setattr(session, boundary, swap)

    # The exclusive create authorizes through the descriptor-relative file ops rather than
    # session.normalize_path, so the patch case injects at that boundary instead.
    authorize = session._files.authorize

    def swap_authorize(path: Path, *, for_write: bool = False) -> Path:
        nonlocal swapped
        result = authorize(path, for_write=for_write)
        if not swapped and for_write and result.name == "target":
            swapped = True
            parent.rename(workspace / "original")
            parent.symlink_to(outside, target_is_directory=True)
        return result

    if operation == "patch":
        monkeypatch.setattr(session._files, "authorize", swap_authorize)
    with pytest.raises(
        (
            OSError,
            ExecNonZeroError,
            WorkspaceArchiveReadError,
            WorkspaceArchiveWriteError,
            InvalidManifestPathError,
        )
    ):
        await _operate(session, operation, Path("parent/target"))
    assert swapped
    sentinel = outside / "target" / "sentinel" if directory else outside / "target"
    assert sentinel.read_bytes() == b"original content"


@pytest.mark.parametrize(
    "operation", ["read", "write", "mkdir", "ls", "rm", "rmtree", "mv", "same_file"]
)
async def test_leaf_swap_does_not_follow_new_symlink(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    target = workspace / "target"
    directory = operation in {"mkdir", "ls", "rmtree"}
    for path in (target, outside):
        if directory:
            path.mkdir()
            (path / "sentinel").write_bytes(b"original content")
        else:
            path.write_bytes(b"original content")
    session = _session(workspace)
    boundary = (
        "_normalize_entry_path"
        if operation in {"rm", "rmtree", "mv", "same_file"}
        else "normalize_path"
    )
    normalize = getattr(session, boundary)
    swapped = False

    def swap(path: Path | str, *, for_write: bool = False) -> Path:
        nonlocal swapped
        result = normalize(path, for_write=for_write)
        if not swapped:
            swapped = True
            target.rename(workspace / "original")
            target.symlink_to(outside, target_is_directory=directory)
        return result

    monkeypatch.setattr(session, boundary, swap)
    if operation in {"rm", "rmtree", "mv", "same_file"}:
        # These act on the entry itself, so a swapped-in symlink is removed, moved or
        # compared as a link, never followed.
        await _operate(session, operation, Path("target"))
    else:
        with pytest.raises(
            (OSError, ExecNonZeroError, WorkspaceArchiveReadError, WorkspaceArchiveWriteError)
        ):
            await _operate(session, operation, Path("target"))
    sentinel = outside / "sentinel" if directory else outside
    assert sentinel.read_bytes() == b"original content"


async def test_safe_symlinks_grants_and_listing_paths_remain_supported(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    allowed = tmp_path / "allowed"
    allowed.mkdir()
    readonly = tmp_path / "readonly"
    readonly.mkdir()
    (readonly / "file").write_bytes(b"read only")
    alias = tmp_path / "alias"
    alias.symlink_to(workspace, target_is_directory=True)
    session = _session(
        alias,
        grants=(
            SandboxPathGrant(path=str(allowed)),
            SandboxPathGrant(path=str(readonly), read_only=True),
        ),
    )
    (workspace / "internal").symlink_to(workspace / "real", target_is_directory=True)
    (workspace / "external").symlink_to(allowed, target_is_directory=True)
    stream = io.BytesIO(b"bytes\x00\xff")
    await session.write(Path("internal/nested/file"), stream)
    assert not stream.closed
    assert (workspace / "real/nested/file").read_bytes() == b"bytes\x00\xff"
    await session.write(Path("external/file"), io.BytesIO(b"allowed"))
    with await session.read(Path("external/file")) as handle:
        assert handle.read() == b"allowed"
    with await session.read(readonly / "file") as handle:
        assert handle.read() == b"read only"
    with pytest.raises(WorkspaceArchiveWriteError):
        await session.write(readonly / "file", io.BytesIO(b"denied"))
    listed = await session.ls(Path("internal/nested"))
    assert [entry.path for entry in listed] == [str(workspace / "real/nested/file")]
    await session.rm(Path("internal"), recursive=True)
    assert not (workspace / "internal").is_symlink()
    assert (workspace / "real/nested/file").read_bytes() == b"bytes\x00\xff"
    assert (allowed / "file").read_bytes() == b"allowed"


@pytest.mark.parametrize("target_kind", ["file", "dangling"])
async def test_rm_unlinks_only_the_named_entry(tmp_path: Path, target_kind: str) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "target"
    if target_kind != "dangling":
        target.write_bytes(b"keep")
    link = workspace / "link"
    link.symlink_to(target)

    await _session(workspace).rm("link")

    assert not link.is_symlink()
    if target_kind != "dangling":
        assert target.read_bytes() == b"keep"


async def test_rm_preserves_literal_backslashes_in_unix_names(tmp_path: Path) -> None:
    (tmp_path / "dir").mkdir()
    target = tmp_path / "dir" / "file"
    target.write_bytes(b"keep")
    link = tmp_path / r"dir\file"
    link.symlink_to(target)

    await _session(tmp_path).rm(link.name)

    assert not link.is_symlink()
    assert target.read_bytes() == b"keep"


async def test_rm_rejects_unauthorized_targets_and_entries(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    readonly = tmp_path / "readonly"
    readonly.mkdir()
    outside = tmp_path / "outside"
    outside.write_bytes(b"keep")
    inside = workspace / "inside"
    inside.write_bytes(b"keep")
    protected = readonly / "protected"
    protected.write_bytes(b"keep")
    (workspace / "ungranted").symlink_to(outside)
    (workspace / "read-only-target").symlink_to(protected)
    (readonly / "read-only-entry").symlink_to(inside)
    session = _session(workspace, grants=(SandboxPathGrant(path=str(readonly), read_only=True),))

    with pytest.raises(InvalidManifestPathError):
        await session.rm("ungranted")
    with pytest.raises(WorkspaceArchiveWriteError):
        await session.rm("read-only-target")
    with pytest.raises(WorkspaceArchiveWriteError):
        await session.rm(readonly / "read-only-entry")

    for link in (
        workspace / "ungranted",
        workspace / "read-only-target",
        readonly / "read-only-entry",
    ):
        assert link.is_symlink()
        assert link.read_bytes() == b"keep"


async def test_rm_does_not_extend_link_removal_to_external_entries(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    target = workspace / "target"
    target.write_bytes(b"keep")
    link = shared / "link"
    link.symlink_to(target)
    session = _session(workspace, grants=(SandboxPathGrant(path=str(shared)),))

    with pytest.raises(InvalidManifestPathError):
        await session.rm(link)
    assert link.is_symlink()
    assert target.read_bytes() == b"keep"


@pytest.mark.skipif(
    sys.version_info < (3, 13), reason="Older pathlib rejects cycles during resolution."
)
async def test_rm_recognizes_links_that_resolve_to_their_own_name(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    external = shared / "loop"
    external.symlink_to("loop")
    internal = workspace / "loop"
    internal.symlink_to("loop")
    session = _session(workspace, grants=(SandboxPathGrant(path=str(shared)),))

    with pytest.raises(InvalidManifestPathError):
        await session.rm(external)
    assert external.is_symlink()
    with pytest.raises(WorkspaceArchiveWriteError):
        await session.rm(internal, user="example-user")
    assert internal.is_symlink()


@pytest.mark.parametrize("alias", ["parent", "leaf", "read_only"])
async def test_rejected_patch_delete_reports_only_the_requested_path(
    tmp_path: Path, alias: str
) -> None:
    from agents.sandbox import SandboxWorkspaceScope
    from agents.sandbox.capabilities.tools import SandboxApplyPatchTool
    from tests.sandbox.capabilities.test_apply_patch_tool import _execute_custom_tool_call
    from tests.utils.hitl import make_context_wrapper

    workspace = tmp_path / "workspace"
    tasks = workspace / "tasks"
    tasks.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    item = workspace / "readable" if alias == "read_only" else outside / "item"
    item.write_bytes(b"keep")
    grants: tuple[SandboxPathGrant, ...] = ()
    if alias == "read_only":
        grants = (SandboxPathGrant(path=str(outside), read_only=True),)
        (outside / "link").symlink_to(item)
        (tasks / "alias").symlink_to(outside, target_is_directory=True)
        requested = "alias/link"
    elif alias == "parent":
        (tasks / "alias").symlink_to(outside, target_is_directory=True)
        requested = "alias/item"
    else:
        (tasks / "alias").symlink_to(item)
        requested = "alias"
    tool = SandboxApplyPatchTool(
        session=SandboxSession(_session(workspace, grants=grants)),
        workspace_scope=SandboxWorkspaceScope.from_cwd("tasks"),
    )
    result = await _execute_custom_tool_call(
        tool,
        context_wrapper=make_context_wrapper(),
        raw_input=f"*** Begin Patch\n*** Delete File: {requested}\n*** End Patch\n",
    )
    if alias == "read_only":
        assert result.output == f"failed to write archive for path: {requested}"
        assert (outside / "link").is_symlink()
    else:
        assert result.output == f"manifest path must not escape root: {requested}"
    assert item.read_bytes() == b"keep"
    assert (tasks / "alias").is_symlink()


async def test_delete_file_missing_parent_uses_requested_path(tmp_path: Path) -> None:
    with pytest.raises(ApplyPatchFileNotFoundError) as caught:
        await _session(tmp_path).apply_patch(
            ApplyPatchOperation(type="delete_file", path="missing/file")
        )
    assert caught.value.context == {"path": "missing/file"}


async def test_delete_file_non_directory_parent_is_a_read_error(tmp_path: Path) -> None:
    parent = tmp_path / "notes.txt"
    parent.write_bytes(b"keep")
    with pytest.raises(WorkspaceArchiveReadError) as caught:
        await _session(tmp_path).apply_patch(
            ApplyPatchOperation(type="delete_file", path="notes.txt/child")
        )
    assert caught.value.context == {"path": "notes.txt/child"}
    assert caught.value.__context__ is None
    assert parent.read_bytes() == b"keep"


async def test_delete_file_through_parent_alias_only_requires_the_file_grant(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    shared = tmp_path / "shared"
    shared.mkdir()
    (workspace / "alias").symlink_to(shared, target_is_directory=True)
    item = shared / "item"
    item.write_bytes(b"delete")
    sibling = shared / "sibling"
    sibling.write_bytes(b"keep")
    session = SandboxSession(_session(workspace, grants=(SandboxPathGrant(path=str(item)),)))

    await session.apply_patch(ApplyPatchOperation(type="delete_file", path="alias/item"))

    assert not item.exists()
    assert sibling.read_bytes() == b"keep"


async def test_apply_patch_delete_file_unlinks_only_the_named_entry(tmp_path: Path) -> None:
    target = tmp_path / "target.txt"
    target.write_bytes(b"keep")
    link = tmp_path / "link.txt"
    link.symlink_to(target)

    result = await SandboxSession(_session(tmp_path)).apply_patch(
        ApplyPatchOperation(type="delete_file", path="link.txt")
    )

    assert result == "Done!"
    assert not link.is_symlink()
    assert target.read_bytes() == b"keep"


async def test_root_replacement_cannot_reauthorize_an_outside_directory(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"original content")
    session = _session(root)
    root.rename(tmp_path / "original")
    root.symlink_to(outside, target_is_directory=True)
    with pytest.raises(InvalidManifestPathError):
        await session.write(Path("file"), io.BytesIO(b"new"))
    assert (outside / "file").read_bytes() == b"original content"


async def test_open_read_handle_survives_parent_replacement(tmp_path: Path) -> None:
    root = tmp_path / "workspace"
    root.mkdir()
    (root / "file").write_bytes(b"inside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"original content")
    session = _session(root)
    with await session.read(Path("file")) as handle:
        root.rename(tmp_path / "original")
        root.symlink_to(outside, target_is_directory=True)
        assert handle.read() == b"inside"


async def test_copy_failure_closes_output_without_closing_input(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    session = _session(tmp_path)
    opened: list[int] = []
    real_open = os.open

    def record_open(
        path: str | os.PathLike[str], flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        opened.append(fd)
        return fd

    class BrokenInput(io.BytesIO):
        def read(self, size: int | None = -1) -> bytes:
            raise RuntimeError("broken input")

    monkeypatch.setattr(os, "open", record_open)
    data = BrokenInput(b"data")
    with pytest.raises(RuntimeError, match="broken input"):
        await session.write(Path("file"), data)
    assert not data.closed
    for fd in set(opened):
        with pytest.raises(OSError):
            os.fstat(fd)


@pytest.mark.parametrize("operation", ["read", "write"])
async def test_open_parent_stays_pinned_when_its_name_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, operation: str
) -> None:
    workspace = tmp_path / "workspace"
    parent = workspace / "parent"
    parent.mkdir(parents=True)
    (parent / "file").write_bytes(b"inside")
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"original content")
    session = _session(workspace)
    real_open = os.open
    swapped = False

    def swap_after_open(
        path: str | os.PathLike[str], flags: int, mode: int = 0o777, *, dir_fd: int | None = None
    ) -> int:
        nonlocal swapped
        fd = real_open(path, flags, mode, dir_fd=dir_fd)
        if path == "parent" and dir_fd is not None:
            parent.rename(workspace / "original")
            parent.symlink_to(outside, target_is_directory=True)
            swapped = True
        return fd

    monkeypatch.setattr(os, "open", swap_after_open)
    result = await _operate(session, operation, Path("parent/file"))
    assert swapped
    assert (outside / "file").read_bytes() == b"original content"
    if operation == "read":
        assert result == b"inside"
    else:
        assert (workspace / "original/file").read_bytes() == b"new"


async def test_search_only_parent_does_not_require_directory_listing_permission(
    tmp_path: Path,
) -> None:
    parent = tmp_path / "parent"
    parent.mkdir()
    (parent / "file").write_bytes(b"inside")
    session = _session(tmp_path)
    parent.chmod(0o111)
    try:
        with await session.read(Path("parent/file")) as handle:
            assert handle.read() == b"inside"
        await session.write(Path("parent/file"), io.BytesIO(b"new"))
        await session.mkdir(Path("parent"))
    finally:
        parent.chmod(0o700)
    assert (parent / "file").read_bytes() == b"new"


async def test_replacing_grant_alias_does_not_expand_authority(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    granted = tmp_path / "granted"
    granted.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "file").write_bytes(b"original content")
    alias = tmp_path / "alias"
    alias.symlink_to(granted, target_is_directory=True)
    session = _session(workspace, grants=(SandboxPathGrant(path=str(alias)),))
    alias.unlink()
    alias.symlink_to(outside, target_is_directory=True)
    with pytest.raises(InvalidManifestPathError):
        await session.write(alias / "file", io.BytesIO(b"new"))
    assert (outside / "file").read_bytes() == b"original content"


async def test_mkdir_existing_directory_does_not_require_search_permission(tmp_path: Path) -> None:
    target = tmp_path / "locked"
    target.mkdir()
    session = _session(tmp_path)
    target.chmod(0)
    try:
        await session.mkdir(Path("locked"))
    finally:
        target.chmod(0o700)
    assert target.is_dir()


async def test_injected_session_uses_current_grants_without_rebinding_aliases(
    tmp_path: Path,
) -> None:
    class ConfigureGrants(Capability):
        type: str = "configure_grants"
        grants: tuple[SandboxPathGrant, ...]

        def process_manifest(self, manifest: Manifest) -> Manifest:
            return manifest.model_copy(update={"extra_path_grants": self.grants})

    workspace = tmp_path / "workspace"
    granted = tmp_path / "granted"
    added = tmp_path / "added"
    outside = tmp_path / "outside"
    for directory in (workspace, granted, added, outside):
        directory.mkdir()
    (outside / "file").write_bytes(b"original content")
    alias = tmp_path / "alias"
    alias.symlink_to(granted, target_is_directory=True)
    session = _session(workspace, grants=(SandboxPathGrant(path=str(alias), read_only=True),))
    agent = SandboxAgent(name="File grant lifecycle")
    manager = SandboxRuntimeSessionManager(
        starting_agent=agent, sandbox_config=SandboxRunConfig(session=session), run_state=None
    )

    async def configure(*grants: SandboxPathGrant) -> None:
        # Exercise the owner of capability updates without starting native process confinement.
        resources = await manager._create_resources(
            agent=agent, capabilities=[ConfigureGrants(grants=grants)], is_resumed_state=False
        )
        assert resources.session is session

    await configure(SandboxPathGrant(path=str(alias)), SandboxPathGrant(path=str(added)))
    await session.write(alias / "file", io.BytesIO(b"upgraded"))
    await session.mkdir(added / "directory")
    await session.write(added / "directory/file", io.BytesIO(b"added"))
    with await session.read(added / "directory/file") as stream:
        assert stream.read() == b"added"
    assert (granted / "file").read_bytes() == b"upgraded"
    await session.rm(added / "directory", recursive=True)

    alias.unlink()
    alias.symlink_to(outside, target_is_directory=True)
    await configure(
        SandboxPathGrant(path=str(alias)), SandboxPathGrant(path=str(added), read_only=True)
    )
    with pytest.raises(InvalidManifestPathError):
        await session.write(alias / "file", io.BytesIO(b"new"))
    with pytest.raises(WorkspaceArchiveWriteError):
        await session.write(added / "file", io.BytesIO(b"new"))
    assert (outside / "file").read_bytes() == b"original content"

    await configure()
    with pytest.raises(InvalidManifestPathError):
        await session.ls(added)


async def test_recursive_removal_of_link_preserves_replacement_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from agents.sandbox.sandboxes import unix_local

    target = tmp_path / "target"
    target.mkdir()
    (target / "original").write_bytes(b"keep")
    link = tmp_path / "link"
    link.symlink_to(target, target_is_directory=True)
    sentinel = link / "sentinel"
    dispatch = unix_local.run_blocking_workspace_io

    # Replace the confirmed link just before the worker runs the selected operation.
    async def replace_at_dispatch(operation: Callable[[], None]) -> None:
        link.unlink()
        link.mkdir()
        sentinel.write_bytes(b"replacement")
        await dispatch(operation)

    monkeypatch.setattr(unix_local, "run_blocking_workspace_io", replace_at_dispatch)
    with pytest.raises(WorkspaceArchiveWriteError):
        await _session(tmp_path).rm("link", recursive=True)

    assert sentinel.read_bytes() == b"replacement"
    assert (target / "original").read_bytes() == b"keep"


async def test_recursive_removal_keeps_worker_owned_until_cancelled_io_finishes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = tmp_path / "workspace"
    child = root / "child"
    child.mkdir(parents=True)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "sentinel").write_bytes(b"original content")
    (child / "external").symlink_to(outside, target_is_directory=True)
    session = _session(root)
    started = threading.Event()
    release = threading.Event()
    real_scandir = os.scandir
    opened: list[int] = []

    def paused_scandir(path: int):
        opened.append(path)
        started.set()
        if not release.wait(timeout=5):
            raise RuntimeError("worker was not released")
        return real_scandir(path)

    monkeypatch.setattr(os, "scandir", paused_scandir)
    task = asyncio.create_task(session.rm(Path("child"), recursive=True))
    try:
        assert await asyncio.to_thread(started.wait, 5)
        task.cancel()
        await asyncio.sleep(0)
        assert not task.done()
    finally:
        release.set()
        with pytest.raises(asyncio.CancelledError):
            await task
    assert not child.exists()
    assert (outside / "sentinel").read_bytes() == b"original content"
    for fd in opened:
        with pytest.raises(OSError):
            os.fstat(fd)


async def test_rename_replaces_the_destination_entry(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "a.txt").write_bytes(b"from a")
    (workspace / "b.txt").write_bytes(b"from b")
    session = _session(workspace)

    await session.mv(Path("a.txt"), Path("b.txt"))

    assert sorted(entry.name for entry in workspace.iterdir()) == ["b.txt"]
    assert (workspace / "b.txt").read_bytes() == b"from a"


async def test_rename_onto_a_directory_fails_and_keeps_the_source(tmp_path: Path) -> None:
    # `mv` would put the source inside the directory and exit 0; a caller that then removes
    # the source would delete the file. `os.rename` refuses instead.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "notes.txt").write_bytes(b"kept")
    (workspace / "docs").mkdir()
    session = _session(workspace)

    with pytest.raises(ExecNonZeroError):
        await session.mv(Path("notes.txt"), Path("docs"))

    assert (workspace / "notes.txt").read_bytes() == b"kept"
    assert list((workspace / "docs").iterdir()) == []


async def test_rename_moves_a_symlink_entry_rather_than_its_target(tmp_path: Path) -> None:
    # Below the session, the operation is on the entry named, so a link moves as a link.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "target.txt"
    target.write_bytes(b"target")
    link = workspace / "link.txt"
    link.symlink_to(target)

    _FileOps().rename(link, workspace / "moved.txt")

    assert target.read_bytes() == b"target"
    assert (workspace / "moved.txt").is_symlink()
    assert not link.exists()


async def test_same_file_answers_by_entry_identity(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    one = workspace / "one.txt"
    one.write_bytes(b"one")
    (workspace / "two.txt").write_bytes(b"two")
    (workspace / "hard.txt").hardlink_to(one)
    session = _session(workspace)

    assert await session.same_file(Path("one.txt"), Path("one.txt")) is True
    assert await session.same_file(Path("one.txt"), Path("hard.txt")) is True
    assert await session.same_file(Path("one.txt"), Path("two.txt")) is False
    assert await session.same_file(Path("one.txt"), Path("missing.txt")) is False


async def test_same_file_distinguishes_a_link_from_its_target_when_asked(
    tmp_path: Path,
) -> None:
    # The session resolves a leaf symlink before the check, so this is the module's answer.
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "target.txt"
    target.write_bytes(b"target")
    link = workspace / "link.txt"
    link.symlink_to(target)

    files = _FileOps()
    assert files.same_file(link, target) is True
    assert files.same_file(link, target, follow_symlinks=False) is False


@pytest.mark.parametrize("user", [None, "example-user"])
async def test_public_entry_operations_preserve_leaf_symlinks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user: str | None
) -> None:
    from agents.sandbox.sandboxes import unix_local
    from agents.sandbox.session.sandbox_session import SandboxSession
    from tests.sandbox.test_unix_local_user_file_io import _worker

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    target = workspace / "target"
    target.write_bytes(b"untouched")
    link = workspace / "link"
    link.symlink_to("target")
    parent_alias = workspace / "alias"
    parent_alias.symlink_to(".", target_is_directory=True)
    session = SandboxSession(_session(workspace))
    if user is not None:
        monkeypatch.setattr(unix_local.shutil, "which", lambda command: "/usr/bin/sudo")
        monkeypatch.setattr(unix_local.subprocess, "run", _worker)

    assert await session.same_file("link", "target", user=user)
    assert not await session.same_file("link", "target", follow_symlinks=False, user=user)
    assert not await session.same_file("link", "link", follow_symlinks=False, user=user)
    await session.mv("alias/link", "moved", user=user)
    assert not link.is_symlink()
    assert (workspace / "moved").is_symlink()
    assert target.read_bytes() == b"untouched"
    (workspace / "replacement").write_bytes(b"replacement")
    await session.mv("replacement", "moved", user=user)
    assert not (workspace / "moved").is_symlink()
    assert (workspace / "moved").read_bytes() == b"replacement"
    assert target.read_bytes() == b"untouched"


@pytest.mark.parametrize("mode", [0o755, 0o600])
async def test_apply_patch_preserves_existing_move_destination(tmp_path: Path, mode: int) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "source"
    source.write_text("before\n")
    destination = workspace / "destination"
    destination.write_text("old destination\n")
    destination.chmod(mode)
    before = destination.stat()

    await _session(workspace).apply_patch(
        ApplyPatchOperation(
            type="update_file", path="source", move_to="destination", diff="@@\n-before\n+after\n"
        )
    )

    assert destination.read_text() == "after\n"
    assert destination.stat().st_ino == before.st_ino
    assert destination.stat().st_mode == before.st_mode
    assert not source.exists()


async def test_apply_patch_can_write_existing_destination_in_protected_directory(
    tmp_path: Path,
) -> None:
    if os.geteuid() == 0:
        pytest.skip("root bypasses directory permissions")
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "source"
    source.write_text("before\n")
    protected = workspace / "protected"
    protected.mkdir()
    destination = protected / "destination"
    destination.write_text("old\n")
    protected.chmod(0o555)
    try:
        await _session(workspace).apply_patch(
            ApplyPatchOperation(
                type="update_file",
                path="source",
                move_to="protected/destination",
                diff="@@\n-before\n+after\n",
            )
        )
        assert destination.read_text() == "after\n"
        assert not source.exists()
    finally:
        protected.chmod(0o755)


async def test_apply_patch_move_under_aliased_workspace_root(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    alias = tmp_path / "alias"
    alias.symlink_to(workspace, target_is_directory=True)
    source = workspace / "source"
    source.write_text("before\n")
    session = _session(alias)

    await session.apply_patch(
        ApplyPatchOperation(
            type="update_file", path="source", move_to="destination", diff="@@\n-before\n+after\n"
        )
    )

    destination = workspace / "destination"
    assert destination.read_text() == "after\n"
    assert not source.exists()
    assert await session.same_file(destination.resolve(), "destination", follow_symlinks=False)
    await session.mv(destination.resolve(), "renamed")
    assert (workspace / "renamed").read_text() == "after\n"


async def test_apply_patch_case_alias_on_real_filesystem(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    source = workspace / "notes.txt"
    source.write_text("before\n")
    if not (workspace / "Notes.txt").exists():
        pytest.skip("volume is case-sensitive")
    await _session(workspace).apply_patch(
        ApplyPatchOperation(
            type="update_file", path="notes.txt", move_to="Notes.txt", diff="@@\n-before\n+after\n"
        )
    )
    assert [entry.name for entry in workspace.iterdir()] == ["Notes.txt"]
    assert (workspace / "Notes.txt").read_text() == "after\n"


async def test_entry_operations_honor_exact_file_grants(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    outside = tmp_path / "outside"
    outside.mkdir()
    source = outside / "source"
    destination = outside / "destination"
    source.write_bytes(b"granted")
    readonly = outside / "readonly"
    readonly.write_bytes(b"read only")
    session = _session(
        workspace,
        grants=(
            SandboxPathGrant(path=str(source)),
            SandboxPathGrant(path=str(destination)),
            SandboxPathGrant(path=str(readonly), read_only=True),
        ),
    )
    assert await session.same_file(source, source, follow_symlinks=False)
    with pytest.raises(WorkspaceArchiveWriteError):
        await session.mv(source, readonly)
    with pytest.raises(InvalidManifestPathError):
        await session.mv(source, outside / "ungranted")
    await session.mv(source, destination)
    assert destination.read_bytes() == b"granted"
    assert readonly.read_bytes() == b"read only"
    assert not source.exists()


@pytest.mark.parametrize("user", [None, "example-user"])
async def test_move_rejects_directory_sources_through_parent_aliases(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user: str | None
) -> None:
    from agents.sandbox.sandboxes import unix_local
    from tests.sandbox.test_unix_local_user_file_io import _worker

    workspace = tmp_path / "workspace"
    workspace.mkdir()
    shared = tmp_path / "shared"
    protected = shared / "tree" / "private"
    protected.mkdir(parents=True)
    payload = protected / "file"
    payload.write_bytes(b"protected")
    alias = workspace / "alias"
    alias.symlink_to(shared, target_is_directory=True)
    session = _session(
        workspace,
        grants=(
            SandboxPathGrant(path=str(shared)),
            SandboxPathGrant(path=str(protected), read_only=True),
        ),
    )
    if user is not None:
        monkeypatch.setattr(unix_local.shutil, "which", lambda command: "/usr/bin/sudo")
        monkeypatch.setattr(unix_local.subprocess, "run", _worker)

    with pytest.raises(ExecNonZeroError, match="regular file or symlink"):
        await session.mv(alias / "tree", workspace / "moved", user=user)

    assert payload.read_bytes() == b"protected"
    assert not (workspace / "moved").exists()
