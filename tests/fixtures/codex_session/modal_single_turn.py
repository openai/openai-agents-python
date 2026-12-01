"""Fix the same shipping bug as local_single_turn.py on a fresh Modal VM.

Install modal>=1.6,<2 in the native wheel environment. Set OPENAI_API_KEY,
MODAL_TOKEN_ID and MODAL_TOKEN_SECRET, then run from the SDK root.
    python tests/fixtures/codex_session/modal_single_turn.py
"""

import asyncio
from pathlib import Path

import modal
from _model import model_name

from agents.extensions._codex_modal import modal_sandbox
from agents.models._codex_session.agent import Agent

PROJECT = Path(__file__).with_name("shipping")


async def main() -> None:
    agent = Agent(model=model_name())
    check = (PROJECT / "check_shipping.py").read_text()
    async with modal_sandbox() as box:
        print(f"Started Modal sandbox {box.id}")
        remote = await modal.Sandbox.from_id.aio(box.id)
        try:
            for source in PROJECT.glob("*.py"):
                await remote.filesystem.copy_from_local.aio(source, f"{box.cwd}/{source.name}")

            result = await agent.run(
                "Run python3 check_shipping.py, fix the bug in shipping.py, and rerun the check.",
                sandbox=box,
            )
            print(result.final_output)

            process = await remote.exec.aio("python3", "-EB", "-c", check, workdir=str(box.cwd))
            if await process.wait.aio() != 0:
                raise RuntimeError(
                    f"Shipping check failed on Modal: {await process.stderr.read.aio()}"
                )
        finally:
            await remote.detach.aio()
    print("Verified shipping fees on Modal and shut down the sandbox.")


if __name__ == "__main__":
    asyncio.run(main())
