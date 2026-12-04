# Python tools and approvals

A tool lets the model request data or actions from your application. The SDK runs the Python function on your worker.

## Add an order lookup

[Set up the SDK and credentials](quickstart.md), then save this as `orders.py`. Running it makes billable model requests.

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
    instructions="Check the order with delivery_date first.",
    tools=[delivery_date],
)
result = asyncio.run(agent.run("When will order A12 arrive?"))
print(result.output_text)
```

Run `python orders.py`. The answer should say Friday. If a tool fails, [check whether its action completed](runtime.md#when-a-turn-fails) before retrying.

`@function_tool` uses the function's name, docstring, and type hints to describe it to the model. Before calling `delivery_date`, the SDK checks that the arguments include an `order_id` string.

## Approve or deny a call

To check a call before the tool runs, set `needs_approval=True` and give the agent an `approval_handler`. This example allows only lookups for order A12. Save it as `approve.py`.

```python
import asyncio
import os

from openai_agents import Agent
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
    instructions="Check the order with delivery_date first.",
    tools=[delivery_date],
    approval_handler=approve,
)
result = asyncio.run(agent.run("When will order A12 arrive?"))
print(result.output_text)
```

Run `python approve.py`. To try a denial, change A12 to B34 in the question and run it again. If the model requests B34, the handler returns `False` and the function does not run. The agent can continue after the denial.

Approval decides whether a proposed tool call may run. In a real application, separately check the authenticated user's access to the order before reading protected data. Python tools run with the worker's permissions, even when native commands use a sandbox.

See [`ApprovalRequest`](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/approvals/#openai_agents.codex.approvals.ApprovalRequest) for the fields your handler can inspect. The [`function_tool` reference](https://openai.github.io/openai-agents-python/beta/v1/ref/codex/tool/#openai_agents.codex.tool.function_tool) also shows options from the development branch. Alpha.3 doesn't accept `input_transform`, `output_transform`, `policy_timeout`, or `defer_loading`.

Next, [keep a session open](sessions.md) so a follow-up question can use the previous answer.
