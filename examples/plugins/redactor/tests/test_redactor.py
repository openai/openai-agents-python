"""Run these tests against the installed wheel without credentials or a model service."""

from __future__ import annotations

import asyncio
import unittest
from collections.abc import AsyncIterator
from importlib.metadata import version

from example_redactor import redact
from openai.types.responses import ResponseOutputMessage, ResponseOutputRefusal, ResponseOutputText

from agents import (
    Agent,
    AssistantTextPart,
    ModelRefusalError,
    Plugin,
    PluginContext,
    RunConfig,
    Runner,
    SQLiteSession,
)
from agents.testing import ScriptedModel, assistant_message


async def chunks(*parts: str) -> AsyncIterator[str]:
    for part in parts:
        yield part


class RedactorTests(unittest.IsolatedAsyncioTestCase):
    async def test_default_protects_assistant_text_before_delivery_and_storage(self) -> None:
        plugin = redact("TICKET-42")
        self.assertEqual(plugin.version, version("agents-example-redactor"))
        message = ResponseOutputMessage(
            id="answer",
            role="assistant",
            status="completed",
            type="message",
            content=[
                ResponseOutputText(type="output_text", annotations=[], text=part)
                for part in ("See TIC", "KET-", "42.")
            ],
        )
        model = ScriptedModel([[message]])
        agent = Agent(name="support", model=model, plugins=[plugin])
        session = SQLiteSession("example")
        self.addCleanup(session.close)
        result = Runner.run_streamed(
            agent, "Test", session=session, run_config=RunConfig(tracing_disabled=True)
        )
        self.assertEqual("".join([part async for part in result.stream_text()]), "See [redacted].")
        self.assertEqual(result.final_output, "See [redacted].")
        self.assertNotIn("TICKET", str(await session.get_items()))
        self.assertNotIn("TIC", str(result.raw_responses))

    async def test_refusal_error_and_events_use_the_filtered_value(self) -> None:
        message = ResponseOutputMessage(
            id="denied",
            role="assistant",
            status="completed",
            type="message",
            content=[ResponseOutputRefusal(type="refusal", refusal="Cannot show TICKET-42.")],
        )
        agent = Agent(name="support", model=ScriptedModel([[message]]))
        config = RunConfig(plugins=[redact("TICKET-42")], tracing_disabled=True)
        result = Runner.run_streamed(agent, "Test", run_config=config)
        with self.assertRaises(ModelRefusalError) as refusal:
            async for event in result.stream_events():
                if event.type == "raw_response_event":
                    self.assertNotIn("TICKET", event.data.model_dump_json())
        self.assertEqual(refusal.exception.refusal, "Cannot show [redacted].")

    async def test_mixed_parts_do_not_reveal_the_secret_in_any_reader(self) -> None:
        for reverse in (False, True):
            for texts in (
                ("Here A", "BC."),
                ("Here A", "AB", "CBC."),
                ("Here AB", "A", "CBC."),
                ("Here AB", "skip", "C."),
                ("Here AB", "x", "D."),
            ):
                with self.subTest(reverse=reverse, texts=texts):
                    content: list[ResponseOutputText | ResponseOutputRefusal] = []
                    for index, value in enumerate(texts):
                        if (index % 2 == 1) != reverse:
                            content.append(ResponseOutputRefusal(type="refusal", refusal=value))
                        else:
                            content.append(
                                ResponseOutputText(type="output_text", text=value, annotations=[])
                            )
                    message = ResponseOutputMessage(
                        id="mixed",
                        role="assistant",
                        status="completed",
                        type="message",
                        content=content,
                    )
                    agent = Agent(
                        name="support",
                        model=ScriptedModel([[message]]),
                        plugins=[redact("ABC", "#")],
                    )
                    result = Runner.run_streamed(
                        agent,
                        "Test",
                        run_config=RunConfig(tracing_disabled=True),
                        error_handlers={"model_refusal": lambda data: data.error.refusal},
                    )
                    deltas = []
                    async for event in result.stream_events():
                        if event.type == "raw_response_event" and event.data.type in (
                            "response.output_text.delta",
                            "response.refusal.delta",
                        ):
                            deltas.append(event.data.delta)

                    self.assertEqual(len(deltas), len(texts))
                    for view in (deltas, deltas[::2], deltas[1::2]):
                        self.assertNotIn("ABC", "".join(view))
                    self.assertNotIn("ABC", result.final_output)
                    self.assertTrue(deltas[0].startswith("Here "))
                    self.assertTrue(deltas[-1].endswith("."))
                    if texts[-1] == "D.":
                        self.assertEqual(deltas, list(texts))
                    else:
                        self.assertIn("#", "".join(deltas))

    async def test_installed_plugin_changes_only_client_text(self) -> None:
        plugin = redact("TICKET-42", client_only=True)
        self.assertEqual(plugin.version, version("agents-example-redactor"))
        original = "See TICKET-42."
        agent = Agent(
            name="support",
            model=ScriptedModel([[assistant_message(original)]]),
            plugins=[plugin],
        )
        result = Runner.run_streamed(agent, "Test", run_config=RunConfig(tracing_disabled=True))
        self.assertEqual("".join([part async for part in result.stream_text()]), "See [redacted].")
        self.assertEqual(result.final_output, original)

    async def test_replacement_across_every_split(self) -> None:
        for secret, text in [
            ("abc", "ababcabcab"),
            ("aba", "ababa"),
            ("🍏", "🍏🍏"),
            ("東京", "旅 東京! 東"),
            ("xyz", ""),
        ]:
            transform = redact(secret, "<hidden>", client_only=True).transform_text
            protect = redact(secret, "<hidden>").filter_assistant_parts
            assert transform is not None
            assert protect is not None
            context = PluginContext(None, "support", 1, True, False, {})
            for split in range(len(text) + 1):
                with self.subTest(text=text, split=split):
                    stream = chunks(text[:split], "", text[split:])
                    actual = "".join([part async for part in transform(stream)])
                    self.assertEqual(actual, text.replace(secret, "<hidden>"))
                    parts = (text[:split], "", text[split:])
                    protected = protect(
                        context,
                        tuple(AssistantTextPart("output_text", text_part) for text_part in parts),
                    )
                    self.assertEqual(len(protected), len(parts))
                    self.assertEqual("".join(protected), actual)

    async def test_interleaved_streams_emit_safe_text_before_reading_more(self) -> None:
        transform = redact("TICKET-42", client_only=True).transform_text
        assert transform is not None
        first = transform(chunks("one TIC", "KET-", "42"))
        second = transform(chunks("two TI", "me"))
        self.assertEqual(await anext(first), "one ")
        self.assertEqual(await anext(second), "two ")
        self.assertEqual([part async for part in first], ["[redacted]"])
        self.assertEqual([part async for part in second], ["TIme"])

    async def test_failure_discards_partial_match(self) -> None:
        async def interrupted() -> AsyncIterator[str]:
            yield "See TICKET-"
            raise RuntimeError("Stream failed")

        transform = redact("TICKET-42", client_only=True).transform_text
        assert transform is not None
        stream = transform(interrupted())
        self.assertEqual(await anext(stream), "See ")
        with self.assertRaisesRegex(RuntimeError, "Stream failed"):
            await anext(stream)

    async def test_cancelled_observer_never_flushes_a_partial_match(self) -> None:
        async def stop(ctx, output):
            raise asyncio.CancelledError

        agent = Agent(
            name="support",
            model=ScriptedModel([[assistant_message("See TIC")]]),
            plugins=[
                Plugin(name="review", version="1", before_output=stop),
                redact("TICKET-42", client_only=True),
            ],
        )
        result = Runner.run_streamed(agent, "Test", run_config=RunConfig(tracing_disabled=True))
        delivered = []
        with self.assertRaises(asyncio.CancelledError):
            async for part in result.stream_text():
                delivered.append(part)
        self.assertNotIn("TIC", "".join(delivered))

    def test_rejects_empty_value_and_markers_that_can_reveal_it(self) -> None:
        with self.assertRaises(ValueError):
            redact("")
        for marker in ("", "a", "b", "<ab>"):
            with self.subTest(marker=marker), self.assertRaises(ValueError):
                redact("ab", marker)
