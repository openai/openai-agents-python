"""Stage Classic and Realtime for the historical v0 source and wheel contract tests."""

import shutil
from pathlib import Path

config = Path(__file__).resolve().parent
repo = config.parents[1]
sdk = repo / "src" / "openai_agents"
legacy = repo / "src" / "agents"

shutil.copytree(sdk / "classic", legacy)
shutil.copytree(sdk / "realtime", legacy / "realtime")
shutil.copyfile(sdk / "py.typed", legacy / "py.typed")
shutil.copyfile(config / "version.py", legacy / "version.py")
for path in legacy.rglob("*.py"):
    source = path.read_bytes()
    restored = source.replace(b"openai_agents.classic", b"agents")
    restored = restored.replace(b"openai_agents.realtime", b"agents.realtime")
    if path.parent == legacy / "realtime":
        restored = restored.replace(b"from ..classic.", b"from ..")
        restored = restored.replace(b"from ..classic import ", b"from .. import ")
    if source != restored:
        path.write_bytes(restored)

for name in ("Makefile", "pyproject.toml", "pyrightconfig.json", "uv.lock"):
    shutil.copyfile(config / name, repo / name)
