"""Single-user demo peer using the official A2A server routes."""

from time import monotonic
from typing import cast
from uuid import uuid4

from a2a.server.request_handlers import RequestHandler
from a2a.server.routes import create_agent_card_routes, create_jsonrpc_routes
from a2a.types import (
    AgentCapabilities,
    AgentCard,
    AgentInterface,
    AgentSkill,
    CancelTaskRequest,
    GetTaskRequest,
    Message,
    Part,
    Role,
    SendMessageRequest,
    Task,
    TaskState,
    TaskStatus,
)
from google.protobuf.struct_pb2 import Value
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.middleware.base import BaseHTTPMiddleware, RequestResponseEndpoint
from starlette.requests import Request
from starlette.responses import Response

from .connection import BASE_URL


class Warehouse:
    """Implement just the three operations used by these local examples."""

    def __init__(self) -> None:
        self.tasks: dict[str, Task] = {}
        self.ready_at: dict[str, float] = {}
        self.pending_reservations: set[str] = set()

    async def on_message_send(self, params: SendMessageRequest, context: object) -> Message | Task:
        message = params.message
        item = message.parts[0]
        conversation = message.context_id or uuid4().hex
        if message.task_id:
            task = self.tasks[message.task_id]
            if (
                task.status.state != TaskState.TASK_STATE_INPUT_REQUIRED
                or task.context_id != conversation
            ):
                return task
            if task.id in self.pending_reservations:
                if item.text == "confirm":
                    self.pending_reservations.remove(task.id)
                    task.status.state = TaskState.TASK_STATE_COMPLETED
                    task.artifacts.add(
                        artifact_id="receipt", parts=[Part(text="Reserved one blue mug")]
                    )
            elif (
                item.HasField("data")
                and item.data.struct_value["site"] == "east"
                and "application/json" in params.configuration.accepted_output_modes
            ):
                task.status.state = TaskState.TASK_STATE_COMPLETED
                data = Value()
                data.struct_value.update({"available": 7})
                task.artifacts.add(artifact_id="stock", parts=[Part(data=data)])
            return task
        states = {
            "recount": TaskState.TASK_STATE_WORKING,
            "report": TaskState.TASK_STATE_WORKING,
            "prepare reservation": TaskState.TASK_STATE_INPUT_REQUIRED,
            "select warehouse": TaskState.TASK_STATE_INPUT_REQUIRED,
            "closed site": TaskState.TASK_STATE_FAILED,
        }
        if item.text in states:
            task = Task(
                id=uuid4().hex, context_id=conversation, status=TaskStatus(state=states[item.text])
            )
            self.tasks[task.id] = task
            if item.text == "prepare reservation":
                self.pending_reservations.add(task.id)
            if item.text == "report":
                self.ready_at[task.id] = monotonic() + 0.2
            return task
        count = "7" if item.text == "blue mugs" else "3"
        return Message(
            message_id=uuid4().hex,
            context_id=conversation,
            role=Role.ROLE_AGENT,
            parts=[Part(text=count)],
        )

    async def on_get_task(self, params: GetTaskRequest, context: object) -> Task | None:
        task = self.tasks.get(params.id)
        if task and params.id in self.ready_at and monotonic() >= self.ready_at[params.id]:
            del self.ready_at[params.id]
            if task.status.state == TaskState.TASK_STATE_WORKING:
                task.status.state = TaskState.TASK_STATE_COMPLETED
                task.artifacts.add(artifact_id="report", parts=[Part(text="10 mugs")])
        return task

    async def on_cancel_task(self, params: CancelTaskRequest, context: object) -> Task | None:
        task = self.tasks.get(params.id)
        if task and task.status.state == TaskState.TASK_STATE_WORKING:
            task.status.state = TaskState.TASK_STATE_CANCELED
        return task


async def check_demo_headers(request: Request, call_next: RequestResponseEndpoint) -> Response:
    # These fixed labels only demonstrate separate credential scopes on loopback.
    expected = {"/private/card": "card-reader", "/private/rpc": "stock-reader"}
    path = request.url.path
    if path in expected and request.headers.get("X-Demo-Role") != expected[path]:
        return Response(status_code=403)
    return await call_next(request)


card = AgentCard(
    name="Warehouse",
    description="Check mug inventory",
    version="1",
    capabilities=AgentCapabilities(),
    default_input_modes=["text/plain", "application/json"],
    default_output_modes=["text/plain", "application/json"],
    skills=[AgentSkill(id="stock", name="Inventory", description="Count mugs", tags=["stock"])],
    supported_interfaces=[
        AgentInterface(url=f"{BASE_URL}/rpc", protocol_binding="JSONRPC", protocol_version="1.0")
    ],
)
private_card = AgentCard()
private_card.CopyFrom(card)
private_card.supported_interfaces[0].url = f"{BASE_URL}/private/rpc"
app = Starlette(
    middleware=[Middleware(BaseHTTPMiddleware, dispatch=check_demo_headers)],
    routes=[
        *create_agent_card_routes(private_card, card_url="/private/card"),
        *create_jsonrpc_routes(cast(RequestHandler, Warehouse()), "/private/rpc"),
        *create_agent_card_routes(card),
        *create_jsonrpc_routes(cast(RequestHandler, Warehouse()), "/rpc"),
    ],
)
