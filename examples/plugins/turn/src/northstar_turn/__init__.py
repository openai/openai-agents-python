"""Append a line to one model request, leaving the agent unchanged."""

from importlib.metadata import version

from agents.plugins import ModelCall, ModelPatch, Plugin


def turn_instruction(line: str, *, turn: int = 1) -> Plugin:
    if turn < 1:
        raise ValueError("Turns start at 1")

    async def patch(call: ModelCall) -> ModelPatch | None:
        if call.turn != turn:
            return None
        instructions = f"{call.instructions}\n{line}" if call.instructions else line
        return ModelPatch(instructions=instructions)

    return Plugin(
        name="northstar-turn", version=version("northstar-turn"), api_version=1, before_model=patch
    )
