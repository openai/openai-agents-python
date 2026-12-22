"""Keep a LangChain runnable's answer and citations together. Run with no API key.

    uv run python examples/agent_patterns/langchain_citations.py

Replace demo_stream with rag_chain.astream and the scripted model with your agent's model. The example expects new answer text and lists of new citations, either in chunks or in one result. Adapt the fields below to your chain's output.
"""

import asyncio
import json
import re
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field, ValidationError

from agents import (
    Agent,
    AgentsException,
    FunctionToolResult,
    Model,
    ModelBehaviorError,
    ModelSettings,
    RunConfig,
    RunContextWrapper,
    Runner,
    ToolsToFinalOutputResult,
)
from agents.decorators import tool
from agents.testing import ScriptedModel, function_call


class Citation(BaseModel, extra="allow"):
    document: str = Field(min_length=1)
    page: int = Field(ge=1)


class CitedAnswer(BaseModel):
    answer: str = Field(min_length=1)
    citations: list[Citation] = Field(min_length=1)


@dataclass
class Search:
    question: str
    astream: Callable[[dict[str, str]], AsyncIterator[dict[str, Any]]]
    on_text: Callable[[str], None]


@tool(failure_error_function=None)
async def search_documents(ctx: RunContextWrapper[Search]) -> str:
    """Answer the user's question with citations from the knowledge base."""
    search = ctx.context
    parts: list[str] = []
    citations: list[dict[str, Any]] = []
    async for chunk in search.astream({"question": search.question}):
        if "answer" in chunk:
            text = chunk["answer"]
            if not isinstance(text, str):
                raise ValueError("Expected an answer text chunk.")
            parts.append(text)
            search.on_text(text)
        citations.extend(chunk.get("citations", []))
    return json.dumps({"answer": "".join(parts), "citations": citations})


async def ask(search: Search, model: Model | str) -> CitedAnswer:
    search_output: str | None = None

    def finish_search(
        ctx: RunContextWrapper[Search], results: list[FunctionToolResult]
    ) -> ToolsToFinalOutputResult:
        nonlocal search_output
        # All searches share one preview, so only a single result can confirm it.
        if len(results) != 1:
            raise ModelBehaviorError("Expected exactly one search result.")
        # These results come from executed function tools, not model-supplied output items.
        search_output = results[0].output
        return ToolsToFinalOutputResult(is_final_output=True, final_output=search_output)

    agent = Agent[Search](
        name="Knowledge bot",
        model=model,
        tools=[search_documents],
        model_settings=ModelSettings(tool_choice="required", parallel_tool_calls=False),
        tool_use_behavior=finish_search,
    )
    await Runner.run(
        agent, search.question, context=search, run_config=RunConfig(tracing_disabled=True)
    )
    if search_output is None:
        raise ModelBehaviorError("The agent did not call the retrieval tool.")
    return CitedAnswer.model_validate_json(search_output, strict=True)


async def demo_stream(inputs: dict[str, str]) -> AsyncIterator[dict[str, Any]]:
    """Stand in for rag_chain.astream without installing LangChain or calling a model."""
    yield {"answer": "Request a refund "}
    yield {"answer": "within 30 days."}
    yield {"citations": [{"document": "returns.pdf", "page": 3, "section": "Refunds"}]}


def _terminal_text(text: str) -> str:
    """Escape control and bidi control characters for display, keeping tabs and newlines."""
    return re.sub(
        r"[\x00-\x08\x0b-\x1f\x7f-\x9f\u061c\u200e\u200f\u202a-\u202e\u2066-\u2069]",
        lambda match: f"\\u{ord(match[0]):04x}",
        text,
    )


async def main() -> None:
    model = ScriptedModel([[function_call("search_documents", {}, call_id="search")]])
    search = Search(
        "What is the refund policy?",
        demo_stream,
        lambda text: print(_terminal_text(text), end="", flush=True),
    )
    print("Preview: ", end="")
    try:
        result = await ask(search, model)
    except (AgentsException, ValidationError):
        print("\nDiscard the preview. The search did not return a valid cited answer.")
        return
    print("\nFinal result:", _terminal_text(result.model_dump_json()))


if __name__ == "__main__":
    asyncio.run(main())
