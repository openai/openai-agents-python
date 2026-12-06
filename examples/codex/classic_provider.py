"""Run Classic models through Agent(provider=...) without network or native execution.

Run this file from a checkout with the SDK dependencies available. The mock HTTP
transport supplies synthetic Chat Completions responses for all three examples.
Replace the client with your own trusted client to use a live provider. Keep
resume_key stable for the same account and route policy; change it when those
bindings change. The application owns client and resolver shutdown.

expected_adapter_model asserts the resolved adapter identifier. It does not
rewrite requests: MultiProvider may strip a resolver prefix, while adapters
retain their own provider and deployment naming rules.
"""

import asyncio
import json
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import httpx2
from openai import AsyncOpenAI

from openai_agents import Agent
from openai_agents.classic import MultiProvider
from openai_agents.classic.models.openai_chatcompletions import OpenAIChatCompletionsModel
from openai_agents.classic.tracing.provider import DefaultTraceProvider
from openai_agents.classic.tracing.setup import set_trace_provider
from openai_agents.codex import ClassicProvider, ConversationState, ModelRoute


@asynccontextmanager
async def offline_client() -> AsyncIterator[AsyncOpenAI]:
    def respond(request: httpx2.Request) -> httpx2.Response:
        body = json.loads(request.content)
        assert body["model"] == "demo-model"
        return httpx2.Response(
            200,
            json={
                "id": "synthetic-response",
                "object": "chat.completion",
                "created": 1,
                "model": body["model"],
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": "Offline answer"},
                    }
                ],
            },
        )

    async with AsyncOpenAI(
        api_key="synthetic",
        base_url="https://example.invalid/v1",
        http_client=httpx2.AsyncClient(transport=httpx2.MockTransport(respond), trust_env=False),
    ) as client:
        yield client


async def single_model() -> str:
    async with offline_client() as client:
        model = OpenAIChatCompletionsModel(model="demo-model", openai_client=client)
        provider = ClassicProvider.from_model(
            model,
            name="assistant",
            expected_adapter_model="demo-model",
            resume_key="demo-account",
            model_settings={"temperature": 0.2},
        )
        # Agent keeps a string model name, exactly matching the granted name.
        result = await Agent(model="assistant").run("Hello", provider=provider)
        assert result.final_output is not None
        return result.final_output


async def multi_provider() -> str:
    async with offline_client() as client:
        resolver = MultiProvider(openai_use_responses=False, openai_client=client)
        provider = ClassicProvider(
            model_provider=resolver,
            resume_key="demo-account",
            routes=(ModelRoute(name="openai/demo-model", expected_adapter_model="demo-model"),),
        )
        try:
            # MultiProvider strips "openai/"; this asserts the returned adapter identifier.
            # expected_adapter_model does not select or rewrite the wire model.
            result = await Agent(model="openai/demo-model").run("Hello", provider=provider)
            assert result.final_output is not None
            return result.final_output
        finally:
            await resolver.aclose()


async def restart() -> str:
    app = Agent(model="assistant")
    async with offline_client() as client:
        provider = ClassicProvider.from_model(
            OpenAIChatCompletionsModel(model="demo-model", openai_client=client),
            name="assistant",
            expected_adapter_model="demo-model",
            resume_key="demo-account",
        )
        first = await app.run("Remember this conversation", provider=provider)
        saved = first.state.to_json()

    # A restarted process supplies fresh clients and the same route name and resume key.
    async with offline_client() as client:
        rebound = ClassicProvider.from_model(
            OpenAIChatCompletionsModel(model="demo-model", openai_client=client),
            name="assistant",
            expected_adapter_model="demo-model",
            resume_key="demo-account",
        )
        result = await app.run(
            "Continue", state=ConversationState.from_json(saved), provider=rebound
        )
        assert result.state["sdk_settings"]["agent"]["model"] == "assistant"
        assert result.final_output is not None
        return result.final_output


async def main() -> None:
    # The offline example has no tracing exporter or background network client.
    set_trace_provider(DefaultTraceProvider())
    print("Single model:", await single_model())
    print("MultiProvider:", await multi_provider())
    print("Restart:", await restart())


if __name__ == "__main__":
    asyncio.run(main())
