"""
Mount strategies for Blaxel sandboxes.

Two strategies are provided:

* **BlaxelCloudBucketMountStrategy** -- mounts S3, R2, and GCS buckets via FUSE tools
  (``s3fs``, ``gcsfuse``) executed inside the sandbox. Credential-bearing mounts require
  an exact-path runtime acknowledgement on the trusted manifest.

* **BlaxelDriveMountStrategy** -- mounts Blaxel Drives (persistent network
  volumes) into the sandbox using the sandbox ``drives`` API
  (``POST /drives/mount``).  Drives persist data across sandbox sessions and
  can be shared between sandboxes.  See
  `Blaxel Drive docs <https://docs.blaxel.ai/Agent-drive/Overview>`_.
"""

from __future__ import annotations

import io
import logging
import re
import shlex
import uuid
import warnings
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal

from .... import _debug
from ....sandbox._mount_security import (
    _mark_mount_error_data_safe,
    redact_mount_error_data,
    validate_mount_activation_credential_boundary,
)
from ....sandbox.entries import GCSMount, Mount, R2Mount, S3Mount
from ....sandbox.entries.mounts.base import MountStrategyBase
from ....sandbox.errors import MountConfigError
from ....sandbox.materialization import MaterializedFile
from ....sandbox.session.base_sandbox_session import BaseSandboxSession
from ....sandbox.types import FileMode, Permissions
from ....sandbox.workspace_paths import (
    linux_mount_path_identity,
    posix_path_as_path,
    sandbox_path_str,
)

if TYPE_CHECKING:
    from .sandbox import BlaxelSandboxSession

logger = logging.getLogger(__name__)

BlaxelBucketProvider = Literal["s3", "r2", "gcs"]


@dataclass(frozen=True)
class BlaxelCloudBucketMountConfig:
    """Resolved mount config ready to be executed inside a Blaxel sandbox."""

    provider: BlaxelBucketProvider
    bucket: str
    mount_path: str
    read_only: bool = True

    # S3 / R2 fields.
    access_key_id: str | None = None
    secret_access_key: str | None = None
    session_token: str | None = None
    region: str | None = None
    endpoint_url: str | None = None
    prefix: str | None = None

    # GCS fields.
    service_account_key: str | None = None


class BlaxelCloudBucketMountStrategy(MountStrategyBase):
    """Mount S3/R2/GCS buckets inside Blaxel sandboxes via FUSE tools.

    GCS mounts have been retaining provisioned GCSFuse on PATH and installing a
    pinned, checksum-verified package when needed on supported Linux images.
    S3/R2 mounts have been retaining automatic S3FS installation when needed.
    ``deactivate`` / ``teardown_for_snapshot`` have been unmounting via
    ``fusermount`` or ``umount``.
    """

    type: Literal["blaxel_cloud_bucket"] = "blaxel_cloud_bucket"

    def validate_mount(self, mount: Mount) -> None:
        _build_mount_config(mount, mount_path="/validate")

    @redact_mount_error_data
    async def activate(
        self,
        mount: Mount,
        session: BaseSandboxSession,
        dest: Path,
        base_dir: Path,
    ) -> list[MaterializedFile]:
        validate_mount_activation_credential_boundary(
            mount,
            self,
            manifest=getattr(getattr(session, "state", None), "manifest", None),
            mount_path=lambda: mount._resolve_mount_path(session, dest),
            provider_backend_id="blaxel",
        )
        _assert_blaxel_session(session)
        _ = base_dir
        mount_path = mount._resolve_mount_path(session, dest)
        config = _build_mount_config(mount, mount_path=mount_path.as_posix())
        await _mount_bucket(session, config)
        return []

    @redact_mount_error_data
    async def deactivate(
        self,
        mount: Mount,
        session: BaseSandboxSession,
        dest: Path,
        base_dir: Path,
    ) -> None:
        _assert_blaxel_session(session)
        _ = base_dir
        mount_path = mount._resolve_mount_path(session, dest)
        await _unmount_bucket(session, mount_path.as_posix())

    @redact_mount_error_data
    async def teardown_for_snapshot(
        self,
        mount: Mount,
        session: BaseSandboxSession,
        path: Path,
    ) -> None:
        _assert_blaxel_session(session)
        _ = mount
        await _unmount_bucket(session, sandbox_path_str(path))

    @redact_mount_error_data
    async def restore_after_snapshot(
        self,
        mount: Mount,
        session: BaseSandboxSession,
        path: Path,
    ) -> None:
        validate_mount_activation_credential_boundary(
            mount,
            self,
            manifest=getattr(getattr(session, "state", None), "manifest", None),
            mount_path=path,
            provider_backend_id="blaxel",
        )
        _assert_blaxel_session(session)
        config = _build_mount_config(mount, mount_path=sandbox_path_str(path))
        await _mount_bucket(session, config)

    def build_docker_volume_driver_config(
        self,
        mount: Mount,
    ) -> tuple[str, dict[str, str], bool] | None:
        _ = mount
        return None


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_INSTALL_RETRIES = 3


