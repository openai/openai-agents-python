"""Run one metadata-only query in the SDK's isolated Code Mode host."""

from openai_agents.codex.engine import Engine, _receive


async def select_names(source: str, tools: list[dict[str, str]]) -> list[str]:
    """Return the validated names emitted by a single, disposable cell."""
    async with Engine() as engine:
        native = engine._start_request("catalog", {"source": source, "tools": tools})
        names: list[str] = engine._result(await _receive(native))
        return names
