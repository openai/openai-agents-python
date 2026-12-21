"""Regression checks that exercise the installed distributions."""

import asyncio
import unittest

from app import Access, install, read_once
from demo_redact import redact, redact_assistant
from fixtures import SECRET, local_recorder

from agents import Agent


class PluginChecks(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        local_recorder()

    def test_assistant_mask(self):
        with self.assertRaises(ValueError):
            redact_assistant("")
        replace = redact_assistant(SECRET).filter_assistant_text
        self.assertEqual(replace(SECRET * 2), "[redacted][redacted]")
        self.assertEqual(replace("public"), "public")
        with self.assertRaises(ValueError):
            redact_assistant("redacted").filter_assistant_text("redacted")

    async def test_repeated_split_values(self):
        transform = redact(SECRET).transform_text
        sample = f"before {SECRET}{SECRET} after SY"

        async def chunks(split):
            yield sample[:split]
            yield sample[split:]

        for i in range(len(sample) + 1):
            parts = [text async for text in transform(chunks(i))]
            self.assertEqual("".join(parts), "before [redacted][redacted] after SY")

    async def test_error_then_retry(self):
        replies = iter(["unavailable", "record/ok"])

        async def read(access, key):
            return next(replies)

        agent, cache = install(Agent(name="Demo"), read)
        values = [await read_once(agent, cache, Access("A")) for _ in range(3)]
        self.assertEqual(values, ["unavailable", "record/ok", "record/ok"])

    async def test_parallel_reads(self):
        calls = []
        started = asyncio.Event()
        finish = asyncio.Event()

        async def read(access, key):
            calls.append(key)
            started.set()
            await finish.wait()
            return "record/ok"

        agent, cache = install(Agent(name="Demo"), read)
        task = asyncio.gather(*(read_once(agent, cache, Access("A")) for _ in range(2)))
        try:
            await asyncio.wait_for(started.wait(), timeout=5)
        finally:
            finish.set()
        self.assertEqual(await task, ["record/ok", "record/ok"])
        self.assertEqual(calls, ["42"])
