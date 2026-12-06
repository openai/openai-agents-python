import asyncio

import pytest

from openai_agents import classic
from openai_agents.classic.testing import ScriptedModel, assistant_message


def test_voice_uses_classic_streaming_and_tracing():
    pytest.importorskip("numpy")
    from openai_agents.classic.voice import SingleAgentVoiceWorkflow

    model = ScriptedModel([[assistant_message("Hello.")]])
    workflow = SingleAgentVoiceWorkflow(classic.Agent(name="Speaker", model=model))

    async def speak():
        with classic.trace("Voice test", disabled=True):
            return [chunk async for chunk in workflow.run("Hi")]

    assert "".join(asyncio.run(speak())) == "Hello."
    model.assert_complete()


@pytest.fixture(autouse=True)
def _require_voice_optional_dependencies():
    pytest.importorskip("numpy")


def test_classic_voice_loads_without_alpha_runtime(monkeypatch):
    import runpy
    import sys
    from typing import get_type_hints

    from openai_agents.classic.voice import workflow

    assert get_type_hints(workflow.SingleAgentVoiceWorkflow.__init__)["agent"]
    # The historical wheel ships the Classic package without the alpha modules.
    for name in tuple(sys.modules):
        if name.startswith("openai_agents.codex"):
            monkeypatch.delitem(sys.modules, name)
    monkeypatch.setitem(sys.modules, "openai_agents", None)
    standalone = runpy.run_path(workflow.__file__, run_name=workflow.__name__)
    workflow_type = standalone["SingleAgentVoiceWorkflow"]
    assert get_type_hints(workflow_type.__init__)["agent"]
    workflow_type(classic.Agent(name="Speaker"))


@pytest.mark.parametrize("streamed", [False, True])
def test_alpha_voice_pipeline_checks_before_synthesis_and_retains_accepted_turns(
    mock_model, streamed
):
    import json

    import numpy as np

    from openai_agents import Agent
    from openai_agents.classic.voice import (
        AudioInput,
        SingleAgentVoiceWorkflow,
        StreamedAudioInput,
        TTSModelSettings,
        VoiceModelProvider,
        VoicePipeline,
        VoicePipelineConfig,
        get_sentence_based_splitter,
    )
    from openai_agents.classic.voice.testing import ScriptedSTTModel, ScriptedTTSModel
    from openai_agents.codex import ModelProvider

    async def run():
        accepted = "A sufficiently long first sentence. A final sentence."
        turns = 2 if streamed else 1
        for _ in range(turns):
            mock_model.reply(accepted)
        stt = ScriptedSTTModel("Recorded question", sessions=[["First question", "Follow up"]])
        tts = ScriptedTTSModel([[b"\x01", b"\0\x02\0"], [b"\x03\0"]] * turns)
        checked = []
        selected = []

        class Provider(VoiceModelProvider):
            def get_stt_model(self, model_name):
                selected.append(model_name)
                return stt

            def get_tts_model(self, model_name):
                selected.append(model_name)
                return tts

        async def check(text):
            assert len(tts.calls) == len(checked) * 2
            checked.append(text)
            return True

        provider = ModelProvider(
            base_url=__import__("os").environ["OPENAI_BASE_URL"], api_key="mock-api-key"
        )
        workflow = SingleAgentVoiceWorkflow(
            Agent(model="offline"), check=check, environment=None, provider=provider
        )
        pipeline = VoicePipeline(
            workflow=workflow,
            stt_model="custom-stt",
            tts_model="custom-tts",
            config=VoicePipelineConfig(
                model_provider=Provider(),
                tracing_disabled=True,
                tts_settings=TTSModelSettings(
                    buffer_size=1, dtype=np.int16, text_splitter=get_sentence_based_splitter(1)
                ),
            ),
        )
        audio = (
            StreamedAudioInput() if streamed else AudioInput(buffer=np.zeros(16, dtype=np.int16))
        )
        if streamed:
            await audio.add_audio(np.zeros(16, dtype=np.int16))
            await audio.add_audio(None)
        result = await pipeline.run(audio)
        events = [event async for event in result.stream()]
        assert checked == [accepted] * turns
        assert [call.text for call in tts.calls] == [
            "A sufficiently long first sentence.",
            "A final sentence.",
        ] * turns
        assert (
            np.concatenate(
                [event.data for event in events if event.type == "voice_stream_event_audio"]
            ).tolist()
            == [1, 2, 3] * turns
        )
        lifecycle = [
            event.event for event in events if event.type == "voice_stream_event_lifecycle"
        ]
        assert lifecycle == ["turn_started", "turn_ended"] * turns + ["session_ended"]
        assert selected == ["custom-tts", "custom-stt"]
        assert result.total_output_text == accepted * turns
        assert result.text_generation_task.done()
        assert workflow._state is not None
        if streamed:
            assert stt.created_sessions[0].closed
            assert accepted in json.dumps(mock_model.requests[1]["input"])
            assert "Follow up" in json.dumps(mock_model.requests[1]["input"])
        else:
            assert stt.calls[0].input.buffer.tolist() == [0] * 16
        tts.assert_complete()

    asyncio.run(asyncio.wait_for(run(), 15))


