# Add an instruction to one model request

`turn_note(2, "Use dollars.")` adds the note on turn two. A retry on that turn uses the same edit. The plugin stops adding the note on turn three.

```python
from agents import Agent
from example_turn_note import turn_note

cashier = Agent(name="Cashier", plugins=[turn_note(2, "Use dollars.")])
```

The [callback](src/example_turn_note/__init__.py) sees the conversation, including earlier tool replies, before your app's filter can redact it. It runs with your app's Python privileges.

## Try the installed factory

Use Python 3.10–3.14 with the [supported SDK range](pyproject.toml). To try this PR, [build the SDK from source](../README.md#try-this-pr-from-source). Run these commands from the directory containing your download.

```sh
python -m pip install ./agents_example_turn_note-1.1.0-py3-none-any.whl
python -I -m example_turn_note
```

The offline check prints the cashier's instruction and the buyer's note on separate lines.

## Keep the supplier's Agent

To choose a turn on someone else's Agent, add the plugin to your run settings.

```python
from dataclasses import replace

from agents import Runner
from example_turn_note import turn_note


async def checkout(approved_agent, settings, question):
    note = turn_note(2, "Use dollars.")
    config = replace(settings, plugins=[*settings.plugins, note])
    return await Runner.run(approved_agent, question, run_config=config)
```

To publish your own factory, start with the [package metadata](pyproject.toml). Build the wheel with `uv build --wheel` from this directory.

[Try two publishers](../first_install/README.md) and check which notes reach the model after the app's filter runs.
