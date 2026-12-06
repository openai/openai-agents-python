"""Recover real native proposals and callbacks across a worker process boundary.

The loopback Responses fixture controls model proposals; it does not replace
model-step dispatch, journal I/O, approval review or the tool callback.
"""

import asyncio
import importlib.util
import json
import multiprocessing
import os
import sqlite3
import tempfile
import unittest
from contextlib import ExitStack
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from pydantic import Field

try:
    from cryptography.fernet import Fernet
except ModuleNotFoundError:
    raise unittest.SkipTest("Requires the existing encrypt extra") from None

from openai_agents.codex import (
    Agent,
    ApprovalRequest,
    FunctionTool,
    ModelProvider,
    RunError,
    RunResult,
    function_tool,
)
from openai_agents.codex._storage_crypto import StorageCipher
from openai_agents.codex.testing import mock_responses
from openai_agents.experimental import durable
from openai_agents.experimental.durable import (
    PausedAction,
    SQLiteModelSteps,
    ToolContext,
    _Activities,
    current_tool_call,
)


def _agent(folder, *, permitted=True, crash=False, default="recipient-one", review=None):
    @function_tool(needs_approval=True)
    async def invoice(amount: int, recipient: str = Field(default_factory=lambda: default)) -> str:
        call = current_tool_call()
        # Exclusive creation makes any unintended duplicate observable; the SDK
        # must avoid calling this function again even without destination dedupe.
        with (folder / "invoice").open("x") as output:
            output.write(f"{call.action_id}:{call.call_id}:{amount}:{recipient}")
        if crash:
            os._exit(79)
        return "created"

    async def policy(request):
        assert request.details["tool"] == "invoice"
        assert request.call_id == "original-call"
        assert request.details["arguments"] == {"amount": 7, "recipient": default}
        return permitted

    return Agent(model="fixture", tools=[invoice], approval_handler=review or policy)


def _host(folder, key, **kwargs):
    return SQLiteModelSteps(
        folder / "approvals.db",
        encryption_key=key,
        approval_scope=kwargs.pop("approval_scope", "tenant-one:policy-v1:invoice-v1"),
        **kwargs,
    )


def _park(folder, key, ready):
    async def run():
        pause = await _host(folder, key).start(
            _agent(folder), "Create one invoice", operation_id="op"
        )
        ready.put(pause)
        # Wait for a decision in application custody, then lose the entire worker.
        await asyncio.Future()

    asyncio.run(run())


def _park_agent_run(folder, key, ready):
    async def run():
        pending = await _agent(folder).run(
            "Create one invoice", durable=_host(folder, key), operation_id="op"
        )
        ready.put(pending)
        await asyncio.Future()

    asyncio.run(run())


def _wait_review(folder, key, ready):
    async def run():
        async def review(_request):
            ready.put(current_tool_call())
            await asyncio.Future()

        host = _host(folder, key)
        pause = await host.start(_agent(folder), "Create", operation_id="op")
        await host.resume(
            _agent(folder, review=review),
            operation_id="op",
            action_id=pause.call.action_id,
            approve=True,
        )

    asyncio.run(run())


def _write_and_die(folder, key, pending):
    asyncio.run(
        _host(folder, key).resume(
            _agent(folder, crash=True),
            operation_id="op",
            action_id=pending.call.action_id,
            version=pending.version,
            approve=True,
        )
    )


def _specialist_agent(
    folder, *, parent_allowed=True, child_allowed=True, extractor=None, crash=False
):
    child = _agent(folder, permitted=child_allowed, crash=crash)

    async def parent_policy(request):
        assert request.details["tool"] == "specialist"
        return parent_allowed

    return Agent(
        model="fixture",
        tools=[
            child.as_tool(
                "specialist",
                "Create the invoice",
                needs_approval=True,
                custom_output_extractor=extractor,
            )
        ],
        approval_handler=parent_policy,
    )


def _park_specialist(folder, key, ready):
    async def run():
        host = _host(folder, key)
        parent = await _specialist_agent(folder).run("Delegate", durable=host, operation_id="op")
        pending = await _specialist_agent(folder).run(
            parent,
            durable=host,
            approve=True,
        )
        ready.put(pending)
        await asyncio.Future()

    asyncio.run(run())


def _finish_specialist_and_die(folder, key, pending):
    save = _Activities.save

    async def lose_parent_return(journal, event):
        if journal.parent is None and "child" in event and event.get("status") == "returned":
            os._exit(81)
        await save(journal, event)

    with patch.object(_Activities, "save", lose_parent_return):
        asyncio.run(
            _host(folder, key).resume(
                _specialist_agent(folder),
                operation_id="op",
                action_id=pending.call.action_id,
                version=pending.version,
                approve=True,
            )
        )


def _write_specialist_and_die(folder, key, pending):
    asyncio.run(
        _host(folder, key).resume(
            _specialist_agent(folder, crash=True),
            operation_id="op",
            action_id=pending.call.action_id,
            version=pending.version,
            approve=True,
        )
    )


