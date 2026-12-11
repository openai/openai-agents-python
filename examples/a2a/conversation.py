"""Start a second task in the same conversation and reuse its SDK session."""

import asyncio

from a2a.helpers.proto_helpers import get_artifact_text, new_data_message
from a2a.server.agent_execution import RequestContext
from a2a.server.tasks import InMemoryTaskStore
from a2a.types import Role, Task, TaskState

from agents import Agent, RunConfig, SQLiteSession
from agents.extensions.a2a import A2AExecutor
from agents.testing import ModelCall, ModelStep, ScriptedModel, assistant_message
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider
from examples.a2a.demo import local_client


async def main() -> None:
    sessions: dict[str, SQLiteSession] = {}

    async def session_for(request: RequestContext) -> SQLiteSession:
        assert request.context_id
        if request.context_id not in sessions:
            sessions[request.context_id] = SQLiteSession(request.context_id)
        return sessions[request.context_id]

    def recall(call: ModelCall) -> ModelStep:
        # Read the first turn from the actual model input assembled by the session.
        return ModelStep(output=[assistant_message(f"You asked about {call.input[0]['content']}")])

    model = ScriptedModel([[assistant_message("Seven available.")], ModelStep.respond(recall)])
    executor = A2AExecutor(
        Agent(name="Inventory", model=model),
        session_factory=session_for,
        run_config=RunConfig(tracing_disabled=True),
    )
    try:
        async with local_client(executor, InMemoryTaskStore()) as client:
            first = await client.send_message(
                new_data_message({"product": "blue mugs"}, role=Role.ROLE_USER)
            )
            assert isinstance(first, Task) and first.status.state == TaskState.TASK_STATE_COMPLETED
            print(get_artifact_text(first.artifacts[0]))
            second = await client.send_message("Which item?", context_id=first.context_id)
            assert (
                isinstance(second, Task) and second.status.state == TaskState.TASK_STATE_COMPLETED
            )
            assert second.id != first.id
            print(get_artifact_text(second.artifacts[0]))
    finally:
        for session in sessions.values():
            session.close()


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    asyncio.run(main())
