"""Check the GitHub example without public services or a JavaScript runtime."""

from __future__ import annotations

import hashlib
import json
import subprocess
from pathlib import Path
from typing import Any

import httpx2
import pytest

from agents.components import Skill
from examples.components import github_skill as demo


@pytest.fixture
def skill(tmp_path: Path) -> Skill:
    (tmp_path / "SKILL.md").write_text("---\nname: docs\ndescription: Research\n---\nCheck guides.")
    script = tmp_path / demo.SCRIPT
    script.parent.mkdir()
    script.write_bytes(b"fixture")
    return Skill.from_directory(tmp_path, resources=True)


def test_helper_change_stops_before_execution(
    skill: Skill, monkeypatch: pytest.MonkeyPatch
) -> None:
    def unexpected(*args: Any, **kwargs: Any) -> None:
        pytest.fail("Unreviewed script reached the subprocess boundary.")

    monkeypatch.setattr(subprocess, "run", unexpected)
    with pytest.raises(ValueError, match="helper changed"):
        demo.resolve_latest(skill, "Current guide")


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [False, True])
async def test_lookup_uses_only_official_guides(
    skill: Skill, monkeypatch: pytest.MonkeyPatch, external: bool
) -> None:
    guide = demo.DOCS + "guides/model.md"
    latest = demo.DOCS + "guides/latest-model.md"
    links = {
        "model": "example",
        "migrationGuideUrl": ("https://other.invalid/" if external else guide) + "#migration",
        "promptingGuideUrl": guide + "#prompting",
    }
    requests: list[str] = []
    workspaces: list[Path] = []

    def serve(request: httpx2.Request) -> httpx2.Response:
        requests.append(str(request.url))
        return httpx2.Response(200, text="Model index" if str(request.url) == latest else "Advice")

    def execute(command: list[str], *, cwd: Path, env: dict[str, str], **kwargs: Any) -> Any:
        workspaces.append(cwd)
        assert set(env) == {"DENO_DIR", "DENO_NO_UPDATE_CHECK"}
        assert "--allow-read=guide.md" in command and "--no-prompt" in command
        assert not any(arg.startswith("--allow-net") for arg in command)
        assert (cwd / "guide.md").read_text() == "Model index"
        assert (cwd / "resolve.cjs").read_bytes() == b"fixture"
        return subprocess.CompletedProcess(command, 0, stdout=json.dumps(links).encode())

    monkeypatch.setattr(demo, "SCRIPT_SHA256", hashlib.sha256(b"fixture").hexdigest())
    monkeypatch.setattr(demo.shutil, "which", lambda _: "/mock/deno")
    monkeypatch.setattr(subprocess, "run", execute)
    async with httpx2.AsyncClient(transport=httpx2.MockTransport(serve)) as client:
        if external:
            with pytest.raises(ValueError, match="official OpenAI"):
                await demo.research(skill, client)
            assert requests == [latest]
        else:
            report = json.loads(await demo.research(skill, client))
            assert report == {"latest": links, "guides": {guide: "Advice"}}
            assert requests == [latest, guide]
    assert len(workspaces) == 1 and not workspaces[0].exists()