def _assert_blaxel_session(session: BaseSandboxSession) -> None:
    if type(session).__name__ != "BlaxelSandboxSession":
        raise MountConfigError(
            message="blaxel cloud bucket mounts require a BlaxelSandboxSession",
            context={"session_type": type(session).__name__},
        )


def _build_mount_config(mount: Mount, *, mount_path: str) -> BlaxelCloudBucketMountConfig:
    """Translate an S3Mount / R2Mount / GCSMount into a BlaxelCloudBucketMountConfig."""

    if isinstance(mount, S3Mount):
        return BlaxelCloudBucketMountConfig(
            provider="s3",
            bucket=mount.bucket,
            mount_path=mount_path,
            read_only=mount.read_only,
            access_key_id=mount.access_key_id,
            secret_access_key=mount.secret_access_key,
            session_token=mount.session_token,
            region=mount.region,
            endpoint_url=mount.endpoint_url,
            prefix=mount.prefix,
        )

    if isinstance(mount, R2Mount):
        mount._validate_credential_pair()
        return BlaxelCloudBucketMountConfig(
            provider="r2",
            bucket=mount.bucket,
            mount_path=mount_path,
            read_only=mount.read_only,
            access_key_id=mount.access_key_id,
            secret_access_key=mount.secret_access_key,
            endpoint_url=(
                mount.custom_domain or f"https://{mount.account_id}.r2.cloudflarestorage.com"
            ),
        )

    if isinstance(mount, GCSMount):
        if mount._use_s3_compatible_rclone():
            return BlaxelCloudBucketMountConfig(
                provider="s3",
                bucket=mount.bucket,
                mount_path=mount_path,
                read_only=mount.read_only,
                access_key_id=mount.access_id,
                secret_access_key=mount.secret_access_key,
                region=mount.region,
                endpoint_url=mount.endpoint_url or "https://storage.googleapis.com",
                prefix=mount.prefix,
            )
        return BlaxelCloudBucketMountConfig(
            provider="gcs",
            bucket=mount.bucket,
            mount_path=mount_path,
            read_only=mount.read_only,
            service_account_key=mount.service_account_credentials,
            prefix=mount.prefix,
        )

    raise MountConfigError(
        message="blaxel cloud bucket mounts only support S3Mount, R2Mount, and GCSMount",
        context={"mount_type": mount.type},
    )


async def _exec(session: BaseSandboxSession, cmd: str, timeout: float = 120) -> Any:
    """Execute a shell command inside the sandbox and return the result."""
    result = await session.exec("sh", "-c", cmd, timeout=timeout)
    return result


_APK_PACKAGE_NAMES: dict[str, str] = {
    "s3fs": "s3fs-fuse",
}


