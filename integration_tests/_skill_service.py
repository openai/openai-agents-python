"""One simulated desk shared by the SDK and the isolated Codex stdio service."""

from __future__ import annotations

import sys
from pathlib import Path

INSTRUCTIONS = (
    "Handle the user's request. Reply with exactly one result code. "
    "For service records return the reported code. For eligibility use eligible or "
    "ineligible. Use clarify if you need more information and general for other tasks."
)
DESCRIPTION = "Return the current service record for a route code."
SERVICES = Path(__file__).with_name("skills") / "services.tsv"


def services() -> list[list[str]]:
    return [row.split("\t") for row in SERVICES.read_text(encoding="utf-8").splitlines()]


WORKFLOWS = SERVICES.with_name("workflows.tsv")
DESK_RULES = (
    "Handle each request in order. Return only the result code, or comma-separated codes "
    "without spaces for multiple checks, in the order requested. Use clarify for missing "
    "facts and general for unrelated requests. Each requested record needs a fresh lookup. "
    "Use the direct route supplied by the user for a raw record. Do not infer other routes."
)


def domains(panel: int) -> list[list[str]]:
    rows = WORKFLOWS.read_text(encoding="utf-8").splitlines()
    return [row.split("\t") for row in rows[6 * panel : 6 * panel + 6]]


def records(panel: int) -> dict[str, str]:
    routes = {}
    for name, _, _, original, change, flag, quote, allowed in domains(panel):
        routes.update(
            {
                original: name + "_filed",
                change: name + "_revised",
                flag: allowed,
                quote: name + "_waived",
            }
        )
    return routes


def serve(ledger: Path, panel: int | None = None) -> None:
    from mcp.server.fastmcp import FastMCP
    from mcp.types import ToolAnnotations

    desk = FastMCP("desk")
    routes = (
        records(panel)
        if panel is not None
        else {key: value for _, _, key, value in services() if key != "-"}
    )

    @desk.tool(
        description=DESCRIPTION,
        annotations=ToolAnnotations.model_validate(
            {"readOnlyHint": True, "destructiveHint": False, "openWorldHint": False}
        ),
    )
    def lookup(route: str) -> str:
        # The client cannot supply a path or arbitrary log content.
        with ledger.open("a", encoding="utf-8") as out:
            print(route if route in routes else "unknown", file=out)
        return routes.get(route, "unknown")

    desk.run()


if __name__ == "__main__":
    serve(Path(sys.argv[1]), int(sys.argv[2]) if len(sys.argv) > 2 else None)
