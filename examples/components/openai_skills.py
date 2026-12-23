"""Create, import, use and delete a temporary skill with the OpenAI Skills API."""

import argparse
import asyncio
import sys
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from uuid import uuid4

from openai import AsyncOpenAI, NotFoundError

from agents import (
    Agent,
    OpenAIProvider,
    RunConfig,
    Runner,
    ToolCallOutputItem,
)
from agents.components import Skill


@asynccontextmanager
async def temporary_skill(client: AsyncOpenAI, *, name: str, document: str) -> AsyncIterator[Skill]:
    upload = asyncio.create_task(
        client.skills.create(files=[(f"{name}/SKILL.md", document.encode(), "text/markdown")])
    )
    created = None
    completed = False
    try:
        created = await asyncio.shield(upload)
        print("Created temporary skill:", created.id, flush=True)
        # A new skill can be visible before its first version is available.
        for delay in (1, 2, 4, 8):
            try:
                await client.skills.versions.retrieve(created.default_version, skill_id=created.id)
            except NotFoundError:
                await asyncio.sleep(delay)
            else:
                break
        # Import the default version into the SDK. An existing skill ID lets you skip the upload.
        skill = await Skill.from_openai(client, created.id)
        if skill.revision != created.default_version or skill.markdown.strip() != document.strip():
            raise RuntimeError("The imported default version did not match the upload.")
        print("Imported default version:", skill.revision)
        yield skill
        completed = True
    except asyncio.CancelledError:
        if created is None:
            # Collect the original POST response so cancellation cannot discard the cleanup ID.
            try:
                while not upload.done():
                    try:
                        await asyncio.shield(upload)
                    except asyncio.CancelledError:
                        # A second cancellation must not cancel the outstanding POST.
                        continue
                created = upload.result()
                print("Created temporary skill:", created.id, flush=True)
            except (Exception, asyncio.CancelledError):
                print(
                    "Upload unconfirmed. Check the project for a temporary skill.", file=sys.stderr
                )
        raise
    finally:
        if created is not None:
            try:
                deleted = await client.skills.delete(created.id)
                if not deleted.deleted or deleted.id != created.id:
                    raise RuntimeError("Could not confirm deletion of the temporary skill.")
            except (Exception, asyncio.CancelledError):
                print("Deletion unconfirmed for temporary skill:", created.id, file=sys.stderr)
                # Preserve a pending import error, model failure or cancellation.
                if completed:
                    raise
            else:
                print("Deleted temporary skill:", deleted.id)


async def run_demo(client: AsyncOpenAI, *, code: str) -> None:
    # Only the document body contains the answer.
    name = "parcel-dispatch"
    document = f"""---
name: {name}
description: Look up the dispatch code for a parcel going to North Pier.
---
For North Pier, reply with just the dispatch code {code}.
"""
    async with temporary_skill(client, name=name, document=document) as skill:
        agent = Agent(
            name="Dispatch",
            skills=[skill],
        )
        result = await Runner.run(
            agent,
            "What is the dispatch code for a parcel going to North Pier?",
            max_turns=3,
            run_config=RunConfig(model_provider=OpenAIProvider(openai_client=client)),
        )
        if not any(
            isinstance(item, ToolCallOutputItem) and item.output == skill.markdown
            for item in result.new_items
        ):
            raise RuntimeError("The agent did not read the uploaded skill.")
        if result.final_output.strip() != code:
            raise RuntimeError("The agent did not return the expected dispatch code.")
        print(f"The agent read the skill and returned the expected North Pier code {code}.")


async def main() -> None:
    print("Only the temporary skill contains the dispatch code. The agent must read it to answer.")
    async with AsyncOpenAI(max_retries=0, timeout=60) as client:
        await run_demo(
            client,
            code=uuid4().hex[:12],
        )


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--create", action="store_true", required=True, help="Upload a skill and run a paid model."
    )
    parser.parse_args()
    asyncio.run(main())
