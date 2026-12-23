from __future__ import annotations

import contextlib
import io
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast, runtime_checkable
from uuid import uuid4

from ..apply_diff import ApplyDiffMode, apply_diff
from ..editor import ApplyPatchOperation, ApplyPatchResult
from .errors import (
    ApplyPatchDecodeError,
    ApplyPatchDiffError,
    ApplyPatchFileNotFoundError,
    ApplyPatchPathError,
    InvalidManifestPathError,
    SandboxError,
    WorkspaceArchiveReadError,
    WorkspaceArchiveWriteError,
    WorkspaceReadNotFoundError,
)
from .workspace_paths import (
    SandboxWorkspaceScope,
    _is_absolute_sandbox_path,
    coerce_posix_path,
    posix_path_for_error,
)

if TYPE_CHECKING:
    from .session.base_sandbox_session import BaseSandboxSession
    from .types import User


@runtime_checkable
class PatchFormat(Protocol):
    @staticmethod
    def apply_diff(input: str, diff: str, mode: ApplyDiffMode = "default") -> str: ...


class V4AFormat:
    @staticmethod
    def apply_diff(input: str, diff: str, mode: ApplyDiffMode = "default") -> str:
        return apply_diff(input, diff, mode=mode)


class WorkspaceEditor:
    def __init__(
        self,
        session: BaseSandboxSession,
        *,
        user: str | User | None = None,
        workspace_scope: SandboxWorkspaceScope | None = None,
    ) -> None:
        self._session = session
        self._user = user
        self._workspace_scope = workspace_scope or SandboxWorkspaceScope()

    async def apply_patch(
        self,
        operations: ApplyPatchOperation
        | dict[str, object]
        | list[ApplyPatchOperation | dict[str, object]],
        *,
        patch_format: PatchFormat | Literal["v4a"] = "v4a",
    ) -> str:
        format_impl = _resolve_patch_format(patch_format)
        for operation in _coerce_operations(operations):
            await self.apply_operation(operation, patch_format=format_impl)
        return "Done!"

    async def apply_operation(
        self,
        operation: ApplyPatchOperation,
        *,
        patch_format: PatchFormat | Literal["v4a"] = "v4a",
    ) -> ApplyPatchResult:
        format_impl = _resolve_patch_format(patch_format)
        relative_path, display_path = self._resolve_path(operation.path)

        if operation.type == "delete_file":
            try:
                await self._session._delete_file(
                    relative_path,
                    user=self._user,
                    check_read=self._ensure_exists,
                )
            except (FileNotFoundError, WorkspaceReadNotFoundError):
                error: SandboxError = ApplyPatchFileNotFoundError(
                    path=posix_path_for_error(display_path)
                )
            except InvalidManifestPathError:
                error = InvalidManifestPathError(rel=display_path, reason="escape_root")
            except WorkspaceArchiveReadError as exc:
                error = WorkspaceArchiveReadError(
                    path=posix_path_for_error(display_path), retryable=exc.retryable
                )
            except WorkspaceArchiveWriteError as exc:
                error = WorkspaceArchiveWriteError(
                    path=posix_path_for_error(display_path), retryable=exc.retryable
                )
            else:
                return ApplyPatchResult(output=f"Deleted {display_path}")
            # Raise outside the handler so the resolved host path stays out of the error chain.
            raise error

        destination = self._session.normalize_path(relative_path)
        if operation.diff is None:
            raise ApplyPatchDiffError(
                message=(
                    f"Missing diff for operation type {operation.type} on path {operation.path}"
                ),
                path=operation.path,
            )

        if operation.type == "update_file":
            decode_path = destination
            if self._workspace_scope.cwd is not None:
                decode_path = posix_path_for_error(
                    operation.path if _is_absolute_sandbox_path(operation.path) else display_path
                )
            original_text = await self._read_text(
                destination,
                op_path=operation.path,
                decode_path=decode_path,
            )
            try:
                updated_text = format_impl.apply_diff(original_text, operation.diff, mode="default")
            except ValueError as exc:
                raise ApplyPatchDiffError(
                    message=str(exc),
                    path=operation.path,
                    cause=exc,
                ) from exc
            if operation.move_to is None:
                await self._write_text(destination, updated_text)
                return ApplyPatchResult(output=f"Updated {display_path}")

            moved_relative_path, moved_display_path = self._resolve_path(operation.move_to)
            moved_destination = self._session.normalize_path(moved_relative_path)
            await self._move_updated_text(
                source=destination,
                moved_destination=moved_destination,
                text=updated_text,
            )
            return ApplyPatchResult(
                output=f"Updated {display_path}\nMoved {display_path} to {moved_display_path}"
            )

        if operation.type == "create_file":
            try:
                created_text = format_impl.apply_diff("", operation.diff, mode="create")
            except ValueError as exc:
                raise ApplyPatchDiffError(
                    message=str(exc),
                    path=operation.path,
                    cause=exc,
                ) from exc
            # Hand over the unresolved path. destination has already been through
            # normalize_path(), which resolves leaf symlinks on some backends, so passing
            # it would ask the backend to create the link target instead of the requested
            # name and a dangling link would be reported as a successful create.
            await self._write_new_text(relative_path, created_text, display_path=display_path)
            return ApplyPatchResult(output=f"Created {display_path}")

        raise ApplyPatchDiffError(
            message=f"Unknown operation type: {operation.type}",
            path=operation.path,
        )

    def normalize_operation(self, operation: ApplyPatchOperation) -> ApplyPatchOperation:
        """Return an operation whose paths use the workspace policy's canonical form."""
        normalized_path = self._validate_path(operation.path).as_posix()
        normalized_move_to = (
            self._validate_path(operation.move_to).as_posix()
            if operation.move_to is not None
            else None
        )
        return ApplyPatchOperation(
            type=operation.type,
            path=normalized_path,
            diff=operation.diff,
            ctx_wrapper=operation.ctx_wrapper,
            move_to=normalized_move_to,
            call_id=operation.call_id,
        )

    def _resolve_path(self, path: str | Path) -> tuple[Path, str]:
        relative_path = self._validate_path(path)
        normalized_path = coerce_posix_path(path)
        display_path = self._workspace_scope.display_path(
            original_path=normalized_path,
            workspace_relative_path=relative_path,
        ).as_posix()
        return relative_path, display_path

    def _validate_path(self, path: str | Path) -> Path:
        if isinstance(path, str) and not path.strip():
            raise ApplyPatchPathError(path=path, reason="empty")

        # Keep raw model-provided strings intact until the sandbox path policy
        # normalizes them. Converting through host-native Path first would make
        # backslash handling depend on the SDK host operating system.
        try:
            normalized_path = coerce_posix_path(path)
            scoped_path = self._workspace_scope.anchor(normalized_path)
            return self._session._workspace_path_policy().relative_path(scoped_path)
        except InvalidManifestPathError as exc:
            raise ApplyPatchPathError(
                path=path,
                reason="escape_root",
                cause=exc,
            ) from exc

    async def _ensure_exists(self, destination: Path) -> None:
        handle = await self._session.read(destination, user=self._user)
        handle.close()

    async def _write_new_text(self, destination: Path, text: str, *, display_path: str) -> None:
        # Backends with a native no-clobber primitive can reject occupied names.
        try:
            await self._session._write_new_file(
                destination,
                io.BytesIO(text.encode("utf-8")),
                user=self._user,
            )
        except FileExistsError as exc:
            raise ApplyPatchDiffError(
                message=(
                    f"apply_patch cannot create {display_path} because it already exists. "
                    "Use an update_file operation to change an existing file."
                ),
                path=display_path,
                cause=exc,
            ) from exc

    async def _read_text(self, destination: Path, *, op_path: str, decode_path: Path) -> str:
        try:
            handle = await self._session.read(destination, user=self._user)
        except (FileNotFoundError, WorkspaceReadNotFoundError) as exc:
            raise ApplyPatchFileNotFoundError(path=Path(op_path), cause=exc) from exc

        try:
            payload = handle.read()
        finally:
            handle.close()

        if isinstance(payload, str):
            return payload
        if isinstance(payload, bytes | bytearray):
            try:
                return bytes(payload).decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ApplyPatchDecodeError(path=decode_path, cause=exc) from exc
        raise ApplyPatchDiffError(
            message=f"apply_patch read() returned non-text content: {type(payload).__name__}",
            path=op_path,
        )

    async def _move_updated_text(
        self,
        *,
        source: Path,
        moved_destination: Path,
        text: str,
    ) -> None:
        """Stage filesystem aliases; retain ordinary destination write semantics otherwise.

        An alias needs a staged replacement because writing and then removing the source
        would delete the updated file. Distinct files retain the released write/remove path,
        including an existing destination's metadata and file-level write permissions.
        If the paths stop identifying the same file after an alias replacement, leave both
        paths alone and report the incomplete move. This includes distinct hardlink aliases.
        These operations do not provide a transaction against concurrent workspace writers.
        """
        if source.as_posix() == moved_destination.as_posix():
            # Not a rename, so nothing needs committing elsewhere. Writing in place is what an
            # update without `move_to` does, and it keeps the inode, the mode and the xattrs.
            #
            # The comparison is on the spelling rather than on `Path` equality, which folds case
            # on a Windows host. Whether two sandbox paths are one file is the sandbox's answer,
            # not the host's: a Windows host talking to a case-sensitive sandbox would otherwise
            # take this branch for a case-only rename and never create the new name. Paths that
            # differ only in case go down the staging path, where `same_file` asks the sandbox.
            await self._write_text(source, text)
            return

        if not await self._session.same_file(
            source, moved_destination, follow_symlinks=False, user=self._user
        ):
            await self._write_text(moved_destination, text)
            await self._session.rm(source, user=self._user)
            return

        staging = moved_destination.with_name(f".apply_patch-{uuid4().hex}.tmp")
        # Protect copied source content from the moment the staging file is created.
        # Failed or cancelled creation does not establish ownership of this pathname.
        # Leave any private partial stage rather than risk deleting another writer's entry.
        await self._session._write_new_file(
            staging, io.BytesIO(text.encode("utf-8")), owner_only=True, user=self._user
        )
        try:
            await self._session.mv(staging, moved_destination, user=self._user)
        except BaseException:
            with contextlib.suppress(Exception):
                await self._session.rm(staging, user=self._user)
            raise
        same_entry = await self._session.same_file(
            source, moved_destination, follow_symlinks=False, user=self._user
        )
        if same_entry and source.name != moved_destination.name:
            # On case-folding APFS, replacing an existing entry through a case-variant path
            # updates its content but keeps its old spelling. Moving that same entry performs
            # the requested case-only rename without touching the committed content.
            await self._session.mv(source, moved_destination, user=self._user)
        elif not same_entry:
            raise ApplyPatchDiffError(
                message=(
                    "Move destination was updated, but source and destination no longer identify "
                    "the same file; source was left untouched"
                ),
            )

    async def _write_text(self, destination: Path, text: str) -> None:
        await self._session.mkdir(destination.parent, parents=True, user=self._user)
        await self._session.write(
            destination,
            io.BytesIO(text.encode("utf-8")),
            user=self._user,
        )


