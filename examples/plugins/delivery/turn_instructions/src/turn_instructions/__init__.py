"""Choose instructions by runner turn without maintaining a counter across runs."""

from collections.abc import Mapping

from agents.plugins import ModelRequest, Plugin


def turn_instructions(overrides: Mapping[int, str]) -> Plugin:
    """Replace instructions on the given one-based turns and pass through all other turns."""
    instructions = dict(overrides)

    async def before_model(request: ModelRequest) -> str | None:
        return instructions.get(request.turn)

    return Plugin(
        name="turn-instructions",
        version="1.0.0",
        api_version=1,
        before_model=before_model,
    )
