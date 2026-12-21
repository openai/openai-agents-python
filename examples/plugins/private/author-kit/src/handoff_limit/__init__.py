"""Stop a chain of transfers without taking control of the app's agent graph."""

from importlib.metadata import version

from agents.plugins import Plugin, PluginContext, PluginError, PluginEvent


def limit_handoffs(maximum: int) -> Plugin:
    """Allow at most maximum selected handoffs per Runner invocation."""
    if maximum < 0:
        raise ValueError("maximum must be nonnegative")

    async def check(ctx: PluginContext, event: PluginEvent) -> None:
        if event.kind != "before_handoff":
            return
        used = ctx.state.get("transfers", 0)
        if used >= maximum:
            raise PluginError(
                f"handoff-limit blocked transfer on turn {ctx.turn} (limit {maximum})"
            )
        ctx.state["transfers"] = used + 1

    return Plugin(
        name="example.handoff-limit",
        version=version("example-agents-handoff-limit"),
        api_version=1,
        on_event=check,
    )
