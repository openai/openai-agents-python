"""Dispatch script requests only within the application's chosen environments."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, TypeVar

from ...run_context import RunContextWrapper
from ...run_internal.script_sessions import run_to_completion, script_session
from ...tool import FunctionTool, function_tool
from ..skill import Skill
from .skill_loading import read_skill_body

if TYPE_CHECKING:
    from ...experimental.components import ScriptRuntime
    from ...sandbox.session import BaseSandboxClient

_Options = TypeVar("_Options")


def sandbox_runner(
    client: BaseSandboxClient[_Options], *, options: _Options, command: tuple[str, ...]
) -> Callable[[Skill, str, list[str], Callable[[], None]], Awaitable[str]]:
    """Use the application-selected backend, with one disposable workspace per call."""
    from ...sandbox import Manifest
    from ...sandbox.entries import File

    @script_session()
    async def run(
        skill: Skill, path: str, args: list[str], check_access: Callable[[], None]
    ) -> str:
        manifest = Manifest(entries={name: File(content=data) for name, data in skill._files})
        session = await client.create(manifest=manifest, options=options)

        async def cleanup() -> None:
            try:
                await session.aclose()
            finally:
                await client.delete(session)

        try:
            check_access()
            await session.start()
            check_access()
            result = await session.exec(*command, path, *args, shell=False, timeout=30)
        except BaseException:
            # Preserve the original error or cancellation if provider cleanup also fails.
            with suppress(Exception, asyncio.CancelledError):
                await run_to_completion(cleanup())
            raise
        await run_to_completion(cleanup())
        if result.exit_code:
            return "Skill script failed."
        if len(result.stdout) > 64 * 1024:
            return "Skill script output exceeded 64 KiB."
        return result.stdout.decode("utf-8", errors="replace")

    return run


@dataclass(frozen=True)
class ScriptBinding:
    """Bind a reusable runtime to a single approved snapshot."""

    skill: Skill
    runtime: ScriptRuntime

    @property
    def paths(self) -> tuple[str, ...]:
        return self.runtime.paths(self.skill)

    @property
    def script_id(self) -> str:
        return self.runtime.script_id(self.skill)

    def execution_skill(self) -> Skill:
        if self.runtime.allowed_scripts is None:
            return self.skill
        allowed = set(self.paths)
        return replace(
            self.skill,
            _files=tuple(
                (name, data)
                for name, data in self.skill._files
                if not name.startswith("scripts/") or name in allowed
            ),
        )


def bind_script_tool(
    scripts: Sequence[ScriptBinding], *, check_access: Callable[[], None]
) -> FunctionTool:
    registry = {binding.script_id: binding for binding in scripts}

    async def needs_approval(
        context: RunContextWrapper[Any], params: dict[str, Any], call_id: str
    ) -> bool:
        script_id = params.get("script_id")
        env = registry.get(script_id) if isinstance(script_id, str) else None
        return env is not None and env.runtime.needs_approval and params.get("path") in env.paths

    @function_tool(needs_approval=needs_approval)
    async def run_skill_script(script_id: str, path: str, args: list[str]) -> str:
        """Run a supported script from a skill. Use the exact script ID and path from the procedure.

        Supply individual arguments without an interpreter or shell. Pass [] for no arguments.
        """
        env = registry.get(script_id)
        if env is None or path not in env.paths:
            return "Unknown script. Check the current procedure."
        check_access()
        if env.skill._binding:
            await read_skill_body(env.skill)
            check_access()
        try:
            output = await env.runtime.runner(env.execution_skill(), path, args, check_access)
        except Exception:
            # Runner exceptions can contain private paths, arguments or environment data.
            return "Skill script failed."
        check_access()
        return output if isinstance(output, str) else "Expected text from the skill script."

    return run_skill_script
