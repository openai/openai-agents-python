"""Use the in-memory queue on a single event loop."""

import asyncio

from agents.run_input_queue import InMemoryRunInputQueue

from ._scenario import demo


async def main() -> None:
    print("InMemoryRunInputQueue | same event loop | no polling")
    for streamed in (False, True):
        await asyncio.wait_for(demo(InMemoryRunInputQueue(), streamed), 10)


if __name__ == "__main__":
    asyncio.run(main())