def _coerce_operations(
    operations: ApplyPatchOperation
    | dict[str, object]
    | list[ApplyPatchOperation | dict[str, object]],
) -> list[ApplyPatchOperation]:
    if isinstance(operations, ApplyPatchOperation):
        return [operations]
    if isinstance(operations, dict):
        return [_coerce_operation_mapping(operations)]
    if isinstance(operations, list):
        coerced: list[ApplyPatchOperation] = []
        for operation in operations:
            if isinstance(operation, ApplyPatchOperation):
                coerced.append(operation)
            elif isinstance(operation, dict):
                coerced.append(_coerce_operation_mapping(operation))
            else:
                raise ApplyPatchDiffError(
                    message=f"Invalid apply_patch operation type: {type(operation).__name__}"
                )
        return coerced
    raise ApplyPatchDiffError(
        message=f"Invalid apply_patch operations payload: {type(operations).__name__}"
    )


def _coerce_operation_mapping(operation: dict[str, object]) -> ApplyPatchOperation:
    raw_type = operation.get("type")
    raw_path = operation.get("path")
    raw_diff = operation.get("diff")
    raw_ctx_wrapper = operation.get("ctx_wrapper")
    raw_move_to = operation.get("move_to")
    raw_call_id = operation.get("call_id")

    if raw_type not in {"create_file", "update_file", "delete_file"}:
        raise ApplyPatchDiffError(
            message=f"Invalid apply_patch operation type: {type(raw_type).__name__}"
        )
    if not isinstance(raw_path, str):
        raise ApplyPatchDiffError(
            message=f"Invalid apply_patch path type: {type(raw_path).__name__}"
        )
    if raw_diff is not None and not isinstance(raw_diff, str):
        raise ApplyPatchDiffError(
            message=f"Invalid apply_patch diff type: {type(raw_diff).__name__}"
        )
    if raw_move_to is not None and not isinstance(raw_move_to, str):
        raise ApplyPatchDiffError(
            message=f"Invalid apply_patch move_to type: {type(raw_move_to).__name__}"
        )
    return ApplyPatchOperation(
        type=raw_type,
        path=raw_path,
        diff=raw_diff,
        ctx_wrapper=cast(Any, raw_ctx_wrapper),
        move_to=raw_move_to,
        call_id=raw_call_id if isinstance(raw_call_id, str) else None,
    )


def _resolve_patch_format(
    patch_format: PatchFormat | Literal["v4a"],
) -> PatchFormat:
    if patch_format == "v4a":
        return V4AFormat
    if isinstance(patch_format, PatchFormat):
        return patch_format
    raise ApplyPatchDiffError(message=f"Unsupported patch format: {patch_format!r}")


__all__ = ["PatchFormat", "V4AFormat", "WorkspaceEditor"]
