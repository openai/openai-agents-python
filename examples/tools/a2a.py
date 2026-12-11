"""Ask an inventory agent about stock over A2A.

Run `uv run python examples/tools/a2a.py` from the repository root. A scripted model chooses the tool, so you do not need an API key. The tool makes a real HTTP request to a local peer and returns its answer.
"""

import asyncio
import json
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from uuid import uuid4

from agents import Agent, RunConfig, Runner
from agents.decorators import tool
from agents.extensions.a2a import A2AClient
from agents.testing import ScriptedModel, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


async def run_agent(inventory: A2AClient) -> str:
    # Keep the destination and credentials in application code. The model supplies only the product.
    @tool(failure_error_function=None)
    async def check_stock(product: str) -> str:
        """Ask the inventory agent how many units of a product are available."""
        reply = await inventory.send_message(product, message_id=str(uuid4()))

        # This peer sends a text message. A peer doing longer work can return a task instead.
        # Save an unfinished task for this user and call inventory.refresh_task(task) to check it.
        match reply:
            case {
                "status": {"state": "TASK_STATE_COMPLETED"},
                "artifacts": [{"parts": [{"text": str(text)}]}],
            }:
                return text
            case {"parts": [{"text": str(text)}]} if "status" not in reply:
                return text
            case _:
                raise ValueError("Expected a text message or a completed inventory task.")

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
    return result.final_output


async def main() -> None:
    # For a real deployment, supply your approved HTTPS URLs and any required token providers.
    with local_inventory() as origin:
        inventory = A2AClient(
            rpc_url=f"{origin}/a2a",
            card_url=f"{origin}/.well-known/agent-card.json",
        )
        print(await run_agent(inventory))


@contextmanager
def local_inventory() -> Iterator[str]:
    """Serve just the Agent Card and SendMessage request used in this demo."""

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
            if request["method"] != "SendMessage":
                self.send_error(400)
                return
            product = request["params"]["message"]["parts"][0]["text"]
            count = {"blue mugs": 7, "green mugs": 3}.get(product, 0)
            self.respond(
                {
                    "jsonrpc": "2.0",
                    "id": request["id"],
                    "result": {
                        "message": {
                            "messageId": str(uuid4()),
                            "role": "ROLE_AGENT",
                            "parts": [{"text": f"{count} {product} are available."}],
                        }
                    },
                }
            )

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
    asyncio.run(main())
