# Use plugins on your agent

Use a plugin when you want to [share a check or formatter](authoring.md#choose-a-hook) with a team that already runs its own agent. Review the publisher before installing its package. Its code runs with your app's Python privileges.

## Use a plugin from a package

After you [install the receipt formatter](#install-the-receipt-formatter), pass it to your agent.

```python title="receipt_agent.py"
from agents import Agent
from receipt_style import amount_first

checkout = Agent(plugins=[amount_first], name="Checkout")
```

The formatter asks for the amount first on each request. It sees the conversation before your app's final input filter, including text the app may later redact. A live model may still word the receipt differently.

## Try it with just the SDK

Download [`first.py`](../assets/plugins/first.py). It defines a formatter locally and prints the instruction a [scripted model](../testing.md) received. It needs no API key.

<!-- fmt: off -->
```python
--8<-- "docs/assets/plugins/first.py"
```
<!-- fmt: on -->

Run it with your SDK's interpreter.

```sh
python first.py
```

```text
Write a receipt.
Put the amount first.
```

The first line came from your agent. The plugin added the second line to this request. Omit the `plugins=[style]` line and run the file again. You'll see just `Write a receipt.`

The agent stores its plugins as a tuple. To keep both configurations, use `checkout.clone(plugins=[])`. This leaves the original agent unchanged.

??? note "Python can't find `agents.plugins`"

    Check the SDK version installed in this interpreter. For example, the published `0.29.0` wheel predates this API. [Get the matching release source](packages.md#find-the-matching-sdk-release).

## Install the receipt formatter

Get the [release source that matches your SDK](packages.md#find-the-matching-sdk-release).

For this trial, activate a fresh virtual environment. Run the commands from the extracted directory. The dot selects that release's SDK.

```sh
python -m pip install . ./examples/plugins/receipt_style
python -m pip check
```

Check what reached the model in an offline run.

```sh
python -I -m receipt_style
```

```text
Put the amount first.
```

Now [pass it to your agent](#use-a-plugin-from-a-package). To add it to an existing app, [keep your SDK pin](packages.md#install-in-an-existing-app).

If you publish a formatter like this one, tell buyers what to import. Your wheel doesn't need to declare any package entry points.

## Add the formatter to someone else's agent

If your shop already runs a supplier's agent, keep the approved agent. Add the installed `receipt_style` formatter to the shop's current run settings.

```python
from dataclasses import replace

from agents import Runner
from receipt_style import amount_first

config = replace(settings, plugins=[*settings.plugins, amount_first])
Runner.run_sync(approved_agent, "How much did I pay?", run_config=config)
```

Choose the agent if only its requests should get the instruction. In the run settings you're opting in the whole tree. A specialist reached through a handoff or `Agent.as_tool()` also gets “Put the amount first.” To remove the formatter, omit it from the next run's settings. A separate `Runner.run()` starts with its own plugins.

Keep `Agent.plugins` and `RunConfig.plugins` unchanged from the call to Runner until the attempt finishes or pauses for approval. For a stream, [finish reading it](packages.md#when-can-i-save-a-streamed-run), including cleanup if you stop it. To run different policies concurrently, give each run its own `RunConfig`. If you own the agent, you can also clone it with different plugins.

[Try it on a supplier's checkout](refund_review.md). Install the formatter and a finance check. While finance holds the refund, remove the formatter and finish the order on another worker.

### What can I change on one request?

In `first.py`, `before_model` returns a `ModelPatch`. For wording your shop supplies itself, such as its currency, consider [dynamic agent instructions](../agents.md#dynamic-instructions).

The [input filter](../running_agents.md#call-model-input-filter) on the active `RunConfig` runs after plugin edits. If a supplier's specialist uses its own run settings, check its filter too. If the publisher must never see a value, keep it out of the prepared conversation, including tool replies and history.

??? example "Checkout removed a URL. Could Pricing still send it?"

    Suppose checkout's filter removes a notice URL added by a run plugin. Checkout calls Pricing as a tool with `RunConfig(tracing_disabled=True)`. Pricing gets the same plugin and has no input filter, so the URL can reach the model on that request.

    To add the notice only to checkout's instructions, install the plugin on that agent. If Pricing must redact the URL too, have the supplier set its filter and [check the whole model request](../testing.md#inspect-model-calls). The forwarded price question can contain the same URL.

For a one-request edit, use `ctx.turn`. Turns start at one. A second user question in a fresh run starts at one again. The `turn_note` package in `examples/plugins` uses this to select a request.

??? note "Combining two publishers"

    The Runner calls plugins in the run settings first, then those on the active agent, in list order. Each callback sees its own copy of the prepared input. A provider retry uses the same edits. Only one publisher can replace each field. The Runner applies replacements before appends. On conflict, look for both entries in `PluginConflictError`. [Try a shop with a duplicate entry](packages.md#resolve-a-conflict-between-two-packages).

??? note "Using one agent for two teams"

    [Give each team its own examples](authoring.md#change-one-model-request). A publisher can use `ctx.context` to read each team's repository name while they share one agent.

## Can I use this in my app?

This preview covers the ordinary Python `Runner` on 3.10–3.14, including sync and streamed runs. [Protected replies require a supported adapter](protected_replies.md#check-your-adapter-before-enabling-protection). Before sending a live order, [try a request with your middleware](compatibility.md#try-one-order-with-your-middleware).

Realtime, voice, hosted history, UI and [workflow integrations such as Temporal](compatibility.md#can-i-use-plugins-in-a-temporal-workflow) are outside this preview.

## Next steps

- [Hold a refund for finance](review_a_tool.md). Try both decisions and check the payment attempts.
- [Stop a transfer or an email](authoring.md#stop-a-transfer-or-an-email). Count what reached the outbox.
- [Mask a pickup code](protected_replies.md). Check what the screen and the reopened order show.
- [Format an email confirmation](protected_replies.md#format-an-email-confirmation) without changing the email tool.
- [Cache an audited catalog lookup](cache.md). Check the bill and audit log across visits.
- [Choose a plugin hook or a native SDK feature](authoring.md#choose-a-hook) for something you want to build.
