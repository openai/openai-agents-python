"""Expose an inventory agent on a loopback A2A endpoint with a public Agent Card."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from pydantic import BaseModel
from starlette.applications import Starlette

from agents import Agent, ModelProvider, RunConfig
from agents.extensions.a2a import A2AExecutor
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

CARD = AgentCard(
    name="Warehouse",
    description="Check available stock or request a slower inventory recount.",
    version="1.0",
    capabilities=AgentCapabilities(streaming=True),
    default_input_modes=["text/plain"],
    default_output_modes=["application/json"],
    supported_interfaces=[
        AgentInterface(
            url="http://127.0.0.1:8765/rpc", protocol_binding="JSONRPC", protocol_version="1.0"
        )
    ],
    skills=[
        AgentSkill(
            id="inventory",
            name="Inventory",
            description="Look up a product by name.",
            tags=["inventory"],
            examples=["blue mugs", "recount green mugs"],
        )
    ],
)


class Stock(BaseModel):
    product: str
    available: int


async def lookup(call: ModelCall) -> ModelStep:
    """Simulate a model that returns different results for different requests."""
    text = call.input[-1]["content"]
    if text.startswith("recount "):
        # Give the caller time to cancel this simulated warehouse operation.
        await asyncio.sleep(10)
        text = text.removeprefix("recount ")
    stock = Stock(product=text, available={"blue mugs": 7, "green mugs": 2}.get(text, 0))
    return ModelStep(output=[assistant_message(stock.model_dump_json())])


class WarehouseModels(ModelProvider):
    """Give each lookup an independent script so the server can handle concurrent requests."""

    def get_model(self, model_name: str | None) -> ScriptedModel:
        return ScriptedModel([ModelStep.respond(lookup)])


def create_app() -> Starlette:
    """Run with uvicorn or use this same app in memory from client.py."""
    set_trace_provider(DefaultTraceProvider())
    agent = Agent(name="Warehouse", output_type=Stock)
    config = RunConfig(model_provider=WarehouseModels(), tracing_disabled=True)
    handler = DefaultRequestHandler(
        agent_executor=A2AExecutor(agent, run_config=config),
        task_store=InMemoryTaskStore(),
        agent_card=CARD,
    )

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await handler.aclose()

    return Starlette(
        routes=[*create_agent_card_routes(CARD), *create_jsonrpc_routes(handler, "/rpc")],
        lifespan=lifespan,
    )
