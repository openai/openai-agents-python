"""A publisher's editor for shops that issue pickup codes."""

from agents.plugins import Plugin, PluginContext, ResponsePart

__all__ = ["mask_code"]
__version__ = "1.0.0"


def mask_code(code: str) -> Plugin[object]:
    """Mask a literal code, even when the model splits it between parts."""
    if not code or "*" in code:
        raise ValueError("Supply a nonempty pickup code without asterisks.")
    stars = "*" * len(code)

    def edit(_ctx: PluginContext[object], parts: tuple[ResponsePart, ...]) -> tuple[str, ...]:
        values = [p.text for p in parts]
        # A screen may display every part, only ordinary text, or only the refusal.
        for kind in (None, "output_text", "refusal"):
            visible = [i for i, p in enumerate(parts) if kind is None or p.kind == kind]
            line = "".join(values[i] for i in visible).replace(code, stars)
            start = 0
            for i in visible:
                end = start + len(values[i])
                values[i] = line[start:end]
                start = end
        return tuple(values)

    return Plugin(name="private_reply.mask_code", version=__version__, filter_response=edit)