@pytest.mark.parametrize("decision", ["reject", "error", "truthy"])
def test_alpha_voice_never_synthesizes_rejected_drafts(mock_model, decision):
    import numpy as np

    from openai_agents import Agent
    from openai_agents.classic.voice import AudioInput, SingleAgentVoiceWorkflow, VoicePipeline
    from openai_agents.classic.voice.testing import ScriptedSTTModel, ScriptedTTSModel
    from openai_agents.codex.extensions.output import OutputRejected

    async def run():
        mock_model.reply("PRIVATE rejected speech draft.")
        tts = ScriptedTTSModel()

        async def check(text):
            assert text == "PRIVATE rejected speech draft."
            if decision == "error":
                raise RuntimeError(text)
            return 1 if decision == "truthy" else False

        workflow = SingleAgentVoiceWorkflow(Agent(model="offline"), check=check, environment=None)
        result = await VoicePipeline(
            workflow=workflow,
            stt_model=ScriptedSTTModel("Question"),
            tts_model=tts,
            config={"tracing_disabled": True},
        ).run(AudioInput(buffer=np.zeros(8, dtype=np.int16)))
        with pytest.raises(OutputRejected) as caught:
            _ = [event async for event in result.stream()]
        assert "PRIVATE" not in str(caught.value)
        assert caught.value.__cause__ is None
        assert caught.value.__context__ is None
        assert not tts.calls
        assert result.total_output_text == ""
        assert result._text_buffer == result._turn_text_buffer == ""
        assert workflow._state is None
        assert workflow._input_history == []
        assert result.text_generation_task.done()

    asyncio.run(asyncio.wait_for(run(), 15))


@pytest.mark.parametrize(
    ("phase", "owner"),
    [("check", "consumer"), ("check_late", "consumer"), ("tts", "consumer"), ("tts", "producer")],
)
@pytest.mark.parametrize("streamed", [False, True])
def test_alpha_voice_interruption_closes_streams_and_discards_pending_text(
    mock_model, phase, streamed, owner
):
    import numpy as np

    from openai_agents import Agent
    from openai_agents.classic.voice import (
        AudioInput,
        SingleAgentVoiceWorkflow,
        StreamedAudioInput,
        TTSModel,
        TTSModelSettings,
        VoicePipeline,
    )
    from openai_agents.classic.voice.testing import ScriptedSTTModel

    async def run():
        mock_model.reply("PRIVATE draft awaiting acceptance.")
        entered, released, closed = asyncio.Event(), asyncio.Event(), asyncio.Event()
        audio_received = asyncio.Event()
        checked = []
        spoken = []

        async def check(text):
            checked.append(text)
            if phase.startswith("check"):
                entered.set()
                try:
                    await released.wait()
                except asyncio.CancelledError:
                    if phase != "check_late":
                        raise
            return True

        class Speech(TTSModel):
            @property
            def model_name(self):
                return "synthetic-speech"

            async def run(self, text, _settings):
                spoken.append(text)
                try:
                    yield b"\x01\0"
                    entered.set()
                    if phase != "check_late":
                        await released.wait()
                finally:
                    closed.set()

        workflow = SingleAgentVoiceWorkflow(Agent(model="offline"), check=check, environment=None)
        stt = ScriptedSTTModel("Question", sessions=[["Question"]])
        result = await VoicePipeline(
            workflow=workflow,
            stt_model=stt,
            tts_model=Speech(),
            config={"tracing_disabled": True, "tts_settings": TTSModelSettings(buffer_size=1)},
        ).run(StreamedAudioInput() if streamed else AudioInput(buffer=np.zeros(8, dtype=np.int16)))
        events = []

        async def consume():
            async for event in result.stream():
                events.append(event)
                if event.type == "voice_stream_event_audio":
                    audio_received.set()

        consumer = asyncio.create_task(consume())
        await entered.wait()
        if phase == "tts":
            await audio_received.wait()
        if owner == "producer":
            result.text_generation_task.cancel()
        else:
            consumer.cancel()
        with pytest.raises(asyncio.CancelledError):
            await consumer
        assert result.text_generation_task.done()
        if owner == "producer":
            assert any(
                event.type == "voice_stream_event_lifecycle" and event.event == "session_ended"
                for event in events
            )
        assert all(task.done() for task in result._tasks)
        if phase.startswith("check"):
            assert not spoken
            assert not any(event.type == "voice_stream_event_audio" for event in events)
            assert workflow._state is None
            assert result.total_output_text == ""
        else:
            assert len(checked) == len(spoken) == 1
            assert closed.is_set()
            assert any(event.type == "voice_stream_event_audio" for event in events)
        if streamed:
            assert stt.created_sessions[0].closed

    asyncio.run(asyncio.wait_for(run(), 15))


