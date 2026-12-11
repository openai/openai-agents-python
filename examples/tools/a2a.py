"""Ask an inventory agent about stock over A2A.

Run `uv run python examples/tools/a2a.py` from the repository root.
A scripted model calls the tool, which sends an HTTP request to a local peer.
No API key is needed. See `examples/tools/a2a.md` for the task workflow.
"""

import argparse
import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

from agents import Agent, RunConfig, Runner
from agents.decorators import tool
from agents.extensions.a2a import A2AClient, A2AMessage, A2ATask
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


def stock_answer(reply: A2AMessage | A2ATask) -> str:
    """Select the one text answer we expect from the inventory agent."""
    if isinstance(reply, A2ATask):
        if reply["status"]["state"] != "TASK_STATE_COMPLETED":
            raise ValueError("The inventory task did not complete.")
        match reply.get("artifacts"):
            case [{"parts": [{"text": str(text)}]}]:
                return text
    else:
        match reply["parts"]:
            case [{"text": str(text)}]:
                return text
    raise ValueError("Expected a single text answer from the inventory agent.")


async def run_agent(inventory: A2AClient, *, background: bool = False) -> tuple[str, list[A2ATask]]:
    # This list belongs to one run. It never enters the model's conversation.
    pending: list[A2ATask] = []

    # Keep the destination and credentials in application code. The model supplies only the product.
    @tool(failure_error_function=None)
    async def check_stock(product: str) -> str:
        """Ask the inventory agent how many units of a product are available."""
        reply = await inventory.send_message(
            product, message_id=str(uuid4()), return_immediately=background
        )

        if isinstance(reply, A2ATask) and reply["status"]["state"] in {
            "TASK_STATE_SUBMITTED",
            "TASK_STATE_WORKING",
            "TASK_STATE_INPUT_REQUIRED",
            "TASK_STATE_AUTH_REQUIRED",
        }:
            pending.append(reply)
            return "The inventory request is pending."
        return stock_answer(reply)

    agent = Agent(
        name="Store assistant",
        tools=[check_stock],
        model=ScriptedModel(
            [[function_call("check_stock", {"product": "blue mugs"}, call_id="stock")]]
        ),
        tool_use_behavior="stop_on_first_tool",
    )
    result = await Runner.run(
        agent, "How many blue mugs are available?", run_config=RunConfig(tracing_disabled=True)
    )
    return result.final_output_as(str, raise_if_incorrect_type=True), pending


async def main(*, background: bool = False) -> None:
    # For a real deployment, supply your approved HTTPS URLs and any required token providers.
    with local_inventory() as origin:
        inventory = A2AClient(
            rpc_url=f"{origin}/a2a",
            card_url=f"{origin}/.well-known/agent-card.json",
        )
        answer, pending = await run_agent(inventory, background=background)
        print(answer)

        # The run has finished. The application chooses when to check each task.
        for task in pending:
            print(task["status"]["state"])
            current = await inventory.refresh_task(task)
            print(current["status"]["state"])
            if current["status"]["state"] == "TASK_STATE_COMPLETED":
                print(stock_answer(current))


@contextmanager
def local_inventory() -> Iterator[str]:
    """Simulate an inventory agent that finishes a background task on the first read."""
    inventory: dict[str, str] = {}

    class InventoryHandler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            if self.path != "/.well-known/agent-card.json":
                self.send_error(404)
                return
            self.respond(
                {
                    "name": "Inventory",
                    "description": "Look up stock by product name.",
                    "version": "1.0",
                    "supportedInterfaces": [
                        {
                            "url": f"{origin}/a2a",
                            "protocolBinding": "JSONRPC",
                            "protocolVersion": "1.0",
                        }
                    ],
                    "capabilities": {},
                    "defaultInputModes": ["text/plain"],
                    "defaultOutputModes": ["text/plain"],
                    "skills": [
                        {
                            "id": "stock",
                            "name": "Check stock",
                            "description": "Return the number of available units.",
                            "tags": ["inventory"],
                        }
                    ],
                }
            )

        def do_POST(self) -> None:
            if self.path != "/a2a":
                self.send_error(404)
                return
            request = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            params = request["params"]
            if request["method"] == "SendMessage":
                product = params["message"]["parts"][0]["text"]
                count = {"blue mugs": 7, "green mugs": 3}.get(product, 0)
                answer = f"{count} {product} are available."
                if params["configuration"].get("returnImmediately"):
                    # This peer can track a task without creating a conversation.
                    task_id = str(uuid4())
                    inventory[task_id] = answer
                    result: dict[str, object] = {
                        "task": {"id": task_id, "status": {"state": "TASK_STATE_WORKING"}}
                    }
                else:
                    result = {
                        "message": {
                            "messageId": str(uuid4()),
                            "contextId": str(uuid4()),
                            "role": "ROLE_AGENT",
                            "parts": [{"text": answer}],
                        }
                    }
            elif request["method"] == "GetTask" and params["id"] in inventory:
                task_id = params["id"]
                result = {
                    "id": task_id,
                    "status": {"state": "TASK_STATE_COMPLETED"},
                    "artifacts": [{"artifactId": task_id, "parts": [{"text": inventory[task_id]}]}],
                }
            else:
                self.send_error(400)
                return
            self.respond({"jsonrpc": "2.0", "id": request["id"], "result": result})

        def respond(self, value: dict[str, object]) -> None:
            data = json.dumps(value).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def log_message(self, format: str, *args: object) -> None:
            pass

    with ThreadingHTTPServer(("127.0.0.1", 0), InventoryHandler) as server:
        origin = f"http://127.0.0.1:{server.server_port}"
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield origin
        finally:
            server.shutdown()
            thread.join()


if __name__ == "__main__":
    # Run the standalone demo without creating a network trace exporter.
    set_trace_provider(DefaultTraceProvider())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--background", action="store_true", help="Request a task and check its status."
    )
    asyncio.run(main(background=parser.parse_args().background))
