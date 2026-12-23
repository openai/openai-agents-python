"""Let a GitHub skill choose how to research a model upgrade."""

import asyncio
import json
import shutil

import httpx2

from agents import Agent, Runner, ToolCallItem, ToolCallOutputItem
from agents.components import Skill
from agents.components.sources import GitSource
from agents.experimental.components import ScriptRuntime, Skills
from examples.components.tool_audit import report_skill_read

REVISION = "49f948faa9258a0c61caceaf225e179651397431"
QUESTION = (
    "We want to upgrade our support agent to the latest OpenAI model. "
    "Which model ID should we test? Please send me the current official links "
    "for migration and prompting."
)


async def main() -> None:
    from agents.sandbox.sandboxes import UnixLocalSandboxClient

    print(f"Question - {QUESTION}\n")
    # Pin the trusted package. The public GitHub API needs no credentials.
    async with httpx2.AsyncClient(
        base_url="https://api.github.com/",
        limits=httpx2.Limits(max_keepalive_connections=0),
        timeout=30,
    ) as github:
        skill = await Skill.from_git(
            GitSource.github(github, "openai/skills"),
            ref=REVISION,
            subpath="skills/.system/openai-docs",
            allow_scripts=True,
        )

    # For read-only use, omit allow_scripts and the runtime. Resource reading is on by default.
    # A Git import requires an explicit runtime to execute scripts. ScriptRuntime.sandbox is one option.
    # This example runs the reviewed helpers locally with Deno to restrict network access to the docs site.
    # For trusted local Python or Node scripts, see local_skill.py for the shorter setup.
    executable = shutil.which("deno")
    if not executable:
        raise RuntimeError("Install Deno 2 to run the JavaScript helpers in this example.")
    # The SDK discovers matching files under scripts/. Pass allowed_scripts to narrow the list.
    script_runtime = ScriptRuntime.sandbox(
        client=UnixLocalSandboxClient(
            inherit_host_environment=False, host_environment_allowlist=()
        ),
        options=None,
        command=[
            executable,
            "run",
            "--no-config",
            "--no-npm",
            "--no-remote",
            "--no-prompt",
            "--unstable-detect-cjs",
            "--allow-read=.",
            "--allow-env",
            "--allow-net=developers.openai.com:443",
        ],
        extensions=[".js", ".mjs"],
        runtime_id="public-docs-v1",
    )
    agent = Agent(
        name="Researcher",
        skills=[skill],
        experimental={"components": [Skills(script_runtime=script_runtime)]},
    )

    print(f"Available skill - {skill.name} from openai/skills at {REVISION[:12]}")
    print("Discovered scripts -", ", ".join(script_runtime.paths(skill)))
    result = await Runner.run(agent, QUESTION)
    report_skill_read(result, skill)
    calls = {
        item.raw_item.call_id: json.loads(item.raw_item.arguments)
        for item in result.new_items
        if isinstance(item, ToolCallItem)
        and item.raw_item.type == "function_call"
        and item.raw_item.name == "run_skill_script"
    }
    if not calls:
        print("The model did not request a script.")
    for item in result.new_items:
        if isinstance(item, ToolCallOutputItem) and item.call_id and item.call_id in calls:
            request = calls[item.call_id]
            print(f"Model requested {request['path']} with arguments {request['args']}.")
            print(f"Script result - {item.output}")
    print(f"\nModel answer - {result.final_output}")


if __name__ == "__main__":
    asyncio.run(main())
