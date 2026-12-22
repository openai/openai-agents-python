# Plugin compatibility and recovery

**Did checkout fail?** [Check whether the previous worker already paid](#did-the-previous-worker-already-pay) before you retry.

## Can I enable plugins in my existing app?

Use the [matching SDK release](packages.md#find-the-matching-sdk-release). This preview covers Python 3.10–3.14 and the ordinary `Runner`, including sync and streamed runs.

| What your app uses | What to check |
| --- | --- |
| A provider-hosted tool | The provider may run it before the shop can ask for review. See [which calls you can review](authoring.md#ask-for-review-of-an-unfamiliar-tool). |
| Protected replies | Use Responses over HTTP or completed `ScriptedModel` output. [Check model and capture settings](protected_replies.md#check-your-adapter-before-enabling-protection). |
| A cache or a wrapper around a tool | [Decide whether to grant access](cache.md#do-you-need-to-grant-access). Without a grant the wrapper is skipped. With one, check for missed audit entries and [duplicate charges on timeout](cache.md#try-the-cache). |
| Supplier cleanup in `failure_error_function` or `timeout_error_function` | [Try a carrier outage before enabling finance](review_a_tool.md#will-the-supplier-release-its-locks-after-an-outage). A helper can run even if the SDK skips its error handler. |
| A supplier's job queue | [Check what it saves](#can-i-save-a-tool-context-for-another-worker). A stale job can pay without review. |
| Middleware that replaces `Runner.run` or `Runner.run_streamed` | [Keep the middleware enabled and leave plugins off that worker](#can-i-keep-my-security-middleware). |

Realtime, voice, hosted history, UI integrations, and [workflow integrations such as Temporal](#can-i-use-plugins-in-a-temporal-workflow) are outside this preview.

### Try one order with your middleware

The SDK checks for replacements of `Runner.run` and `Runner.run_streamed` when a run starts. You can construct the agent even if the worker will refuse the run.

Before queueing live work, put [`first.py`](../assets/plugins/first.py) beside your app's entry script on a test worker. This agent has no tools. It uses a scripted model and needs no API key. Importing it leaves your middleware and trace provider in place.

After the worker's usual setup, **run one of these blocks in a test-only handler**. Your middleware still sees the test text. The model has one scripted reply. To try another mode, start a fresh test worker.

??? example "Async worker"

    ```python
    from agents import Runner
    from first import checkout, model

    await Runner.run(checkout, "I paid $18.50.")
    print(model.calls[0].system_instructions)
    ```

??? example "Streamed worker"

    ```python
    from agents import Runner
    from first import checkout, model

    result = Runner.run_streamed(checkout, "I paid $18.50.")
    async for event in result.stream_events():
        pass
    print(model.calls[0].system_instructions)
    ```

??? example "Synchronous worker"

    ```python
    from agents import Runner
    from first import checkout, model

    Runner.run_sync(checkout, "I paid $18.50.")
    print(model.calls[0].system_instructions)
    ```

Look for both lines in the model's request.

```text
Write a receipt.
Put the amount first.
```

If the SDK reports a replaced Runner method, [keep your middleware enabled](#can-i-keep-my-security-middleware) and leave plugins off that worker. If you see both lines, you've checked one request. Next, [try your supplier's full checkout on a test ledger](#can-i-keep-my-security-middleware).

## Did the previous worker already pay?

[Check the payment service's ledger](../human_in_the_loop.md#recovering-after-a-crash). Even when the app gets an inventory error, the SQLite session can contain a redacted receipt for an earlier payment. If the outcome is uncertain, leave the order pending.

Suppose a specialist reports a plugin conflict after Shipping buys a label. The `RunState` you passed to the Runner may already record the purchase. If the state can be exported, [save its current contents](../human_in_the_loop.md#keep-approval-state-on-the-server) alongside the original snapshot. Replaying the older snapshot can buy the label again.

**If a specialist's check vetoes the refund, it stays blocked.** The SDK skips the error formatter on that delegated call, even if carrier cleanup then fails. Jobs already underway can finish and issue receipts. To review express shipping fees too, [require finance at checkout](authoring.md#require-review-from-checkout). Even if a shipment started before the veto, its payment tool then needs approval.

### Finance never got the proposal. Can I resume the order?

If the Runner is still working, wait for its result. Save the latest state before transferring the order. If a review changed while you were saving, take the copy again from the latest result.

Suppose [carrier cleanup fails](review_a_tool.md#will-the-supplier-release-its-locks-after-an-outage) as Returns sends its result back. You can get `This order doesn't contain the response that needs tool review.` There may be no resumable state. Don't replay a pre-outage snapshot.

Check the shop's decision record as well as the [payment service's ledger](../human_in_the_loop.md#recovering-after-a-crash). No debit could mean that finance declined.

- If the service paid, get its receipt. Honor a recorded decline. If you're unsure, keep the refund pending.
- If you have a current proposal, compare its payee, amount, currency and decision to the service's records before resuming.
- If the shop and service confirm an outstanding, authorized refund and the order can't resume, request a fresh proposal under finance review. Have the service check the original order and idempotency key on that attempt too.

### Why is the run still waiting after a payment?

Suppose checkout has a session and an output guardrail. The customer gets their refund, then a plugin fails during a rate lookup. The Runner can save a redacted record of the payment call. It waits for any [parallel input guardrail](../guardrails.md#execution-modes) to admit the turn first.

Give that guardrail a way to finish even if the handoff or end hook never runs. Set a timeout if it calls a fraud service. For a check that must pass before checkout starts, use `run_in_parallel=False` on the starting agent.

Even after admission, the SDK can omit the receipt when the original model response includes a reasoning item. Cancellation can also leave the session without a receipt. Check the payment service's ledger before retrying.

## Choose a resume worker when adding plugins

Installing finance today leaves yesterday's saved orders unchanged. An order waiting for address approval may have no requirement to review a later refund. Route it to a worker with your [current policy](authoring.md#require-review-from-checkout).

| What the worker finds | Next step |
| --- | --- |
| A supervisor declined a saved native approval before finance ran | Before resuming, record the decline at the payment service. If the call to Returns is exempt, its usual outage handler can still mail a check. Have the service enforce the decline on the mailed refund and its fee too. |
| After an SDK upgrade, the worker holds an old order where Returns already ran | Keep it pending while you [look up the original order at the payment service](#did-the-previous-worker-already-pay). If Returns paid but checkout never got its result, an older worker can pay again. |
| A missing required check | Keep the order pending. Install `RequiredChecks` with the recorded policy ID, plugin name, and check hooks. A compatible wheel update can supply them. |
| Runner can't identify the agent for a saved refund through a supplier's till | Keep the order pending. [Check how the till calls the bank](review_a_tool.md#why-cant-the-worker-identify-the-agent-on-restore). |
| A sandbox router hides a check in the returns desk's run settings | [Move the existing check with your supplier](#how-do-i-resume-a-refund-in-a-sandbox). |
| A new review request for a local MCP payment you already approved | A saved name can't identify the live server. Check which server this worker will pay through. Have the supervisor decide and resume on that worker. |
| A state that belongs to a different starting agent | A live `RunState` still refers to the original agent. Restore with `await RunState.from_string(approved_agent, state.to_string())`. Use that same approved agent and today's settings to resume. |
| Schema `1.29` on SDK `0.29.0` | This SDK refuses orders saved with required checks or plugin reviews. [Route to a compatible release](packages.md#find-the-matching-sdk-release). |
| An order from an earlier experimental plugin build | This preview doesn't migrate those snapshots. Drain or reconcile the order on its original deployment. |

[Keep the worker's plugin lists stable](index.md#add-the-formatter-to-someone-elses-agent) during an attempt. Give handoff destinations distinct names before saving orders. If an approval could go to the wrong desk, leave the order pending. You can restore it with the original agents if your shop still approves them.

### Can I queue a refund before checkout starts?

If no worker has started the order, queue the original question. Your shop must restrict this queue to workers that [install the shop's `RequiredChecks` at checkout](review_a_tool.md#require-review-from-checkout). If no worker can supply finance, leave the order pending.

Claim the order once and run the approved agent with the question and your usual session. Creating a `RunState` by hand for a new order can skip input guardrails and earlier session history.

After a pause, transfer the state from `result.to_state()`. It carries the finance requirement. [Check the payment service's ledger](#did-the-previous-worker-already-pay) before retrying any order that might already have run.

## How do I resume a refund in a sandbox?

If the `SandboxAgent` router hides the finance settings passed to `returns.as_tool()`, you can recover the order with both sandboxes in place.

1. With the supplier, move the existing `RequiredChecks` entry to the [shop's starting agent](authoring.md#require-review-from-checkout) or outer run.
2. Keep the policy ID from the error. Audit exemptions for the wider scope.
3. On the new worker, restore the same order with `await RunState.from_string(approved_agent, snapshot)`.

If the supplier declares the returns agent on that route, moving the entry to that agent keeps the check local.

If the supplier can't move the entry, keep the order pending. Adding a second copy can cause a conflict [after another tool has paid](#did-the-previous-worker-already-pay).

## Can I save a tool context for another worker?

For another process, [save the pending `RunState` on the server](../human_in_the_loop.md#keep-approval-state-on-the-server). Use `state.to_string()` and restore it with `await RunState.from_string(approved_agent, snapshot)`.

Within a live call, forward the `ToolContext` issued by the SDK. You can make a standard shallow copy or use `dataclasses.replace(ctx, context=order)` to give the desk its own app data. To hand a job to an existing worker on the same event loop, [also forward the caller's Python context](authoring.md#what-if-the-supplier-queues-calls).

!!! warning "Replaying a job can pay a refund that's waiting for review"

    Suppose only the returns desk requires finance. Before that desk runs, a supplier might pickle the checkout's live tool context or copy it as a custom subclass. The desk then puts the refund on hold. If the supplier replays the old job after finance is removed, it can start a new automatic refund. **Money can leave the account without a supervisor's decision.**

    Don't pickle a live tool context or reconstruct it as a vendor subclass. Set aside any jobs already saved that way and reconcile them with the payment service before retrying.

For a shop-wide rule, [require finance on the starting agent](authoring.md#require-review-from-checkout) or the outer run. That setting doesn't make pickled or rebuilt contexts safe. Authorize each payment and enforce idempotency at the service.

??? note "How can I check a supplier I don't control?"

    Ask what its workers save between shifts. Then try its usual restart against your payment service's **test ledger**. While a refund waits for finance, give the order to a test worker without finance installed. The original order should stay pending, with zero payment attempts.

    Put finance back and decline that same refund. On a separate order, pay once by approving it. These checks tell you about the jobs you tested. Reconcile older jobs separately.

## What if the supplier uses its own tool context?

If a plugin or `RunConfig.on_plugin_event` listener is already active at this call, `MyToolContext.from_agent_context(...)` raises `PluginError` when converting to a supplier's subclass. It can fail even if this tool never delegates. If a specialist introduces the first plugin later, that conversion can succeed and [a copy can lose a finance hold](#can-i-save-a-tool-context-for-another-worker).

The supplier can keep its own visit data inside the standard [`ToolContext`](../context.md#advanced-toolcontext). For example, this pickup tool gets the desk from the shop that called it.

```python
from dataclasses import dataclass

from agents.decorators import tool
from agents.tool_context import ToolContext


@dataclass(frozen=True)
class StoreVisit:
    pickup_desk: str


@tool
def pickup_location(ctx: ToolContext[StoreVisit]) -> str:
    return f"Collect your order at {ctx.context.pickup_desk}."
```

If the shop passes `context=StoreVisit(pickup_desk="Harbor Pier")` to `Runner.run()`, this tool returns `Collect your order at Harbor Pier.` A supplier wrapper can forward the context it receives or use the standard `ToolContext.from_agent_context(...)` factory.

## Can I keep my security middleware?

If your middleware replaces `Runner.run` or `Runner.run_streamed`, there's no supported way to enable plugins on that worker, even if your app calls `Runner.run_sync`. **Keep the middleware enabled.** Runs without plugins still use it. The SDK [checks when a run starts](#try-one-order-with-your-middleware), but a replacement can bypass the SDK entirely.

!!! warning "Account for old jobs before changing this worker"

    If the replacement catches the SDK's refusal or leaves work running in the background, an old invocation can still bill after you remove the shop's policy. If you remove the replacement while a delegation is queued, a new run can disclose the shop's private cost.

    Stop sending new orders to the worker. With your vendor, check that its queued and running jobs have finished, including any that outlived the handler. [Save pending orders as RunState](#can-i-save-a-tool-context-for-another-worker). If you can't account for a job, keep its payment blocked at the service.

    If the worker already changed, check what those jobs disclosed and reconcile their payments before retrying.

Ask your vendor for an integration that protects the supplier's specialist and leaves those methods in place. A [hook on the checkout alone can miss a refund](authoring.md#choose-a-hook). Plugins work with native hooks, guardrails, [trace processors](../tracing.md), and supported model adapters. An experimental default runner can still forward runs and their settings to the SDK.

Suppose a frozen customer may look up their address but may never enter the returns desk. Moving that rule to a blocking input guardrail in the shop's run settings can stop a direct request and still miss the supplier's call when checkout resumes.

A wrapper that changes only `Runner.run_sync` and forwards to the SDK can pass the synchronous probe. If you call a supplier through that wrapper, it sees checkout. The supplier can still reach Returns through an asynchronous call that the wrapper never sees.

Try the vendor's update with simulated accounts.

| Test order | What to check |
| --- | --- |
| Approve the address lookup for a frozen account. | Confirm with the supplier that the returns desk was never entered. |
| Freeze an account after finance approves. | On resume, the customer can't reenter the desk or pay. |
| For two eligible accounts, [decline one refund and approve the other](review_a_tool.md#try-both-decisions). | Only the approved refund appears in the test ledger, once. |

Zero debits alone could mean the order is still waiting for finance. Keep live orders pending until you've verified both the access rule and the payment decision.

## Can I use plugins in a Temporal workflow?

[Temporal](../running_agents.md#temporal) and other workflow integrations are outside the plugin preview. In a Temporal checkout, an order stayed pending when the workflow tried to restore the returns desk's required finance check.

A shop can own the payment check in its workflow code. In a versioned workflow, that check let the reviewer stop a refund. When a later deployment omitted the check, the workflow scheduled the payment activity. Keep the guard in every workflow version that can handle the order, and verify approval at the payment service.
