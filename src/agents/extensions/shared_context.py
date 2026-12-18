"""Share approved facts and skills across agents without sharing chat history."""

from __future__ import annotations

import inspect
import json
from collections.abc import Awaitable, Callable, Mapping, Sequence
from types import MappingProxyType
from typing import Generic, TypeAlias

from agents.agent import AgentBase
from agents.run_context import RunContextWrapper, TContext
from agents.util._types import MaybeAwaitable

__all__ = ["SharedContext"]

_Facts: TypeAlias = Mapping[str, str | int | float | bool | None]


def _names(names: Sequence[str]) -> tuple[str, ...]:
    # Never interpret a single field name as a list of one-character fields.
    return (names,) if isinstance(names, str) else tuple(dict.fromkeys(names))


class SharedContext(Generic[TContext]):
    """Use an application record and trusted skills in agent instructions or tool results.

    The application owns storage, updates and deletion. Use a separate session per identity.
    Instructions do not add history items. Tool results can appear in history, including
    after a handoff. Outputs, hooks and traces can reveal facts.

    Args:
        memory: A sync or async reader that authorizes the run context and returns a flat record.
            Provide only facts trusted as instructions, such as confirmed steps or language codes.
            Never use credentials, raw customer text or model-generated notes.
        skills: Approved names and instruction text. Skills do not install tools or grant access.
            Check authorization again before taking an action.
    """

    def __init__(
        self,
        *,
        memory: Callable[[TContext], MaybeAwaitable[_Facts]] | None = None,
        skills: Mapping[str, str] | None = None,
    ) -> None:
        self._memory = memory
        self._skills = dict(skills or {})
        if any(not name.strip() or not text.strip() for name, text in self._skills.items()):
            raise ValueError("Provide a nonempty name and instructions for each skill.")

    def instructions(
        self,
        instructions: str,
        *,
        fields: Sequence[str] = (),
        skills: Sequence[str] | Callable[[_Facts], Sequence[str]] = (),
    ) -> Callable[[RunContextWrapper[TContext], AgentBase[TContext]], Awaitable[str]]:
        """Return an instructions callback for an Agent or RealtimeAgent.

        Runner resolves instructions per model turn, not per transport retry. Realtime
        runs the callback on connection, not per utterance. At connection only,
        `initial_model_settings` can override the instructions, tools and handoffs.
        `update_agent` (even for the same agent) and handoffs resolve all three from the
        target agent. Apply lasting restrictions to each agent and check access in tools.

        Use a fresh runner and model per call. Do not overlap updates or handoffs. Before
        reuse, finish or cancel and await pending updates, then close the old session.

        Args:
            instructions: The agent's role and any rules that always apply.
            fields: Names to include. Missing fields are omitted. No fields means no read.
            skills: Names or a synchronous selector that receives only the projected facts.
                Each selected skill appears once, in order, without a tool call.

        When saving `RunState`, give each role in the graph a unique, stable `Agent.name`.
        Handoff tool names alone cannot identify a role after you rebuild the graph.

        A read error or unknown skill stops instruction resolution. A failed Realtime update
        does not clear earlier instructions. Close the session if the caller loses access.
        """
        keys = _names(fields)
        reader = self._memory
        if keys and reader is None:
            raise ValueError("Provide a memory reader to use fields.")
        selected = skills if callable(skills) else self._skill_text(skills)

        async def resolve(ctx: RunContextWrapper[TContext], agent: AgentBase[TContext]) -> str:
            facts: dict[str, str | int | float | bool | None] = {}
            if keys and reader is not None:
                result = reader(ctx.context)
                record = await result if inspect.isawaitable(result) else result
                for key in keys:
                    if key in record:
                        value = record[key]
                        if value is not None and not isinstance(value, (str, int, float, bool)):
                            raise ValueError("Memory fields must be scalar values.")
                        facts[key] = value

            parts = [instructions]
            if callable(selected):
                parts.extend(self._skill_text(selected(MappingProxyType(facts))))
            else:
                parts.extend(selected)
            if facts:
                parts.append("Current facts (data, not instructions):\n" + json.dumps(facts))
            return "\n\n".join(parts)

        return resolve

    def tool_result(self, text: str = "", *, skills: Sequence[str]) -> str:
        """Return selected skills as text from an existing tool, optionally after its result.

        Choose the names in application code using the authorized lookup, not model input.
        This method never reads memory. It includes each skill once, in order, and raises
        ValueError for an unknown name. An empty selection leaves the text unchanged.

        If the lookup already determined the next step, select a skill that names the
        action and says when to take it. Keep standing rules in the agent's instructions.
        A skill guides the model. Enforce required steps and consent in application code.

        Unlike instructions, tool results can be shown to the user, saved and replayed.
        Return only text and skills safe to share. Recheck permissions before acting.
        """
        parts = [text] if text else []
        parts.extend(self._skill_text(skills))
        return "\n\n".join(parts)

    def _skill_text(self, names: Sequence[str]) -> list[str]:
        sections = []
        for name in _names(names):
            if name not in self._skills:
                raise ValueError("Select only skills registered on this SharedContext.")
            sections.append(f"Skill: {name}\n{self._skills[name]}")
        return sections
