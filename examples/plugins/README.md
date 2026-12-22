# Install a plugin on an Agent

Where you define your Agent, add a list of plugins. Keep your usual tools, model and instructions. Here the model gets the receipt style on its first request. If it makes a second request in the same run, it also gets the note about dollars.

```python
from agents import Agent
from example_turn_note import turn_note
from receipt_style import amount_first

cashier = Agent(
    name="Cashier",
    instructions="Write receipts.",
    plugins=[amount_first, turn_note(2, "Use dollars.")],
)
```

If a supplier already gave you an Agent, add the plugins to your `RunConfig`. See [how the receipt shop does it](first_install/README.md). Its price tool requires the supplier's original Agent.

Before you install a publisher, review its callback. Both of these plugins run with your app's Python privileges and see the conversation before your app's input filter.

| Package to build | What your app imports | Check your installed wheel offline |
| --- | --- | --- |
| [`example-receipt-style`](receipt_style/README.md) | `from receipt_style import amount_first` | `python -I -m receipt_style` |
| [`agents-example-turn-note`](turn_note/README.md) | `from example_turn_note import turn_note` | `python -I -m example_turn_note` |

## More examples

- Run [first.py](../../docs/assets/plugins/first.py) with just the SDK installed. It prints the instructions that reached the model.
- [Require approval for a tool call](finance_review/README.md). Decline the refund and check that the payment service received no request.
- Run `uv run python examples/plugins/hold_report.py` from the repository root. A report to the wrong recipient creates one draft and sends no email.
- [Protect a reply](private_reply/README.md) and check what a new worker reads from history.
- [Cache an audited tool](tool_cache/README.md) and compare backend reads for two customers.

## Install from a released tag

Download a source archive for a tag that meets both packages' SDK requirements ([receipt style](receipt_style/pyproject.toml), [turn note](turn_note/pyproject.toml)). Use a Python 3.10–3.14 virtual environment. From the extracted directory, install the tagged SDK and both plugins.

```sh
python -m pip install . ./examples/plugins/receipt_style ./examples/plugins/turn_note
python -I examples/plugins/first_install
```

The [shop](first_install/README.md) needs no API key. It checks that both edits reached the model, then prints a $6 receipt.

## Try this PR from source

To try an unreleased change, start at the root of your Git checkout in a POSIX shell with uv. These commands build a temporary copy of your current commit and get dependencies from your configured index.

```sh
trial=$(mktemp -d)
(
    set -eu
    commit=$(git rev-parse HEAD)
    git archive --prefix=source/ --output="$trial/sdk.tar" "$commit"
    tar -xf "$trial/sdk.tar" -C "$trial"
    cd "$trial/source"
    uv version --frozen "0.30.0+plugins.g$commit"
    uv build --wheel --out-dir "$trial/wheels"
    uv venv --python 3.12 --seed "$trial/venv"
    python=$trial/venv/bin/python
    uv pip install --python "$python" "$trial"/wheels/openai_agents-*.whl
    "$python" -I -c 'from importlib.metadata import version; print(version("openai-agents"))'
)
```

Use `"$trial/venv/bin/python"` as your interpreter for the examples. Include the printed SDK version in bug reports. The hash after `+plugins.g` identifies your source commit.

Install both publishers in the trial environment and check each one on an Agent.

```sh
uv pip install --python "$trial/venv/bin/python" "$trial"/wheels/openai_agents-*.whl \
    "$trial/source/examples/plugins/receipt_style" \
    "$trial/source/examples/plugins/turn_note"
"$trial/venv/bin/python" -I -m receipt_style
"$trial/venv/bin/python" -I -m example_turn_note
```

Now try both packages together on the shop's existing Agent.

```sh
"$trial/venv/bin/python" -I "$trial/source/examples/plugins/first_install"
```

The shop needs no API key. Look for `Put the amount first.` and `Use dollars.` in the second request. [Try the shop's input filter or remove one purchase](first_install/README.md#exercise-the-shops-final-say) and see what changes.

## Write your own callback

The [receipt callback](receipt_style/src/receipt_style/__init__.py) adds the same instruction to each request. The [note factory](turn_note/src/example_turn_note/__init__.py) lets your customer choose an instruction and which request should get it.

If your hook calls an external service, set a timeout on that request. A streamed run can wait for the hook even after a parallel input guardrail rejects the input.

## If your supplier queues tool calls

Forward a decorated tool's original invoker from inside the supplier's `on_invoke_tool` callback and await the answer there. At that point Runner has finished approval and input checks. Pass along the SDK context you received.

To estimate fees before approval, call a separate read-only helper. Calling the decorated refund invoker from an input guardrail raises `PluginError`, even if the model uses a copy of the refund tool. A queued job also gets that error if it reuses the context after the invocation ends.

Runner enforces this ordering whenever the run uses plugins, even a receipt formatter alone. Removing an optional finance plugin also leaves any review it already requested in force.

Serializing a tool context doesn't transfer a pending approval. To resume a paused order on another worker, restore its `RunState` and let Runner issue a new context.
