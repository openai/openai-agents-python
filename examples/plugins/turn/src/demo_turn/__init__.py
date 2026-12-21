"""Append one instruction to a single model request."""

from importlib.metadata import version

from agents.plugins import ModelPatch, ModelRequest, Plugin, PluginContext


def instruct_on(turn: int, instruction: str) -> Plugin:
    """Number turns from one. Preserve the agent's existing instructions."""
    if turn < 1:
        raise ValueError("turn must be positive")

    async def before_model(ctx: PluginContext, request: ModelRequest) -> ModelPatch | None:
        if ctx.turn != turn:
            return None
        prefix = f"{request.instructions}\n" if request.instructions else ""
        return ModelPatch(instructions=prefix + instruction)

    return Plugin(
        name="demo.turn", version=version("demo-turn"), api_version=1, before_model=before_model
    )
