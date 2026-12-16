"""Run with an Agents SDK installation that provides A2AExecutor."""

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import uvicorn
from a2a.server.request_handlers import DefaultRequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import AgentCapabilities, AgentCard, AgentInterface, AgentSkill
from pydantic import BaseModel
from starlette.applications import Starlette

from agents import Agent, RunConfig
from agents.extensions import a2a


class Stock(BaseModel):
    available: int


def create_app() -> Starlette:
    executor = getattr(a2a, "A2AExecutor", None)
    if executor is None:
        raise RuntimeError(
            "Start this server with the SDK that includes A2AExecutor. See README.md."
        )

    card = AgentCard(
        name="Stock desk",
        description="Report blue mug inventory.",
        version="1",
        capabilities=AgentCapabilities(),
        default_input_modes=["text/plain"],
        default_output_modes=["application/json"],
        skills=[AgentSkill(id="stock", name="Inventory", description="Count mugs", tags=["stock"])],
        supported_interfaces=[
            AgentInterface(
                url="http://127.0.0.1:8755/rpc", protocol_binding="JSONRPC", protocol_version="1.0"
            )
        ],
    )
    worker = Agent(
        name="Stock desk",
        model="gpt-6.2-sol",
        instructions="Report the available stock. Our warehouse has seven blue mugs.",
        output_type=Stock,
    )
    handler = DefaultRequestHandler(
        agent_executor=executor(worker, run_config=RunConfig(tracing_disabled=True)),
        task_store=InMemoryTaskStore(),
        agent_card=card,
    )

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncIterator[None]:
        try:
            yield
        finally:
            await handler.aclose()

    return Starlette(
        routes=[*create_agent_card_routes(card), *create_jsonrpc_routes(handler, "/rpc")],
        lifespan=lifespan,
    )


if __name__ == "__main__":
    uvicorn.run(create_app(), host="127.0.0.1", port=8755)
