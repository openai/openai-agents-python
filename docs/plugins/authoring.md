# Write a plugin for someone else's agent

## Choose a hook

If you own the tool, you can [mark it as needing approval](../human_in_the_loop.md#marking-tools-that-need-approval). If you own the app, use [lifecycle hooks](../agents.md#lifecycle-events-hooks) to observe a run, [guardrails](../guardrails.md) to check data, or [the model input filter](../running_agents.md#call-model-input-filter) to make the final edit to a request.

A shop can stop a direct refund by raising an exception in `RunHooks.on_tool_start`. In the [supplier tutorial](refund_review.md), that hook sees `shipping_address` and `ask_returns`. The returns desk issues the refund under its own settings, where the shop's hook and input filter don't run. The shop's required tool check applies to that payment.

| What your customer needs | Hook to publish | What to check before using it |
| --- | --- | --- |
| Change an instruction on one turn | [`before_model`](#change-one-model-request) | It sees the prepared conversation, including text the app may later redact. |
| Ask finance about a payment | [`check_tool`](#ask-for-review-of-an-unfamiliar-tool) | The Runner must dispatch the tool locally. Only the app can approve. |
| Stop a transfer | [`before_handoff`](#stop-a-transfer-or-an-email) | It can distinguish two handoffs to the same desk. For an `Agent.as_tool()` route, use `check_tool` on the registered tool. |
| Stop an end hook from sending a report | [`before_output`](#stop-a-transfer-or-an-email) | Earlier stream events and tool traces may already contain the report. If a tool sends it, check that tool. |
| Format an email confirmation | [`filter_response` on the assistant's reply](protected_replies.md#format-an-email-confirmation) | You need no access to the email tool. If the app displays the tool result itself, format it in the app. |
| Keep a private value off the client's screen | [`filter_response` to edit, `check_response` to veto release](protected_replies.md) | This waits for the completed reply and requires a supported adapter. |
| Cache a lookup and format each visit | [`around_handler` for the cache, `around_call` for the formatter](cache.md) | [Without a grant](cache.md#what-happens-if-a-worker-forgets-the-grant), that wrapper is skipped. On a paying tool, [even a formatter can delay the receipt enough to trigger a second charge](cache.md#try-the-cache). |

## Ask for review of an unfamiliar tool

A shop wants finance review for its supplier's payment tool. It can [use your check](review_a_tool.md) without giving you the tool's name or argument schema. Let the shop pass the exact tool objects it has audited to your factory.

```python
from agents import FunctionTool
from agents.plugins import Plugin, PluginContext, PluginDecision, PluginToolCall


def finance_review(*exempt_tools: FunctionTool) -> Plugin[object]:
    def check(ctx: PluginContext[object], call: PluginToolCall) -> PluginDecision | None:
        if any(call.matches(tool) for tool in exempt_tools):
            return None
        return PluginDecision.REVIEW

    return Plugin(name="my_finance_review.refunds", version="1.0.0", check_tool=check)
```

The check gets a read-only view with the tool name, namespace and call ID. It receives no payment arguments. To exempt a tool, have the shop audit the exact object in the supplier's inventory, including any wrappers.

- If an adapter registers a copy, the check requests review even if the name is identical.
- If the supplier changes the behavior of the same object, it still matches. Re-audit it before using the exemption.

| Return value | Who decides |
| --- | --- |
| `None` | Every other check still applies, including the supplier's usual approvals. |
| `PluginDecision.REVIEW` | Only the app can approve. The shop chooses and authenticates the reviewer. |
| `PluginDecision.DENY` | The action cannot run, even if the app would approve. |

One decision can cover two plugins requesting review of the same payment. Either plugin can still deny it. A previous "always approve" can't satisfy a new review. Get a fresh decision for a [changed payment](review_a_tool.md#what-is-the-supervisor-approving).

Review covers local functions and tools the Runner dispatches through a local MCP client. A provider-hosted tool may execute before the Runner receives its result.

Ask a prospective buyer to [try their supplier's outage recovery](review_a_tool.md#will-the-supplier-release-its-locks-after-an-outage). For example, if the supplier normally unlocks its desk in a tool error handler, that desk could stay locked.

## Change one model request

Two teams share one repository guide. Each team wants examples from its own project. As the publisher, describe the one field your plugin needs. The buyer can keep their own context type. Use the buyer's model as `model` below.

```python
from dataclasses import dataclass
from typing import Protocol

from agents import Agent, Runner, RunResult
from agents.plugins import ModelPatch, Plugin, PluginContext
from agents.run_config import ModelInputData


class HasRepo(Protocol):
    @property
    def repo(self) -> str: ...


def use_project(ctx: PluginContext[HasRepo], request: ModelInputData) -> ModelPatch | None:
    if ctx.turn == 1:
        return ModelPatch(append_instructions=f"Give examples from {ctx.context.repo}.")
    return None


repo_guide = Plugin[HasRepo](name="repo_guide", version="1.0.0", before_model=use_project)


# The buyer supplies its own context and model.
@dataclass(frozen=True)
class Project:
    repo: str


guide = Agent[Project](plugins=[repo_guide], name="Repository guide", model=model)


async def explain(project: Project, question: str) -> RunResult:
    return await Runner.run(guide, question, context=project)
```

For example, `await explain(Project(repo="shop/catalog"), "Where are the tests?")` adds `Give examples from shop/catalog.` to that run's first request. Pass a `Project` for each request. Two teams can use the same agent concurrently without changing its settings.

!!! warning "Who sees the repository name?"

    Use a repository name the team can share with the model. Reading private files would require a separate, authorized tool. The plugin can see both the [app context](../context.md) and the prepared conversation, including earlier tool replies and text the app may later redact.

### Which desk's data does the callback see?

To use `repo_guide` at both checkout and returns, move it from the agent to the outer `RunConfig.plugins`. The inherited callback receives **the active desk's app data** in `ctx.context`.

Desks share that data by default. A supplier can give returns just its order by passing `dataclasses.replace(tool_ctx, context=order)` to its original `Agent.as_tool()` invoker. If `order.repo` is `"shop/returns"`, the specialist's first request gets `Give examples from shop/returns.`

Use a small protocol like `HasRepo` for fields every desk can supply. For example, a finance check might need just `order.customer`. Leave the shop's private books and approval credentials out of that order. Keep authority to approve payments with the app or payment service.

### Combine two authors' edits

The Runner calls run plugins first, then the active agent's plugins, in list order. Each `before_model` callback sees its own copy of the same prepared request. A provider retry uses the same edits.

Use `ModelPatch(instructions=...)` or `ModelPatch(input=...)` to replace that field. The Runner applies replacements before appends. Only one publisher can replace each field. On a conflict, `PluginConflictError` names both entries before the provider call. The app's `call_model_input_filter` runs last.

Model turns start at one. A handoff continues that count. An `Agent.as_tool()` call starts its own count. To test an instruction, [inspect the request](../testing.md#inspect-model-calls) on the intended turn. A live model may still word its answer differently.

[Try a conflict between two installed packages](packages.md#resolve-a-conflict-between-two-packages) and check the instructions after you fix it.

## Decide how far a check should apply

An ordinary agent plugin applies while its agent is active. Run plugins follow handoffs and `Agent.as_tool()` calls, even to a specialist with its own run settings. So do required checks, observers, and the outer app's tool grants.

A direct `Runner.run()` call starts an independent installation, even inside a hook. If your app orchestrates several runs, install its policies on each one.

For example, a vendor starts a run to export a report. If its export check vetoes while inventory fails, the report stays withheld. The vendor's caller may handle the inventory error by charging an outage fee. Require finance on the run that dispatches that fee, or enforce review at the service.

### Require review from checkout

[Install `RequiredChecks` on the starting agent or the run](review_a_tool.md#require-review-from-checkout) if the next worker must supply that check.

The shop chooses the policy ID because it decides what finance review means and who can approve. For example, `shop.refunds.v1` could mean that every tool call outside the shop's audited exemptions waits for a finance supervisor.

On another worker, supply that same policy ID, plugin name, and all the recorded check hooks. Only checks become requirements. The shop can upgrade to a publisher version that still fulfills its policy or remove an unrelated formatter. If you give new orders a different requirement, keep a compatible worker for orders saved under the old one.

Suppose you save an order while Bank waits for finance to review a refund. Courier has an approved shipment in the same order. If the next worker lacks Bank's required check, Runner holds the whole order. Even Courier's shipment waits.

Bank's check follows agents that Bank delegates to. Courier is a sibling of Bank, so it keeps its own checks. If you install finance only on Bank, a worker without finance can resume an order saved before Bank's first visit or after Bank finishes. To require finance at those points too, install it at checkout.

A saved `RunState` can't load a plugin or grant tool access. Supply today's approved Agent, exemptions and grants on each worker. See [how to recover a held order](compatibility.md#choose-a-resume-worker-when-adding-plugins).

### What if the supplier queues calls?

If the supplier just needs a concurrency limit, share `slots = asyncio.Semaphore(2)` across calls on the same event loop. Inside the tool wrapper, call the original async invoker with the SDK context and arguments.

```python
async with slots:
    return await invoke(ctx, args)
```

This keeps the call in the requesting task. If you forward a granted wrapper or a delegate with plugins to an existing worker, passing its `ToolContext` alone isn't enough. The Runner refuses to run the plugin in another call's Python context, even within one order. An ordinary queued function can still use `check_tool` for finance review without a grant.

??? note "Forwarding to an existing worker"

    Suppose one worker serves two shops. Calling the invoker inline can put Harbor's pickup time in Hill's trace.

    For a worker on the same event loop, capture `issued = contextvars.copy_context()` in the requesting wrapper. Enqueue it with `ctx`, `args` and the original `invoke`. The worker can read your app's context variables even if you gave it just an order in `ctx.context`.

    At dequeue, **leave the previous customer's `except` block before creating or awaiting the task**. An eager task can start inside that handler, and a failed await there can attach the other customer's exception.

    ```python
    async def forward(invoke, ctx, args):
        return await invoke(ctx, args)


    task = issued.run(asyncio.create_task, forward(invoke, ctx, args))
    ```

    This calls `invoke` in Harbor's context, even if the supplier chooses the invoice currency before returning a coroutine. It can't change a task the supplier has already started.

    Have the worker await `task` and pass the result or error back to the waiting wrapper. Copying context alone can leave a pickup running after the caller cancels. Skip cancelled jobs, cancel and await any task they've started, and notify waiting callers if the worker stops.

    Once the wrapper returns, its invocation can no longer delegate under the shop's policy. To wait for a person across restarts, [save the pending order](refund_review.md#2-save-the-order-before-anyone-proposes-a-refund).

If the next worker is in **another process**, [save and restore the order with `RunState`](compatibility.md#can-i-save-a-tool-context-for-another-worker). Replaying a pickled tool context can start a new payment without review.

Try a full order through the approved supplier before granting raw tool access in production. If the supplier bought a shipping label before forwarding the ticket, a refusal at that point can't undo the charge. Check the service's ledger before retrying.

## Stop a transfer or an email

Ask how the supplier reaches the report desk. If it uses `Agent.as_tool()`, `before_handoff` never sees that call. [Check the registered tool](#ask-for-review-of-an-unfamiliar-tool) to keep the desk from running.

From the [matching release source](packages.md#find-the-matching-sdk-release), try both checks on the same report desk. Use that release's SDK interpreter. The model is scripted and the outbox is local. You don't need an API key.

```sh
python -I examples/plugins/hold_report.py
```

```text
Order               Outcome   Transfers   Drafts   Emails
Finance hold        Held              0        0        0
Wrong recipient     Held              1        1        0
Finance inbox       Sent              1        1        1
```

On the finance hold, `before_handoff` stops the transfer itself. For the wrong recipient, `before_output` sees the drafted report and prevents the end hook from sending it. Both checks pass for the finance inbox.

### Write your own veto

The supplier's checkout can preview a letter or post it. Both routes go to Reports. On a preview order, the shop wants to keep the preview open and prevent a postage charge. Let the shop pass your plugin the exact route it audited.

```python
from agents import Handoff
from agents.plugins import Plugin, PluginContext, PluginDecision, PluginHandoff, VetoDecision


def preview_only(preview: Handoff) -> Plugin[object]:
    def check(ctx: PluginContext[object], selected: PluginHandoff) -> VetoDecision:
        if selected.matches(preview):
            return None
        return PluginDecision.DENY

    return Plugin(name="reports.preview_only", version="1.0.0", before_handoff=check)
```

Ask the supplier for the registered `Handoff` object to audit. For example, if it put `preview = handoff(reports, on_handoff=open_preview)` in `Agent.handoffs`, use that same object as `audited_preview`. A copy won't match. Listing just the destination agent lets the Runner create a new route. Re-audit if the supplier changes the callback on the registered route.

Keep the supplier's approved agent. For each preview order, add your check to the shop's usual settings.

```python
from dataclasses import replace

from agents.plugins import RequiredChecks

preview_settings = replace(
    settings,
    plugins=[
        *settings.plugins,
        RequiredChecks(preview_only(audited_preview), policy_id="shop.preview.v1"),
    ],
)
```

Try both routes with `run_config=preview_settings`. The preview should open. Check the posting service's ledger for zero charges. This check declines any route except the audited preview.

The check gets a read-only view with the selected tool name and declared destination. It gets no call arguments. For a desk-wide closure, you could check `selected.agent_name == "Reports"`. Here that would close both routes.

Use `VetoDecision` for `before_handoff`, `before_output`, and `check_response`. Return `PluginDecision.DENY` to veto or `None` to continue with the next check. Only `check_tool` can return `PluginDecision.REVIEW`.

| Check | When it runs |
| --- | --- |
| `before_handoff` | Checks the selected route before its callback runs. A custom callback can select a different agent. Enable [`run_handoff_input_guardrails`](../guardrails.md#input-guardrails-after-a-handoff) to run the selected agent's input guardrails. |
| `before_output` | Checks an independent copy of the typed final output, even for a report written by a tool. Use types that support `copy.deepcopy()`. A veto or copy failure stops both end hooks. |

A `before_output` veto can't recall earlier stream events. [Protect the reply](protected_replies.md) if you need to check it before the client sees the first word. If a tool wrote the report, its result may already be in a trace. The SDK includes sensitive trace data by default. [Choose what to capture](../tracing.md#sensitive-data) before the run starts.

A veto raises `PluginDeniedError`. A broken callback raises `PluginError`. Both stop the checked action. If [other work fails at the same time](#decide-how-far-a-check-should-apply), the app may see that error.

## Explain a decision without collecting the payload

Set [`RunConfig.on_plugin_event`](../ref/run_config.md#agents.run_config.RunConfig.on_plugin_event) to a synchronous callback. [`PluginEvent`](../ref/plugins.md#agents.plugins.PluginEvent) gives the publisher, version, hook, turn, and action.

Keep private values out of plugin names, versions and policy IDs. For example, a policy ID containing a customer's card number could appear in a recovery error.

**A notice can arrive after the bank has paid.** If the listener raises `ValueError`, the decision still stands. To stop a payment, use `check_tool`.

For the single proposed payment in the [refund tutorial](refund_review.md), follow it from request to ledger.

| What the shop wants to know | Where to look |
| --- | --- |
| Did finance request review? | Look for `hook="check_tool"` and `action="requested"`. The tool may never run. |
| Did the Runner dispatch the tool? | `check_tool` reports `withheld` if the Runner never invoked the tool on that attempt. `dispatched` means it invoked the tool. The call can still fail, or a wrapper can skip the body. |
| Did money move? | Check the payment service's ledger. Even after a debit, [the run can still be waiting](compatibility.md#why-is-the-run-still-waiting-after-a-payment). |

??? note "When and where will my listener run?"

    It runs on the event loop that started the run with your settings. For example, the shop can receive a specialist's notices on the shop loop even if the specialist works on another thread. Log safe fields from the event. The listener's Python context can include private data from the reporting desk.

    Each distinct listener is called once per event. On a shared loop, the shop's listener runs first. The run that installed a listener delivers its queued notices before it returns, pauses for approval, or raises. For a streamed run, wait for the stream to finish. Work still finishing can report later if the loop stays open.

### Which of two concurrent payments did the Runner dispatch?

You can match an outcome to an individual call **if you or the supplier observed that call's `ToolContext`**. In that tutorial, your outer hook sees the `ask_returns` delegation. For payments inside the returns desk, ask the supplier for the mapping. The supplier can pass `hooks=` to [`Agent.as_tool()`](../ref/agent.md#agents.agent.Agent.as_tool) to observe those payments.

Keep a `call_ids` dictionary with that desk's run. Two orders can have the same `tool_call_id`. In [`on_tool_start`](../ref/lifecycle.md#agents.lifecycle.RunHooksBase.on_tool_start), record both IDs.

```python
from agents.tool_context import ToolContext

if isinstance(context, ToolContext):
    call_ids[context.invocation_id] = context.tool_call_id
```

At this point, approvals and tool input guardrails have passed. A final argument check can still refuse the call. Keep the mapping through the run, even after `on_tool_end`. When you receive a `dispatched` or `withheld` event, look up its `invocation_id`. This works with tracing off.

If you have no match, leave the event unassigned. You can still approve or decline the refund. If a bank sends the money and the connection closes before it replies, check that order's ledger entry before retrying.

??? note "Why might an event or ID be missing?"

    Earlier holds and decisions have no invocation ID. A resumed delegation can continue without a fresh start hook and pause again without an end hook. Immediate cancellation can leave you without an outcome event.

The same mapping tells you which of two concurrent [catalog reads](cache.md) was a cache hit. The example cache's `body_replaced` event identifies the read that skipped the backend. Validation and delivery can still fail afterward.

## Give your customer a wheel

In a new directory, save the [finance factory](#ask-for-review-of-an-unfamiliar-tool) as `src/my_finance_review/__init__.py`. Its plugin name is `my_finance_review.refunds`. The following builds a wheel pinned to the SDK version in your test environment.

```sh
set -eu
sdk="$(python -I -c 'from importlib.metadata import version; print(version("openai-agents"))')"
touch src/my_finance_review/py.typed
cat > pyproject.toml <<EOF
[project]
name = "my-finance-review"
version = "1.0.0"
requires-python = ">=3.10,<3.15"
dependencies = ["openai-agents===$sdk"]
keywords = ["openai-agents-plugin"]

[build-system]
requires = ["hatchling"]
build-backend = "hatchling.build"
EOF
python -m pip wheel --no-deps --wheel-dir dist .
```

## Try your own wheel on the two workers

Set `REVIEW_WHEEL` to the absolute path of your wheel in `dist/`. In a fresh directory, complete [step 1 of the refund tutorial](refund_review.md#1-install-the-two-packages). In the same shell, install your wheel with those workers' SDK and dependency versions pinned.

```sh
"$first" -m pip install -c worker-versions.txt "$REVIEW_WHEEL"
"$first" -m pip check
"$second" -m pip install -c worker-versions.txt "$REVIEW_WHEEL"
"$second" -m pip check
```

In this shop's `shop.py`, change the import to `from my_finance_review import finance_review`. Both workers use that handler. The original package is still installed, but the shop now uses yours.

[Start a new order](refund_review.md#2-save-the-order-before-anyone-proposes-a-refund). On the second worker, look for `my_finance_review.refunds asked you to review …`. If it still says `finance_review.refunds`, check the handler's import and the plugin name in the wheel you built.

Follow the remaining steps. Look for zero payment attempts on the declined order and one on the approved order. If you already have orders pending under another publisher, [keep a worker for them](compatibility.md#choose-a-resume-worker-when-adding-plugins).

### Tell buyers what to expect

Before publishing, set your own distribution name and issue URL. Declare the Python and SDK ranges you've tested. Tell buyers what data your hooks see, what you retain, and which changes affect pending orders. Include a command to test the installed wheel.

If your package supplies tools, have the buyer register them in the ordinary `Agent.tools` inventory before audit. Honor the buyer's wrappers, filters, and removals.

See the [API reference](../ref/plugins.md) for callback signatures.
