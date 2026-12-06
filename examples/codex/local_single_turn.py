"""Fix a shipping bug in a temporary local sandbox.

Set OPENAI_API_KEY and OPENAI_MODEL, then run from the repository root.
"""

import asyncio
import os
import shutil
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory

from codex_cli_bin import bundled_codex_path

from openai_agents.codex import Agent, local_sandbox

PROJECT = Path(__file__).with_name("shipping")


async def main() -> None:
    agent = Agent(model=os.environ["OPENAI_MODEL"], codex_tools=True)
    check = (PROJECT / "check_shipping.py").read_text()
    with TemporaryDirectory() as directory:
        for source in PROJECT.glob("*.py"):
            shutil.copy(source, directory)

        async with local_sandbox(directory) as box:
            result = await agent.run(
                "Run python3 check_shipping.py, fix the bug in shipping.py, and rerun the check.",
                environment=box,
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
