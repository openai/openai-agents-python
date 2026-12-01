"""Fix a shipping bug in a temporary local sandbox.

Set OPENAI_API_KEY and run from the SDK root in the native wheel environment.
    python tests/fixtures/codex_session/local_single_turn.py
"""

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from _model import model_name
from codex_cli_bin import bundled_codex_path

from agents.models._codex_sandbox import local_sandbox
from agents.models._codex_session.agent import Agent

PROJECT = Path(__file__).with_name("shipping")


async def main() -> None:
    agent = Agent(model=model_name())
    check = (PROJECT / "check_shipping.py").read_text()
    with TemporaryDirectory() as directory:
        for source in PROJECT.glob("*.py"):
            shutil.copy(source, directory)

        async with local_sandbox(directory) as box:
            result = await agent.run(
                "Run python3 check_shipping.py, fix the bug in shipping.py, and rerun the check.",
                sandbox=box,
            )
            print(result.final_output)

        # Run the original check against the edited module in a fresh sandbox.
        await asyncio.to_thread(
            subprocess.run,
            [bundled_codex_path(), "sandbox", "--", sys.executable, "-EB", "-c", check],
            cwd=directory,
            env={"PATH": os.environ["PATH"]},
            check=True,
            timeout=15,
        )
        print("Verified shipping fees below, at, and above $50.")


if __name__ == "__main__":
    asyncio.run(main())
