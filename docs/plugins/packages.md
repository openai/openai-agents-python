# Find and install a plugin

## Find the matching SDK release

For the tutorials, choose a [stable SDK release](https://github.com/openai/openai-agents-python/releases) in the `openai-agents>=0.30.0,<1` range. If you're adding a plugin to an existing app, match the SDK version in your lockfile. To check a worker's installed version, run `python -m pip show openai-agents` with its interpreter.

Download the release's **Source code (zip)** and extract it. In a Git checkout, use the tag named on the release. Each package in `examples/plugins/` declares its supported Python and SDK versions in its `pyproject.toml`.

In the fresh-environment commands, the dot (`.`) selects the SDK from that source, even if your index has a newer SDK. For an [existing app](#install-in-an-existing-app), keep the approved SDK installed.

To try one package with just the SDK, [install the receipt formatter](index.md#install-the-receipt-formatter). You can also [choose an example](#choose-an-example) for your task.

## Install in an existing app

Suppose your shop wants both receipt formatting and finance review. Before queueing real orders, [check worker compatibility](compatibility.md#can-i-enable-plugins-in-my-existing-app). You can [try a scripted order with your middleware](compatibility.md#try-one-order-with-your-middleware) without giving the agent any payment tools.

Activate a test copy of the app's environment and start in the matching release source. Keep the app's approved SDK version fixed during installation.

```sh
sdk="$(python -I -c 'from importlib.metadata import version; print(version("openai-agents"))')"
python -m pip install "openai-agents===$sdk" ./examples/plugins/finance_review ./examples/plugins/receipt_style
python -m pip check
```

The three equals signs (`===`) match the full installed version, including any local build label. If a package needs a different SDK, pip reports a conflict.

Keep your approved SDK pin when you update the app's lockfile. Inspect the diff and [test both decisions through your supplier](refund_review.md). Before deploying a worker for live payments, [check how your supplier saves orders](compatibility.md#can-i-save-a-tool-context-for-another-worker).

### When can I save a streamed run?

For tool approval, finish reading `result.stream_events()` and save `result.to_state()` at the pause. Changing the plugin lists for the next order won't change the paused order's snapshot, even if you save it later.

If you call `to_state()` before the Runner task selects its plugins, you may get a `PluginError` saying “Runner hasn't verified this stream's plugin settings.”

- If the stream is still running, keep reading it. **It can still dispatch tools.**
- If this initial check fails or is cancelled, `to_state()` can still refuse after the stream ends. Runner leaves the `RunState` you were resuming unchanged. Keep it while you fix the worker's installation.

A specialist can report a plugin conflict after checkout buys a shipping label. Replaying an older snapshot can buy it again. If a worker might have acted, [check the service's ledger and the current state](compatibility.md#did-the-previous-worker-already-pay) before retrying.

Ordinary runs without plugins keep their existing behavior. With custom settings, the refusal can happen if checking for plugins would call app code, even a getter that would return `[]`.

To transfer a refund before any worker starts it, [queue the original question](compatibility.md#can-i-queue-a-refund-before-checkout-starts).

### Check what this worker installed

Use the worker's interpreter. For example, `python -m pip show example-receipt-style` gives the installed version even if there's another wheel in your downloads. This guide uses receipt style 2.0.0, finance review 1.0.1 and catalog cache 0.2.0.

If pip says a fixed wheel is already installed, check the version on each worker. Ask the publisher to give a new version to a changed wheel. With two wheels of the same name and version, pip can leave the old code in place.

## Choose an example

| Try this | Directory in `examples/plugins/` | Distribution | What to import |
| --- | --- | --- | --- |
| [Ask finance about a refund](refund_review.md) | `finance_review` | `example-finance-review` | `finance_review.finance_review` |
| [Put the amount first](index.md#install-the-receipt-formatter) | `receipt_style` | `example-receipt-style` | `receipt_style.amount_first` |
| [Pick the turn and the instruction](#resolve-a-conflict-between-two-packages) | `turn_note` | `agents-example-turn-note` | `example_turn_note.turn_note` |
| [Mask a pickup code](protected_replies.md) | `private_reply` | `example-private-reply` | `private_reply.mask_code` |
| [Cache a typed lookup](cache.md) | `tool_cache` | `openai-agents-tool-cache` | `agents_tool_cache.cache_reads` |

Independent publishers can supply wheels through PyPI, a private index, or a direct download. Look for the `openai-agents-plugin` keyword in a catalog you trust. Review the publisher before you install anything. Its code will have your app's Python privileges.

You can inspect a wheel as a ZIP file. Compare `Requires-Python` and `Requires-Dist` in `.dist-info/METADATA` with your lockfile. Some publishers advertise the import in `entry_points.txt`. For example, `receipt_style:amount_first` means `from receipt_style import amount_first`. The SDK has no entry-point loader.

The SDK checks `Plugin.api_version` when the plugin is created. This preview uses API 1. Keep the v1 alpha in a separate environment. It shares the `openai-agents` distribution name, and its Classic and Codex loops are outside this preview.

## Resolve a conflict between two packages

Try a shop with a standing instruction and a turn-specific note. The buyer has added the note twice. To see the error for yourself, activate a fresh virtual environment and start in the [matching release source](#find-the-matching-sdk-release).

```sh
python -m pip install . ./examples/plugins/receipt_style ./examples/plugins/turn_note
python -m pip check
```

Run this shop offline. You don't need an API key.

```sh
python -I examples/plugins/first_install conflict
```

```text
example.turn-note 1.1.0 at RunConfig.plugins[1] and example.turn-note 1.1.0 at RunConfig.plugins[2] install the same plugin name. Remove one of these entries.
Provider calls and price lookups both stayed at zero.
```

Keep one copy of the note. In this example, omit `conflict` to run with the extra entry removed. Both packages should still work.

```sh
python -I examples/plugins/first_install
```

```text
Request 2 received
Write receipts.
Put the amount first.
Use dollars.

Receipt
Total $6.
```

This shop checks what reached the model on all three requests. Only the second request gets “Use dollars.” The receipt instruction reaches all three.

## Diagnose and report a problem

If the error came from a specialist, another tool may already have run. [Check the service records](compatibility.md#did-the-previous-worker-already-pay) before retrying.

| Symptom | What to do |
| --- | --- |
| `PluginConflictError` names the same formatter at `RunConfig.plugins[0]` and `Agent.plugins[0]` | The supplier installed it on the agent, and the shop added it to the run. Remove the shop's entry. |
| Two plugins replace `instructions` | Choose which publisher supplies the instructions. The other can use `append_instructions`. See [how edits combine](authoring.md#combine-two-authors-edits). |
| `The tool's plugins need the caller's Python context.` | The supplier needs to [forward the job in the caller's Python context](authoring.md#what-if-the-supplier-queues-calls). |
| `A custom context subclass cannot copy this invocation's plugin policy.` | The supplier can [put its own data inside the SDK's tool context](compatibility.md#what-if-the-supplier-uses-its-own-tool-context). |
| A receipt still starts with a greeting | Inspect the first [model request](../testing.md#inspect-model-calls). If the instruction arrived, the model chose how to word the receipt. |

For a bug report, include the installed SDK and plugin versions, the command, and the expected and actual result with synthetic data. Use the publisher's issue tracker. For the examples above, use the [SDK issue tracker](https://github.com/openai/openai-agents-python/issues). Leave customer prompts, saved orders, and payment details out of the report.

For example, suppose the instruction is missing when you try the formatter on a no-tools agent. Report what you saw on the **first** request of a fresh run. That tells the publisher where to look even if the model happened to write a perfect receipt.

When you receive a fixed wheel, [keep your original SDK pin](#install-in-an-existing-app). Run the same reproduction outside any source checkout to verify the installed fix. To roll back, restore the previous wheel and lockfile. [Check that this worker can resume existing orders](compatibility.md#choose-a-resume-worker-when-adding-plugins) before sending it any.
