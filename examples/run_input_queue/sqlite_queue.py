"""Use a local SQLite file from separate processes on one machine."""

from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from agents.run_input_queue.sqlite import SQLiteRunInputQueue

from ._scenario import check_storage, demo, send


async def main() -> None:
    if len(sys.argv) == 4:
        await send(SQLiteRunInputQueue(sys.argv[2], db_path=sys.argv[1]), sys.argv[3])
        return
    with TemporaryDirectory() as directory:
        path = Path(directory) / "example.db"
        await check_storage(
            SQLiteRunInputQueue("probe", db_path=path), SQLiteRunInputQueue("other", db_path=path)
        )
        print("SQLiteRunInputQueue | separate sender processes | polling")
        for streamed in (False, True):
            run_id = uuid4().hex
            queue = SQLiteRunInputQueue(run_id, db_path=path)
            sender = ("examples.run_input_queue.sqlite_queue", str(path), run_id)
            await asyncio.wait_for(demo(queue, streamed, sender), 30)


if __name__ == "__main__":
    asyncio.run(main())
