# Add an instruction on one model turn

`turn_note(2, "Check unit prices.")` adds a line to the instructions on the second model turn of a run. The first model call starts turn one. A tool call doesn't count as a turn.

## Build and test the wheel

Use Python 3.10 or later and `uv` from the SDK repository root. Use the private SDK wheel built below. Its version pin keeps installers from selecting the published SDK without plugin support. The tests use synthetic data and need no API key.

```sh
uv run --no-project python examples/plugins/build_preview.py --out-dir dist/sdk
uv build examples/plugins/turn_note --out-dir dist/turn_note
uv run --no-project --with ./dist/sdk/openai_agents-0.28.1.dev1-py3-none-any.whl \
    --with ./dist/turn_note/agents_example_turn_note-1.0.1.post1-py3-none-any.whl \
    python -m unittest discover -s examples/plugins/turn_note/tests
```

The tests load the `example.turn-note` factory from the wheel's `openai_agents.plugins.v1` entry point. They check what `ScriptedModel` received on three turns with and without streaming.

In your app, keep the plugins on your existing `agent` and add the note last.

```python
from example_turn_note import turn_note

shop = agent.clone(plugins=[*agent.plugins, turn_note(2, "Check unit prices.")])
```

Run `shop` in place of `agent`. The [callback](src/example_turn_note/__init__.py) returns a `ModelPatch` on turn two. It leaves the original agent's instructions intact. Pass only trusted text as the note because the model receives it as an instruction.

## Reproduce a bug and install the fix

A sample bug report for version 1.0.0 says, "I set a note for turn two. After the second tool call, the model got the same note on turn three." The old callback used `ctx.turn >= turn`. Version 1.0.1 tests for equality. Its packaging update, 1.0.1.post1, requires the private SDK wheel.

```sh
uv run --no-project python examples/plugins/build_preview.py --out-dir dist/sdk
uv build examples/plugins/redactor --wheel --out-dir dist/redactor
uv run --no-project python examples/plugins/turn_note/release_lab.py \
    dist/sdk/openai_agents-0.28.1.dev1-py3-none-any.whl \
    dist/redactor/agents_example_redactor-1.0.1-py3-none-any.whl
```

The [release script](release_lab.py) builds both versions in a temporary directory. It installs the old wheel with the SDK and redactor in a fresh environment. After it reproduces the failure, it uses `uv pip install --no-index` to upgrade only the note plugin. It checks dependencies, compares every installed version and reruns the tests. Look for `Verified agents-example-turn-note 1.0.1.post1. Kept agents-example-redactor 1.0.1.` The script deletes the temporary environment when it exits.

For your own release, set `__version__` in the module. Hatchling uses it for the wheel and the plugin reports the same version. Before you publish, change the SDK range in [pyproject.toml](pyproject.toml) to the released versions you tested with plugin API version 1.
