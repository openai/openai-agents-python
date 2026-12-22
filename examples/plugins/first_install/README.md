# Install two publishers on the Agent you already run

The supplier's price tool requires the exact Agent the shop approved. In [checkout](./__main__.py), keep that Agent and install two plugins in the shop's run settings.

Before you install the [receipt formatter](../receipt_style/src/receipt_style/__init__.py) or the [note factory](../turn_note/src/example_turn_note/__init__.py), review their callbacks. Each runs with your app's Python privileges and sees the conversation before your input filter can redact it.

## See what reached the model

Start with an SDK that meets both publishers' requirements ([receipt style](../receipt_style/pyproject.toml), [turn note](../turn_note/pyproject.toml)). If you're trying this PR, [build and run the shop in a fresh environment](../README.md#try-this-pr-from-source).

If you already have a compatible SDK, build and install the wheels from the repository root.

```sh
uv build --wheel --out-dir dist examples/plugins/receipt_style
uv build --wheel --out-dir dist examples/plugins/turn_note
python -m pip install dist/example_receipt_style-2.0.0-py3-none-any.whl dist/agents_example_turn_note-1.1.0-py3-none-any.whl
python -I examples/plugins/first_install
```

The local Responses endpoint looks up two prices and writes the receipt on request three. The shop checks that the receipt style reached all three requests and that only the second got the note about dollars. You should see

```text
Request 2 received
Write receipts.
Put the amount first.
Use dollars.

Receipt
Total $6.
```

The [receipt publisher](../receipt_style/README.md) exports a plugin ready to install. The [note publisher](../turn_note/README.md) exports a factory. The shop chooses the turn and the words.

## Exercise the shop's final say

```sh
python -I examples/plugins/first_install app
python -I examples/plugins/first_install conflict
```

In the first visit the shop's input filter removes `Use dollars.` before the request reaches the endpoint. In the second visit the shop installs the note twice. The error identifies both list entries.

Run `python -I examples/plugins/first_install` again to try the fix. With the second note removed, the price lookups and both edits should work.

## Keep one purchase

In your app, remove the receipt import and its installation entry. The `without-receipt` visit in this example omits both, so you can try uninstalling the wheel.

```sh
python -m pip uninstall example-receipt-style
python -I examples/plugins/first_install without-receipt
```

Request two still contains `Use dollars.` The local receipt still totals $6.
