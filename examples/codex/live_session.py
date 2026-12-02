import asyncio
import sys
from collections.abc import Awaitable, Callable
from pathlib import Path
from tempfile import TemporaryDirectory

from openai_agents import Agent
from openai_agents.codex import RunResult, function_tool
from openai_agents.codex.testing import mock_responses


async def serve_client(action: str, handle: Callable[[str], Awaitable[str]]) -> None:
    client = await asyncio.create_subprocess_exec(
        sys.executable,
        "-I",
        __file__,
        action,
        stdin=asyncio.subprocess.PIPE,
        stdout=asyncio.subprocess.PIPE,
    )
    try:
        assert client.stdout is not None
        request = (await client.stdout.readline()).decode().strip()
        reply = await handle(request)
        await client.communicate((reply + "\n").encode())
        if client.returncode:
            raise RuntimeError("Client failed")
    finally:
        if client.returncode is None:
            client.kill()
            await client.wait()


async def owner() -> None:
    started = asyncio.Event()
    release = asyncio.Event()
    calls = 0
    job: asyncio.Task[RunResult] | None = None

    @function_tool
    async def prepare_report() -> str:
        """Prepare a report for the requesting client."""
        nonlocal calls
        calls += 1
        started.set()
        await release.wait()
        return "Ready"

    agent = Agent(model="fixture", tools=[prepare_report])
    async with agent.session(environment=None) as session:

        async def handle(action: str) -> str:
            nonlocal job
            if action == "start" and job is None:
                job = asyncio.create_task(session.run("Prepare the report."))
                await started.wait()
                return "Started"
            if action == "result" and job is not None:
                result = await job
                if result.output_text is None:
                    raise ValueError("Missing report")
                return result.output_text
            raise ValueError("Unexpected request")

        try:
            await serve_client("start", handle)
            assert job is not None and not job.done()
            release.set()
            await serve_client("result", handle)
            assert calls == 1
        finally:
            release.set()
            if job is not None:
                await job


def main() -> None:
    with TemporaryDirectory() as folder, mock_responses(Path(folder)) as model:
        model.call("prepare_report", {})
        model.reply("Report ready")
        asyncio.run(asyncio.wait_for(owner(), timeout=30))
    print("Two clients, one tool call.")


if __name__ == "__main__":
    if len(sys.argv) == 1:
        main()
    else:
        action = sys.argv[1]
        print(action, flush=True)
        reply = input()
        if reply != {"start": "Started", "result": "Report ready"}[action]:
            raise RuntimeError("Unexpected reply")
        print(reply, file=sys.stderr)
