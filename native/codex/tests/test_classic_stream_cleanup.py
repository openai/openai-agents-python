"""Check stream ownership when a caller cancels an in-flight read or close."""

import asyncio
from types import SimpleNamespace

import pytest
from openai.types.chat import ChatCompletionChunk

from openai_agents.classic import ModelSettings, OpenAIChatCompletionsModel
from openai_agents.classic.models.interface import ModelTracing


@pytest.mark.parametrize("cancel_during", ["read", "close"])
def test_cancellation_leaves_one_provider_close_running(cancel_during):
    async def run():
        reading = asyncio.Event()
        closing = asyncio.Event()
        release = asyncio.Event()
        closed = asyncio.Event()
        calls = []

        # A scripted model cannot suspend a provider's close independently of the caller.
        class ProviderStream:
            async def __aiter__(self):
                reading.set()
                if cancel_during == "read":
                    await release.wait()
                yield ChatCompletionChunk(
                    id="chunk",
                    created=0,
                    model="test",
                    object="chat.completion.chunk",
                    choices=[{"index": 0, "delta": {"content": "Hello"}, "finish_reason": "stop"}],
                )

            async def aclose(self):
                calls.append("close")
                closing.set()
                await release.wait()
                closed.set()

        async def create(**_kwargs):
            return ProviderStream()

        client = SimpleNamespace(
            base_url="https://provider.example/v1",
            chat=SimpleNamespace(completions=SimpleNamespace(create=create)),
        )
        model = OpenAIChatCompletionsModel("test", client)

        async def consume():
            async for _ in model.stream_response(
                None,
                "hello",
                ModelSettings(),
                [],
                None,
                [],
                ModelTracing.DISABLED,
                previous_response_id=None,
                conversation_id=None,
                prompt=None,
            ):
                pass

        consumer = asyncio.create_task(consume())
        try:
            await asyncio.wait_for((reading if cancel_during == "read" else closing).wait(), 5)
            consumer.cancel()
            with pytest.raises(asyncio.CancelledError):
                await asyncio.wait_for(asyncio.shield(consumer), 5)
            await asyncio.wait_for(closing.wait(), 5)
            assert not closed.is_set()
            release.set()
            await asyncio.wait_for(closed.wait(), 5)
            assert calls == ["close"]
        finally:
            release.set()
            consumer.cancel()
            await asyncio.gather(consumer, return_exceptions=True)

    asyncio.run(run())