def test_alpha_voice_requires_explicit_check_and_preserves_classic_context():
    from openai_agents import Agent
    from openai_agents.classic.voice import SingleAgentVoiceWorkflow

    with pytest.raises(ValueError, match="output check"):
        SingleAgentVoiceWorkflow(Agent(model="offline"))
    with pytest.raises(ValueError, match="context"):
        SingleAgentVoiceWorkflow(Agent(model="offline"), check=asyncio.sleep, context={})


def test_alpha_voice_rejection_keeps_only_previously_accepted_history(mock_model):
    import json

    from openai_agents import Agent
    from openai_agents.classic.voice import SingleAgentVoiceWorkflow
    from openai_agents.codex.extensions.output import OutputRejected

    async def run():
        for text in ("Accepted prior answer.", "PRIVATE rejected draft.", "Accepted follow up."):
            mock_model.reply(text)

        async def check(text):
            return "PRIVATE" not in text

        workflow = SingleAgentVoiceWorkflow(Agent(model="offline"), check=check, environment=None)
        assert [text async for text in workflow.run("First question")] == ["Accepted prior answer."]
        prior = workflow._state
        with pytest.raises(OutputRejected):
            _ = [text async for text in workflow.run("Rejected question")]
        assert workflow._state is prior
        assert [text async for text in workflow.run("Follow up")] == ["Accepted follow up."]
        history = json.dumps(mock_model.requests[-1]["input"])
        assert "Accepted prior answer." in history
        assert "PRIVATE rejected draft" not in history
        assert "Rejected question" not in history

    asyncio.run(asyncio.wait_for(run(), 15))


def test_alpha_voice_preserves_speech_trace_timing_and_privacy(mock_model):
    import numpy as np

    from openai_agents import Agent
    from openai_agents.classic.tracing import (
        TracingProcessor,
        get_trace_provider,
        set_trace_provider,
    )
    from openai_agents.classic.tracing.provider import DefaultTraceProvider
    from openai_agents.classic.voice import AudioInput, SingleAgentVoiceWorkflow, VoicePipeline
    from openai_agents.classic.voice.testing import ScriptedSTTModel, ScriptedTTSModel

    class Recorder(TracingProcessor):
        def __init__(self):
            self.spans = []
            self.events = []

        def on_trace_start(self, _trace):
            self.events.append("trace_start")

        def on_trace_end(self, _trace):
            self.events.append("trace_end")

        def on_span_start(self, _span):
            self.events.append("span_start")

        def on_span_end(self, span):
            self.spans.append(span)
            self.events.append("span_end")

        def shutdown(self):
            pass

        def force_flush(self):
            pass

    recorder = Recorder()

    async def run():
        mock_model.reply("Checked speech.")

        async def check(_text):
            return True

        result = await VoicePipeline(
            workflow=SingleAgentVoiceWorkflow(
                Agent(model="offline"), check=check, environment=None
            ),
            stt_model=ScriptedSTTModel("Private question"),
            tts_model=ScriptedTTSModel([[b"\x01\0"]]),
            config={
                "trace_include_sensitive_data": False,
                "trace_include_sensitive_audio_data": False,
            },
        ).run(AudioInput(buffer=np.zeros(8, dtype=np.int16)))
        _ = [event async for event in result.stream()]
        spans = recorder.spans
        speech = [span for span in spans if span.span_data.type == "speech"]
        assert len(speech) == 1
        assert speech[0].span_data.first_content_at is not None
        assert speech[0].ended_at is not None
        assert speech[0].span_data.input == speech[0].span_data.output == ""
        assert "Checked speech" not in repr([span.export() for span in spans])
        assert recorder.events[-1] == "trace_end"

    previous = get_trace_provider()
    provider = DefaultTraceProvider()
    provider.set_processors([recorder])
    set_trace_provider(provider)
    try:
        asyncio.run(asyncio.wait_for(run(), 15))
    finally:
        set_trace_provider(previous)
        provider.shutdown()