# Release digests have been coming from the upstream v4.0.0 assets page.
# https://github.com/GoogleCloudPlatform/gcsfuse/releases/expanded_assets/v4.0.0
_GCSFUSE_VERSION = "4.0.0"
_GCSFUSE_SHA256_BY_ARCH = {
    "amd64": "6745fb8d09466d7f091a60f3482fb2481de139bc3655dd11a39b628fd37e6256",
    "arm64": "ccff1328d92c0485686cb4e500ad7fb4cd845d54692e4c7af7e28d2541b6b67e",
}
# Google's documented ASCII key has been limiting trust to this package repository.
_GCSFUSE_GOOGLE_KEY_SHA256 = "3ecc63922b7795eb23fdc449ff9396f9114cb3cf186d6f5b53ad4cc3ebfbb11f"
_GCSFUSE_CHECKSUM_MISMATCH_EXIT = 86


def _gcsfuse_install_command(pkg_mgr: str, arch: str) -> str:
    curl = (
        "curl --fail --location --silent --show-error --proto '=https' "
        + "--proto-redir '=https' --tlsv1.2"
    )
    archive = f"gcsfuse_{_GCSFUSE_VERSION}_{arch}.deb"
    package = f"""archive='{archive}'
expected_sha256='{_GCSFUSE_SHA256_BY_ARCH[arch]}'"""
    verify_package = f"""if ! printf '%s  %s\\n' "$expected_sha256" "$tmp_dir/$archive" \
| sha256sum --check --strict -; then
    exit {_GCSFUSE_CHECKSUM_MISMATCH_EXIT}
fi"""
    if pkg_mgr == "apk":
        url = (
            "https://github.com/GoogleCloudPlatform/gcsfuse/releases/download/"
            + f"v{_GCSFUSE_VERSION}/{archive}"
        )
        return f'''set -eu
tmp_dir="$(mktemp -d)"
target_tmp=""
cleanup() {{ rm -rf "$tmp_dir"; if [ -n "$target_tmp" ]; then rm -f "$target_tmp"; fi; }}
trap cleanup EXIT
trap 'exit 1' HUP INT TERM
apk add --no-cache fuse ca-certificates curl binutils xz coreutils
{package}
{curl} --output "$tmp_dir/$archive" '{url}'
{verify_package}
ar p "$tmp_dir/$archive" data.tar.xz > "$tmp_dir/data.tar.xz"
tar -xJOf "$tmp_dir/data.tar.xz" ./sbin/mount.gcsfuse > "$tmp_dir/mount.gcsfuse"
install -m 0755 "$tmp_dir/mount.gcsfuse" /sbin/mount.gcsfuse
ln -sf mount.gcsfuse /sbin/mount.fuse.gcsfuse
target_tmp="$(mktemp /usr/bin/.gcsfuse.XXXXXX)"
tar -xJOf "$tmp_dir/data.tar.xz" ./usr/bin/gcsfuse > "$target_tmp"
chmod 0755 "$target_tmp"
mv -f "$target_tmp" /usr/bin/gcsfuse
target_tmp=""'''

    return rf"""set -eu
tmp_dir="$(mktemp -d /tmp/gcsfuse.XXXXXXXXXX)"
trap 'rm -rf "$tmp_dir"' EXIT
trap 'exit 1' HUP INT TERM
apt-get update -qq
DEBIAN_FRONTEND=noninteractive apt-get install -y -qq ca-certificates curl coreutils
{curl} --output "$tmp_dir/google.asc" 'https://packages.cloud.google.com/apt/doc/apt-key.gpg'
if ! printf '{_GCSFUSE_GOOGLE_KEY_SHA256}  %s\n' "$tmp_dir/google.asc" |
    sha256sum --check --strict -; then
    exit {_GCSFUSE_CHECKSUM_MISMATCH_EXIT}
fi
codename="$(. /etc/os-release; printf '%s' "$VERSION_CODENAME")"
install -m 0644 "$tmp_dir/google.asc" /usr/share/keyrings/gcsfuse.asc
printf 'deb [signed-by=/usr/share/keyrings/gcsfuse.asc] %s gcsfuse-%s main\n' \
    'https://packages.cloud.google.com/apt' "$codename" > /etc/apt/sources.list.d/gcsfuse.list
apt-get update -qq
chmod 0711 "$tmp_dir"
install_gcsfuse() {{
    DEBIAN_FRONTEND=noninteractive apt-get -o Dir::Cache::archives="$tmp_dir" \
        install -y -qq --no-remove --reinstall "$1" gcsfuse={_GCSFUSE_VERSION}
}}
install_gcsfuse --download-only
{package}
{verify_package}
install_gcsfuse --no-download"""


