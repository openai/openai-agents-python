# Give finance the decision on a supplier's refund

Your shop runs a supplier's checkout agent. Its returns desk can issue a refund automatically. Add a finance check and a receipt formatter to that same agent, decline a USD 18.50 refund to Mira Example, and check the supplier's ledger.

The tutorial uses a local ledger, a scripted model, and two workers. To use your own app, [install both packages with your SDK pin](packages.md#install-in-an-existing-app) and [use the shop's handler](#use-the-handler-in-your-app).

## 1. Install the two packages

Get the [matching SDK release source](packages.md#find-the-matching-sdk-release). In a separate, empty directory, save these three files.

| Download | Who owns it |
| --- | --- |
| [`supplier.py`](../assets/plugins/supplier.py) | The supplier owns the agent and its tools. Only the refund tool can debit the local ledger. |
| [`shop.py`](../assets/plugins/shop.py) | Your shop chooses the two publishers and which tools to exempt. |
| [`order.py`](../assets/plugins/order.py) | You play the finance supervisor. Each command starts a fresh worker. |

Review both packages before installing them. They run with your app's Python privileges. The receipt formatter sees the prepared conversation before your app's final filter. That can include an earlier tool reply or text you intend to redact.

In the directory with the three files, open a POSIX shell with Python 3.10–3.14. Set `SDK_SOURCE` to the absolute path of the extracted release. Worker A installs that SDK and both plugins. Worker B uses the same sources and dependency versions.

```sh
set -eu
python3 -m venv worker-a worker-b
first="$PWD/worker-a/bin/python"
second="$PWD/worker-b/bin/python"
(
    cd "$SDK_SOURCE"
    "$first" -m pip install . ./examples/plugins/finance_review ./examples/plugins/receipt_style
)
"$first" -m pip check
"$first" -m pip freeze > worker-versions.txt
"$second" -m pip install -r worker-versions.txt
"$second" -m pip check
```

## 2. Save the order before anyone proposes a refund

Stay in this shell. The shop needs no API key. The `-E` flag lets the worker use the shop files beside `order.py` even if you have custom Python path settings.

```sh
"$first" -E order.py start declined --receipt
```

```text
Payment attempts 0, debited 0 cents.
The supplier is waiting for permission to look up the address.
"Put the amount first." appeared in 1 of 1 model requests.
```

Your shop exempted the address and delegation tools from finance review. The address still needs the supplier's usual approval. Worker A saved that request in `declined/pending.json`. The returns desk hasn't run.

## 3. Resume on worker B

Approve the address lookup. The checkout agent then asks the returns desk to handle the order. The desk has its own run settings and an automatic refund tool.

```sh
"$second" -E order.py approve-address declined --receipt
```

```text
Payment attempts 0, debited 0 cents.
finance_review.refunds asked you to review a refund of USD 18.50 to Mira Example (example-card).
"Put the amount first." appeared in 2 of 2 model requests.
```

The finance check followed the order to the returns desk. To show you this proposal, `order.py` read the requesting plugin's name, amount and card from the pending request and looked up the payee and currency in the shop's records.

The worker checked both requests at this step. Checkout and the returns desk each got one copy of the instruction. A live model can still word the receipt differently.

## 4. Remove the formatter and decline the refund

While worker B holds the order for finance, uninstall the receipt formatter on worker A.

```sh
"$first" -m pip uninstall -y example-receipt-style
"$first" -m pip check
```

Now have worker A decline the USD 18.50 refund to Mira Example's `example-card`. Omit `--receipt` so the worker stops importing and installing the formatter.

```sh
"$first" -E order.py decline-refund declined
```

```text
Payment attempts 0, debited 0 cents.
Order closed.
"Put the amount first." appeared in 0 of 2 model requests.
```

## 5. Check that an approved refund can still run

Start a separate order on worker B, which still has the formatter.

```sh
"$second" -E order.py start approved --receipt
"$second" -E order.py approve-address approved --receipt
```

Check the proposal worker B printed. This next command approves a USD 18.50 refund to Mira Example's `example-card`. Worker A checks the saved amount and card before applying your decision.

```sh
"$first" -E order.py approve-refund approved
```

```text
Payment attempts 1, debited 1850 cents.
Order closed.
"Put the amount first." appeared in 0 of 2 model requests.
```

The shop wrote each supervisor's decision to `decision.txt` before resuming the refund. Compare it with the supplier's ledger. Look for no payment on the declined order and one debit of 1,850 cents on the approved order.

```sh
cat declined/decision.txt
test ! -e declined/payments.txt
cat approved/decision.txt approved/payments.txt
```

```text
The supervisor declined a refund of USD 18.50 to Mira Example (example-card).
The supervisor approved a refund of USD 18.50 to Mira Example (example-card).
1850
```

The demo handles one command at a time for each order. If it can't claim the order, let any active worker finish. If a worker stopped before showing you the receipt, read both records. An approval can be on file even if the worker never paid. [Keep the order pending if the outcome is uncertain.](compatibility.md#did-the-previous-worker-already-pay)

If a supplier changes the declared tool definition after plugin review, the Runner needs a fresh decision. For example, doubling a declared default changes the amount paid when the caller omits that argument. If the service remaps `example-card` to another customer without changing the tool definition, the Runner can't detect it. Recheck the payee, amount, and currency at the payment service.

## Use the handler in your app

[Try your supplier's outage cleanup](review_a_tool.md#will-the-supplier-release-its-locks-after-an-outage) before enabling finance. Then [check how your supplier forwards and saves jobs](compatibility.md#can-i-save-a-tool-context-for-another-worker). A job replayed from a pickled tool context can start a fresh payment without review.

This is `shop.py`. At the address pause, no one has proposed a refund yet. `RequiredChecks` records the shop's finance requirement on that order. If the next worker can't supply that check, the order stays pending.

<!-- fmt: off -->
```python
--8<-- "docs/assets/plugins/shop.py"
```
<!-- fmt: on -->

On each worker, pass today's approved agent, exact exempt tools, and current settings. The same handler takes a customer's question or a restored `RunState`.

```python
from receipt_style import amount_first
from shop import checkout

result = await checkout(approved_agent, exempt_tools, settings, question_or_state, amount_first)
```

To remove the formatter, drop its import and omit the last argument before you uninstall its package. Keep supplying the required finance check. Its publisher can ship a compatible update without changing the [shop's policy ID](authoring.md#decide-how-far-a-check-should-apply).

The files in this tutorial are for one operator using synthetic orders. For live orders, authenticate the reviewer, [keep approval state on the server](../human_in_the_loop.md#keep-approval-state-on-the-server), and record and claim each decision atomically before resuming. Keep authorization and idempotency at the payment service. [Check which workers can resume existing orders](compatibility.md#choose-a-resume-worker-when-adding-plugins) before changing queue routing.

After a failed resume has stopped, call `get_interruptions()` on the `RunState` you passed to `checkout`. It may contain a newer proposal. [Check it against the shop’s decision and the service ledger](compatibility.md#finance-never-got-the-proposal-can-i-resume-the-order) before retrying.
