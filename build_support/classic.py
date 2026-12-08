"""Supply unchanged Classic modules from the released SDK before packaging v1."""

from __future__ import annotations

import hashlib
import re
import sys
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path

HERE = Path(__file__).resolve().parent
CLASSIC = HERE.parent / "src/openai_agents/classic"
REQUIREMENT = (HERE / "classic.txt").read_text(encoding="utf-8").split()[0]


def sources() -> dict[Path, str]:
    files = {}
    for line in (HERE / "classic.sha256").read_text(encoding="utf-8").splitlines():
        digest, name = line.split("  ")
        if not re.fullmatch(r"(?:\w+/)*\w+\.py", name) or Path(name) in files:
            raise ValueError(f"Invalid Classic module path: {name}")
        files[Path(name)] = digest
    return files


def missing_files() -> dict[Path, str]:
    missing = {}
    root = CLASSIC.resolve()
    for name, digest in sources().items():
        path = root / name
        if not path.resolve().is_relative_to(root):
            raise ValueError(f"Classic module outside the package: {name}")
        if not path.is_file():
            missing[name] = digest
        elif hashlib.sha256(path.read_bytes()).hexdigest() != digest:
            raise ValueError(
                f"Modified Classic module: {path}. See CONTRIBUTING.md to keep or restore it."
            )
    return missing


def prepare(source: Path | None = None) -> None:
    # A source distribution already contains all modules, including the release files.
    missing = missing_files()
    if not missing:
        return
    if source is None:
        try:
            release = distribution("openai-agents")
        except PackageNotFoundError as error:
            raise RuntimeError(f"Build in isolation with {REQUIREMENT}") from error
        if f"openai-agents=={release.version}" != REQUIREMENT:
            raise RuntimeError(f"Build in isolation with {REQUIREMENT}")
        source = Path(release.locate_file("agents"))

    checked = {}
    for name, digest in missing.items():
        data = (source / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError(f"Classic release checksum mismatch: {name}")
        checked[CLASSIC / name] = data

    for path, data in checked.items():
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("xb") as output:
            output.write(data)


if __name__ == "__main__":
    if sys.argv[1:] == ["--check"]:
        if missing_files():
            raise SystemExit(
                "Missing Classic modules. Run uv sync --reinstall-package openai-agents."
            )
        ignored = (HERE.parent / "src/.gitignore").read_text(encoding="utf-8").splitlines()
        expected = [f"/openai_agents/classic/{name.as_posix()}" for name in sources()]
        if [line for line in ignored if not line.startswith("#")] != expected:
            raise SystemExit("Keep src/.gitignore in sync with build_support/classic.sha256.")
    else:
        prepare(Path(sys.argv[1]))