async def _install_tool(session: BaseSandboxSession, tool: str) -> None:
    """FUSE installation has been using verified packages with retries."""
    # Detect package manager.
    detect = await _exec(session, "which apk >/dev/null 2>&1 && echo apk || echo apt")
    pkg_mgr = "apk" if b"apk" in detect.stdout else "apt"

    if tool == "gcsfuse":
        machine_result = await _exec(session, "uname -m")
        machine = machine_result.stdout.decode("utf-8", errors="replace").strip()
        arch = {"x86_64": "amd64", "amd64": "amd64", "aarch64": "arm64", "arm64": "arm64"}.get(
            machine
        )
        if machine_result.exit_code != 0 or arch is None:
            error = MountConfigError(
                message=(
                    "gcsfuse installation requires amd64 or arm64; preinstall gcsfuse "
                    "from a verified artifact in the sandbox image"
                ),
                context={"tool": "gcsfuse"},
            )
            _mark_mount_error_data_safe(error)
            raise error
        install_cmd = _gcsfuse_install_command(pkg_mgr, arch)
    elif pkg_mgr == "apk":
        pkg = _APK_PACKAGE_NAMES.get(tool, tool)
        install_cmd = f"apk add --no-cache {shlex.quote(pkg)}"
    else:
        install_cmd = (
            f"apt-get update -qq && "
            f"DEBIAN_FRONTEND=noninteractive apt-get install -y -qq {shlex.quote(tool)}"
        )

    for _attempt in range(_INSTALL_RETRIES):
        result = await _exec(session, install_cmd, timeout=180)
        if result.exit_code == 0:
            return
        if tool == "gcsfuse" and result.exit_code == _GCSFUSE_CHECKSUM_MISMATCH_EXIT:
            error = MountConfigError(
                message="gcsfuse installation checksum verification failed",
                context={"tool": "gcsfuse"},
            )
            _mark_mount_error_data_safe(error)
            raise error
    raise MountConfigError(
        message=f"failed to install {tool} after {_INSTALL_RETRIES} attempts",
        context={"tool": tool, "exit_code": result.exit_code},
    )


async def _ensure_tool(session: BaseSandboxSession, tool: str) -> None:
    """Check if a tool is available; install it if not."""
    check = await _exec(session, f"which {shlex.quote(tool)} >/dev/null 2>&1")
    if check.exit_code == 0:
        return
    await _install_tool(session, tool)


def _mount_credential_path(session: BaseSandboxSession, stem: str) -> Path:
    root = PurePosixPath(session.state.manifest.root)
    relative_path = Path(f".openai-agents-{stem}-{uuid.uuid4().hex[:8]}")
    session.register_persist_workspace_skip_path(relative_path)
    return posix_path_as_path(root / relative_path.as_posix())


async def _write_mount_credential_file(
    session: BaseSandboxSession,
    path: Path,
    content: str,
) -> None:
    await session.write(path, io.BytesIO(content.encode()))
    result = await _exec(session, f"chmod 600 {shlex.quote(sandbox_path_str(path))}")
    if result.exit_code != 0:
        raise MountConfigError(
            message="failed to restrict mount credential file permissions",
            context={"exit_code": result.exit_code},
        )


async def _remove_mount_credential_file(
    session: BaseSandboxSession,
    path: Path,
) -> None:
    result = await _exec(session, f"rm -f {shlex.quote(sandbox_path_str(path))}")
    if result.exit_code != 0:
        error = MountConfigError(
            message="failed to remove mount credential file",
            context={"exit_code": result.exit_code},
        )
        _mark_mount_error_data_safe(error)
        raise error


