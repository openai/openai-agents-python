from __future__ import annotations

from pathlib import Path
from typing import TYPE_CHECKING

from ..entries import BaseEntry, Dir, Mount
from ..manifest import Manifest
from ..materialization import MaterializationResult, MaterializedFile
from .manifest_application import ManifestApplier

if TYPE_CHECKING:
    from collections.abc import Sequence

    from .base_sandbox_session import BaseSandboxSession


async def apply_manifest(
    session: BaseSandboxSession,
    *,
    manifest: Manifest | None = None,
    only_ephemeral: bool = False,
    provision_accounts: bool = True,
) -> MaterializationResult:
    applier = _build_manifest_applier(session, include_entry_concurrency=True)
    return await applier.apply_manifest(
        manifest if manifest is not None else session.state.manifest,
        only_ephemeral=only_ephemeral,
        provision_accounts=provision_accounts,
        base_dir=session._manifest_base_dir(),
    )


async def reapply_except_retained_mounts(
    session: BaseSandboxSession,
    retained: Sequence[tuple[Mount, Path]],
) -> None:
    """Reapply runtime entries without activating surviving or already restored mounts twice."""
    if not retained:
        await session.apply_manifest(only_ephemeral=True)
        return

    await session._validate_manifest_application(only_ephemeral=True)
    await apply_manifest(
        session,
        manifest=without_retained_mounts(session.state.manifest, retained),
        only_ephemeral=True,
        provision_accounts=False,
    )


def without_retained_mounts(manifest: Manifest, retained: Sequence[tuple[Mount, Path]]) -> Manifest:
    # Filter one application pass without changing the live or persisted manifest.
    restored = {(id(mount), path) for mount, path in retained}

    def remaining(
        entries: dict[str | Path, BaseEntry], parent: Path
    ) -> dict[str | Path, BaseEntry]:
        result: dict[str | Path, BaseEntry] = {}
        for key, entry in entries.items():
            rel_path = parent / Manifest._coerce_rel_path(key)
            if (
                isinstance(entry, Mount)
                and (id(entry), manifest._mount_target(entry, rel_path)) in restored
            ):
                continue
            if isinstance(entry, Dir):
                entry = entry.model_copy(update={"children": remaining(entry.children, rel_path)})
            result[key] = entry
        return result

    return manifest.model_copy(update={"entries": remaining(manifest.entries, Path())})


async def provision_manifest_accounts(session: BaseSandboxSession) -> None:
    applier = _build_manifest_applier(session, include_entry_concurrency=False)
    await applier.provision_accounts(session.state.manifest)


async def apply_entry_batch(
    session: BaseSandboxSession,
    entries: Sequence[tuple[Path, BaseEntry]],
    *,
    base_dir: Path,
) -> list[MaterializedFile]:
    applier = _build_manifest_applier(session, include_entry_concurrency=True)
    return await applier._apply_entry_batch(entries, base_dir=base_dir)


def _build_manifest_applier(
    session: BaseSandboxSession,
    *,
    include_entry_concurrency: bool,
) -> ManifestApplier:
    max_entry_concurrency = (
        session._max_manifest_entry_concurrency if include_entry_concurrency else None
    )

    async def apply_entry(entry: BaseEntry, dest: Path, base_dir: Path) -> list[MaterializedFile]:
        files = await entry.apply(session, dest, base_dir)
        if isinstance(entry, Mount):
            await session._after_mount_applied(entry, dest)
        return files

    return ManifestApplier(
        mkdir=lambda path: session.mkdir(path, parents=True),
        exec_checked_nonzero=session._exec_checked_nonzero,
        apply_entry=apply_entry,
        max_entry_concurrency=max_entry_concurrency,
    )


__all__ = [
    "apply_entry_batch",
    "apply_manifest",
    "reapply_except_retained_mounts",
    "provision_manifest_accounts",
]
