from __future__ import annotations

import base64
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, ClassVar

from pydantic import BaseModel, Field, ValidationError

from ....run_context import RunContextWrapper
from ....run_internal.run_cancellation import _raise_if_stopped
from ....tool import FunctionTool, ToolOutputImage
from ...errors import InvalidManifestPathError, WorkspaceReadNotFoundError
from ...session.base_sandbox_session import BaseSandboxSession
from ...types import User
from ...workspace_paths import SandboxWorkspaceScope, coerce_posix_path, sandbox_path_str
from ._input_errors import format_invalid_arguments

_MAX_IMAGE_BYTES = 10 * 1024 * 1024
_MAX_IMAGE_SIZE_LABEL = "10MB"
_SVG_SNIFF_BYTES = 2048


def _detect_image_mime_type(path: Path, payload: bytes) -> str | None:
    if payload.startswith(b"\x89PNG\r\n\x1a\n"):
        return "image/png"
    if payload.startswith(b"\xff\xd8\xff"):
        return "image/jpeg"
    if payload.startswith((b"GIF87a", b"GIF89a")):
        return "image/gif"
    if payload.startswith(b"RIFF") and payload[8:12] == b"WEBP":
        return "image/webp"
    if payload.startswith(b"BM"):
        return "image/bmp"
    if payload.startswith((b"II*\x00", b"MM\x00*")):
        return "image/tiff"

    snippet = payload[:_SVG_SNIFF_BYTES].lstrip().lower()
    if snippet.startswith(b"<svg") or (snippet.startswith(b"<?xml") and b"<svg" in snippet):
        return "image/svg+xml"

    if path.suffix.lower() in {".svg", ".svgz"}:
        return "image/svg+xml"
    return None


def _encode_data_url(mime_type: str, payload: bytes) -> str:
    encoded = base64.b64encode(payload).decode("ascii")
    return f"data:{mime_type};base64,{encoded}"


def _coerce_payload_bytes(payload: object) -> bytes:
    if isinstance(payload, bytes):
        return payload
    if isinstance(payload, str):
        return payload.encode("utf-8")
    if isinstance(payload, bytearray):
        return bytes(payload)
    if isinstance(payload, memoryview):
        return payload.tobytes()
    raise TypeError(f"view_image read an unsupported payload type: {type(payload).__name__}")


class ViewImageArgs(BaseModel):
    path: str = Field(
        description=(
            "Path to the image file. Workspace paths and explicitly granted sandbox paths are "
            "supported."
        ),
        min_length=1,
    )


@dataclass(init=False)
class ViewImageTool(FunctionTool):
    tool_name: ClassVar[str] = "view_image"
    args_model: ClassVar[type[ViewImageArgs]] = ViewImageArgs
    tool_description: ClassVar[str] = (
        "Loads an image from the sandbox workspace or an explicitly granted sandbox path and "
        "returns it as a structured image output."
    )
    session: BaseSandboxSession = field(init=False, repr=False, compare=False)
    user: str | User | None = field(default=None, init=False, repr=False, compare=False)
    workspace_scope: SandboxWorkspaceScope = field(
        default_factory=SandboxWorkspaceScope,
        init=False,
        repr=False,
        compare=False,
    )

    def __init__(
        self,
        *,
        session: BaseSandboxSession,
        user: str | User | None = None,
        needs_approval: (
            bool | Callable[[RunContextWrapper[Any], dict[str, Any], str], Awaitable[bool]]
        ) = False,
        workspace_scope: SandboxWorkspaceScope | None = None,
    ) -> None:
        self.session = session
        self.user = user
        self.workspace_scope = workspace_scope or SandboxWorkspaceScope()
        super().__init__(
            name=self.tool_name,
            description=self.tool_description,
            params_json_schema=self.args_model.model_json_schema(),
            on_invoke_tool=self._invoke,
            strict_json_schema=False,
            needs_approval=needs_approval,
        )

    async def _invoke(self, _: object, raw_input: str) -> ToolOutputImage | str:
        try:
            args = self.args_model.model_validate_json(raw_input)
        except ValidationError as exc:
            return format_invalid_arguments(exc, self.args_model)
        try:
            resolved_path, display_path = self._prepare_path(args)
        except InvalidManifestPathError:
            return "Invalid path. Use a path within the workspace or an explicitly granted path."
        return await self._run(resolved_path, display_path)

    async def run(self, args: ViewImageArgs) -> ToolOutputImage | str:
        return await self._run(*self._prepare_path(args))

    def _prepare_path(self, args: ViewImageArgs) -> tuple[Path, str]:
        input_path = args.path
        scoped_path = self.workspace_scope.anchor(coerce_posix_path(input_path))
        path_policy = self.session._workspace_path_policy()
        resolved_path = path_policy.normalize_path(scoped_path)
        try:
            workspace_relative_path = path_policy.relative_path(scoped_path)
            display_path = self.workspace_scope.display_path(
                original_path=scoped_path,
                workspace_relative_path=workspace_relative_path,
            ).as_posix()
        except InvalidManifestPathError:
            display_path = sandbox_path_str(resolved_path)
        return resolved_path, display_path

    async def _run(self, resolved_path: Path, display_path: str) -> ToolOutputImage | str:
        _raise_if_stopped()
        try:
            file_obj = await self.session._read_for_image(
                resolved_path, max_bytes=_MAX_IMAGE_BYTES + 1, user=self.user
            )
        except (FileNotFoundError, WorkspaceReadNotFoundError):
            return f"image path `{display_path}` was not found"
        except Exception as exc:
            return f"unable to read image at `{display_path}`: {type(exc).__name__}"

        try:
            payload = file_obj.read(_MAX_IMAGE_BYTES + 1)
        finally:
            try:
                file_obj.close()
            except Exception:
                pass

        try:
            payload = _coerce_payload_bytes(payload)
        except TypeError as exc:
            return f"unable to read image at `{display_path}`: {exc}"
        if len(payload) > _MAX_IMAGE_BYTES:
            return (
                f"image path `{display_path}` exceeded the allowed size of "
                f"{_MAX_IMAGE_SIZE_LABEL}; resize or compress the image and try again"
            )

        mime_type = _detect_image_mime_type(resolved_path, payload)
        if mime_type is None:
            return f"image path `{display_path}` is not a supported image file"

        return ToolOutputImage(image_url=_encode_data_url(mime_type, payload))
