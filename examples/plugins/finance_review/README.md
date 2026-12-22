# Review tools your shop didn't write

Install this package on the supplier's existing Agent. Any local function you haven't exempted waits for a decision from your app. This includes local MCP tools dispatched by Runner. Provider-hosted tools run outside this check.

## Try both decisions

Use Python 3.10–3.14. This wheel requires [`openai-agents>=0.30.0,<1`](pyproject.toml).

If your index has no compatible SDK yet, [build the preview from source](../README.md#try-this-pr-from-source). Activate the environment it creates with `. "$trial/venv/bin/activate"`.

To build the finance wheel, run `uv build --wheel` in this package's directory. You'll find it in `dist/`. Run these commands from the directory containing your built or downloaded wheel.

If you're upgrading a preview worker, include the path to the matching SDK wheel on the `pip install` line. An earlier SDK preview can satisfy the version range and still lack `call.matches`, which finance 1.0.1 uses to check your exemptions.

```sh
python -m pip install ./example_finance_review-1.0.1-py3-none-any.whl
python -I -m finance_review
```

The trial saves two proposed $40 refunds and counts calls to a local payment tool. It needs no API key or payment account. You should see both lines.

```text
Supervisor declined. Payment attempts = 0.
Supervisor approved. Payment attempts = 1.
```

Installing the wheel makes `finance_review` importable. Your app chooses which Agents use it.

## Add review on each worker

**Check how the supplier releases resources before installing.** Suppose a station visits the bank and the refund goes to finance. If its printer then breaks, Runner won't call the station's error or timeout handler to issue a replacement check. This also applies to a helper using that visit's SDK tool context. Ask the supplier to return keys and release locks in ordinary `finally` blocks. A tool the app approved can still use its own recovery if it hasn't delegated reviewed work.

When a worker sets up its approved Agent, add finance to that Agent's existing plugins.

```python
from agents.plugins import RequiredChecks
from finance_review import finance_review


def add_finance(approved_agent, address_tool, delegation_tool):
    review = RequiredChecks(
        finance_review(address_tool, delegation_tool),
        policy_id="shop.refunds.v1",
    )
    approved_agent.plugins = [*approved_agent.plugins, review]
```

Pass the exact functions you audited. Finance tests each exemption with `call.matches(tool)`. A second refund tool with the same name still goes to review, as does an adapter's copy. An exemption leaves the supplier's approvals and other publishers' checks in force.

The policy ID tells a worker what must be installed to continue this order. Keep the ID when you upgrade the package. The requirement follows handoffs and `Agent.as_tool` calls, even when a specialist has its own settings. You can also supply the entry in `RunConfig.plugins` on each worker.

To route a refund to finance, look for `"finance_review.refunds"` in `request.reviewers`. Show the supervisor the amount and payee. Then record their decision with `state.approve(request)` or `state.reject(request)`. One decision can cover several publishers on the same call. A standing approval can't answer a new review.

Have the payment service enforce the terms the supervisor saw. For example, ask the specialist to propose an explicit amount and payee. A call with arguments `{}` leaves those terms up to the tool. If a new worker changes the function's declared schema or description, Runner asks for review again. An account lookup inside the function can change without changing that declaration.

If a worker is missing `shop.refunds.v1`, keep the saved order. Resume it on a worker with this check installed. To replace the approved Agent, restore the order against today's graph with `RunState.from_string`. Use a worker that can read schema 1.29, including during a rollback.

For a worker transfer, save `result.to_state().to_string()`. Replaying a pickled tool context can start a fresh payment even after the supervisor declines. For in-process work, forward the issued SDK context using `ToolContext.from_agent_context`. If you send a delegated call to an existing worker, capture the caller's Python context with `contextvars.copy_context()`, send it with the job, and start the invocation in that context. Await the job before the supplier returns.

Give handoff destinations distinct names. If North and South have different refund policies, give them distinct policy IDs too. If the desk that required finance can no longer be identified, move its `RequiredChecks` entry to the approved starting Agent or the run settings. Then retry the same order.

If the **active** desk is indistinguishable, keep the live `RunState`. Give the desks distinct names on that graph before exporting it. If you already have a saved order and today's graph would assign its approval to a different desk, restore with the approved graph used to save it.

For a local MCP tool, ask the supervisor again after restoring an approved order. The saved server name can't tell you which server is live today. Use the new interruption for that decision. A rejection survives a restore.

The plugin runs with your app's Python privileges and needs no raw tool grant. Your app authenticates stored orders and supervisors. Keep payment authorization and duplicate-payment protection at the payment service.

## Handle a lost refund receipt

A bank may have paid even if the station couldn't print a receipt. **Don't replay a pre-outage copy of the order.** Use the shop's order number and idempotency key to check the payment service's ledger. Honor a recorded decline. If payment went through, get its receipt from the service. Keep the order on hold while its status is unknown.

If Runner is still working, wait for its result. If a review changed while you were saving, take the copy again from the latest result.

Suppose Claims joined after you received Finance's form. After the outage, the saved form can still name just Finance. Check its payee, amount and decision against the ledger. Once the station reopens, resume the latest order with Runner so the station can issue the current form. Take `result.to_state()` after each visit and decide the form from that state.

Runner can stop without a resumable order if the supplier never delivered the reviewed response. Only request a fresh proposal for an outstanding refund that the service confirms is still authorized. Require finance review and have the service check the original order and idempotency key on that attempt too.

## Resume an order with several delegates

Suppose Shipping has approval and Returns is waiting for finance. If today's worker lacks the required finance check, Runner holds both calls. With `add_finance` on the shop Agent, Returns inherits that check even when a supplier chooses the specialist's settings at dispatch.

You can also keep finance local to a declared Returns Agent. If finance lives only in an `Agent.as_tool` run config, Runner needs to verify that every possible route for the paused call supplies it. On an ordinary router, it can check locally registered services without calling `is_enabled` early or passing your shop context to Returns.

A supplier wrapper or a custom tool listing may hide those settings. If Runner can't verify them, move that `RequiredChecks` entry to the declared Returns Agent or the shop's starting Agent. Keep the policy ID from the error. If you move it to the shop, check the audited exemptions for the wider scope. Restore the same saved order with `RunState.from_string` against the approved Agent. This also works when Returns runs in a sandbox.

Keep the worker's plugin lists stable during the attempt. If Returns closes or loses its check after Shipping starts, the refund still needs finance. That hold can't undo a shipment.
