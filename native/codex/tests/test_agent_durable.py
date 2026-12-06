"""Agent-owned recovery with real SQLite, policies and tools, and scripted model steps.

Only generation and the native version lookup are replaced. The fixture does not
prove native model-step wire compatibility. Native wire and replacement-process
coverage lives in test_midturn_recovery.py.
"""

import asyncio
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

from openai_agents import Agent
from openai_agents.codex import (
    InMemorySessionStorage,
    ModelProvider,
    RunError,
    RunResult,
    function_tool,
)
from openai_agents.experimental import durable
from openai_agents.experimental.durable import PausedAction, SQLiteModelSteps, current_tool_call
from openai_agents.experimental.model_steps import use_model_steps


class AgentDurableTests(unittest.TestCase):
    def setUp(self):
        self.stack = ExitStack()
        self.addCleanup(self.stack.close)
        self.folder = Path(self.stack.enter_context(tempfile.TemporaryDirectory()))
        self.key = Fernet.generate_key()
        self.requests, self.defaults, self.reviews, self.effects = [], [], [], []
        self.permitted = True
        self.crash = False
        self.review_failure = False
        self.provider = ModelProvider(
            base_url="https://unused.invalid/v1", api_key="synthetic-unused"
        )

        async def generate(request, *, provider):
            self.assertEqual(provider, self.provider)
            self.requests.append(deepcopy(request))
            child = request["settings"]["instructions"] == "child"
            edge = {"parent": "specialist", "root": "delegate"}.get(
                request["settings"]["instructions"]
            )
            if request["input"]["kind"] == "start":
                return {
                    "turn_id": "child-turn" if child else "turn",
                    "events": [],
                    "history": {"thread_id": "child-thread" if child else "thread", "items": []},
                    "calls": [
                        {
                            "name": edge or "save",
                            "call_id": "child-call" if child else "call",
                            "arguments": {"input": "Save"} if edge else {"amount": 7},
                        }
                    ],
                }
            return {
                "turn_id": "child-turn" if child else "turn",
                "events": [],
                "state": {
                    "thread_id": "child-thread" if child else "thread",
                    "version": 1,
                    "items": [],
                },
                "thread_usage": None,
                "model_context_window": 8192,
                "final_output": "Done",
            }

        self.stack.enter_context(patch.object(durable, "run_model_step", generate))
        self.stack.enter_context(
            patch.object(durable, "codex_version", return_value="offline-version")
        )

    def journal(self, **options):
        return SQLiteModelSteps(
            self.folder / "journal.db",
            encryption_key=self.key,
            approval_scope=options.pop("approval_scope", "account:tool-v1:policy-v1"),
            provider=self.provider,
            **options,
        )

    def agent(self):
        def fresh():
            result = f"request-{len(self.defaults) + 1}"
            self.defaults.append(result)
            return result

        @function_tool(needs_approval=True)
        async def save(amount: int, request_id: str = Field(default_factory=fresh)) -> str:
            call = current_tool_call()
            self.effects.append((call, amount, request_id))
            if self.crash:
                raise RuntimeError("Worker lost after dispatch")
            return "saved"

        async def review(request):
            self.reviews.append((current_tool_call(), deepcopy(request.details)))
            if self.review_failure:
                raise RuntimeError("Worker lost during live review")
            return self.permitted

        return Agent(model="offline", tools=[save], approval_handler=review)

    def test_agent_restores_identity_defaults_and_current_review(self):
        async def run():
            pending = await self.agent().run("Save", durable=self.journal(), operation_id="op")
            self.assertIsInstance(pending, PausedAction)
            self.assertFalse(self.effects or self.reviews)
            restored = await self.agent().run(durable=self.journal(), operation_id="op")
            self.assertEqual(restored, pending)
            agent, journal = self.agent(), self.journal()
            proposal = await journal.inspect_approval(
                agent,
                operation_id="op",
                action_id=restored.call.action_id,
                version=restored.version,
            )
            expected = {"tool": "save", "arguments": {"amount": 7, "request_id": "request-1"}}
            self.assertEqual(proposal.details, expected)
            proposal.details["arguments"]["request_id"] = "reader mutation"
            final = await agent.run(restored, durable=journal, approve=True)
            self.assertIsInstance(final, RunResult)
            self.assertEqual(self.defaults, ["request-1"])
            self.assertEqual(self.effects, [(pending.call, 7, "request-1")])
            self.assertEqual(self.reviews, [(pending.call, expected)])
            self.assertEqual(len(self.requests), 2)
            await self.agent().run(durable=self.journal(), operation_id="op")
            self.assertEqual(len(self.effects), 1)
            with self.assertRaises(RunError):
                await self.agent().run(pending, durable=self.journal(), approve=True)
            self.assertEqual(len(self.effects), 1)

        asyncio.run(run())

    def test_saved_decision_cannot_override_current_denial(self):
        async def run():
            pending = await self.agent().run("Save", durable=self.journal(), operation_id="op")
            self.permitted = False
            result = await self.agent().run(pending, durable=self.journal(), approve=True)
            self.assertIsInstance(result, RunResult)
            self.assertFalse(self.effects)
            self.assertEqual(self.reviews[0][0], pending.call)
            self.assertIn("Rejected by application", str(self.requests[-1]))

        asyncio.run(run())

    def test_unstarted_saved_grant_is_rechecked_on_operation_recovery(self):
        async def run():
            for permitted in (False, True):
                with self.subTest(permitted=permitted):
                    operation = f"saved-grant-{permitted}"
                    pending = await self.agent().run(
                        "Save", durable=self.journal(), operation_id=operation
                    )
                    self.review_failure = True
                    effects = list(self.effects)
                    with self.assertRaises(RunError) as error:
                        await self.agent().run(pending, durable=self.journal(), approve=True)
                    self.assertEqual(error.exception.code, "approval_error")
                    self.assertEqual(self.effects, effects)
                    self.review_failure = False
                    self.permitted = permitted
                    final = await self.agent().run(durable=self.journal(), operation_id=operation)
                    self.assertIsInstance(final, RunResult)
                    self.assertEqual(self.reviews[-1][0], pending.call)
                    self.assertEqual(len(self.effects), len(effects) + int(permitted))
                    if permitted:
                        self.assertEqual(self.effects[-1][0], pending.call)

        asyncio.run(run())

    def test_changed_identity_and_scope_fail_before_review_or_effect(self):
        async def run():
            pending = await self.agent().run("Save", durable=self.journal(), operation_id="op")
            for candidate, journal in (
                (replace(pending, version=pending.version + 1), self.journal()),
                (
                    replace(pending, call=replace(pending.call, action_id="another-action")),
                    self.journal(),
                ),
                (pending, self.journal(approval_scope="another-account:tool-v1:policy-v1")),
            ):
                with self.assertRaises(RunError) as error:
                    await self.agent().run(candidate, durable=journal, approve=True)
                self.assertEqual(error.exception.code, "operation_conflict")
            self.assertFalse(self.effects or self.reviews)
            self.assertEqual(len(self.requests), 1)
            with self.assertRaises(ValueError):
                await self.agent().run(
                    pending, durable=self.journal(), operation_id="other", approve=True
                )
            await self.agent().run(pending, durable=self.journal(), approve=False)
            self.assertFalse(self.effects or self.reviews)

        asyncio.run(run())

    def test_dispatched_action_with_no_receipt_is_not_retried(self):
        async def run():
            pending = await self.agent().run("Save", durable=self.journal(), operation_id="op")
            self.crash = True
            with self.assertRaises(RuntimeError):
                await self.agent().run(pending, durable=self.journal(), approve=True)
            self.crash = False
            restored = await self.agent().run(durable=self.journal(), operation_id="op")
            self.assertEqual(restored.reason, "outcome_unknown")
            self.assertEqual(restored.call, pending.call)
            with self.assertRaises(RunError):
                await self.agent().run(restored, durable=self.journal(), approve=True)
            self.assertEqual(len(self.effects), 1)
            self.assertEqual(len(self.requests), 1)

        asyncio.run(run())

    def test_durable_run_rejects_incompatible_session_and_executor_options(self):
        async def run():
            agent, journal = self.agent(), self.journal()
            for options in (
                {"storage": InMemorySessionStorage()},
                {"state": {}},
                {"session_id": "session"},
                {"workspace": self.folder},
                {"provider": self.provider},
            ):
                with self.subTest(options=tuple(options)), self.assertRaises(RunError) as error:
                    await agent.run("Save", durable=journal, operation_id="op", **options)
                self.assertEqual(error.exception.code, "unsupported_step")
            for options in ({"approve": True}, {"operation_id": "op"}):
                with self.assertRaises(TypeError):
                    await agent.run("Save", **options)
            with self.assertRaises(TypeError):
                await agent.run("Save", durable=journal, operation_id="op", approve=True)
            with self.assertRaises(ValueError):
                await agent.run("Save", durable=journal)
            self.assertFalse((self.folder / "journal.db").exists())
            self.assertFalse(self.requests or self.effects or self.reviews)

        asyncio.run(run())

    def test_step_budget_is_shared_with_returning_specialist_and_can_be_removed(self):
        async def run():
            for maximum in (3, None):
                child = self.agent()
                child.instructions = "child"
                parent = Agent(
                    model="offline",
                    instructions="parent",
                    tools=[child.as_tool("specialist", "Save")],
                )
                journal = self.journal(max_steps=maximum)
                operation = f"limit-{maximum}"
                before = len(self.requests)
                pending = await parent.run("Save", durable=journal, operation_id=operation)
                self.assertEqual(len(self.requests) - before, 2)
                if maximum is not None:
                    with self.assertRaises(RunError) as error:
                        await parent.run(pending, durable=journal, approve=True)
                    self.assertEqual(error.exception.code, "step_limit_exceeded")
                    self.assertEqual(len(self.requests) - before, 3)
                    self.assertEqual(len(self.effects), 1)
                    with self.assertRaises(RunError):
                        await parent.run(durable=journal, operation_id=operation)
                    self.assertEqual(len(self.requests) - before, 3)
                    self.assertEqual(len(self.effects), 1)
                else:
                    final = await parent.run(pending, durable=journal, approve=True)
                    self.assertEqual(final.final_output, "Done")
                    self.assertEqual(len(self.requests) - before, 4)

        asyncio.run(run())

    def test_deep_specialists_share_budget_and_recover_cached_descendants(self):
        async def run():
            for limit in (5, None):
                with self.subTest(limit=limit):
                    generated = []

                    async def generate(request, *, provider):
                        self.assertEqual(provider, self.provider)
                        side = request["settings"]["instructions"]
                        generated.append(side)
                        reply = {"turn_id": side + "-turn", "events": []}
                        if request["input"]["kind"] == "start":
                            return {
                                **reply,
                                "history": {"thread_id": side, "items": []},
                                "calls": [
                                    {
                                        "name": "save" if side == "leaf" else "specialist",
                                        "call_id": side + "-call",
                                        "arguments": {"amount": 7}
                                        if side == "leaf"
                                        else {"input": "Save"},
                                    }
                                ],
                            }
                        return {
                            **reply,
                            "state": {"thread_id": side, "version": 1, "items": []},
                            "thread_usage": None,
                            "model_context_window": 8192,
                            "final_output": side + " done",
                        }

                    leaf = self.agent()
                    leaf.instructions = "leaf"
                    middle = Agent(
                        model="offline",
                        instructions="middle",
                        tools=[
                            leaf.as_tool("specialist", "Save"),
                        ],
                    )
                    root = Agent(
                        model="offline",
                        instructions="root",
                        tools=[
                            middle.as_tool("specialist", "Delegate"),
                        ],
                    )
                    before = len(self.effects)
                    first, second = self.journal(max_steps=limit), self.journal(max_steps=limit)
                    operation = "deep-" + str(limit)
                    with patch.object(durable, "run_model_step", generate):
                        pending = await root.run("Save", durable=first, operation_id=operation)
                        self.assertEqual(pending.call.call_id, "leaf-call")
                        self.assertEqual(pending.step, 3)
                        if limit is None:
                            final = await root.run(pending, durable=second, approve=True)
                            self.assertEqual(final.final_output, "root done")
                            self.assertEqual(
                                await root.run(durable=first, operation_id=operation), final
                            )
                            self.assertEqual(len(generated), 6)
                        else:
                            for index in range(2):
                                with self.assertRaises(RunError) as error:
                                    if index == 0:
                                        await root.run(pending, durable=second, approve=True)
                                    else:
                                        await root.run(durable=first, operation_id=operation)
                                self.assertEqual(error.exception.code, "step_limit_exceeded")
                                self.assertEqual(len(generated), 5)
                        self.assertEqual(len(self.effects), before + 1)
                        self.assertEqual(self.effects[-1][0], pending.call)

        asyncio.run(run())

    def test_nested_dispatch_rechecks_authority_after_final_ancestor_review(self):
        async def run(change):
            self.effects.clear()
            entered, release = asyncio.Event(), asyncio.Event()
            reviews = []
            middle_revision = 1
            adjustment = 0
            child = self.agent()
            child.instructions = "child"

            def rewrite(arguments):
                return {**arguments, "amount": arguments["amount"] + adjustment}

            async def leaf_review(_request):
                reviews.append("leaf")
                return True

            async def middle_review(_request):
                if reviews:
                    reviews.append("middle")
                return middle_revision == 1

            async def root_review(_request):
                if reviews:
                    entered.set()
                    await release.wait()
                return True

            async def revoked(_request):
                return False

            def binding(request):
                if request.details["tool"] == "specialist":
                    return f"account:record-v1:policy-{middle_revision}"
                return "account:record-v1:policy-1"

            child.tools[0] = replace(child.tools[0], input_transform=rewrite)
            child.approval_handler = leaf_review
            parent = Agent(
                model="offline",
                instructions="parent",
                tools=[child.as_tool("specialist", "Save", needs_approval=True)],
                approval_handler=middle_review,
            )
            root = Agent(
                model="offline",
                instructions="root",
                tools=[parent.as_tool("delegate", "Delegate", needs_approval=True)],
                approval_handler=root_review,
            )
            host = self.journal(action_binding=binding if change == "policy" else None)
            before = len(self.requests)
            pending = await root.run("Save", durable=host, operation_id=change)
            for _ in range(2):
                pending = await root.run(pending, durable=host, approve=True)
            self.assertEqual(pending.call.tool_name, "save")
            work = asyncio.create_task(root.run(pending, durable=host, approve=True))
            try:
                await entered.wait()
                self.assertEqual(reviews, ["leaf", "middle"])
                if change == "policy":
                    middle_revision += 1
                elif change == "reviewer":
                    child.approval_handler = revoked
                else:
                    adjustment += 1
                release.set()
                with self.assertRaises(RunError) as error:
                    await work
                self.assertEqual(error.exception.code, "operation_conflict")
            finally:
                release.set()
                if not work.done():
                    work.cancel()
                    await asyncio.gather(work, return_exceptions=True)
            self.assertEqual(self.effects, [])
            self.assertEqual(len(self.requests) - before, 3)
            if change == "policy":
                with self.assertRaises(RunError) as error:
                    await root.run(durable=host, operation_id=change)
                self.assertEqual(error.exception.code, "operation_conflict")
            else:
                unknown = await root.run(durable=host, operation_id=change)
                self.assertEqual(unknown.reason, "outcome_unknown")
                self.assertEqual(unknown.call, pending.call)
                with self.assertRaises(RunError):
                    await root.run(unknown, durable=host, approve=True)
            self.assertEqual(self.effects, [])
            self.assertEqual(len(self.requests) - before, 3)

        for change in ("reviewer", "policy", "rewrite"):
            with self.subTest(change=change):
                asyncio.run(asyncio.wait_for(run(change), 10))

    def test_stale_parent_version_is_rejected_after_child_approval_pause(self):
        async def run():
            parent_reviews = []
            now = 100_000_000_000

            async def review(request):
                nonlocal now
                parent_reviews.append(request.call_id)
                if len(parent_reviews) == 1:
                    # Expire the first grant while its reviewer is running.
                    now += 10_000_000_000
                return True

            child = self.agent()
            child.instructions = "child"
            parent = Agent(
                model="offline",
                instructions="parent",
                tools=[child.as_tool("specialist", "Save", needs_approval=True)],
                approval_handler=review,
            )
            journal = self.journal(approval_ttl_seconds=10)
            with patch.object(durable, "time_ns", side_effect=lambda: now):
                delegation = await parent.run("Save", durable=journal, operation_id="op")
                renewed = await parent.run(delegation, durable=journal, approve=True)
                self.assertEqual(renewed.call, delegation.call)
                self.assertEqual(renewed.version, delegation.version + 1)
                pending = await parent.run(renewed, durable=journal, approve=True)
                self.assertEqual(pending.call.call_id, "child-call")
                reviewed = list(parent_reviews)
                for stale, decision in (
                    (delegation, True),
                    (delegation, False),
                    (replace(pending, version=pending.version + 1), True),
                ):
                    with self.assertRaises(RunError) as error:
                        await parent.run(stale, durable=journal, approve=decision)
                    self.assertEqual(error.exception.code, "operation_conflict")
                    self.assertEqual(parent_reviews, reviewed)
                    self.assertFalse(self.reviews or self.effects)
                    self.assertEqual(len(self.requests), 2)
                final = await parent.run(pending, durable=journal, approve=True)
                self.assertEqual(final.final_output, "Done")
                self.assertEqual(len(self.effects), 1)
                self.assertEqual(self.effects[0][0], pending.call)
                self.assertEqual(await parent.run(durable=journal, operation_id="op"), final)
                self.assertEqual(len(self.effects), 1)
                self.assertEqual(len(self.requests), 4)

        asyncio.run(run())

    def test_ordinary_agent_run_keeps_the_model_step_route(self):
        async def generate(request):
            self.assertEqual(request["input"]["text"], "Ordinary")
            return {
                "turn_id": "ordinary",
                "events": [],
                "state": {"thread_id": "ordinary", "version": 1, "items": []},
                "thread_usage": None,
                "model_context_window": None,
                "final_output": "Ordinary result",
            }

        async def run():
            with use_model_steps(generate):
                result = await Agent(model="offline").run("Ordinary")
                self.assertIsInstance(result, RunResult)
                self.assertEqual(result.final_output, "Ordinary result")
                with self.assertRaises(RunError) as error:
                    await self.agent().run("Save", durable=self.journal(), operation_id="nested")
                self.assertEqual(error.exception.code, "unsupported_step")

        asyncio.run(run())
