"""Hand a conversation from one Python worker to another through a JSON file.

Set OPENAI_API_KEY and run from the SDK root in the native wheel environment.
    python tests/fixtures/codex_session/resume_after_shutdown.py
"""

import asyncio
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from _model import model_name

from agents.models._codex_sandbox import local_sandbox
from agents.models._codex_session.agent import Agent
from agents.models._codex_session.result import ConversationState


async def save(state_file: Path) -> None:
    agent = Agent(model=model_name())
    with TemporaryDirectory() as directory:
        async with (
            local_sandbox(directory) as box,
            agent.session(sandbox=box) as session,
        ):
            await session.run(
                "For my sales reports, sum amount only where channel is 'kiosk' and "
                "status is 'paid'. This excludes refunds. "
                "Remember the rule for the next batch."
            )
            snapshot = session.snapshot()
            assert snapshot is not None
            state_file.write_text(snapshot.to_json(), encoding="utf-8")
            print(f"Saved thread {snapshot.thread_id}.")


async def resume(state_file: Path) -> None:
    state = ConversationState.from_json(state_file.read_bytes())
    agent = Agent(model=model_name())
    with TemporaryDirectory() as directory:
        Path(directory, "orders.csv").write_text(
            "channel,status,amount\nkiosk,paid,17\nweb,paid,40\nkiosk,refunded,9\nkiosk,paid,6\n"
        )
        async with (
            local_sandbox(directory) as box,
            agent.session(sandbox=box, state=state) as session,
        ):
            result = await session.run(
                "Read the new orders.csv. What's the total under my reporting rule? "
                "Reply with just the integer."
            )
        if result.state.thread_id != state.thread_id:
            raise ValueError("Expected to resume the saved thread")
        if (result.final_output or "").strip() != "23":
            raise ValueError(f"Expected a total of 23, got {result.final_output!r}")
        print(f"Resumed thread {state.thread_id}. Verified total: {result.final_output}.")


def main() -> None:
    if len(sys.argv) == 3:
        worker = {"save": save, "resume": resume}[sys.argv[1]]
        asyncio.run(worker(Path(sys.argv[2])))
        return

    with TemporaryDirectory() as directory:
        state_file = Path(directory, "conversation.json")
        for step in ("save", "resume"):
            subprocess.run([sys.executable, __file__, step, state_file], check=True)


if __name__ == "__main__":
    main()
