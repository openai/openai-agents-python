"""Use Chat Completions for an agent or as a session default.

    from openai_agents.codex import Agent, ChatCompletionsProvider

    chat = ChatCompletionsProvider(base_url=endpoint, api_key=key)
    agent = Agent(model=model_id, provider=chat, tool_mode="direct", subagents=False)
    result = await agent.run("Hello.")

Pass a trusted provider again on resume. Pick a model that supports the
input and tools your agent uses. Hosted tools and Code Mode require Responses.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from functools import partial
from typing import Any, cast
from uuid import uuid4

from openai_agents.codex.provider import CallbackProvider, ResponsesProvider


class ChatCompletionsProvider(CallbackProvider):
    """Stream Chat Completions with the SDK's existing Chat converters.

    The application supplies a trusted HTTPS endpoint and key. Loopback HTTP
    is allowed for testing. Each request closes its client when done. The
    endpoint and key stay out of conversation state.
    """

    def __init__(self, *, base_url: str, api_key: str) -> None:
        endpoint = ResponsesProvider(base_url=base_url, api_key=api_key)
        super().__init__(adapter=partial(_stream, endpoint))


async def _stream(
    endpoint: ResponsesProvider, request: dict[str, Any]
) -> AsyncIterator[dict[str, Any]]:
    import httpx2
    from openai import AsyncOpenAI, omit
    from openai.types.chat import (
        ChatCompletionFunctionToolParam,
        ChatCompletionToolChoiceOptionParam,
    )
    from openai.types.responses import Response

    from openai_agents.classic.models.chatcmpl_converter import Converter
    from openai_agents.classic.models.chatcmpl_helpers import HEADERS
    from openai_agents.classic.models.chatcmpl_stream_handler import ChatCmplStreamHandler

    if request.get("previous_response_id") or request.get("conversation"):
        raise ValueError("Chat Completions requires complete client-managed history")
    tools: list[ChatCompletionFunctionToolParam] = []
    for tool in request.get("tools", []):
        if tool.get("type") != "function" or tool.get("namespace"):
            raise ValueError("Chat Completions supports plain function tools only")
        tools.append(
            cast(
                ChatCompletionFunctionToolParam,
                {
                    "type": "function",
                    "function": {
                        key: tool[key]
                        for key in ("name", "description", "parameters", "strict")
                        if key in tool
                    },
                },
            )
        )
    choice = request.get("tool_choice", "auto")
    if isinstance(choice, dict):
        if choice.get("type") != "function" or choice.get("namespace"):
            raise ValueError("Chat Completions supports plain function tool choices only")
        choice = {"type": "function", "function": {"name": choice["name"]}}
    items = []
    for item in request["input"]:
        content = item.get("content")
        if isinstance(content, list):
            converted = []
            for part in content:
                if part.get("type") == "input_audio":
                    url = part.get("audio_url", "")
                    prefix = "data:audio/wav;base64,"
                    if not isinstance(url, str) or not url.startswith(prefix):
                        raise ValueError("Chat Completions audio requires inline WAV input")
                    part = {
                        "type": "input_audio",
                        "input_audio": {"data": url[len(prefix) :], "format": "wav"},
                    }
                converted.append(part)
            item = {**item, "content": converted}
        items.append(item)
    messages = Converter.items_to_messages(
        items,
        model=request["model"],
        base_url=endpoint.base_url,
        strict_feature_validation=True,
    )
    if request.get("instructions"):
        messages.insert(0, {"role": "system", "content": request["instructions"]})
    settings: dict[str, Any] = {}
    for key in ("temperature", "top_p", "parallel_tool_calls"):
        if key in request:
            settings[key] = request[key]
    if request.get("max_output_tokens") is not None:
        settings["max_completion_tokens"] = request["max_output_tokens"]
    reasoning = request.get("reasoning") or {}
    if reasoning.get("effort") is not None:
        settings["reasoning_effort"] = reasoning["effort"]
    text = request.get("text") or {}
    if text.get("format", {}).get("type") == "json_schema":
        settings["response_format"] = {
            "type": "json_schema",
            "json_schema": {k: v for k, v in text["format"].items() if k != "type"},
        }
    async with AsyncOpenAI(
        base_url=endpoint.base_url,
        api_key=endpoint.api_key,
        organization=None,
        project=None,
        default_headers=HEADERS,
        max_retries=0,
        http_client=httpx2.AsyncClient(
            trust_env=endpoint.base_url.lower().startswith("https:"),
            follow_redirects=False,
        ),
    ) as client:
        client.organization = None
        client.project = None
        stream = await client.chat.completions.create(
            model=request["model"],
            messages=messages,
            tools=tools or omit,
            tool_choice=cast(ChatCompletionToolChoiceOptionParam, choice) if tools else omit,
            stream=True,
            stream_options={"include_usage": True},
            **settings,
        )
        async with stream:
            response = Response(
                id="resp_" + uuid4().hex,
                created_at=time.time(),
                model=request["model"],
                object="response",
                output=[],
                tools=[],
                tool_choice="auto",
                parallel_tool_calls=False,
            )
            async for event in ChatCmplStreamHandler.handle_stream(
                response,
                stream,
                model=request["model"],
                strict_feature_validation=True,
                require_finish_reason=True,
                raise_on_length_truncation=True,
            ):
                yield event.model_dump(mode="json", exclude_none=True)