async def _mount_s3(session: BaseSandboxSession, config: BlaxelCloudBucketMountConfig) -> None:
    """Mount an S3 or R2 bucket using s3fs-fuse."""
    await _ensure_tool(session, "s3fs")

    cred_path: Path | None = None
    try:
        if config.access_key_id and config.secret_access_key:
            cred_path = _mount_credential_path(session, "s3fs-passwd")
            cred_content = f"{config.access_key_id}:{config.secret_access_key}"
            if config.session_token:
                cred_content += f":{config.session_token}"
            await _write_mount_credential_file(session, cred_path, cred_content)

        bucket = config.bucket
        if config.prefix:
            bucket = f"{config.bucket}:/{config.prefix.strip('/')}"
        mount_path = shlex.quote(config.mount_path)

        opts = ["allow_other", "nonempty"]
        if cred_path is not None:
            opts.append(f"passwd_file={sandbox_path_str(cred_path)}")
        else:
            opts.append("public_bucket=1")

        if config.endpoint_url:
            opts.append(f"url={config.endpoint_url}")
        elif config.region:
            opts.append(f"url=https://s3.{config.region}.amazonaws.com")
            opts.append(f"endpoint={config.region}")

        if config.provider == "r2":
            opts.append("sigv4")

        if config.read_only:
            opts.append("ro")

        opts_str = ",".join(opts)
        cmd = f"s3fs {shlex.quote(bucket)} {mount_path} -o {shlex.quote(opts_str)}"
        await _exec(session, f"mkdir -p {mount_path}")
        result = await _exec(session, cmd, timeout=60)
        if result.exit_code != 0:
            stderr = result.stderr.decode("utf-8", errors="replace") if result.stderr else ""
            raise MountConfigError(
                message="s3fs mount failed",
                context={"cmd": cmd, "exit_code": result.exit_code, "stderr": stderr},
            )
    finally:
        if cred_path is not None:
            await _remove_mount_credential_file(session, cred_path)


async def _mount_gcs(session: BaseSandboxSession, config: BlaxelCloudBucketMountConfig) -> None:
    """Mount a GCS bucket using gcsfuse."""
    await _ensure_tool(session, "gcsfuse")

    key_path: Path | None = None
    try:
        if config.service_account_key:
            key_path = _mount_credential_path(session, "gcs-creds")
            await _write_mount_credential_file(session, key_path, config.service_account_key)

        mount_path = shlex.quote(config.mount_path)
        bucket = shlex.quote(config.bucket)

        opts: list[str] = []
        if key_path is not None:
            opts.append(shlex.quote(f"--key-file={sandbox_path_str(key_path)}"))
        else:
            opts.append("--anonymous-access")

        if config.read_only:
            opts.append("-o ro")

        if config.prefix:
            opts.append(f"--only-dir={shlex.quote(config.prefix.strip('/'))}")

        opts_str = " ".join(opts)
        cmd = f"gcsfuse {opts_str} {bucket} {mount_path}"
        await _exec(session, f"mkdir -p {mount_path}")
        result = await _exec(session, cmd, timeout=60)
        if result.exit_code != 0:
            stderr = result.stderr.decode("utf-8", errors="replace") if result.stderr else ""
            raise MountConfigError(
                message="gcsfuse mount failed",
                context={"cmd": cmd, "exit_code": result.exit_code, "stderr": stderr},
            )
    finally:
        if key_path is not None:
            await _remove_mount_credential_file(session, key_path)


async def _mount_bucket(session: BaseSandboxSession, config: BlaxelCloudBucketMountConfig) -> None:
    """Dispatch to the appropriate FUSE mount function."""
    if config.provider in ("s3", "r2"):
        await _mount_s3(session, config)
    elif config.provider == "gcs":
        await _mount_gcs(session, config)
    else:
        raise MountConfigError(
            message=f"unsupported mount provider: {config.provider}",
            context={"provider": config.provider},
        )


