# Ask finance before a supplier pays

Start with a simulated refund. Then try the same check with your supplier, including an order where its returns desk makes the payment.

## Try both decisions

Activate a fresh virtual environment. From the [matching SDK release source](packages.md#find-the-matching-sdk-release), install the finance package.

```sh
python -m pip install . ./examples/plugins/finance_review
python -m pip check
```

The package proposes two simulated $40 refunds and saves each order before deciding. It counts calls to a local tool. It needs no account or API key.

```sh
python -I -m finance_review
```

```text
Supervisor declined. Payment attempts = 0.
Supervisor approved. Payment attempts = 1.
```

## Require review from checkout

Suppose Checkout asks Returns to handle a refund. **Approving that delegation alone can let Returns pay automatically.** Require finance on the starting agent to get a decision on the payment itself.

Keep your usual `checkout_model` and `checkout_tools`. Put the exact tools the shop audited for exemption in `finance_exemptions`. They keep their usual supplier approvals.

```python
from agents import Agent
from agents.plugins import RequiredChecks
from finance_review import finance_review

finance = finance_review(*finance_exemptions)
checkout = Agent(
    plugins=[RequiredChecks(finance, policy_id="shop.refunds.v1")],
    name="Checkout",
    model=checkout_model,
    tools=checkout_tools,
)
```

If you already run a supplier's approved agent, keep using that agent. Download the [shop's handler](../assets/plugins/shop.py). It appends the same finance requirement to today's run settings and keeps your existing plugins. [Try this handler with two workers](refund_review.md). You can remove the formatter on one worker while the other holds the refund.

??? note "Can I use `plugins=[finance]`?"

    A bare finance plugin on an agent reviews the tools that agent dispatches. On Checkout, the supervisor could see “ask Returns” and never see “refund.”

    A bare plugin in `RunConfig.plugins` reaches Returns too. But a new worker could resume an earlier address approval without it and pay automatically. With `RequiredChecks` at checkout, that worker must supply the check to continue.

## What is the supervisor approving?

The demo tool takes only a dollar amount and counts attempts. In your app, show the **payee, amount and currency** for the saved request. Check them against your own order records. Let an authenticated supervisor make the decision.

A different amount or changed tool definition can require new consent. For example, the new definition might double a default fee. The payment service must also authorize the actual charge, including changes internal to the service.

## Before you enable finance on a live route

With finance on both test workers, save a refund on the supplier's actual payment route. Decline it on the second worker and check the ledger for zero attempts. Approve a separate order and check for one. A worker without finance should leave a pending refund on hold.

[Check what your workers save](compatibility.md#can-i-save-a-tool-context-for-another-worker). An old job containing a live tool context can pay without review.

### Why can't the worker identify the agent on restore?

Suppose the supplier's decorated `till` function calls `on_invoke_tool()` on Bank's agent tool. A native approval can reopen there. With `RequiredChecks`, you may see “Cannot identify the Agent handling this protected order.” Runner can't verify who asked through `till`, even with finance on the starting agent and Bank listed as a uniquely named handoff.

- **If the order is already held,** leave it pending. Keep the file and any decision. [Check the original order at the payment service](compatibility.md#did-the-previous-worker-already-pay). Don't reroute it, remove finance or resubmit the payment.
- **For new orders,** have the supplier register `bank.as_tool(...)` directly in the shop's `tools`. Check that the till's existing protections still run and repeat the restart test before enabling payments.

### Will the supplier release its locks after an outage?

Suppose Returns closes a carrier ticket as it sends its refund proposal to checkout. Ask the supplier to try a carrier outage on a test order.

- **Can finance decline the refund?** Look for this order's proposal. Decline it and check for zero payment attempts. If there's an error and no proposal, [check whether the order can be resumed](compatibility.md#finance-never-got-the-proposal-can-i-resume-the-order).
- **Can the next customer start an order?** If the carrier helper returns a packing key in its SDK error handler, that customer can be locked out. Have the supplier release the key in its own Python `finally` block.

If closing the ticket is optional, the helper could record “Carrier hasn't confirmed closure” when it catches that specific carrier error. Try both checks again. Review paid fallbacks too.

If your route needs finance and you can't verify cleanup, keep the payment tool unavailable or use a different supplier. Removing finance can make the payment automatic.

??? note "Which error handlers can be skipped?"

    While Returns still owes checkout a finance-reviewed result, the SDK won't use that open call's tool context to run an error or timeout handler. This applies to a helper's `failure_error_function` and `timeout_error_function` too. It can stop a handler from buying a replacement shipment. It can also skip a harmless outage message.

    The helper body itself can still run and charge you. Check the ledger. The approved tool keeps its own native error handling if it hasn't delegated reviewed work. Independent orders keep their own handlers.

To publish your own rule, see [what the check receives](authoring.md#ask-for-review-of-an-unfamiliar-tool) and [how to choose a policy ID](authoring.md#decide-how-far-a-check-should-apply).
