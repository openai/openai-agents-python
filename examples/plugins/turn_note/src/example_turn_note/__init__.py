"""Append an instruction to one model request."""

from __future__ import annotations

from typing import Any

from agents import ModelPatch, Plugin, PluginContext
from agents.run_config import ModelInputData

__version__ = "1.0.1.post1"


def turn_note(turn: int, note: str) -> Plugin[Any]:
    """Add a note only on the given logical model turn, counting from one."""
    if turn < 1:
        raise ValueError("Turn numbers start at one.")

    def before_model(ctx: PluginContext[Any], request: ModelInputData) -> ModelPatch | None:
        if ctx.turn == turn:
            return ModelPatch(append_instructions=note)
        return None

    return Plugin(
        name="example.turn-note", version=__version__, api_version=1, before_model=before_model
    )
