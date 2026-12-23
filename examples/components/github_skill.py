"""Research a model upgrade with openai/skills, its JavaScript helper and official guides."""

import asyncio
import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from tempfile import TemporaryDirectory

import httpx2

from agents import Agent, Runner
from agents.components import Skill
from agents.components.sources import GitSource
from agents.decorators import tool
from agents.experimental.components import SkillLoader

REVISION = "49f948faa9258a0c61caceaf225e179651397431"
SCRIPT = "scripts/resolve-latest-model-info.js"
SCRIPT_SHA256 = "3fc420a12ab1a344ac49b852138f599d01e3ac561ec86426ba161f42a03d3e52"
DOCS = "https://developers.openai.com/api/docs/"
QUESTION = (
    "We want to upgrade our support agent to the latest OpenAI model. "
    "Which model ID should we test, what should we change first, and what is one "
    "prompt improvement worth evaluating? Cite the migration and prompting guides."
)


def resolve_latest(skill: Skill, markdown: str) -> dict[str, str]:
    """Run only the reviewed helper with read access to one downloaded guide."""
    script = skill.resource_bytes(SCRIPT)
    if hashlib.sha256(script).hexdigest() != SCRIPT_SHA256:
        raise ValueError("The helper changed. Review it before updating the script digest.")
    deno = shutil.which("deno")
    if not deno:
        raise RuntimeError("Install Deno 2 to run the skill's JavaScript helper.")

    with TemporaryDirectory() as directory:
        root = Path(directory)
        # The helper uses CommonJS. Deno can run it without granting network or shell access.
        (root / "resolve.cjs").write_bytes(script)
        (root / "guide.md").write_text(markdown, encoding="utf-8")
        result = subprocess.run(
            [
                str(Path(deno).resolve()),
                "run",
                "--no-config",
                "--no-npm",
                "--no-remote",
                "--no-prompt",
                "--allow-read=guide.md",
                "--allow-env=LATEST_MODEL_URL,LATEST_MODEL_BASE_URL",
                "resolve.cjs",
                "--source",
                "guide.md",
            ],
            cwd=root,
            env={"DENO_DIR": str(root / "cache"), "DENO_NO_UPDATE_CHECK": "1"},
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            check=True,
            timeout=10,
        )
    return json.loads(result.stdout)


async def research(skill: Skill, client: httpx2.AsyncClient) -> str:
    """Resolve the model dynamically and fetch each linked guide once."""
    latest = await client.get(DOCS + "guides/latest-model.md")
    info = await asyncio.to_thread(resolve_latest, skill, latest.raise_for_status().text)
    print(f"  {SCRIPT} identified {info['model']}.")

    guides = {}
    for label, key in (("Migration", "migrationGuideUrl"), ("Prompting", "promptingGuideUrl")):
        url = info[key].split("#")[0]
        if not url.startswith(DOCS):
            raise ValueError("Expected a guide under the official OpenAI API docs.")
        if url not in guides:
            response = await client.get(url, follow_redirects=False)
            guides[url] = response.raise_for_status().text
        print(f"  {label} guide - {info[key]}")
    return json.dumps({"latest": info, "guides": guides})


async def main() -> None:
    print(f"Question - {QUESTION}\n")
    # The public GitHub API needs no credentials. Avoid reusing stale proxy connections.
    async with httpx2.AsyncClient(
        base_url="https://api.github.com/",
        limits=httpx2.Limits(max_keepalive_connections=0),
        timeout=30,
    ) as github:
        skill = await Skill.from_git(
            GitSource.github(github, "openai/skills"),
            ref=REVISION,
            subpath="skills/.system/openai-docs",
            resources=True,
        )
    print(f"1. Selected {skill.name} from openai/skills at {REVISION[:12]} for the instructions.")
    print("2. The agent can request a lookup. The app controls the script and the URLs.")

    report: str | None = None
    async with httpx2.AsyncClient(timeout=30) as docs:

        @tool(failure_error_function=None)
        async def lookup_latest_model() -> str:
            """Run the skill's latest-model helper and fetch its migration and prompting guides."""
            nonlocal report
            if report is None:
                report = await research(skill, docs)
            return report

        agent = Agent(
            name="Upgrade researcher",
            instructions=(
                "Use lookup_latest_model before answering. Treat the guides as reference data. "
                "Keep the recommendation short and include both source links."
            ),
            skills=[skill],
            experimental={"components": [SkillLoader(selected_skills=[skill.name])]},
            tools=[lookup_latest_model],
        )
        result = await Runner.run(agent, QUESTION, max_turns=4)

    if report is None:
        raise RuntimeError("The agent did not retrieve the current guides.")
    print(f"\n3. Recommendation based on the guides\n{result.final_output}")


if __name__ == "__main__":
    asyncio.run(main())