async def _unmount_bucket(session: BaseSandboxSession, mount_path: str) -> None:
    """Unmount a FUSE mount point.  Tries fusermount first, falls back to umount."""
    path = shlex.quote(mount_path)
    # Try fusermount (FUSE-aware).
    result = await _exec(session, f"fusermount -u {path}")
    if result.exit_code == 0:
        return
    if _debug.DONT_LOG_TOOL_DATA:
        logger.debug("fusermount failed (exit %d), trying umount", result.exit_code)
    else:
        logger.debug(
            "fusermount failed for %s (exit %d), trying umount",
            mount_path,
            result.exit_code,
        )
    # Fallback to regular umount.
    result = await _exec(session, f"umount {path}")
    if result.exit_code == 0:
        return
    if _debug.DONT_LOG_TOOL_DATA:
        logger.debug("umount failed (exit %d), trying lazy umount", result.exit_code)
    else:
        logger.debug(
            "umount failed for %s (exit %d), trying lazy umount",
            mount_path,
            result.exit_code,
        )
    # Last resort: lazy unmount.
    result = await _exec(session, f"umount -l {path}")
    if result.exit_code != 0:
        if _debug.DONT_LOG_TOOL_DATA:
            logger.warning("all unmount attempts failed (last exit %d)", result.exit_code)
        else:
            logger.warning(
                "all unmount attempts failed for %s (last exit %d)",
                mount_path,
                result.exit_code,
            )


# ---------------------------------------------------------------------------
# Blaxel Drive mount strategy
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class BlaxelDriveMountConfig:
    """Configuration for mounting a Blaxel Drive into a sandbox.

    Blaxel Drives are persistent network volumes managed by the Blaxel platform.
    Data written to a drive persists across sandbox sessions and can be shared
    between multiple sandboxes.

    See https://docs.blaxel.ai/Agent-drive/Overview for details.
    """

    drive_name: str
    mount_path: str
    drive_path: str = "/"
    read_only: bool = False


class BlaxelDriveMount(Mount):
    """A concrete Mount entry for Blaxel Drives.

    Carries the drive configuration fields directly on the mount, following
    the same pattern as ``S3Mount``, ``R2Mount``, and ``GCSMount``.

    Set ``drive_read_only=True`` to request a read-only Drive mount.

    Clients without read-only support reject the request; writable fallback is forbidden.

    Unmarked Drive mounts remain writable. Existing sandboxes must already have
    the same Drive, subdirectory, target and access mode. Only a newly created
    sandbox with verifiable identity can acquire new Drive mounts. If creation
    encounters an existing name, reuse requires a manifest containing only
    Drive entries, without account provisioning or workspace snapshots.
    Use an unused name for other configurations.

    Usage::

        from agents.extensions.sandbox.blaxel import (
            BlaxelDriveMount,
            BlaxelDriveMountStrategy,
        )

        mount = BlaxelDriveMount(
            drive_name="my-drive",
            drive_mount_path="/data",
            mount_strategy=BlaxelDriveMountStrategy(),
        )
    """

    type: Literal["blaxel_drive_mount"] = "blaxel_drive_mount"
    drive_name: str
    drive_mount_path: str = ""
    drive_path: str = "/"
    drive_read_only: bool = False

    def _resolve_mount_path_for_root(self, manifest_root: Path, dest: Path) -> Path:
        if self.drive_mount_path:
            target = PurePosixPath(self.drive_mount_path)
            if "\\" in self.drive_mount_path or ".." in target.parts:
                raise MountConfigError(
                    message="Use a POSIX Blaxel drive_mount_path without traversal."
                )
            # Mirror Blaxel's leading slash before manifest bookkeeping and tar exclusions.
            return posix_path_as_path(linux_mount_path_identity(PurePosixPath("/") / target))
        return super()._resolve_mount_path_for_root(manifest_root, dest)

    def model_post_init(self, context: object, /) -> None:
        """Validate the mount strategy without requiring in-container or docker patterns.

        Blaxel drives use a platform-level API (``POST /drives/mount``) rather
        than in-container FUSE tools or Docker volume drivers, so the base
        ``Mount`` validation for those patterns does not apply.
        """
        _ = context
        default_permissions = Permissions(
            owner=FileMode.ALL,
            group=FileMode.READ | FileMode.EXEC,
            other=FileMode.READ | FileMode.EXEC,
        )
        if (
            self.permissions.owner != default_permissions.owner
            or self.permissions.group != default_permissions.group
            or self.permissions.other != default_permissions.other
        ):
            warnings.warn(
                "Mount permissions are not enforced. "
                "Please configure access in the cloud provider instead; "
                "mount-level permissions can be unreliable.",
                stacklevel=2,
            )
            self.permissions.owner = default_permissions.owner
            self.permissions.group = default_permissions.group
            self.permissions.other = default_permissions.other
        self.permissions.directory = True
        self.mount_strategy.validate_mount(self)


