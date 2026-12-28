"""Dispatch script requests only within the application's chosen environments."""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from contextlib import suppress
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, TypeVar

from ..exceptions import UserError
from ..run_context import RunContextWrapper
from ..run_internal.script_sessions import run_to_completion, script_session
from ..tool import FunctionTool, function_tool
from ..tool_context import ToolContext
from ._selection import current_selections
from .skill import Skill

if TYPE_CHECKING:
    from ..agent_internal.skill_registration import SkillRegistration
    from ..sandbox.session import BaseSandboxClient, SandboxSession
    from .script_runtime import ScriptRuntime

_Options = TypeVar("_Options")


def sandbox_runner(
    client: BaseSandboxClient[_Options], *, options: _Options, command: tuple[str, ...]
) -> Callable[[Skill, str, list[str], Callable[[], None]], Awaitable[str]]:
    """Use the application-selected backend, with one disposable workspace per call."""
    from ..sandbox import Manifest
    from ..sandbox.entries import File

    @script_session()
    async def run(
        skill: Skill, path: str, args: list[str], check_access: Callable[[], None]
    ) -> str:
        manifest = Manifest(
            entries={
                "SKILL.md": File(content=skill.markdown.encode("utf-8")),
                **{name: File(content=data) for name, data in skill._files},
            }
        )
        session: SandboxSession | None = None

        async def acquire() -> None:
            nonlocal session
            check_access()
            session = await client.create(manifest=manifest, options=options)

        async def cleanup() -> None:
            if session is None:
                return
            try:
                await session.aclose()
            finally:
                await client.delete(session)

        try:
            # A provider can allocate a sandbox before it finishes waiting for readiness.
            await run_to_completion(acquire())
            assert session is not None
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

    registration: SkillRegistration
    runtime: ScriptRuntime
    name: str
    preselected: bool

    @property
    def skill(self) -> Skill:
        return self.registration.skill

    @property
    def selection_pin(self) -> str:
        return self.registration.selection_pin(self.script_id)

    def is_selected(self) -> bool:
        return self.preselected or self.selection_pin in current_selections().names.get(
            self.name, ()
        )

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
    scripts: Sequence[ScriptBinding],
) -> FunctionTool:
    registry = {binding.name: binding for binding in scripts}

    async def needs_approval(
        context: RunContextWrapper[Any], params: dict[str, Any], call_id: str
    ) -> bool:
        name = params.get("skill_name")
        env = registry.get(name) if isinstance(name, str) else None
        if env is None or not env.runtime.needs_approval or params.get("path") not in env.paths:
            return False
        calls = current_selections().calls
        if call_id in calls:
            return calls[call_id] == env.selection_pin
        if not env.is_selected():
            # A concurrent read must not turn this skipped approval into an executable call.
            calls[call_id] = None
            return False
        return True

    @function_tool(needs_approval=needs_approval)
    async def run_skill_script(
        ctx: RunContextWrapper[Any], skill_name: str, path: str, args: list[str]
    ) -> str:
        """Run a script using the exact skill name and path from the procedure.

        Supply individual arguments without an interpreter or shell. Pass [] for no arguments.
        """
        env = registry.get(skill_name)
        calls = current_selections().calls
        # A resumed selection applies only to its pending call, even if an ID recurs later.
        call_id = ctx.tool_call_id if isinstance(ctx, ToolContext) else None
        bound = call_id is not None and call_id in calls
        approved = calls.pop(call_id, None) if call_id is not None else None

        def selected() -> bool:
            return env is not None and (
                approved == env.selection_pin if bound else env.is_selected()
            )

        if env is None or path not in env.paths or not selected():
            return (
                "Unknown script or unselected skill. For a catalog skill, call read_skill "
                "with its exact name in this run, even if you read it in an earlier run."
            )

        def check_access() -> None:
            # A later handoff or another read can change the selection during a suspended call.
            if not selected():
                raise UserError("Skill selection changed.")

        try:
            output = await env.runtime.runner(env.execution_skill(), path, args, check_access)
        except Exception:
            # Runner exceptions can contain private paths, arguments or environment data.
            return "Skill script failed."
        check_access()
        return output if isinstance(output, str) else "Expected text from the skill script."

    return run_skill_script