@unittest.skipUnless(
    importlib.util.find_spec("openai_agents.codex._native"),
    "Requires the unmodified pinned native module",
)
class MidTurnRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.key = Fernet.generate_key()

    def parked(self, model, *, worker=_park):
        model.call("invoice", {"amount": "7"}, call_id="original-call")
        context = multiprocessing.get_context("spawn")
        ready = context.Queue()
        process = context.Process(target=worker, args=(self.folder, self.key, ready))
        process.start()
        try:
            pending = ready.get(timeout=20)
            self.assertIsInstance(pending, PausedAction)
            self.assertEqual(pending.call.call_id, "original-call")
            self.assertFalse((self.folder / "invoice").exists())
            return pending
        finally:
            if process.is_alive():
                process.terminate()
            process.join(timeout=10)
            if process.is_alive():
                process.kill()
                process.join()
            process.close()
            ready.close()
            ready.join_thread()

    def parked_specialist(self, model):
        model.call("specialist", {"input": "Create one invoice"}, call_id="parent-call")
        model.call("invoice", {"amount": 7}, call_id="original-call")
        context = multiprocessing.get_context("spawn")
        ready = context.Queue()
        process = context.Process(target=_park_specialist, args=(self.folder, self.key, ready))
        process.start()
        try:
            pending = ready.get(timeout=20)
            self.assertIsInstance(pending, PausedAction)
            self.assertEqual(pending.call.call_id, "original-call")
            self.assertFalse((self.folder / "invoice").exists())
            return pending
        finally:
            if process.is_alive():
                process.terminate()
            process.join(timeout=10)
            if process.is_alive():
                process.kill()
                process.join()
            process.close()
            ready.close()
            ready.join_thread()

    def test_returning_specialist_resumes_original_child_and_leaf_after_worker_loss(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked_specialist(model)
            seen = []

            async def review(_request):
                seen.append(current_tool_call())
                return True

            async def run():
                host = _host(self.folder, self.key)
                agent = _specialist_agent(self.folder)
                edge = agent.tools[0].handler
                edge.agent.approval_handler = review
                for action_id, version in (
                    ("other-action", pending.version),
                    (pending.call.action_id, pending.version + 1),
                ):
                    with self.assertRaises(RunError):
                        await host.resume(
                            agent,
                            operation_id="op",
                            action_id=action_id,
                            version=version,
                            approve=True,
                        )
                self.assertFalse((self.folder / "invoice").exists())
                self.assertEqual(len(model.requests), 2)
                inspected = await host.inspect_approval(
                    agent,
                    operation_id="op",
                    action_id=pending.call.action_id,
                    version=pending.version,
                )
                self.assertEqual(inspected.call_id, pending.call.call_id)
                self.assertEqual(inspected.thread_id, pending.call.thread_id)
                self.assertEqual(inspected.turn_id, pending.call.turn_id)
                self.assertFalse(seen)
                model.reply("Child finished")
                model.reply("Parent finished")
                decision_file = self.folder / "application-approval.json"
                decision_file.write_text(
                    json.dumps(
                        {
                            "operation_id": "op",
                            "action_id": pending.call.action_id,
                            "version": pending.version,
                            "approve": True,
                        }
                    )
                )
                result = await host.resume(agent, **json.loads(decision_file.read_text()))
                self.assertEqual(result.final_output, "Parent finished")
                self.assertEqual(await host.resume(agent, operation_id="op"), result)

            asyncio.run(run())
            self.assertEqual(seen, [pending.call])
            self.assertTrue(
                (self.folder / "invoice").read_text().startswith(pending.call.action_id)
            )
            self.assertEqual(len(model.requests), 4)
            self.assertIn("Child finished", json.dumps(model.requests[-1]))

    def test_returning_specialist_settled_child_survives_loss_before_parent_return(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked_specialist(model)
            model.reply("Saved child completion")
            process = multiprocessing.get_context("spawn").Process(
                target=_finish_specialist_and_die, args=(self.folder, self.key, pending)
            )
            process.start()
            try:
                process.join(timeout=20)
                self.assertEqual(process.exitcode, 81)
            finally:
                if process.is_alive():
                    process.kill()
                    process.join()
                process.close()
            written = (self.folder / "invoice").read_text()
            model.reply("Recovered parent")
            result = asyncio.run(
                _host(self.folder, self.key).resume(
                    _specialist_agent(self.folder), operation_id="op"
                )
            )
            self.assertEqual(result.final_output, "Recovered parent")
            self.assertEqual((self.folder / "invoice").read_text(), written)
            self.assertEqual(len(model.requests), 4)
            self.assertIn("Saved child completion", json.dumps(model.requests[-1]))

    def test_returning_specialist_never_replays_an_abandoned_leaf_write(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked_specialist(model)
            process = multiprocessing.get_context("spawn").Process(
                target=_write_specialist_and_die, args=(self.folder, self.key, pending)
            )
            process.start()
            try:
                process.join(timeout=20)
                self.assertEqual(process.exitcode, 79)
            finally:
                if process.is_alive():
                    process.kill()
                    process.join()
                process.close()
            written = (self.folder / "invoice").read_text()
            for _ in range(2):
                unknown = asyncio.run(
                    _host(self.folder, self.key).resume(
                        _specialist_agent(self.folder), operation_id="op"
                    )
                )
                self.assertEqual(unknown.call, pending.call)
                self.assertEqual(unknown.reason, "outcome_unknown")
            self.assertEqual((self.folder / "invoice").read_text(), written)
            self.assertEqual(len(model.requests), 2)

            host, agent = _host(self.folder, self.key), _specialist_agent(self.folder)
            with self.assertRaises(RunError):
                asyncio.run(
                    host.resume(
                        agent,
                        operation_id="op",
                        action_id=pending.call.action_id,
                        version=pending.version,
                        approve=True,
                    )
                )
            receipt = "synthetic-verified-child-receipt"
            model.reply("Accepted child summary")
            model.reply("Recovered parent")
            result = asyncio.run(
                host.resume(
                    agent,
                    operation_id="op",
                    action_id=pending.call.action_id,
                    version=pending.version,
                    receipt=receipt,
                )
            )
            self.assertEqual(result.final_output, "Recovered parent")
            self.assertIn(receipt, json.dumps(model.requests[2]))
            parent_request = json.dumps(model.requests[3])
            self.assertIn("Accepted child summary", parent_request)
            self.assertNotIn(receipt, parent_request)
            self.assertNotIn("recipient-one", parent_request)
            self.assertNotIn(pending.call.action_id, parent_request)
            self.assertEqual(asyncio.run(host.resume(agent, operation_id="op")), result)
            self.assertEqual(len(model.requests), 4)
            self.assertEqual((self.folder / "invoice").read_text(), written)

    def test_returning_specialist_rechecks_child_policy_after_worker_loss(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked_specialist(model)
            model.reply("Child declined write")
            model.reply("Parent handled refusal")
            result = asyncio.run(
                _host(self.folder, self.key).resume(
                    _specialist_agent(self.folder, child_allowed=False),
                    operation_id="op",
                    action_id=pending.call.action_id,
                    version=pending.version,
                    approve=True,
                )
            )
            self.assertEqual(result.final_output, "Parent handled refusal")
            self.assertFalse((self.folder / "invoice").exists())
            self.assertEqual(len(model.requests), 4)

    def test_returning_specialist_rejects_live_parent_and_child_drift(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked_specialist(model)
            for changed in ("parent", "child", "scope", "provider", "target"):
                with self.subTest(changed=changed):
                    agent = _specialist_agent(self.folder)
                    options = {}
                    if changed == "parent":
                        agent.instructions = "Changed parent policy"
                    elif changed == "child":
                        agent.tools[0].handler.agent.tools[0].needs_approval = False
                    elif changed == "scope":
                        options["approval_scope"] = "different-policy"
                    elif changed == "provider":
                        options["provider"] = ModelProvider(
                            base_url="https://fixture.invalid/v1", api_key="changed-key"
                        )
                    else:
                        options["action_binding"] = lambda _: "changed-target"
                    with self.assertRaises(RunError):
                        asyncio.run(
                            _host(self.folder, self.key, **options).resume(
                                agent,
                                operation_id="op",
                                action_id=pending.call.action_id,
                                version=pending.version,
                                approve=True,
                            )
                        )
            self.assertEqual(len(model.requests), 2)
            self.assertFalse((self.folder / "invoice").exists())

    def test_returning_specialist_rechecks_parent_policy_before_child_dispatch(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked_specialist(model)
            model.reply("Parent declined specialist")
            result = asyncio.run(
                _host(self.folder, self.key).resume(
                    _specialist_agent(self.folder, parent_allowed=False),
                    operation_id="op",
                    action_id=pending.call.action_id,
                    version=pending.version,
                    approve=True,
                )
            )
            self.assertEqual(result.final_output, "Parent declined specialist")
            self.assertFalse((self.folder / "invoice").exists())
            self.assertEqual(len(model.requests), 3)

    def test_agent_run_recovers_native_proposal_after_process_loss(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked(model, worker=_park_agent_run)
            model.reply("Done")
            agent, host = _agent(self.folder), _host(self.folder, self.key)
            restored = asyncio.run(agent.run(durable=host, operation_id="op"))
            self.assertEqual(restored, pending)
            result = asyncio.run(agent.run(restored, durable=host, approve=True))
            self.assertEqual(result.final_output, "Done")
            written = (self.folder / "invoice").read_text()
            self.assertTrue(written.startswith(pending.call.action_id))
            self.assertEqual(asyncio.run(agent.run(durable=host, operation_id="op")), result)
            self.assertEqual((self.folder / "invoice").read_text(), written)
            self.assertEqual(len(model.requests), 2)

    def test_restart_retains_original_call_and_dispatches_only_once(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked(model)
            model.reply("Done")

            async def run():
                host, agent = _host(self.folder, self.key), _agent(self.folder)
                self.assertEqual(await host.resume(agent, operation_id="op"), pending)
                request = await host.inspect_approval(
                    agent,
                    operation_id="op",
                    action_id=pending.call.action_id,
                    version=pending.version,
                )
                self.assertIsInstance(request, ApprovalRequest)
                self.assertEqual(request.call_id, "original-call")
                self.assertEqual(
                    request.details["arguments"], {"amount": 7, "recipient": "recipient-one"}
                )
                self.assertFalse((self.folder / "invoice").exists())
                self.assertEqual(len(model.requests), 1)
                result = await host.resume(
                    agent, operation_id="op", action_id=pending.call.action_id, approve=True
                )
                self.assertEqual(result.final_output, "Done")
                self.assertEqual(await host.resume(agent, operation_id="op"), result)
                with self.assertRaises(RunError):
                    await host.resume(
                        agent, operation_id="op", action_id=pending.call.action_id, approve=True
                    )
                self.assertEqual(
                    (self.folder / "invoice").read_text(),
                    f"{pending.call.action_id}:original-call:7:recipient-one",
                )

            asyncio.run(run())
            self.assertEqual(len(model.requests), 2)

    def interrupted_grant(self, model):
        model.call("invoice", {"amount": 7}, call_id="original-call")
        context = multiprocessing.get_context("spawn")
        ready = context.Queue()
        process = context.Process(target=_wait_review, args=(self.folder, self.key, ready))
        process.start()
        try:
            original = ready.get(timeout=20)
        finally:
            if process.is_alive():
                process.terminate()
            process.join(timeout=10)
            if process.is_alive():
                process.kill()
                process.join()
            process.close()
            ready.close()
            ready.join_thread()
        return original

    def test_worker_dies_inside_reviewer_and_new_policy_denies_recorded_grant(self):
        with mock_responses(self.folder / "model") as model:
            original = self.interrupted_grant(model)
            seen = []

            async def deny(_request):
                seen.append(current_tool_call())
                return False

            model.reply("Denied")
            result = asyncio.run(
                _host(self.folder, self.key).resume(
                    _agent(self.folder, review=deny), operation_id="op"
                )
            )
            self.assertEqual(seen, [original])
            self.assertEqual(result.final_output, "Denied")
            self.assertFalse((self.folder / "invoice").exists())

    def test_interrupted_grant_requires_exact_checkpoint_and_can_be_explicitly_disallowed(self):
        with mock_responses(self.folder / "model") as model:
            original = self.interrupted_grant(model)
            seen = []

            async def unexpected(request):
                seen.append(request)
                self.fail("An explicit disallow must not re-enter review")

            host, agent = _host(self.folder, self.key), _agent(self.folder, review=unexpected)
            changed = replace(agent, tools=[replace(agent.tools[0], needs_approval=False)])
            for candidate, expected_prompt in ((agent, "Other checkpoint"), (changed, "Create")):
                with (
                    self.subTest(expected_prompt=expected_prompt),
                    self.assertRaises(RunError) as conflict,
                ):
                    asyncio.run(
                        host.resume(
                            candidate,
                            operation_id="op",
                            action_id=original.action_id,
                            approve=True,
                            expected_prompt=expected_prompt,
                        )
                    )
                self.assertEqual(conflict.exception.code, "operation_conflict")
                self.assertFalse((self.folder / "invoice").exists())
            self.assertEqual(len(model.requests), 1)
            model.reply("Declined")
            result = asyncio.run(
                host.resume(
                    agent,
                    operation_id="op",
                    action_id=original.action_id,
                    approve=False,
                    expected_prompt="Create",
                )
            )
            self.assertEqual(result.final_output, "Declined")
            for decision in (True, False):
                with self.subTest(decision=decision), self.assertRaises(RunError):
                    asyncio.run(
                        _host(self.folder, self.key).resume(
                            agent, operation_id="op", action_id=original.action_id, approve=decision
                        )
                    )
            self.assertFalse(seen)
            self.assertFalse((self.folder / "invoice").exists())
            self.assertEqual(len(model.requests), 2)

    def test_commit_failure_before_or_after_dispatch_and_receipt_preserves_effect_order(self):
        # Inject storage faults at the durable acknowledgement boundary. The
        # native proposal, real callback and subsequent reload remain unchanged.
        for stage in ("before_dispatch", "after_dispatch", "before_returned", "after_returned"):
            with self.subTest(stage=stage), tempfile.TemporaryDirectory() as folder:
                path, key = Path(folder), Fernet.generate_key()
                with mock_responses(path / "model") as model:
                    model.call("invoice", {"amount": 7}, call_id="original-call")
                    host, agent = _host(path, key), _agent(path)
                    pending = asyncio.run(host.start(agent, "Create", operation_id="op"))
                    real_save = _Activities.save
                    failed = False
                    status = "dispatched" if stage.endswith("dispatch") else "returned"

                    async def fail_commit(journal, event):
                        nonlocal failed
                        if event.get("status") == status and not failed:
                            failed = True
                            if stage.startswith("after"):
                                await real_save(journal, event)
                            raise OSError("Synthetic journal acknowledgement failure")
                        await real_save(journal, event)

                    with patch.object(_Activities, "save", fail_commit), self.assertRaises(OSError):
                        asyncio.run(
                            host.resume(
                                agent,
                                operation_id="op",
                                action_id=pending.call.action_id,
                                approve=True,
                            )
                        )
                    self.assertTrue(failed)
                    invoice = path / "invoice"
                    self.assertEqual(invoice.exists(), status == "returned")
                    self.assertEqual(len(model.requests), 1)
                    host, agent = _host(path, key), _agent(path)
                    if stage in ("after_dispatch", "before_returned"):
                        unknown = asyncio.run(host.resume(agent, operation_id="op"))
                        self.assertEqual(unknown, replace(pending, reason="outcome_unknown"))
                        for decision in (True, False):
                            with self.assertRaises(RunError):
                                asyncio.run(
                                    host.resume(
                                        agent,
                                        operation_id="op",
                                        action_id=pending.call.action_id,
                                        approve=decision,
                                    )
                                )
                        if stage == "after_dispatch":
                            renewed = asyncio.run(
                                host.resume(
                                    agent,
                                    operation_id="op",
                                    action_id=pending.call.action_id,
                                    confirmed_not_sent=True,
                                )
                            )
                            self.assertEqual(renewed.version, pending.version + 1)
                            resolution = {
                                "action_id": renewed.call.action_id,
                                "version": renewed.version,
                                "approve": True,
                            }
                        else:
                            resolution = {"action_id": pending.call.action_id, "receipt": "created"}
                    else:
                        resolution = {}
                    model.reply("Done")
                    result = asyncio.run(host.resume(agent, operation_id="op", **resolution))
                    self.assertEqual(result.final_output, "Done")
                    self.assertEqual(
                        invoice.read_text(),
                        f"{pending.call.action_id}:original-call:7:recipient-one",
                    )
                    self.assertEqual(
                        asyncio.run(_host(path, key).resume(_agent(path), operation_id="op")),
                        result,
                    )
                    for decision in (True, False):
                        with self.assertRaises(RunError):
                            asyncio.run(
                                host.resume(
                                    agent,
                                    operation_id="op",
                                    action_id=pending.call.action_id,
                                    approve=decision,
                                )
                            )
                    self.assertEqual(len(model.requests), 2)

    def test_restart_current_policy_can_deny_without_a_write(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked(model)
            model.reply("Denied")
            result = asyncio.run(
                _host(self.folder, self.key).resume(
                    _agent(self.folder, permitted=False),
                    operation_id="op",
                    action_id=pending.call.action_id,
                    approve=True,
                )
            )
            self.assertEqual(result.final_output, "Denied")
            self.assertFalse((self.folder / "invoice").exists())
            self.assertIn("Rejected by application", str(model.requests[-1]["input"]))

    def test_explicit_denial_does_not_ask_or_invoke_again(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked(model)
            model.reply("Declined")

            async def unexpected(_request):
                self.fail("An explicit denial must not ask for approval again")

            result = asyncio.run(
                _host(self.folder, self.key).resume(
                    _agent(self.folder, review=unexpected),
                    operation_id="op",
                    action_id=pending.call.action_id,
                    approve=False,
                )
            )
            self.assertEqual(result.final_output, "Declined")
            self.assertFalse((self.folder / "invoice").exists())

    def test_approval_is_one_call_and_completed_receipt_does_not_authorize_next_call(self):
        with mock_responses(self.folder / "model") as model:
            model.respond(
                *[
                    {
                        "type": "function_call",
                        "name": "invoice",
                        "call_id": identity,
                        "arguments": '{"amount":7}',
                    }
                    for identity in ("original-call", "second-call")
                ]
            )
            model.reply("Done")
            host, agent = _host(self.folder, self.key), _agent(self.folder)
            first = asyncio.run(host.start(agent, "Create", operation_id="op"))
            second = asyncio.run(
                host.resume(agent, operation_id="op", action_id=first.call.action_id, approve=True)
            )
            self.assertEqual(second.call.call_id, "second-call")
            self.assertNotEqual(first.call.action_id, second.call.action_id)
            # Reopen both the store and agent while the next action is pending.
            # The settled first action must replay its receipt without a callback.
            host, agent = _host(self.folder, self.key), _agent(self.folder)
            restored = asyncio.run(host.resume(agent, operation_id="op"))
            self.assertEqual(restored, second)
            self.assertEqual(
                (self.folder / "invoice").read_text(),
                f"{first.call.action_id}:original-call:7:recipient-one",
            )
            with self.assertRaises(RunError):
                asyncio.run(
                    host.resume(
                        agent, operation_id="op", action_id=first.call.action_id, approve=True
                    )
                )
            result = asyncio.run(
                host.resume(
                    agent, operation_id="op", action_id=second.call.action_id, approve=False
                )
            )
            self.assertEqual(result.final_output, "Done")
            self.assertEqual(
                (self.folder / "invoice").read_text(),
                f"{first.call.action_id}:original-call:7:recipient-one",
            )

    def test_changed_scope_tool_missing_policy_and_invalid_credentials_block(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked(model)
            agent = _agent(self.folder)
            changed_tool = replace(agent.tools[0], parameters={"type": "object", "properties": {}})
            for host, candidate in (
                (_host(self.folder, self.key, approval_scope="tenant-two:revoked"), agent),
                (_host(self.folder, self.key), replace(agent, tools=[changed_tool])),
                (_host(self.folder, self.key), replace(agent, approval_handler=None)),
                (
                    _host(
                        self.folder,
                        self.key,
                        provider=ModelProvider(
                            base_url=os.environ["OPENAI_BASE_URL"],
                            api_key="invalid-fixture-credential",
                        ),
                    ),
                    agent,
                ),
                (_host(self.folder, Fernet.generate_key()), agent),
            ):
                with (
                    self.subTest(candidate=candidate.model),
                    self.assertRaises((RunError, ValueError)),
                ):
                    asyncio.run(
                        host.resume(
                            candidate,
                            operation_id="op",
                            action_id=pending.call.action_id,
                            approve=True,
                        )
                    )
            self.assertFalse((self.folder / "invoice").exists())
            self.assertEqual(len(model.requests), 1)

    def test_replay_preserves_the_default_already_resolved_for_the_original_action(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked(model)
            seen = []

            async def policy(request):
                seen.append(request.details["arguments"])
                return request.details["arguments"] == {"amount": 7, "recipient": "recipient-one"}

            # Replacing a factory cannot replace the original action's values.
            # Changes to the actual target still require a fresh action binding.
            changed = _agent(self.folder, default="recipient-two", review=policy)
            host = _host(self.folder, self.key)
            model.reply("Done")
            result = asyncio.run(
                host.resume(
                    changed, operation_id="op", action_id=pending.call.action_id, approve=True
                )
            )
            self.assertEqual(result.final_output, "Done")
            self.assertEqual(seen, [{"amount": 7, "recipient": "recipient-one"}])
            self.assertEqual(
                (self.folder / "invoice").read_text(),
                f"{pending.call.action_id}:original-call:7:recipient-one",
            )
            self.assertEqual(asyncio.run(host.resume(changed, operation_id="op")), result)

    def test_changed_target_during_review_blocks_stale_dispatch(self):
        with mock_responses(self.folder / "model") as model:
            model.call("invoice", {"amount": 7}, call_id="original-call")
            target = ["target-one:version-1"]
            host = _host(self.folder, self.key, action_binding=lambda _: target[0])
            pending = asyncio.run(host.start(_agent(self.folder), "Create", operation_id="op"))

            async def change(_):
                target[0] = "target-two:version-1"
                return True

            updated = asyncio.run(
                host.resume(
                    _agent(self.folder, review=change),
                    operation_id="op",
                    action_id=pending.call.action_id,
                    approve=True,
                )
            )
            self.assertNotEqual(updated.call.action_id, pending.call.action_id)
            self.assertFalse((self.folder / "invoice").exists())

    def test_lost_private_reference_pauses_without_dispatch_or_secret(self):
        with mock_responses(self.folder / "model") as model:
            model.call("invoice", {"amount": 7}, call_id="original-call")
            target = ["synthetic-private-reference"]
            host = _host(self.folder, self.key, action_binding=lambda _: target[0])
            pending = asyncio.run(host.start(_agent(self.folder), "Create", operation_id="op"))
            target[0] = None
            unknown = asyncio.run(
                host.resume(
                    _agent(self.folder),
                    operation_id="op",
                    action_id=pending.call.action_id,
                    approve=True,
                )
            )
            self.assertEqual(unknown.reason, "binding_required")
            self.assertNotIn("synthetic-private-reference", repr(unknown))
            self.assertFalse((self.folder / "invoice").exists())
            target[0] = "synthetic-private-reference"
            updated = asyncio.run(host.resume(_agent(self.folder), operation_id="op"))
            self.assertEqual(updated.reason, "approval_required")
            self.assertNotEqual(updated.call.action_id, pending.call.action_id)

    def test_expired_grant_requires_a_new_version_and_old_decision_cannot_dispatch(self):
        with mock_responses(self.folder / "model") as model:
            model.call("invoice", {"amount": 7}, call_id="original-call")
            host = _host(self.folder, self.key, approval_ttl_seconds=10)
            pending = asyncio.run(host.start(_agent(self.folder), "Create", operation_id="op"))

            async def unavailable(_request):
                raise RuntimeError("synthetic-private-policy-error")

            with patch("openai_agents.experimental.durable.time_ns", return_value=100_000_000_000):
                with self.assertRaises(RunError) as failed:
                    asyncio.run(
                        host.resume(
                            _agent(self.folder, review=unavailable),
                            operation_id="op",
                            action_id=pending.call.action_id,
                            approve=True,
                        )
                    )
                self.assertNotIn("synthetic-private-policy-error", str(failed.exception))
                self.assertIsNone(failed.exception.__context__)
            with patch("openai_agents.experimental.durable.time_ns", return_value=110_000_000_000):
                renewed = asyncio.run(host.resume(_agent(self.folder), operation_id="op"))
            self.assertEqual(renewed.call, pending.call)
            self.assertEqual(renewed.version, pending.version + 1)
            with self.assertRaises(RunError):
                asyncio.run(
                    host.resume(
                        _agent(self.folder),
                        operation_id="op",
                        action_id=pending.call.action_id,
                        approve=True,
                    )
                )
            self.assertFalse((self.folder / "invoice").exists())

    def test_crash_after_real_write_never_replays_an_unknown_effect(self):
        with mock_responses(self.folder / "model") as model:
            pending = self.parked(model)
            process = multiprocessing.get_context("spawn").Process(
                target=_write_and_die, args=(self.folder, self.key, pending)
            )
            process.start()
            try:
                process.join(timeout=20)
                self.assertEqual(process.exitcode, 79)
            finally:
                if process.is_alive():
                    process.kill()
                    process.join()
                process.close()
            host, agent = _host(self.folder, self.key), _agent(self.folder)
            unknown = asyncio.run(host.resume(agent, operation_id="op"))
            self.assertEqual(unknown, replace(pending, reason="outcome_unknown"))
            with self.assertRaises(RunError):
                asyncio.run(
                    host.resume(
                        agent, operation_id="op", action_id=pending.call.action_id, approve=True
                    )
                )
            self.assertEqual(len(model.requests), 1)
            self.assertEqual(
                (self.folder / "invoice").read_text(),
                f"{pending.call.action_id}:original-call:7:recipient-one",
            )
            model.reply("Recovered")
            recovered = asyncio.run(
                host.resume(
                    agent, operation_id="op", action_id=pending.call.action_id, receipt="created"
                )
            )
            self.assertEqual(recovered.final_output, "Recovered")
            self.assertEqual(len(model.requests), 2)


class PreparedActionRecoveryTests(unittest.TestCase):
    """Public recovery with only the model-activity result and version lookup replaced.

    A normal native proposal cannot deterministically choose local default-factory
    output or suspension points. This fixture supplies the activity's response
    data; the SDK run loop, journal, review, argument preparation and callback
    dispatch remain real. No engine, socket or alternate runtime is started.
    """

    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.key = Fernet.generate_key()
        self.provider = ModelProvider(
            base_url="https://fixture.invalid/v1", api_key="synthetic-unused-key"
        )
        self.generated = []
        self.prepared = []
        self.executed = []
        self.reviewed = []

        async def model_step(request, *, provider):
            self.assertIs(provider, self.provider)
            self.generated.append(deepcopy(request))
            if request["input"]["kind"] == "start":
                return {
                    "turn_id": "original-turn",
                    "events": [],
                    "history": {"thread_id": "original-thread", "items": []},
                    "calls": [
                        {"name": "invoice", "call_id": "original-call", "arguments": {"amount": 7}}
                    ],
                }
            return {
                "turn_id": "original-turn",
                "events": [],
                "state": {"thread_id": "original-thread", "version": 1, "items": []},
                "thread_usage": None,
                "model_context_window": 8192,
                "final_output": "Done",
            }

        self.stack.enter_context(
            patch.object(durable, "codex_version", return_value="pinned-offline-version")
        )
        self.stack.enter_context(patch.object(durable, "run_model_step", model_step))

    def fresh_id(self):
        value = f"synthetic-private-request-{len(self.prepared) + 1}"
        self.prepared.append(value)
        return value

    def test_live_ancestor_revocation_during_last_review_blocks_descendant_effect(self):
        async def run():
            for depth, revoked, replace_policy in (
                (1, 0, False),
                (1, 0, True),
                (2, None, False),
                (2, 0, False),
                (2, 1, False),
            ):
                with self.subTest(depth=depth, revoked=revoked, replace_policy=replace_policy):
                    permitted = [True] * depth
                    generated, reviews, completed, executed = [], [], [], []
                    entered, release = asyncio.Event(), asyncio.Event()

                    async def model_step(request, *, provider):
                        self.assertIs(provider, self.provider)
                        level = int(request["settings"]["instructions"])
                        generated.append(level)
                        thread = f"thread-{level}"
                        reply = {"turn_id": f"turn-{level}", "events": []}
                        if request["input"]["kind"] == "start":
                            calls = (
                                [
                                    {"name": "remember", "call_id": "receipt", "arguments": {}},
                                    {
                                        "name": "leaf",
                                        "call_id": "leaf-call",
                                        "arguments": {"value": 7},
                                    },
                                ]
                                if level == depth
                                else [
                                    {
                                        "name": f"edge_{level}",
                                        "call_id": f"edge-{level}",
                                        "arguments": {"input": "Delegate"},
                                    }
                                ]
                            )
                            return {
                                **reply,
                                "history": {"thread_id": thread, "items": []},
                                "calls": calls,
                            }
                        return {
                            **reply,
                            "state": {"thread_id": thread, "version": 1, "items": []},
                            "thread_usage": None,
                            "model_context_window": 8192,
                            "final_output": f"Finished {level}",
                        }

                    @function_tool
                    async def remember() -> str:
                        completed.append("completed-receipt")
                        return "completed-receipt"

                    @function_tool(needs_approval=True)
                    async def leaf(value: int) -> str:
                        executed.append(value)
                        return "executed"

                    async def leaf_review(request):
                        self.assertEqual(request.details["arguments"], {"value": 7})
                        entered.set()
                        await release.wait()
                        return True

                    agent = Agent(
                        model="offline-fixture",
                        instructions=str(depth),
                        tools=[remember, leaf],
                        approval_handler=leaf_review,
                    )
                    ancestors = {}
                    for level in reversed(range(depth)):

                        def policy(index, *, deny=False):
                            async def review(request):
                                call = current_tool_call()
                                self.assertEqual(request.call_id, f"edge-{index}")
                                self.assertEqual(request.thread_id, call.thread_id)
                                self.assertEqual(request.turn_id, call.turn_id)
                                self.assertEqual(
                                    request.details["arguments"], {"input": "Delegate"}
                                )
                                allowed = False if deny else permitted[index]
                                reviews.append((index, call, allowed))
                                return allowed

                            return review

                        agent = Agent(
                            model="offline-fixture",
                            instructions=str(level),
                            tools=[agent.as_tool(f"edge_{level}", "Delegate", needs_approval=True)],
                            approval_handler=policy(level),
                        )
                        ancestors[level] = agent
                    host, operation = self.worker(), f"revoke-{depth}-{revoked}-{replace_policy}"
                    with patch.object(durable, "run_model_step", model_step):
                        pending = await agent.run("Delegate", durable=host, operation_id=operation)
                        while pending.call.tool_name != "leaf":
                            pending = await agent.run(pending, durable=host, approve=True)
                        self.assertEqual(completed, ["completed-receipt"])
                        before = len(generated)
                        work = asyncio.create_task(agent.run(pending, durable=host, approve=True))
                        try:
                            await entered.wait()
                            if revoked is not None:
                                if replace_policy:
                                    ancestors[revoked].approval_handler = policy(revoked, deny=True)
                                else:
                                    permitted[revoked] = False
                            release.set()
                            result = await work
                        finally:
                            release.set()
                            if not work.done():
                                work.cancel()
                                await asyncio.gather(work, return_exceptions=True)
                        self.assertIsInstance(result, RunResult)
                        expected_effects = [7] if revoked is None else []
                        self.assertEqual(executed, expected_effects)
                        self.assertEqual(completed, ["completed-receipt"])
                        if revoked is not None:
                            self.assertTrue(
                                any(i == revoked and not allowed for i, _, allowed in reviews)
                            )
                        for level in range(depth):
                            calls = [call for i, call, _ in reviews if i == level]
                            self.assertTrue(all(call == calls[0] for call in calls))
                        if revoked is not None:
                            self.assertTrue(all(level <= revoked for level in generated[before:]))
                        journal = _Activities(host, agent, operation)
                        journal.load()
                        records = journal.saved
                        while any("child" in event for event in records):
                            records = next(e["child"]["records"] for e in records if "child" in e)
                        leaf_event = next(
                            e for e in records if e.get("action_id") == pending.call.action_id
                        )
                        self.assertEqual(
                            leaf_event["status"], "returned" if revoked is None else "approved"
                        )
                        self.assertIn("completed-receipt", json.dumps(records))
                        with self.assertRaises(RunError):
                            await agent.run(pending, durable=host, approve=True)
                        self.assertEqual(executed, expected_effects)
                        self.assertEqual(completed, ["completed-receipt"])

        asyncio.run(asyncio.wait_for(run(), 15))

    def test_cached_specialist_output_requires_text_and_retains_live_parent_review(self):
        async def run():
            cases = (
                ("Saved child completion", True),
                ({"unexpected": "value"}, True),
                ("Saved child completion", False),
            )
            for index, (output, permitted) in enumerate(cases):
                with self.subTest(output=output, permitted=permitted):
                    generated, reviewed = [], []
                    allowed = True

                    async def model_step(request, *, provider):
                        self.assertIs(provider, self.provider)
                        generated.append(deepcopy(request))
                        child = request["settings"]["instructions"] == "child"
                        thread = "child-thread" if child else "parent-thread"
                        reply = {"turn_id": f"{thread}-turn", "events": []}
                        if not child and request["input"]["kind"] == "start":
                            return {
                                **reply,
                                "history": {"thread_id": thread, "items": []},
                                "calls": [
                                    {
                                        "name": "specialist",
                                        "call_id": "specialist-call",
                                        "arguments": {"input": "Delegate"},
                                    }
                                ],
                            }
                        return {
                            **reply,
                            "state": {"thread_id": thread, "version": 1, "items": []},
                            "thread_usage": None,
                            "model_context_window": 8192,
                            "final_output": "Saved child completion" if child else "Parent done",
                        }

                    async def review(request):
                        reviewed.append(request.details["tool"])
                        return allowed

                    child = Agent(model="offline-fixture", instructions="child")
                    agent = Agent(
                        model="offline-fixture",
                        tools=[child.as_tool("specialist", "Delegate", needs_approval=True)],
                        approval_handler=review,
                    )
                    host, operation = self.worker(), f"cached-{index}"
                    with patch.object(durable, "run_model_step", model_step):
                        pending = await host.start(agent, "Delegate", operation_id=operation)
                        self.assertIsInstance(pending, PausedAction)
                        self.assertFalse(reviewed)
                        await host.resume(
                            agent,
                            operation_id=operation,
                            action_id=pending.call.action_id,
                            approve=True,
                        )
                        self.assertEqual(reviewed, ["specialist"])
                        self.assertEqual(len(generated), 3)

                        # Retain an authenticated child receipt at the parent-return loss boundary.
                        journal = _Activities(host, agent, operation)
                        journal.load()
                        event = deepcopy(journal.saved[1])
                        event["status"] = "approved"
                        event.pop("output")
                        event["child"]["output"] = output
                        with sqlite3.connect(host._store._path) as db:
                            db.execute(
                                "DELETE FROM agents_model_steps WHERE operation=? AND position>1",
                                (journal.key,),
                            )
                        journal.position = 1
                        await journal.save(event)
                        allowed = permitted

                        if isinstance(output, str):
                            result = await host.resume(agent, operation_id=operation)
                            self.assertEqual(result.final_output, "Parent done")
                            self.assertEqual(len(generated), 4)
                            if permitted:
                                self.assertIn(output, json.dumps(generated[-1]["input"]))
                            else:
                                self.assertNotIn(output, json.dumps(generated[-1]["input"]))
                                self.assertIn(
                                    "Rejected by application", json.dumps(generated[-1]["input"])
                                )
                        else:
                            with self.assertRaises(RunError) as error:
                                await host.resume(agent, operation_id=operation)
                            self.assertEqual(error.exception.code, "operation_conflict")
                            self.assertEqual(len(generated), 3)
                        self.assertEqual(reviewed, ["specialist", "specialist"])
                        self.assertEqual(
                            sum(r["settings"]["instructions"] == "child" for r in generated), 1
                        )

        asyncio.run(asyncio.wait_for(run(), 10))

    def worker(self, **options):
        return SQLiteModelSteps(
            self.folder / "journal.db",
            encryption_key=self.key,
            approval_scope="tenant:invoice-v1:policy-v1",
            provider=self.provider,
            **options,
        )

    def application(self, *, review=None, transform=None):
        @function_tool(needs_approval=True, input_transform=transform)
        async def invoice(
            amount: int, request_id: str = Field(default_factory=self.fresh_id)
        ) -> str:
            call = current_tool_call()
            self.executed.append((call, amount, request_id))
            with (self.folder / "invoice").open("a") as output:
                output.write(f"{call.action_id}:{request_id}\n")
            return "created"

        async def policy(request):
            self.assertEqual(request.details["tool"], "invoice")
            self.reviewed.append(deepcopy(request.details["arguments"]))
            return True if review is None else await review(request)

        return Agent(model="offline-fixture", tools=[invoice], approval_handler=policy)

    def test_root_generation_budget_includes_recovered_specialist_receipts(self):
        async def run():
            for options, root_steps, child_steps in (({}, 4, 6), ({"max_steps": 3}, 1, 2)):
                with self.subTest(options=options):
                    generated = []
                    rounds = {"root": 0, "child": 0}

                    async def model_step(request, *, provider):
                        self.assertIs(provider, self.provider)
                        side = request["settings"]["instructions"]
                        rounds[side] += 1
                        step = rounds[side]
                        generated.append((side, step))
                        reply = {"turn_id": side + "-turn", "events": []}
                        if (side == "child" and step == child_steps) or (
                            side == "root" and step > root_steps
                        ):
                            return {
                                **reply,
                                "state": {"thread_id": side, "version": 1, "items": []},
                                "thread_usage": None,
                                "model_context_window": 8192,
                                "final_output": side + " done",
                            }
                        name, arguments = "tick", {}
                        if side == "root" and step == root_steps:
                            name, arguments = "specialist", {"input": "Create one invoice"}
                        elif side == "child" and step == 1:
                            name, arguments = "invoice", {"amount": 7}
                        return {
                            **reply,
                            "history": {"thread_id": side, "items": []},
                            "calls": [
                                {
                                    "name": name,
                                    "call_id": side + "-call-" + str(step),
                                    "arguments": arguments,
                                }
                            ],
                        }

                    @function_tool
                    async def tick() -> str:
                        return "tick"

                    child = self.application()
                    child = replace(child, instructions="child", tools=[*child.tools, tick])
                    agent = Agent(
                        model="offline-fixture",
                        instructions="root",
                        tools=[tick, child.as_tool("specialist", "Delegate")],
                    )
                    first, second = self.worker(**options), self.worker(**options)
                    operation = "shared-" + str(root_steps)
                    before = len(self.executed)
                    with patch.object(durable, "run_model_step", model_step):
                        pending = await first.start(agent, "Delegate", operation_id=operation)
                        self.assertIsInstance(pending, PausedAction)
                        self.assertEqual(len(generated), root_steps + 1)
                        with self.assertRaises(RunError) as error:
                            await second.resume(
                                agent,
                                operation_id=operation,
                                action_id=pending.call.action_id,
                                version=pending.version,
                                approve=True,
                            )
                        self.assertEqual(error.exception.code, "step_limit_exceeded")
                        self.assertEqual(len(generated), root_steps + child_steps)
                        self.assertEqual(rounds, {"root": root_steps, "child": child_steps})
                        self.assertEqual(self.executed[before][0], pending.call)
                        self.assertEqual(len(self.executed), before + 1)
                        self.assertEqual(pending.step, root_steps + 1)
                        # Cached child output must not refund its model generations.
                        with self.assertRaises(RunError) as replay:
                            await first.resume(agent, operation_id=operation)
                        self.assertEqual(replay.exception.code, "step_limit_exceeded")
                        self.assertEqual(len(generated), root_steps + child_steps)
                        self.assertEqual(len(self.executed), before + 1)
                        with self.assertRaises(RunError) as spent:
                            await second.resume(
                                agent,
                                operation_id=operation,
                                action_id=pending.call.action_id,
                                version=pending.version,
                                approve=True,
                            )
                        self.assertEqual(spent.exception.code, "step_limit_exceeded")
                        self.assertEqual(len(generated), root_steps + child_steps)
                        self.assertEqual(len(self.executed), before + 1)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_approval_batch_and_receipt_replay_spend_one_generation(self):
        async def run():
            generated = []

            async def model_step(request, *, provider):
                self.assertIs(provider, self.provider)
                generated.append(deepcopy(request))
                reply = {"turn_id": "original-turn", "events": []}
                if request["input"]["kind"] == "start":
                    return {
                        **reply,
                        "history": {"thread_id": "original-thread", "items": []},
                        "calls": [
                            {"name": "invoice", "call_id": name, "arguments": {"amount": 7}}
                            for name in ("first-call", "second-call")
                        ],
                    }
                return {
                    **reply,
                    "state": {"thread_id": "original-thread", "version": 1, "items": []},
                    "thread_usage": None,
                    "model_context_window": 8192,
                    "final_output": "Done",
                }

            agent = self.application()
            first, second = self.worker(max_steps=2), self.worker(max_steps=2)
            with patch.object(durable, "run_model_step", model_step):
                pending = await first.start(agent, "Create", operation_id="batch")
                next_action = await second.resume(
                    agent,
                    operation_id="batch",
                    action_id=pending.call.action_id,
                    approve=True,
                )
                self.assertIsInstance(next_action, PausedAction)
                self.assertEqual(len(generated), 1)
                self.assertEqual(next_action.step, 1)
                self.assertNotEqual(next_action.call.action_id, pending.call.action_id)
                with self.assertRaises(RunError) as spent:
                    await first.resume(
                        agent,
                        operation_id="batch",
                        action_id=pending.call.action_id,
                        version=pending.version,
                        approve=True,
                    )
                self.assertEqual(spent.exception.code, "operation_conflict")
                self.assertEqual(len(generated), 1)
                self.assertEqual(len(self.executed), 1)
                final = await first.resume(
                    agent,
                    operation_id="batch",
                    action_id=next_action.call.action_id,
                    version=next_action.version,
                    approve=True,
                )
                self.assertIsInstance(final, RunResult)
                self.assertEqual(len(generated), 2)
                self.assertEqual(
                    [entry[0] for entry in self.executed],
                    [pending.call, next_action.call],
                )
                self.assertEqual(await second.resume(agent, operation_id="batch"), final)
                self.assertEqual(len(generated), 2)
                self.assertEqual(len(self.executed), 2)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_approval_recovery_at_full_budget_reuses_the_spent_generation(self):
        async def run():
            agent = self.application()
            first, second = self.worker(max_steps=1), self.worker(max_steps=1)
            pending = await first.start(agent, "Create", operation_id="last-step")
            self.assertEqual(pending.step, 1)
            with self.assertRaises(RunError) as error:
                await second.resume(
                    agent,
                    operation_id="last-step",
                    action_id=pending.call.action_id,
                    version=pending.version,
                    approve=True,
                )
            self.assertEqual(error.exception.code, "step_limit_exceeded")
            self.assertEqual(len(self.generated), 1)
            self.assertEqual(len(self.executed), 1)
            self.assertEqual(self.executed[0][0], pending.call)
            with self.assertRaises(RunError) as replay:
                await first.resume(agent, operation_id="last-step")
            self.assertEqual(replay.exception.code, "step_limit_exceeded")
            self.assertEqual(len(self.generated), 1)
            self.assertEqual(len(self.executed), 1)
            with self.assertRaises(RunError) as spent:
                await second.resume(
                    agent,
                    operation_id="last-step",
                    action_id=pending.call.action_id,
                    version=pending.version,
                    approve=True,
                )
            self.assertEqual(spent.exception.code, "operation_conflict")
            self.assertEqual(len(self.executed), 1)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_finite_and_uncapped_limits_are_bound_across_workers(self):
        async def run():
            for limit, prelude in ((2, 0), (None, 10)):
                with self.subTest(limit=limit):
                    generated = []

                    async def model_step(request, *, provider):
                        self.assertIs(provider, self.provider)
                        generated.append(deepcopy(request))
                        reply = {"turn_id": "original-turn", "events": []}
                        if len(generated) > prelude + 1:
                            return {
                                **reply,
                                "state": {
                                    "thread_id": "original-thread",
                                    "version": 1,
                                    "items": [],
                                },
                                "thread_usage": None,
                                "model_context_window": 8192,
                                "final_output": "Done",
                            }
                        return {
                            **reply,
                            "history": {"thread_id": "original-thread", "items": []},
                            "calls": [
                                {
                                    "name": "tick" if len(generated) <= prelude else "invoice",
                                    "call_id": "call-" + str(len(generated)),
                                    "arguments": {} if len(generated) <= prelude else {"amount": 7},
                                }
                            ],
                        }

                    @function_tool
                    async def tick() -> str:
                        return "tick"

                    agent = self.application()
                    agent = replace(agent, tools=[*agent.tools, tick])
                    operation = "limit-" + str(limit)
                    first = self.worker(max_steps=limit)
                    second = self.worker(max_steps=limit)
                    before = len(self.executed)
                    with patch.object(durable, "run_model_step", model_step):
                        pending = await first.start(agent, "Create", operation_id=operation)
                        changed = self.worker(max_steps=None if limit is not None else 10)
                        with self.assertRaises(RunError) as error:
                            await changed.resume(
                                agent,
                                operation_id=operation,
                                action_id=pending.call.action_id,
                                approve=True,
                            )
                        self.assertEqual(error.exception.code, "operation_conflict")
                        self.assertEqual(len(generated), prelude + 1)
                        self.assertEqual(len(self.executed), before)
                        request = await second.inspect_approval(
                            agent,
                            operation_id=operation,
                            action_id=pending.call.action_id,
                            version=pending.version,
                        )
                        self.assertEqual(request.call_id, pending.call.call_id)
                        final = await second.resume(
                            agent,
                            operation_id=operation,
                            action_id=pending.call.action_id,
                            version=pending.version,
                            approve=True,
                        )
                        self.assertIsInstance(final, RunResult)
                        self.assertEqual(len(generated), prelude + 2)
                        self.assertEqual(self.executed[before][0], pending.call)
                        self.assertEqual(len(self.executed), before + 1)
                        self.assertEqual(await first.resume(agent, operation_id=operation), final)
                        self.assertEqual(len(generated), prelude + 2)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_experimental_call_identity_survives_restart_review_and_dispatch(self):
        async def run():
            with self.assertRaisesRegex(RuntimeError, "No active durable function tool call"):
                current_tool_call()
            pending = await self.worker().start(self.application(), "Create", operation_id="op")
            self.assertIsInstance(pending.call, ToolContext)
            self.assertEqual(pending.call.operation_id, "op")
            self.assertTrue(pending.call.action_id)
            seen = []

            async def review(request):
                self.assertEqual(request.details["tool"], "invoice")
                self.assertNotIn("name", request.details)
                seen.append(current_tool_call())
                return True

            final = await self.worker().resume(
                self.application(review=review),
                operation_id="op",
                action_id=pending.call.action_id,
                version=pending.version,
                approve=True,
            )
            self.assertIsInstance(final, RunResult)
            self.assertEqual(seen, [pending.call])
            self.assertEqual(self.executed, [(pending.call, 7, self.prepared[0])])
            self.assertEqual(
                await self.worker().resume(self.application(), operation_id="op"), final
            )
            self.assertEqual(len(self.executed), 1)
            with self.assertRaisesRegex(RuntimeError, "No active durable function tool call"):
                current_tool_call()

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_inspection_after_restart_returns_detached_request_without_deciding(self):
        async def run():
            pending = await self.worker().start(self.application(), "Create", operation_id="op")
            before = (self.folder / "journal.db").read_bytes()

            async def forbidden_save(*_args):
                self.fail("Inspection must not write an action or model record")

            with patch.object(_Activities, "save", forbidden_save):
                for _ in range(2):
                    request = await self.worker().inspect_approval(
                        self.application(),
                        operation_id="op",
                        action_id=pending.call.action_id,
                        version=pending.version,
                    )
                    self.assertIsInstance(request, ApprovalRequest)
                    self.assertEqual(request.kind, "function_tool")
                    self.assertEqual(request.thread_id, pending.call.thread_id)
                    self.assertEqual(request.turn_id, pending.call.turn_id)
                    self.assertEqual(request.call_id, pending.call.call_id)
                    self.assertEqual(
                        request.details,
                        {
                            "tool": "invoice",
                            "arguments": {"amount": 7, "request_id": self.prepared[0]},
                        },
                    )
                    self.assertNotIn(self.prepared[0], repr(request))
                    request.details["arguments"]["request_id"] = "reader-mutated"
            self.assertEqual((self.folder / "journal.db").read_bytes(), before)
            self.assertEqual(len(self.prepared), 1)
            self.assertEqual(len(self.generated), 1)
            self.assertFalse(self.reviewed)
            self.assertFalse(self.executed)
            self.assertEqual(
                await self.worker().resume(self.application(), operation_id="op"), pending
            )
            final = await self.worker().resume(
                self.application(),
                operation_id="op",
                action_id=pending.call.action_id,
                version=pending.version,
                approve=True,
            )
            self.assertIsInstance(final, RunResult)
            self.assertEqual(
                await self.worker().resume(self.application(), operation_id="op"), final
            )
            self.assertEqual(self.executed, [(pending.call, 7, self.prepared[0])])
            self.assertEqual(self.reviewed, [{"amount": 7, "request_id": self.prepared[0]}])
            self.assertEqual(len(self.prepared), 1)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_inspection_rejects_wrong_identity_and_changed_authority_without_disclosure(self):
        async def run():
            agent = self.application()
            pending = await self.worker().start(agent, "Create", operation_id="op")
            options = {
                "operation_id": "op",
                "action_id": pending.call.action_id,
                "version": pending.version,
            }
            cases = [
                (self.worker(), agent, {**options, "operation_id": "other"}),
                (self.worker(), agent, {**options, "action_id": "other"}),
                (self.worker(), agent, {**options, "version": pending.version + 1}),
                (self.worker(), replace(agent, approval_handler=None), options),
                (self.worker(), replace(agent, approval_handler=lambda _: True), options),
                (self.worker(), replace(agent, approval_policy="on-request"), options),
                (self.worker(), replace(agent, guardian=True), options),
                (
                    self.worker(),
                    replace(agent, tools=[replace(agent.tools[0], needs_approval=False)]),
                    options,
                ),
                (
                    self.worker(),
                    replace(agent, tools=[replace(agent.tools[0], description="Changed")]),
                    options,
                ),
                (
                    SQLiteModelSteps(
                        self.folder / "journal.db",
                        encryption_key=self.key,
                        approval_scope="other-tenant",
                        provider=self.provider,
                    ),
                    agent,
                    options,
                ),
                (
                    SQLiteModelSteps(
                        self.folder / "journal.db",
                        encryption_key=self.key,
                        approval_scope="tenant:invoice-v1:policy-v1",
                        provider=replace(self.provider, api_key="other-unused-key"),
                    ),
                    agent,
                    options,
                ),
                (
                    SQLiteModelSteps(
                        self.folder / "journal.db",
                        encryption_key=Fernet.generate_key(),
                        approval_scope="tenant:invoice-v1:policy-v1",
                        provider=self.provider,
                    ),
                    agent,
                    options,
                ),
            ]
            before = (self.folder / "journal.db").read_bytes()
            for host, candidate, identity in cases:
                with self.subTest(identity=identity, candidate=candidate.model):
                    with self.assertRaises((RunError, ValueError)) as failure:
                        await host.inspect_approval(candidate, **identity)
                    self.assertNotIn(self.prepared[0], str(failure.exception))
                    self.assertNotIn(self.prepared[0], repr(failure.exception))
            self.assertEqual((self.folder / "journal.db").read_bytes(), before)
            self.assertEqual(len(self.generated), 1)
            self.assertEqual(len(self.prepared), 1)
            self.assertFalse(self.reviewed)
            self.assertFalse(self.executed)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_inspection_rejects_changed_target_and_rewrite_without_rebinding(self):
        async def run():
            target = ["private-target:version-one"]
            amount = [7]

            def binding(_request):
                return target[0]

            def rewrite(arguments):
                return {**arguments, "amount": amount[0]}

            pending = await self.worker(action_binding=binding).start(
                self.application(transform=rewrite), "Create", operation_id="op"
            )
            before = (self.folder / "journal.db").read_bytes()
            for changed_target, changed_amount in (
                (None, 7),
                ("private-target:version-two", 7),
                (target[0], 8),
            ):
                target[0], amount[0] = changed_target, changed_amount
                with self.assertRaises(RunError) as failure:
                    await self.worker(action_binding=binding).inspect_approval(
                        self.application(transform=rewrite),
                        operation_id="op",
                        action_id=pending.call.action_id,
                        version=pending.version,
                    )
                self.assertEqual(failure.exception.code, "operation_conflict")
                self.assertNotIn(self.prepared[0], repr(failure.exception))
                self.assertNotIn("private-target", repr(failure.exception))
            self.assertEqual((self.folder / "journal.db").read_bytes(), before)
            target[0], amount[0] = "private-target:version-one", 7
            request = await self.worker(action_binding=binding).inspect_approval(
                self.application(transform=rewrite),
                operation_id="op",
                action_id=pending.call.action_id,
                version=pending.version,
            )
            self.assertEqual(request.details["arguments"]["request_id"], self.prepared[0])
            self.assertFalse(self.reviewed)
            self.assertFalse(self.executed)
            self.assertEqual(len(self.prepared), 1)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_inspection_rejects_unknown_dispatch_invalid_receipts_and_settled_actions(self):
        async def run():
            pending = await self.worker().start(self.application(), "Create", operation_id="op")
            options = {
                "operation_id": "op",
                "action_id": pending.call.action_id,
                "version": pending.version,
            }
            with self.assertRaises(TypeError):
                await self.worker().inspect_approval(
                    self.application(), **options, receipt="created"
                )
            with self.assertRaises(ValueError):
                await self.worker().resume(self.application(), **options, receipt=7)
            save = _Activities.save

            async def lose_receipt(journal, event):
                if event.get("status") == "returned":
                    raise OSError("Synthetic receipt commit failure")
                await save(journal, event)

            with patch.object(_Activities, "save", lose_receipt), self.assertRaises(OSError):
                await self.worker().resume(self.application(), **options, approve=True)
            unknown = await self.worker().resume(self.application(), operation_id="op")
            self.assertEqual(unknown.reason, "outcome_unknown")
            before = (self.folder / "journal.db").read_bytes()
            with self.assertRaises(RunError) as failure:
                await self.worker().inspect_approval(self.application(), **options)
            self.assertEqual(failure.exception.code, "operation_conflict")
            self.assertNotIn(self.prepared[0], repr(failure.exception))
            self.assertEqual((self.folder / "journal.db").read_bytes(), before)
            final = await self.worker().resume(self.application(), **options, receipt="created")
            self.assertIsInstance(final, RunResult)
            with self.assertRaises(RunError):
                await self.worker().inspect_approval(self.application(), **options)
            self.assertEqual(len(self.executed), 1)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_omitted_default_is_resolved_once_and_replayed_with_the_original_action(self):
        async def run():
            pending = await self.worker().start(self.application(), "Create", operation_id="op")
            self.assertEqual(
                await self.worker().resume(self.application(), operation_id="op"), pending
            )
            result = await self.worker().resume(
                self.application(),
                operation_id="op",
                action_id=pending.call.action_id,
                approve=True,
            )
            self.assertIsInstance(result, RunResult)
            self.assertEqual(self.executed, [(pending.call, 7, self.prepared[0])])
            self.assertEqual(self.reviewed, [{"amount": 7, "request_id": self.prepared[0]}])
            self.assertEqual(
                await self.worker().resume(self.application(), operation_id="op"), result
            )
            for decision in (True, False):
                with self.assertRaises(RunError):
                    await self.worker().resume(
                        self.application(),
                        operation_id="op",
                        action_id=pending.call.action_id,
                        approve=decision,
                    )
            self.assertEqual(len(self.prepared), 1)
            self.assertEqual(len(self.executed), 1)
            self.assertEqual(len(self.generated), 2)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_changed_target_requires_fresh_approval_without_regenerating_defaults(self):
        async def run():
            target = ["account-one:version-one"]

            def binding(_request):
                return target[0]

            pending = await self.worker(action_binding=binding).start(
                self.application(), "Create", operation_id="op"
            )
            target[0] = "account-two:version-one"
            updated = await self.worker(action_binding=binding).resume(
                self.application(),
                operation_id="op",
                action_id=pending.call.action_id,
                approve=True,
            )
            self.assertIsInstance(updated, PausedAction)
            self.assertNotEqual(updated.call.action_id, pending.call.action_id)
            self.assertFalse(self.executed)
            self.assertFalse(self.reviewed)
            with self.assertRaises(RunError):
                await self.worker(action_binding=binding).resume(
                    self.application(),
                    operation_id="op",
                    action_id=pending.call.action_id,
                    approve=True,
                )
            target[0] = "account-one:version-one"
            restored = await self.worker(action_binding=binding).resume(
                self.application(), operation_id="op"
            )
            self.assertNotEqual(restored.call.action_id, updated.call.action_id)
            result = await self.worker(action_binding=binding).resume(
                self.application(),
                operation_id="op",
                action_id=restored.call.action_id,
                approve=True,
            )
            self.assertIsInstance(result, RunResult)
            self.assertEqual(self.executed, [(restored.call, 7, self.prepared[0])])
            self.assertEqual(len(self.prepared), 1)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_changed_rewrite_or_removed_field_cannot_replace_the_authorized_payload(self):
        async def run():
            state = ["original"]

            def rewrite(arguments):
                if state[0] == "removed":
                    return {}
                return {"amount": arguments["amount"] * (2 if state[0] == "changed" else 1)}

            pending = await self.worker().start(
                self.application(transform=rewrite), "Create", operation_id="op"
            )
            for mode in ("changed", "removed"):
                state[0] = mode
                with self.assertRaises(RunError) as conflict:
                    await self.worker().resume(
                        self.application(transform=rewrite),
                        operation_id="op",
                        action_id=pending.call.action_id,
                        approve=True,
                    )
                self.assertEqual(conflict.exception.code, "operation_conflict")
                self.assertFalse(self.executed)
                self.assertEqual(len(self.prepared), 1)
            state[0] = "original"
            result = await self.worker().resume(
                self.application(transform=rewrite),
                operation_id="op",
                action_id=pending.call.action_id,
                approve=True,
            )
            self.assertIsInstance(result, RunResult)
            self.assertEqual(self.executed, [(pending.call, 7, self.prepared[0])])
            self.assertEqual(len(self.prepared), 1)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_review_failure_is_sanitized_and_retry_preserves_the_original_values(self):
        async def run():
            pending = await self.worker().start(self.application(), "Create", operation_id="op")

            async def unavailable(request):
                raise RuntimeError(request.details["arguments"]["request_id"])

            with self.assertRaises(RunError) as failure:
                await self.worker().resume(
                    self.application(review=unavailable),
                    operation_id="op",
                    action_id=pending.call.action_id,
                    approve=True,
                )
            self.assertEqual(failure.exception.code, "approval_error")
            self.assertNotIn(self.prepared[0], str(failure.exception))
            self.assertIsNone(failure.exception.__context__)
            self.assertIsNone(failure.exception.__cause__)
            self.assertFalse(self.executed)
            result = await self.worker().resume(self.application(), operation_id="op")
            self.assertIsInstance(result, RunResult)
            self.assertEqual(self.executed, [(pending.call, 7, self.prepared[0])])
            self.assertEqual(len(self.prepared), 1)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_cancelled_review_cleans_up_without_accepting_a_late_grant(self):
        async def run():
            entered, release, finished = asyncio.Event(), asyncio.Event(), asyncio.Event()

            async def late(_request):
                entered.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    await release.wait()
                finally:
                    finished.set()
                return True

            pending = await self.worker().start(self.application(), "Create", operation_id="op")
            task = asyncio.create_task(
                self.worker().resume(
                    self.application(review=late),
                    operation_id="op",
                    action_id=pending.call.action_id,
                    approve=True,
                )
            )
            try:
                await asyncio.wait_for(entered.wait(), 5)
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
                self.assertFalse(self.executed)
            finally:
                task.cancel()
                release.set()
                await asyncio.gather(task, return_exceptions=True)
                await asyncio.wait_for(finished.wait(), 5)
            with self.assertRaises(RuntimeError):
                current_tool_call()
            result = await self.worker().resume(self.application(), operation_id="op")
            self.assertIsInstance(result, RunResult)
            self.assertEqual(self.executed, [(pending.call, 7, self.prepared[0])])
            self.assertEqual(len(self.prepared), 1)

        asyncio.run(asyncio.wait_for(run(), 10))

    def test_mutable_defaults_reviews_and_callbacks_cannot_replace_saved_private_values(self):
        async def run():
            retained = []

            def default():
                value = {"request_id": self.fresh_id()}
                retained.append(value)
                return value

            @function_tool(needs_approval=True)
            async def invoice(
                amount: int, metadata: dict[str, str] = Field(default_factory=default)
            ) -> str:
                self.executed.append((current_tool_call(), amount, deepcopy(metadata)))
                metadata["request_id"] = "callback-mutated"
                return "created"

            async def review(request):
                self.assertEqual(
                    request.details["arguments"]["metadata"], {"request_id": self.prepared[0]}
                )
                request.details["arguments"]["metadata"]["request_id"] = "reviewer-mutated"
                return True

            agent = Agent(model="offline-fixture", tools=[invoice], approval_handler=review)
            pending = await self.worker().start(agent, "Create", operation_id="op")
            retained[0]["request_id"] = "retained-factory-mutated"
            result = await self.worker().resume(
                agent, operation_id="op", action_id=pending.call.action_id, approve=True
            )
            self.assertIsInstance(result, RunResult)
            self.assertEqual(self.executed, [(pending.call, 7, {"request_id": self.prepared[0]})])
            self.assertEqual(await self.worker().resume(agent, operation_id="op"), result)
            self.assertEqual(len(self.executed), 1)
            self.assertEqual(len(self.prepared), 1)
            self.assertNotIn(self.prepared[0], repr(pending))
            self.assertNotIn(self.prepared[0], repr(self.generated))
            self.assertNotIn(self.prepared[0].encode(), (self.folder / "journal.db").read_bytes())
            cipher = StorageCipher(self.key)
            operation = "workflow:" + cipher.digest(b"op")
            with sqlite3.connect(self.folder / "journal.db") as db:
                (sealed,) = db.execute(
                    "SELECT payload FROM agents_model_steps WHERE operation=? AND position=1",
                    (operation,),
                ).fetchone()
            saved = json.loads(cipher.open(sealed, f"{operation}:1"))
            self.assertEqual(
                saved["arguments"], {"amount": 7, "metadata": {"request_id": self.prepared[0]}}
            )

        asyncio.run(asyncio.wait_for(run(), 10))


class DurableImportScopeTests(unittest.TestCase):
    def test_specialist_metadata_does_not_expose_private_child_configuration(self):
        child = Agent(model="fixture", instructions="synthetic-private-child-instructions")
        tool = child.as_tool("specialist", "Delegate")
        self.assertNotIn("synthetic-private-child-instructions", repr(tool))
        self.assertNotIn("synthetic-private-child-instructions", repr(tool.handler))

    def test_identity_helpers_are_experimental_adapter_exports(self):
        import openai_agents.codex as codex

        self.assertIs(durable.ToolContext, ToolContext)
        self.assertIs(durable.current_tool_call, current_tool_call)
        self.assertIn("ToolContext", durable.__all__)
        self.assertIn("current_tool_call", durable.__all__)
        self.assertFalse(hasattr(codex, "ToolContext"))
        self.assertFalse(hasattr(codex, "current_tool_call"))
        self.assertNotIn("ToolContext", codex.__all__)
        self.assertNotIn("current_tool_call", codex.__all__)


class PreparedArgumentsTests(unittest.TestCase):
    def test_existing_handler_validates_and_prepared_handler_does_not_repeat_defaults(self):
        defaults, calls = [], []

        def default():
            defaults.append("resolved")
            return "recipient-one"

        @function_tool
        async def invoice(amount: int, recipient: str = Field(default_factory=default)) -> str:
            calls.append((amount, recipient))
            return "created"

        async def run():
            self.assertEqual(await invoice.handler({"amount": "7"}), "created")
            prepared = invoice._prepare_review({"amount": "8"})
            self.assertEqual(
                await invoice._handler_for_call(None, prepared=True)(prepared), "created"
            )

        asyncio.run(run())
        self.assertEqual(defaults, ["resolved", "resolved"])
        self.assertEqual(calls, [(7, "recipient-one"), (8, "recipient-one")])

    def test_invalid_arguments_cannot_reach_callback(self):
        calls = []

        @function_tool(needs_approval=True)
        async def invoice(amount: int) -> str:
            calls.append(amount)
            return "created"

        with self.assertRaises(ValueError):
            invoice._prepare_review({"amount": "invalid"})
        self.assertFalse(calls)


class RecoveryFailureTests(unittest.TestCase):
    def test_wrong_key_blocks_before_any_generation(self):
        async def forbidden(_arguments):
            self.fail("A callback must not run")

        tool = FunctionTool(
            name="manual",
            description="Unsupported manual callback",
            parameters={},
            handler=forbidden,
        )
        agent = Agent(model="fixture", tools=[tool])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            with self.assertRaises(RunError) as unsupported:
                asyncio.run(
                    _host(path, Fernet.generate_key()).start(agent, "Start", operation_id="op")
                )
            self.assertEqual(unsupported.exception.code, "unsupported_step")
            with self.assertRaisesRegex(ValueError, "authentication failed"):
                asyncio.run(
                    _host(path, Fernet.generate_key()).start(agent, "Start", operation_id="op")
                )

    def test_legacy_receipts_cannot_be_rekeyed_by_opening_with_another_key(self):
        # Older encrypted log rows have no database-level key marker. A worker
        # must not silently bind that log to a key that cannot locate its receipts.
        original_key = Fernet.generate_key()
        cipher = StorageCipher(original_key)
        operation = "workflow:" + cipher.digest(b"op")
        proposal = cipher.seal(
            json.dumps({"id": "model", "prompt": "Start", "binding": [], "reply": {}}),
            f"{operation}:0",
        )
        receipt = cipher.seal(
            json.dumps(
                {
                    "id": "action",
                    "action_id": "original-action",
                    "status": "returned",
                    "output": "created",
                }
            ),
            f"{operation}:1",
        )
        rows = [
            (operation, -1, cipher.digest(receipt.encode())),
            (operation, 0, proposal),
            (operation, 1, receipt),
        ]

        async def forbidden(_arguments):
            self.fail("An unverified legacy journal must not dispatch")

        tool = FunctionTool(
            name="manual", description="No inference is required", parameters={}, handler=forbidden
        )
        for key in (original_key, Fernet.generate_key()):
            with (
                self.subTest(original_key=key == original_key),
                tempfile.TemporaryDirectory() as folder,
            ):
                path = Path(folder)
                with sqlite3.connect(path / "approvals.db") as db:
                    db.execute(
                        "CREATE TABLE agents_model_steps (operation TEXT, position INTEGER, "
                        "payload TEXT NOT NULL, PRIMARY KEY (operation, position))"
                    )
                    db.executemany("INSERT INTO agents_model_steps VALUES (?,?,?)", rows)
                with self.assertRaises(RunError) as blocked:
                    asyncio.run(
                        _host(path, key).start(
                            Agent(model="fixture", tools=[tool]), "Start", operation_id="op"
                        )
                    )
                self.assertEqual(blocked.exception.code, "operation_conflict")
                with sqlite3.connect(path / "approvals.db") as db:
                    self.assertEqual(
                        db.execute("SELECT * FROM agents_model_steps ORDER BY position").fetchall(),
                        rows,
                    )
                    self.assertEqual(
                        db.execute("SELECT COUNT(*) FROM agents_model_step_key").fetchone(), (0,)
                    )

    def test_empty_legacy_log_can_initialize_a_key_without_dispatch(self):
        async def forbidden(_arguments):
            self.fail("The unsupported callback must not run")

        tool = FunctionTool(
            name="manual", description="No inference is required", parameters={}, handler=forbidden
        )
        agent = Agent(model="fixture", tools=[tool])
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder)
            with sqlite3.connect(path / "approvals.db") as db:
                db.execute(
                    "CREATE TABLE agents_model_steps (operation TEXT, position INTEGER, "
                    "payload TEXT NOT NULL, PRIMARY KEY (operation, position))"
                )
            with self.assertRaises(RunError) as unsupported:
                asyncio.run(
                    _host(path, Fernet.generate_key()).start(agent, "Start", operation_id="op")
                )
            self.assertEqual(unsupported.exception.code, "unsupported_step")
            with self.assertRaisesRegex(ValueError, "authentication failed"):
                asyncio.run(
                    _host(path, Fernet.generate_key()).start(agent, "Start", operation_id="op")
                )

    def test_invalid_decision_and_invalid_provider_credentials_do_not_dispatch(self):
        with tempfile.TemporaryDirectory() as folder:
            host = _host(Path(folder), Fernet.generate_key())
            with self.assertRaises(ValueError):
                asyncio.run(
                    host.resume(
                        Agent(model="fixture"), operation_id="op", action_id="action", approve=1
                    )
                )
            with self.assertRaises(ValueError):
                ModelProvider(base_url="http://127.0.0.1:1/v1", api_key="")
            self.assertFalse((Path(folder) / "approvals.db").exists())

    def test_specialist_extractors_are_rejected_before_dispatch(self):
        child = Agent(model="fixture").as_tool(
            "specialist", "Consult a specialist", custom_output_extractor=lambda _: "effects"
        )
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(RunError) as rejected:
            asyncio.run(
                _host(Path(folder), Fernet.generate_key()).start(
                    Agent(model="fixture", tools=[child]), "Start", operation_id="op"
                )
            )
        self.assertEqual(rejected.exception.code, "unsupported_step")

    def test_cyclic_specialist_graph_is_rejected_before_dispatch(self):
        agent = Agent(model="fixture")
        agent.tools.append(agent.as_tool("specialist", "Recursive child"))
        with tempfile.TemporaryDirectory() as folder, self.assertRaises(RunError) as rejected:
            asyncio.run(
                _host(Path(folder), Fernet.generate_key()).start(agent, "Start", operation_id="op")
            )
        self.assertEqual(rejected.exception.code, "unsupported_step")

    def test_encrypted_payload_is_bound_to_its_record(self):
        cipher = StorageCipher(Fernet.generate_key())
        token = cipher.seal("synthetic-private-arguments", "original-action")
        self.assertNotIn("synthetic-private-arguments", token)
        self.assertEqual(cipher.open(token, "original-action"), "synthetic-private-arguments")
        with self.assertRaises(ValueError):
            cipher.open(token, "other-action")
        with self.assertRaisesRegex(ValueError, "authentication failed"):
            StorageCipher(Fernet.generate_key()).open(token, "original-action")