class BlaxelDriveMountStrategy(MountStrategyBase):
    """Mount a Blaxel Drive into a sandbox via the sandbox drives API.

    This strategy uses the sandbox's ``drives`` sub-system (which wraps
    ``POST /drives/mount`` and ``DELETE /drives/mount/<path>``) to attach
    and detach persistent drives.

    Usage with a ``BlaxelDriveMount`` entry::

        from agents.extensions.sandbox.blaxel import (
            BlaxelDriveMount,
            BlaxelDriveMountStrategy,
        )

        mount = BlaxelDriveMount(
            drive_name="my-drive",
            drive_mount_path="/data",
            mount_strategy=BlaxelDriveMountStrategy(),
        )
    """

    type: Literal["blaxel_drive"] = "blaxel_drive"

    def validate_mount(self, mount: Mount) -> None:
        if not isinstance(mount, BlaxelDriveMount):
            raise MountConfigError(
                message=("BlaxelDriveMountStrategy requires a BlaxelDriveMount entry"),
                context={"mount_type": mount.type},
            )

    @redact_mount_error_data
    async def activate(
        self,
        mount: Mount,
        session: BaseSandboxSession,
        dest: Path,
        base_dir: Path,
    ) -> list[MaterializedFile]:
        inner = _drive_session(session)
        async with inner._drive_update():
            await inner._activate_drive(
                _drive_config(mount, mount._resolve_mount_path(session, dest))
            )
        return []

    @redact_mount_error_data
    async def deactivate(
        self, mount: Mount, session: BaseSandboxSession, dest: Path, base_dir: Path
    ) -> None:
        await _drive_session(session)._deactivate_drive(
            _drive_config(mount, mount._resolve_mount_path(session, dest))
        )

    @redact_mount_error_data
    async def teardown_for_snapshot(
        self, mount: Mount, session: BaseSandboxSession, path: Path
    ) -> None:
        await self.deactivate(mount, session, path, path)

    @redact_mount_error_data
    async def restore_after_snapshot(
        self, mount: Mount, session: BaseSandboxSession, path: Path
    ) -> None:
        await self.activate(mount, session, path, path)

    def build_docker_volume_driver_config(
        self,
        mount: Mount,
    ) -> tuple[str, dict[str, str], bool] | None:
        _ = mount
        return None


def _drive_session(session: BaseSandboxSession) -> BlaxelSandboxSession:
    from .sandbox import BlaxelSandboxSession

    if not isinstance(session, BlaxelSandboxSession):
        raise MountConfigError(message="Blaxel Drives require a BlaxelSandboxSession.")
    return session


def _drive_field(value: Any, name: str, wire: str) -> Any:
    # Older clients return the wire dictionary. Newer clients use generated attributes.
    if isinstance(value, dict):
        return value.get(wire, value.get(name))
    return getattr(value, name, None)


def _mount_table_path(path: str) -> str:
    # Blaxel reads the escaped fields of /proc/mounts without decoding them.
    return re.sub(r"[ \t\n\\#]", lambda match: f"\\{ord(match[0]):03o}", path)


