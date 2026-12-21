"""List wheel metadata without installing the packages or importing factories."""

import sys
from importlib.metadata import distributions
from pathlib import Path

for path in sorted(Path(sys.argv[1]).glob("*.whl")):
    (package,) = distributions(path=[str(path.resolve())])
    print(
        package.name,
        package.version,
        "requires Python",
        package.metadata["Requires-Python"],
    )
    print(" ", package.metadata["Summary"])
    for requirement in package.requires or ():
        if requirement.startswith("openai-agents"):
            print(" ", requirement)
    for entry in package.entry_points.select(group="agents.plugins"):
        print(" ", entry.name, "->", entry.value)