def _scripted_alpha_voice_agent():
    from openai_agents import Agent
    from openai_agents.codex.items import MessageItem
    from openai_agents.codex.result import ConversationState, RunResult
    from openai_agents.codex.stream import TurnStream
    from openai_agents.codex.usage import Usage

    class ScriptedAgent(Agent):
        """Isolate workflow ownership with public streams, without a model server."""

        def __init__(self):
            super().__init__(model="offline")
            self.calls = []
            self.results = {}

        def stream(self, transcription, *, state=None, **_options):
            self.calls.append((transcription, state))
            text = f"{transcription} answer."
            result = RunResult(
                turn_id=transcription,
                final_output=text,
                new_items=[MessageItem(id=None, raw={}, role="assistant", text=text)],
                usage=Usage(responses=[]),
                state=ConversationState(thread_id=transcription, version=1, items=[]),
            )
            self.results[transcription] = result

            async def events():
                yield result

            return TurnStream(events())

    return ScriptedAgent()


@pytest.mark.parametrize("pipeline", [False, True], ids=["workflow-state", "pipeline-speech"])
def test_alpha_voice_older_approval_cannot_replace_completed_newer_turn(pipeline):
    from openai_agents.classic.voice import SingleAgentVoiceWorkflow

    async def run():
        agent = _scripted_alpha_voice_agent()
        checking, release = asyncio.Event(), asyncio.Event()

        async def check(text):
            if text == "Older answer.":
                checking.set()
                await release.wait()
            return True

        workflow = SingleAgentVoiceWorkflow(agent, check=check, environment=None)
        if pipeline:
            import numpy as np

            from openai_agents.classic.voice import AudioInput, VoicePipeline
            from openai_agents.classic.voice.testing import ScriptedSTTModel, ScriptedTTSModel

            speech = ScriptedTTSModel([[b"\x01\0"]] * 3)

        async def speak(transcription):
            if not pipeline:
                return [chunk async for chunk in workflow.run(transcription)]
            result = await VoicePipeline(
                workflow=workflow,
                stt_model=ScriptedSTTModel(transcription),
                tts_model=speech,
                config={"tracing_disabled": True},
            ).run(AudioInput(buffer=np.zeros(8, dtype=np.int16)))
            _ = [event async for event in result.stream()]
            return [result.total_output_text] if result.total_output_text else []

        older = asyncio.create_task(speak("Older"))
        try:
            await checking.wait()
            assert await speak("Newer") == ["Newer answer."]
            # The newer turn has fully finished before the older approval resumes.
            release.set()
            old_output = await older
            assert await speak("Follow up") == ["Follow up answer."]
            if pipeline:
                assert [call.text for call in speech.calls] == [
                    "Newer answer.",
                    "Follow up answer.",
                ]
            assert agent.calls[-1][1] is agent.results["Newer"].state
            assert old_output == []
        finally:
            release.set()
            if not older.done():
                older.cancel()
            await asyncio.gather(older, return_exceptions=True)

    asyncio.run(asyncio.wait_for(run(), 10))


def test_alpha_voice_current_turns_preserve_sequential_history():
    from openai_agents.classic.voice import SingleAgentVoiceWorkflow

    async def run():
        agent = _scripted_alpha_voice_agent()
        checked = []

        async def check(text):
            checked.append(text)
            return True

        workflow = SingleAgentVoiceWorkflow(agent, check=check, environment=None)
        assert [chunk async for chunk in workflow.run("First")] == ["First answer."]
        assert [chunk async for chunk in workflow.run("Second")] == ["Second answer."]
        assert checked == ["First answer.", "Second answer."]
        assert agent.calls == [("First", None), ("Second", agent.results["First"].state)]

    asyncio.run(asyncio.wait_for(run(), 10))