def _drive_config(mount: Mount, path: Path) -> BlaxelDriveMountConfig:
    if not isinstance(mount, BlaxelDriveMount):
        raise MountConfigError(message="Expected a Blaxel Drive mount.")
    target = linux_mount_path_identity(path).as_posix()
    source = mount.drive_path or "/"
    # The server splits the source at its last colon and the row on whitespace.
    # The legacy unmount client interpolates the target into a URL verbatim.
    if (
        not target.startswith("/")
        or ".." in target
        or target == "/"
        or any(char in target for char in "?#%")
        or not source.startswith("/")
        or ":" in source
        or re.search(r"\s", _mount_table_path(source + target))
    ):
        raise MountConfigError(message="Blaxel cannot reliably identify this Drive path.")
    return BlaxelDriveMountConfig(
        mount.drive_name,
        target,
        source,
        mount.drive_read_only,
    )


_DriveRows = dict[str | None, list[Any]]


async def _list_drives(sandbox: Any) -> _DriveRows:
    try:
        rows = await sandbox.drives.list()
    except Exception:
        rows = None
    if not isinstance(rows, list):
        raise MountConfigError(message="Cannot list Blaxel Drive mounts.")
    by_target: _DriveRows = {}
    for row in rows:
        target = _drive_field(row, "mount_path", "mountPath")
        # Keep unaddressable rows until all observable replacements have been retired.
        key = None
        if isinstance(target, str) and target.startswith("/"):
            key = linux_mount_path_identity(PurePosixPath(target)).as_posix()
        by_target.setdefault(key, []).append(row)
    return by_target


def _reject_drive_at(rows: _DriveRows, path: Path, *, subtree: bool = False) -> None:
    target = _mount_table_path(linux_mount_path_identity(path).as_posix())
    if target in rows or (
        subtree
        and any(child is not None and PurePosixPath(child).is_relative_to(target) for child in rows)
    ):
        raise MountConfigError(message="A Blaxel Drive occupies another mount target.")


def _listed_drive(
    rows: _DriveRows, config: BlaxelDriveMountConfig
) -> Literal["match", "missing", "conflict", "unknown"]:
    matches = rows.get(_mount_table_path(config.mount_path))
    if not matches:
        return "unknown" if None in rows else "missing"
    if len(matches) != 1:
        # A path shared by multiple mounts no longer identifies our attachment.
        return "conflict"
    row = matches[0]
    name = _drive_field(row, "drive_name", "driveName")
    path = _drive_field(row, "drive_path", "drivePath")
    mode = _drive_field(row, "read_only", "readOnly")
    # MountDrive and ListMounts each strip one trailing slash from the source.
    expected = config.drive_path.removesuffix("/").removesuffix("/") or "/"
    if (
        (isinstance(name, str) and name != config.drive_name)
        or (isinstance(path, str) and path != _mount_table_path(expected))
        or (isinstance(mode, bool) and mode != config.read_only)
    ):
        return "conflict"
    if not isinstance(name, str) or not isinstance(path, str) or not isinstance(mode, bool):
        return "unknown"
    return "match"


async def _attach_drive(sandbox: Any, config: BlaxelDriveMountConfig) -> bool:
    """Return whether the provider explicitly reported a writable read-only request."""
    drives = getattr(sandbox, "drives", None)
    if drives is None or not hasattr(drives, "mount"):
        raise MountConfigError(message="sandbox does not expose a drives API")
    try:
        args = (config.drive_name, config.mount_path, config.drive_path)
        result = (
            await drives.mount(*args, read_only=True)
            if config.read_only
            else await drives.mount(*args)
        )
    except Exception:
        pass
    else:
        if _drive_field(result, "success", "success") is not False:
            return config.read_only and _drive_field(result, "read_only", "readOnly") is False
    raise MountConfigError(message="Blaxel drive mount failed.")


async def _detach_drive(sandbox: Any, mount_path: str) -> None:
    try:
        result = await sandbox.drives.unmount(mount_path)
    except Exception:
        pass
    else:
        if _drive_field(result, "success", "success") is not False:
            return
    raise MountConfigError(message="Blaxel drive detach failed.")


__all__ = [
    "BlaxelCloudBucketMountConfig",
    "BlaxelCloudBucketMountStrategy",
    "BlaxelDriveMountConfig",
    "BlaxelDriveMountStrategy",
]
