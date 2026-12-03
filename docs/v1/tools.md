# Add a Python tool

A tool lets the model request data or actions from your application. The SDK runs the Python function on your worker.

## Add an order lookup

Complete the [Quickstart](quickstart.md), then save this as `orders.py`. Running it makes billable model requests.

```python
import asyncio
import os

from openai_agents import Agent
from openai_agents.codex import function_tool


@function_tool
def delivery_date(order_id: str) -> str:
    """Look up the expected delivery date for an order."""
    return {"A12": "Friday"}.get(order_id, "Unknown order")


agent = Agent(
    model=os.environ["OPENAI_MODEL"],
    instructions="Use delivery_date to check the order before you answer.",
    tools=[delivery_date],
)
result = asyncio.run(agent.run("When will order A12 arrive?"))
print(result.output_text)
```

Run `python orders.py`. The answer should say Friday.

## Approve or deny a call

Set `needs_approval=True` on the tool and register an `approval_handler` on the agent. In `orders.py`, replace everything from the `openai_agents.codex` import through the `agent` definition. Keep the other imports and the last two lines.

```python
from openai_agents.codex import ApprovalRequest, function_tool


@function_tool(needs_approval=True)
def delivery_date(order_id: str) -> str:
    """Look up the expected delivery date for an order."""
    return {"A12": "Friday"}.get(order_id, "Unknown order")


def approve(request: ApprovalRequest) -> bool:
    return (
        request.kind == "function_tool"
        and request.details.get("tool") == "delivery_date"
        and request.details.get("arguments") == {"order_id": "A12"}
    )


agent = Agent(
    model=os.environ["OPENAI_MODEL"],
    instructions="Use delivery_date to check the order before you answer.",
    tools=[delivery_date],
    approval_handler=approve,
)
```

Run the script again. The handler approves only the lookup for A12. To try a denial, change A12 to B34 in the prompt and run it again. If the model requests that lookup, the handler returns `False` and the function does not run. The agent can continue after the denial.

Approval decides whether a proposed tool call may run. In a real application, separately check the authenticated user's access to the order before reading protected data. Python tools run with the worker's permissions, even when native commands use a sandbox.

See the [function tool reference](https://openai.github.io/openai-agents-python/v1/ref/codex/tool/) and [approval reference](https://openai.github.io/openai-agents-python/v1/ref/codex/approvals/) for other options.
