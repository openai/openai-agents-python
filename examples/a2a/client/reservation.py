"""Confirm a prepared reservation once and reconcile a lost reply."""

import argparse
import asyncio
import json

import httpx2
from a2a.types import Task, TaskState

from agents import Agent, ModelSettings, RunConfig, Runner
from agents.decorators import tool
from agents.extensions.a2a import A2AClient, A2AError

from .connection import BASE_URL, warehouse


async def lose_confirmation(response: httpx2.Response) -> None:
    # Drop only the confirmation reply, after the warehouse has processed the request.
    if json.loads(response.request.content)["method"] == "SendMessage":
        await response.aclose()
        raise httpx2.ReadError("Lost confirmation")


async def main(lose_reply: bool) -> None:
    client = warehouse()
    pending = await client.send_message("prepare reservation")
    if not isinstance(pending, Task) or pending.status.state != TaskState.TASK_STATE_INPUT_REQUIRED:
        raise RuntimeError("Expected a reservation awaiting confirmation")

    # A production app would persist these IDs with the authorized user's order before confirming.
    task_id, context_id = pending.id, pending.context_id
    async with httpx2.AsyncClient(
        trust_env=False, event_hooks={"response": [lose_confirmation] if lose_reply else []}
    ) as http:
        worker = A2AClient(
            rpc_url=f"{BASE_URL}/rpc", card=await client.discover(), http_client=http
        )

        @tool(failure_error_function=None)
        async def confirm_reservation() -> str:
            """Confirm the one blue mug reservation selected by the application."""
            result = await worker.continue_task("confirm", task_id=task_id, context_id=context_id)
            if isinstance(result, Task) and result.status.state == TaskState.TASK_STATE_COMPLETED:
                return "Reservation confirmed"
            return "Check the order before taking further action"

        agent = Agent(
            name="Buyer",
            model="gpt-6.2-sol",
            tools=[confirm_reservation],
            model_settings=ModelSettings(tool_choice="required", parallel_tool_calls=False),
            tool_use_behavior="stop_on_first_tool",
        )
        try:
            run = await Runner.run(
                agent, "Confirm my reservation.", run_config=RunConfig(tracing_disabled=True)
            )
        except A2AError as error:
            if not error.outcome_unknown:
                raise
            print("Confirmation outcome unknown. Checking the original task.")
            current = await client.get_task(task_id, context_id=context_id)
            print("Observed:", TaskState.Name(current.status.state))
        else:
            print(run.final_output)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--lose-reply", action="store_true")
    asyncio.run(main(parser.parse_args().lose_reply))
