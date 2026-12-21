"""Run with python -I against installed wheels. No requests or remote exporters."""

import asyncio
import unittest
from typing import Any
from unittest.mock import Mock

import httpx2
from harbor_redact import protect
from openai import AsyncOpenAI
from openai.types import responses as resp
from openai.types.responses import (
    ResponseOutputMessage,
    ResponseOutputRefusal,
    ResponseOutputText,
    ResponseTextDeltaEvent,
)

from agents import (
    Agent,
    GuardrailFunctionOutput,
    InputGuardrailTripwireTriggered,
    ModelBehaviorError,
    ModelSettings,
    ModelTimeoutError,
    ModelTracing,
    OpenAIResponsesModel,
    RunConfig,
    Runner,
    SQLiteSession,
    Usage,
)
from agents.decorators import input_guardrail
from agents.plugins import read_response_usage, set_response_usage
from agents.testing import ModelStep, ScriptedModel, assistant_message, function_call
from agents.tracing import TracingProcessor, set_trace_provider
from agents.tracing.provider import DefaultTraceProvider

SECRET = "violet-42"


class ProtectedReplies(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.trace = Mock(spec=TracingProcessor)
        provider = DefaultTraceProvider()
        provider.register_processor(self.trace)
        set_trace_provider(provider)

    async def test_completed_reply_is_the_only_source_for_all_recipients(self):
        for refusal in (False, True):
            with self.subTest(refusal=refusal):
                parts = [
                    ResponseOutputRefusal(type="refusal", refusal=s)
                    if refusal
                    else ResponseOutputText(type="output_text", text=s, annotations=[])
                    for s in ("Code: viol", "et-", "42. teal.")
                ]
                # ScriptedModel emits a delta per part, snapshots and a completed response.
                message = ResponseOutputMessage(
                    id="msg", type="message", role="assistant", status="completed", content=parts
                )
                step = ModelStep(output=[message], response_id=SECRET)
                model = ScriptedModel([step, step, step], emit_traces=True)
                agent = Agent(name="Test", model=model)
                config = RunConfig(
                    plugins=[protect(SECRET, "teal")], trace_include_sensitive_data=False
                )
                options: dict[str, Any] = {
                    "run_config": config,
                    "error_handlers": {"model_refusal": lambda info: info.error.refusal},
                }
                session = SQLiteSession("test")
                try:
                    result = Runner.run_streamed(agent, "go", session=session, **options)
                    events = [event async for event in result.stream_events()]
                    history = await session.get_items()
                finally:
                    session.close()
                raw = [e.data for e in events if e.type == "raw_response_event"]
                kind = "refusal" if refusal else "output_text"
                self.assertEqual(
                    [e.type for e in raw], [f"response.{kind}.delta", "response.completed"]
                )
                self.assertEqual(raw[0].model_dump()["delta"], "Code: █. █.")
                self.assertEqual(result.final_output, "Code: █. █.")
                self.assertIn(result.final_output, str(history))
                self.assertNotIn(
                    SECRET, str((events, history, result.raw_responses, result.to_input_list()))
                )
                self.assertNotIn("viol", str([e.model_dump() for e in raw]))
                client = Runner.run_streamed(agent, "go", **options)
                chunks = [s async for s in client.stream_text()]
                self.assertEqual(chunks, ["Code: █. █."])
                plain = await Runner.run(agent, "go", **options)
                self.assertEqual(plain.final_output, result.final_output)
                self.assertNotIn(SECRET, str(plain.raw_responses))
                self.assertIs(agent.model, model)
                self.assertEqual([c.tracing for c in model.calls], [ModelTracing.DISABLED] * 3)
                spans = [call.args[0].export() for call in self.trace.on_span_end.call_args_list]
                self.assertTrue(spans)
                self.assertNotIn(SECRET, str(spans))
                print(
                    kind,
                    {
                        "client": chunks,
                        "app": result.final_output,
                        "store": history[-1]["content"],
                        "events": [e.type for e in raw],
                        "spans_checked": len(spans),
                        "trace_contains_secret": False,
                    },
                )

    async def test_veto_does_not_keep_provider_frames(self):
        ready = asyncio.Event()
        closed = asyncio.Event()

        @input_guardrail(run_in_parallel=True)
        async def veto(ctx, agent, data):
            await ready.wait()
            return GuardrailFunctionOutput(output_info=None, tripwire_triggered=True)

        async def stream(_call):
            try:
                yield ResponseTextDeltaEvent(
                    type="response.output_text.delta",
                    item_id="msg",
                    output_index=0,
                    content_index=0,
                    sequence_number=0,
                    delta=SECRET,
                    logprobs=[],
                )
                ready.set()
                await asyncio.Event().wait()
            finally:
                closed.set()

        model = ScriptedModel([ModelStep.stream(stream)])
        config = RunConfig(
            plugins=[protect(SECRET)], trace_include_sensitive_data=False, input_guardrails=[veto]
        )
        result = Runner.run_streamed(Agent(name="Test", model=model), "go", run_config=config)
        try:
            async for _ in result.stream_text():
                self.fail("No text on rejected input")
        except InputGuardrailTripwireTriggered as trip:
            # from None can hide retained exception contexts. Inspect the live chain.
            pending = [trip]
            seen = set()
            while pending:
                error = pending.pop()
                if id(error) in seen:
                    continue
                seen.add(id(error))
                pending.extend(e for e in (error.__context__, error.__cause__) if e is not None)
                tb = error.__traceback__
                while tb:
                    frame = tb.tb_frame
                    self.assertNotIn(frame.f_code, (stream.__code__,))
                    for value in frame.f_locals.values():
                        if isinstance(value, ResponseTextDeltaEvent):
                            self.assertNotIn(SECRET, value.delta)
                    tb = tb.tb_next
        else:
            self.fail("The original guardrail decision must survive")
        self.assertTrue(closed.is_set())

    async def test_aggregate_adapter_usage(self):
        usage = Usage()
        for tokens in (5, 11):
            report = Usage(requests=1, input_tokens=tokens, total_tokens=tokens)
            report.input_tokens_details.cached_tokens = tokens - 1
            report.input_tokens_details = report.input_tokens_details.model_copy(
                update={"metadata": SECRET}
            )
            usage.add(report)
        step = ModelStep(output=[assistant_message("ok")], usage=usage)
        agent = Agent(
            name="Test",
            model=ScriptedModel([step, step, ModelBehaviorError(SECRET, terminal_usage=usage)]),
        )
        config = RunConfig(plugins=[protect(SECRET)], trace_include_sensitive_data=False)

        def check(report):
            self.assertEqual((report.requests, report.total_tokens), (2, 16))
            entries = report.request_usage_entries
            self.assertEqual([e.total_tokens for e in entries], [5, 11])
            self.assertEqual([e.input_tokens_details.cached_tokens for e in entries], [4, 10])
            self.assertNotIn(SECRET, str(report))

        plain = await Runner.run(agent, "go", run_config=config)
        check(plain.context_wrapper.usage)
        result = Runner.run_streamed(agent, "go", run_config=config)
        self.assertEqual([s async for s in result.stream_text()], ["ok"])
        check(result.context_wrapper.usage)
        with self.assertRaises(ModelBehaviorError) as failure:
            await Runner.run(agent, "go", run_config=config)
        check(failure.exception.terminal_usage)

        # Some adapters know the number of physical requests but not the token cost.
        terminal = resp.Response(
            id="msg",
            model="synthetic",
            created_at=0,
            object="response",
            status="completed",
            output=[assistant_message("ok")],
            tools=[],
            parallel_tool_calls=False,
            tool_choice="none",
        )
        set_response_usage(terminal, Usage(requests=3), reported=False)
        event = resp.ResponseCompletedEvent(
            type="response.completed", response=terminal, sequence_number=0
        )
        model = ScriptedModel([ModelStep.stream([event])])
        result = Runner.run_streamed(Agent(name="Test", model=model), "go", run_config=config)
        raw = [e.data async for e in result.stream_events() if e.type == "raw_response_event"]
        self.assertIsNone(raw[-1].response.usage)
        self.assertEqual(result.context_wrapper.usage.requests, 3)

    async def test_snapshot_and_single_attempt_accounting(self):
        usage = Usage(requests=1, input_tokens=4, output_tokens=2, total_tokens=6)
        response = resp.Response(
            id="msg",
            model="synthetic",
            created_at=0,
            object="response",
            status="completed",
            output=[assistant_message("ok")],
            tools=[],
            parallel_tool_calls=False,
            tool_choice="none",
        )
        set_response_usage(response, usage)
        usage.input_tokens_details.cached_tokens = 2
        self.assertEqual(response.usage.input_tokens_details.cached_tokens, 0)
        # Plain Responses payloads have no SDK-specific snapshot.
        ordinary = resp.Response.model_validate(response.model_dump())
        read_response_usage(ordinary).output_tokens_details.reasoning_tokens = 1
        self.assertEqual(ordinary.usage.output_tokens_details.reasoning_tokens, 0)

    async def test_late_failure_updates_one_attempt(self):
        usage = Usage(requests=1, input_tokens=4, output_tokens=2, total_tokens=6)
        response = resp.Response(
            id="msg",
            model="synthetic",
            created_at=0,
            object="response",
            status="completed",
            output=[assistant_message("ok")],
            tools=[],
            parallel_tool_calls=False,
            tool_choice="none",
        )
        set_response_usage(response, usage)
        event = resp.ResponseCompletedEvent(
            type="response.completed",
            response=response,
            sequence_number=0,
        )
        config = RunConfig(plugins=[protect(SECRET)], trace_include_sensitive_data=False)

        async def check(later):
            async def stream(_call):
                yield event
                raise ModelBehaviorError(SECRET, terminal_usage=later)

            model = ScriptedModel([ModelStep.stream(stream)])
            result = Runner.run_streamed(Agent(name="Test", model=model), "go", run_config=config)
            with self.assertRaises(ModelBehaviorError):
                async for _ in result.stream_text():
                    self.fail("Never publish a failed reply")
            actual = result.context_wrapper.usage
            self.assertEqual(actual.requests, 1)
            self.assertEqual(len(actual.request_usage_entries), 1)
            self.assertEqual(actual.total_tokens, (later or usage).total_tokens)

        await check(None)
        await check(Usage(requests=1, input_tokens=4, output_tokens=3, total_tokens=7))

    async def test_reports_survive_cancellation_during_provider_cleanup(self):
        async def run(failed, timed):
            waiting = asyncio.Event()
            closed = asyncio.Event()
            usage = Usage(requests=1, input_tokens=4, output_tokens=2, total_tokens=6)
            reply = resp.Response(
                id="msg",
                model="synthetic",
                created_at=0,
                object="response",
                status="completed",
                output=[assistant_message(SECRET)],
                tools=[],
                parallel_tool_calls=False,
                tool_choice="none",
            )
            set_response_usage(reply, usage)

            class Source:
                sent = False

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    if failed:
                        raise ModelBehaviorError(SECRET, terminal_usage=usage)
                    if self.sent:
                        waiting.set()
                        await asyncio.Event().wait()
                    self.sent = True
                    return resp.ResponseCompletedEvent(
                        type="response.completed", response=reply, sequence_number=0
                    )

                async def aclose(self):
                    try:
                        if failed:
                            waiting.set()
                            await asyncio.Event().wait()
                    finally:
                        closed.set()

            class Provider(ScriptedModel):
                def stream_response(self, *args, **kwargs):
                    return Source()

            config = RunConfig(
                plugins=[protect(SECRET)],
                trace_include_sensitive_data=False,
                model_settings=ModelSettings(timeout=0.3 if timed else None),
            )
            result = Runner.run_streamed(
                Agent(name="Test", model=Provider()), "go", run_config=config
            )
            await asyncio.wait_for(waiting.wait(), 3)
            if timed:
                with self.assertRaises(ModelTimeoutError):
                    async for _ in result.stream_text():
                        self.fail("No text on timeout")
            else:
                result.cancel()
                self.assertEqual([s async for s in result.stream_text()], [])
            self.assertTrue(closed.is_set())
            actual = result.context_wrapper.usage
            self.assertEqual((actual.requests, actual.total_tokens), (1, 6))
            self.assertEqual(len(actual.request_usage_entries), 1)

        await run(False, False)
        await run(True, False)
        await run(False, True)

    async def test_late_terminal_counts_without_delivery(self):
        async def run(protected, timed, failure):
            started = asyncio.Event()
            closed = asyncio.Event()
            usage = Usage(requests=1, input_tokens=4, output_tokens=2, total_tokens=6)
            reply = resp.Response(
                id="msg",
                model="synthetic",
                created_at=0,
                object="response",
                status="completed",
                output=[assistant_message(SECRET)],
                tools=[],
                parallel_tool_calls=False,
                tool_choice="none",
            )
            set_response_usage(reply, usage)

            async def stream(_call):
                try:
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        if failure:
                            raise ModelBehaviorError(
                                "provider failed", terminal_usage=usage
                            ) from None
                        yield resp.ResponseCompletedEvent(
                            type="response.completed", response=reply, sequence_number=0
                        )
                        self.fail("No further pull after stop")
                finally:
                    closed.set()

            config = RunConfig(
                plugins=[protect(SECRET)] if protected else [],
                trace_include_sensitive_data=False,
                model_settings=ModelSettings(timeout=0.2 if timed else None),
            )
            model = ScriptedModel([ModelStep.stream(stream)])
            result = Runner.run_streamed(Agent(name="Test", model=model), "go", run_config=config)
            await asyncio.wait_for(started.wait(), 3)
            if timed:
                with self.assertRaises(ModelTimeoutError):
                    async for _ in result.stream_text():
                        self.fail("No text on timeout")
            else:
                result.cancel()
                if failure and not protected:
                    # The unwrapped adapter raises the provider's error directly.
                    with self.assertRaises(ModelBehaviorError):
                        async for _ in result.stream_text():
                            self.fail("No text on provider failure")
                else:
                    self.assertEqual([s async for s in result.stream_text()], [])
            self.assertTrue(closed.is_set())
            self.assertEqual(result.raw_responses, [])
            actual = result.context_wrapper.usage
            self.assertEqual((actual.requests, actual.total_tokens), (1, 6))
            self.assertEqual(len(actual.request_usage_entries), 1)

        for protected in (False, True):
            for timed in (False, True):
                for failure in (False, True):
                    with self.subTest(protected=protected, timed=timed, failure=failure):
                        await run(protected, timed, failure)

    async def test_invalid_counts_do_not_escape_the_error_boundary(self):
        def respond(request):
            return httpx2.Response(
                200,
                json={
                    "id": "test",
                    "model": "synthetic",
                    "created_at": 0,
                    "object": "response",
                    "status": "failed",
                    "error": {"code": "server_error", "message": "failed"},
                    "tools": [],
                    "tool_choice": "auto",
                    "parallel_tool_calls": False,
                    "output": [assistant_message(SECRET).model_dump()],
                    "usage": {
                        "input_tokens": 4,
                        "output_tokens": 2,
                        "total_tokens": 6,
                        "input_tokens_details": {"cached_tokens": 0, "cache_write_tokens": 0},
                        "output_tokens_details": {"reasoning_tokens": SECRET},
                    },
                },
            )

        async with AsyncOpenAI(
            api_key="synthetic",
            base_url="https://provider.invalid/v1",
            http_client=httpx2.AsyncClient(
                transport=httpx2.MockTransport(respond), trust_env=False
            ),
        ) as client:
            config = RunConfig(plugins=[protect(SECRET)], trace_include_sensitive_data=False)
            agent = Agent(name="Test", model=OpenAIResponsesModel("synthetic", client))
            with self.assertRaisesRegex(ModelBehaviorError, "Protected model failed") as failure:
                await Runner.run(agent, "go", run_config=config)
            self.assertIsNone(failure.exception.__context__)
            self.assertNotIn(SECRET, str(failure.exception))

    async def test_stop_inside_buffered_provider_pull(self):
        async def check(timeout):
            started = asyncio.Event()
            closed = asyncio.Event()
            extra_pulls = []

            async def stream(_call):
                try:
                    started.set()
                    try:
                        await asyncio.Event().wait()
                    except asyncio.CancelledError:
                        yield ResponseTextDeltaEvent(
                            type="response.output_text.delta",
                            item_id="msg",
                            output_index=0,
                            content_index=0,
                            sequence_number=0,
                            delta=SECRET,
                            logprobs=[],
                        )
                        extra_pulls.append("late")
                finally:
                    closed.set()

            model = ScriptedModel([ModelStep.stream(stream)])
            config = RunConfig(
                plugins=[protect(SECRET)],
                trace_include_sensitive_data=False,
                model_settings=ModelSettings(timeout=timeout),
            )
            result = Runner.run_streamed(Agent(name="Test", model=model), "go", run_config=config)
            await asyncio.wait_for(started.wait(), 3)
            result.cancel()
            await asyncio.wait_for(closed.wait(), 3)
            self.assertEqual([s async for s in result.stream_text()], [])
            self.assertEqual(extra_pulls, [])

        await check(None)
        await check(10)

    async def test_close_only_stream_and_failed_attempt_usage(self):
        usage = Usage(requests=1, input_tokens=3, output_tokens=4, total_tokens=7)
        usage.input_tokens_details.cached_tokens = 2
        usage.input_tokens_details.cache_write_tokens = 1
        usage.output_tokens_details.reasoning_tokens = 3
        usage.input_tokens_details = usage.input_tokens_details.model_copy(
            update={"metadata": SECRET}
        )

        def check_usage(actual):
            self.assertEqual(actual.requests, 1)
            self.assertEqual(actual.total_tokens, 7)
            self.assertEqual(actual.input_tokens_details.cached_tokens, 2)
            self.assertEqual(actual.input_tokens_details.cache_write_tokens, 1)
            self.assertEqual(actual.output_tokens_details.reasoning_tokens, 3)
            self.assertNotIn(SECRET, str(actual))

        config = RunConfig(plugins=[protect(SECRET)], trace_include_sensitive_data=False)

        async def check(success):
            response = resp.Response(
                id="msg",
                model="synthetic",
                created_at=0,
                object="response",
                status="completed" if success else "incomplete",
                output=[assistant_message("Code: " + SECRET)],
                tools=[],
                parallel_tool_calls=False,
                tool_choice="none",
                usage=resp.ResponseUsage.model_validate(usage, from_attributes=True),
            )
            event = (
                resp.ResponseCompletedEvent(
                    type="response.completed", response=response, sequence_number=0
                )
                if success
                else resp.ResponseIncompleteEvent(
                    type="response.incomplete", response=response, sequence_number=0
                )
            )
            closed = []

            class Source:
                def __init__(self):
                    self.events = [event]

                def __aiter__(self):
                    return self

                async def __anext__(self):
                    if not self.events:
                        raise StopAsyncIteration
                    return self.events.pop()

                def close(self):
                    closed.append("closed")

            class Provider(ScriptedModel):
                def stream_response(self, *args, **kwargs):
                    return Source()

            agent = Agent(name="Test", model=Provider())
            result = Runner.run_streamed(agent, "go", run_config=config)
            if success:
                self.assertEqual([s async for s in result.stream_text()], ["Code: █"])
            else:
                with self.assertRaises(ModelBehaviorError) as failure:
                    async for _ in result.stream_text():
                        self.fail("No private chunks on incomplete streams")
                self.assertNotIn(SECRET, str(failure.exception))
            self.assertEqual(closed, ["closed"])
            check_usage(result.context_wrapper.usage)
            self.assertNotIn(SECRET, str(result.raw_responses))

        await check(True)
        await check(False)
        model = ScriptedModel([ModelBehaviorError(SECRET, terminal_usage=usage)])
        with self.assertRaises(ModelBehaviorError) as failure:
            await Runner.run(Agent(name="Test", model=model), "go", run_config=config)
        self.assertNotIn(SECRET, str(failure.exception))
        check_usage(failure.exception.terminal_usage)

        model = ScriptedModel([ModelStep(output=[assistant_message("ok")], usage=usage)])
        plain = await Runner.run(Agent(name="Test", model=model), "go", run_config=config)
        check_usage(plain.context_wrapper.usage)
        self.assertNotIn(SECRET, str(plain.raw_responses))

        class FailedStream:
            fail_close = False

            def __aiter__(self):
                return self

            async def __anext__(self):
                raise ModelBehaviorError(SECRET, terminal_usage=usage)

            async def aclose(self):
                if self.fail_close:
                    raise RuntimeError(SECRET)

        class FailedProvider(ScriptedModel):
            def stream_response(self, *args, **kwargs):
                return FailedStream()

        for fail_close in (False, True):
            FailedStream.fail_close = fail_close
            agent = Agent(name="Test", model=FailedProvider())
            result = Runner.run_streamed(agent, "go", run_config=config)
            with self.assertRaises(ModelBehaviorError) as failure:
                async for _ in result.stream_text():
                    self.fail("No text after a provider error")
            self.assertNotIn(SECRET, str(failure.exception))
            check_usage(result.context_wrapper.usage)

    async def test_never_publish_partial_mixed_or_failed_turns(self):
        partial = ResponseTextDeltaEvent(
            type="response.output_text.delta",
            sequence_number=0,
            content_index=0,
            output_index=0,
            item_id="msg",
            logprobs=[],
            delta=SECRET,
        )
        for step in (
            ModelStep.stream([partial]),
            [assistant_message(SECRET), function_call("read", {}, call_id="read")],
            RuntimeError(SECRET),
        ):
            with self.subTest(step=type(step)):
                config = RunConfig(
                    model=ScriptedModel([step]),
                    plugins=[protect(SECRET)],
                    trace_include_sensitive_data=False,
                )
                result = Runner.run_streamed(Agent(name="Test"), "go", run_config=config)
                with self.assertRaises(ModelBehaviorError) as failure:
                    async for event in result.stream_events():
                        self.assertNotEqual(event.type, "raw_response_event")
                self.assertNotIn(SECRET, str(failure.exception))
                self.assertIsNone(failure.exception.__context__)


if __name__ == "__main__":
    unittest.main()
