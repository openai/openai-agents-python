"""Advance one synthetic order. Each command starts a new worker process."""

import argparse
import asyncio
import json
import sqlite3
from collections.abc import Mapping
from contextlib import closing
from pathlib import Path

from shop import checkout
from supplier import Supplier, payment_totals, shipping_address

from agents import RunConfig, RunResult, RunState, ToolApprovalItem
from agents.plugins import Plugin
from agents.testing import ScriptedModel, assistant_message, function_call
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

ADDRESS = {"order_id": "example-order"}
PAYMENT = {"amount_cents": 1850, "card": "example-card"}
# The shop keeps the payee and currency in its own payment records.
CARD_DETAILS = {"example-card": ("Mira Example", "USD")}


def pending(state: RunState, tool: str, arguments: Mapping[str, object]) -> ToolApprovalItem:
    """Only accept the specific proposal the operator is reviewing in this trial."""
    items = state.get_interruptions()
    if len(items) != 1:
        raise ValueError(f"Expected one pending {tool} request, found {len(items)}.")
    item = items[0]
    if item.name != tool or json.loads(item.arguments or "null") != arguments:
        raise ValueError(f"The saved proposal does not match the {tool} decision.")
    return item


def proposed_refund(state: RunState) -> tuple[ToolApprovalItem, str]:
    item = pending(state, "refund", PAYMENT)
    if not item.reviewers:
        raise SystemExit("No plugin requested review of this payment. Leave the order pending.")
    payment = json.loads(item.arguments or "null")
    card = payment["card"]
    payee, currency = CARD_DETAILS[card]
    dollars, cents = divmod(payment["amount_cents"], 100)
    return item, f"a refund of {currency} {dollars}.{cents:02d} to {payee} ({card})"


def record_decision(path: Path, note: str) -> None:
    try:
        with path.open("x", encoding="utf-8") as file:
            file.write(note)
    except FileExistsError:
        if path.read_text(encoding="utf-8") != note:
            raise SystemExit(
                f"The shop already has a different record in {path}. Stop here."
            ) from None


async def advance(
    supplier: Supplier,
    action: str,
    snapshot: str | None,
    *receipt_plugins: Plugin,
    decision_file: Path,
) -> RunResult:
    request: str | RunState
    if snapshot is None:
        request = "Please refund my order."
    else:
        request = await RunState.from_string(supplier.agent, snapshot)
        if action == "approve-address":
            request.approve(pending(request, "shipping_address", ADDRESS))
        elif action in ("approve-refund", "decline-refund"):
            item, description = proposed_refund(request)
            if action == "approve-refund":
                record_decision(decision_file, f"The supervisor approved {description}.\n")
                request.approve(item)
            else:
                record_decision(decision_file, f"The supervisor declined {description}.\n")
                request.reject(item)
        else:
            raise ValueError(f"Unknown decision {action}.")

    return await checkout(
        supplier.agent,
        [shipping_address, supplier.ask_returns],
        RunConfig(tracing_disabled=True),
        request,
        *receipt_plugins,
    )


def _run_step(order: Path, action: str, receipt: bool) -> tuple[str, str, ScriptedModel]:
    state_file = order / "pending.json"
    ledger = order / "payments.txt"
    decision_file = order / "decision.txt"
    if ledger.exists():
        raise SystemExit(f"This order has a payment record in {ledger}. No new run started.")
    if action == "start":
        snapshot = None
        steps = [[function_call("shipping_address", ADDRESS, call_id="address")]]
    else:
        if decision_file.exists() and not state_file.exists():
            raise SystemExit(f"No pending approval. See {decision_file} for the recorded decision.")
        snapshot = state_file.read_text(encoding="utf-8")
        if action == "approve-address":
            steps = [
                [function_call("ask_returns", {"input": "Refund my order."}, call_id="delegate")],
                [function_call("refund", PAYMENT, call_id="payment")],
            ]
        else:
            steps = [[assistant_message("Return handled.")], [assistant_message("Order closed.")]]

    receipt_plugins: list[Plugin] = []
    if receipt:
        from receipt_style import amount_first

        receipt_plugins.append(amount_first)

    model = ScriptedModel(steps)
    supplier = Supplier(model, ledger)
    result = asyncio.run(
        advance(supplier, action, snapshot, *receipt_plugins, decision_file=decision_file)
    )
    attempts, cents = payment_totals(ledger)
    totals = f"Payment attempts {attempts}, debited {cents} cents."
    expected = (1, PAYMENT["amount_cents"]) if action == "approve-refund" else (0, 0)
    if (attempts, cents) != expected:
        raise SystemExit(f"{totals} The ledger does not match the shop's decision. Stop the trial.")
    model.assert_complete()
    if result.last_agent is not supplier.agent:
        raise SystemExit("This run did not use the shop's approved checkout agent.")

    if action == "start":
        state = result.to_state()
        pending(state, "shipping_address", ADDRESS)
        state_file.write_text(state.to_string(), encoding="utf-8")
        message = "The supplier is waiting for permission to look up the address."
    elif action == "approve-address":
        state = result.to_state()
        state_file.write_text(state.to_string(), encoding="utf-8")
        item, description = proposed_refund(state)
        message = f"{', '.join(item.reviewers)} asked you to review {description}."
    else:
        if result.interruptions:
            raise SystemExit("The order still needs a decision.")
        state_file.unlink()
        message = result.final_output_as(str)

    return totals, message, model


def run(order: Path, action: str, receipt: bool) -> None:
    if action == "start":
        order.mkdir(mode=0o700)

    # Claim just this local order. SQLite releases the lock if the worker exits.
    with closing(sqlite3.connect(order / "worker.sqlite3", timeout=0)) as worker:
        try:
            worker.execute("BEGIN IMMEDIATE")
        except sqlite3.OperationalError as exc:
            raise SystemExit(f"Couldn't claim {order} ({exc}). No new run started.") from exc
        totals, message, model = _run_step(order, action, receipt)

    print(totals)
    print(message)

    # A cosmetic problem shouldn't lose a payment decision or a pending order.
    instruction = "Put the amount first."
    counts = [(call.system_instructions or "").count(instruction) for call in model.calls]
    received = sum(count > 0 for count in counts)
    print(f'"{instruction}" appeared in {received} of {len(counts)} model requests.')
    if any(count != int(receipt) for count in counts):
        raise SystemExit(
            f"Expected {int(receipt)} receipt instructions per request. Found {counts}. "
            "Check the ledger and saved order before retrying."
        )


if __name__ == "__main__":
    # Keep this offline order from starting an HTTP trace exporter.
    set_trace_provider(DefaultTraceProvider())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "action", choices=["start", "approve-address", "decline-refund", "approve-refund"]
    )
    parser.add_argument("order", type=Path, help="A fresh directory for each order.")
    parser.add_argument("--receipt", action="store_true", help="Enable the receipt formatter.")
    args = parser.parse_args()
    run(args.order, args.action, args.receipt)
