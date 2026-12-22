# Put the amount first on a receipt

Add `amount_first` to the Agent that writes your receipts. Each time it asks the model for an answer, the plugin appends `Put the amount first.` to its instructions.

```python
from agents import Agent
from receipt_style import amount_first

cashier = Agent(name="Cashier", plugins=[amount_first])
```

This changes each request the cashier prepares, including its first. The input filter on the active RunConfig can still change the request. The model chooses the wording.

The [callback](src/receipt_style/__init__.py) runs with your app's Python privileges. Install it only if you trust the publisher with the conversation, including tool replies and text your filter will later redact.

## Check the wheel

Use Python 3.10–3.14 and an SDK that meets the [package requirement](pyproject.toml). If you're testing this PR, [build the SDK from source](../README.md#try-this-pr-from-source) first. From the directory containing your download, run

```sh
python -m pip install ./example_receipt_style-2.0.0-py3-none-any.whl
python -I -m receipt_style
```

The check prints `Put the amount first.` after verifying that the model received the instruction. It also runs the Agent without the plugin and checks that the instruction is gone. You don't need an API key.

## Keep the supplier's Agent

To apply the style while running someone else's Agent, add it to your run settings. This also sends the instruction to agents reached through handoffs and `Agent.as_tool()`. If only the receipt writer should get it, install the plugin on that Agent.

```python
from dataclasses import replace

from agents import Runner
from receipt_style import amount_first


async def checkout(approved_agent, settings, question):
    config = replace(settings, plugins=[*settings.plugins, amount_first])
    return await Runner.run(approved_agent, question, run_config=config)
```

To build the wheel yourself, run `uv build --wheel` in this directory. To see the instructions that reach a Responses endpoint, [install two publishers on the same Agent](../first_install/README.md).
