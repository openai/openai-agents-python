from __future__ import annotations

import asyncio
import base64
from collections import deque
from collections.abc import AsyncIterator, Awaitable
from typing import Any

from ..exceptions import UserError
from ..logger import (
    log_model_action_error,
    log_model_and_tool_action_error,
    logger,
)
from ..tracing import Span, SpeechGroupSpanData, speech_group_span, speech_span
from ..tracing.spans import _report_span_exception
from ..tracing.util import time_iso
from ..util._error_tracing import get_trace_error
from .events import (
    VoiceStreamEvent,
    VoiceStreamEventAudio,
    VoiceStreamEventError,
    VoiceStreamEventLifecycle,
)
from .imports import np, npt
from .model import TTSModel, TTSModelSettings
from .pipeline_config import VoicePipelineConfig


def _audio_to_base64(audio_data: list[bytes]) -> str:
    joined_audio_data = b"".join(audio_data)
    return base64.b64encode(joined_audio_data).decode("utf-8")


class _SynthesisGate:
    """Limit new segments without blocking audio or terminal events from active calls."""

    def __init__(self, max_active: int, max_bytes: int | None) -> None:
        self._max_active = max_active
        self._max_bytes = max_bytes
        self._active = 0
        self._unread_bytes = 0
        self._changed = asyncio.Event()
        self.error: BaseException | None = None

    async def acquire(self) -> None:
        # Only the workflow producer reserves slots. Reserve before creating a task.
        while self.error is None:
            if self._active < self._max_active and (
                self._max_bytes is None or self._unread_bytes < self._max_bytes
            ):
                self._active += 1
                return
            self._changed.clear()
            await self._changed.wait()
        raise self.error

    def finished(self, task: asyncio.Task[Any]) -> None:
        # Retrieving a cancelled task's exception can consume the reason before gather sees it.
        if not task.cancelled():
            # Observe every failure even when a segment has already recorded the first error.
            error = task.exception()
            if self.error is None:
                self.error = error
        self._active -= 1
        self._changed.set()

    def buffered(self, data: npt.NDArray[Any]) -> None:
        if self._max_bytes is not None:
            self._unread_bytes += data.nbytes

    def consumed(self, data: npt.NDArray[Any]) -> None:
        if self._max_bytes is not None:
            self._unread_bytes -= data.nbytes
            self._changed.set()


class StreamedAudioResult:
    """The output of a `VoicePipeline`. Streams events and audio data as they're generated."""

    def __init__(
        self,
        tts_model: TTSModel,
        tts_settings: TTSModelSettings,
        voice_pipeline_config: VoicePipelineConfig,
    ):
        """Create a new `StreamedAudioResult` instance.

        Args:
            tts_model: The TTS model to use.
            tts_settings: The TTS settings to use.
            voice_pipeline_config: The voice pipeline config to use.
        """
        self.tts_model = tts_model
        self.tts_settings = tts_settings
        self.total_output_text = ""
        self.instructions = tts_settings.instructions
        self.text_generation_task: asyncio.Task[Any] | None = None

        self._voice_pipeline_config = voice_pipeline_config
        self._text_buffer = ""
        self._turn_text_buffer = ""
        self._queue: asyncio.Queue[VoiceStreamEvent] = asyncio.Queue()
        self._synthesis_gate: _SynthesisGate | None = None
        self._tasks: list[asyncio.Task[Any]] = []
        self._ordered_tasks: deque[asyncio.Queue[VoiceStreamEvent | None]] = (
            deque()
        )  # New: deque to hold local queues for each text segment
        self._dispatcher_event = asyncio.Event()
        self._dispatcher_task: asyncio.Task[Any] | None = (
            None  # Task to dispatch audio chunks in order
        )

        self._done_processing = False
        self._buffer_size = tts_settings.buffer_size
        self._started_processing_turn = False
        self._first_byte_received = False
        self._generation_start_time: str | None = None
        self._completed_session = False
        self._terminal_event_enqueued = False
        self._stored_exception: BaseException | None = None
        self._tracing_span: Span[SpeechGroupSpanData] | None = None
        self._turn_error_type: type[BaseException] | None = None

    async def _start_turn(self):
        if self._started_processing_turn:
            return

        self._tracing_span = speech_group_span()
        self._tracing_span.start()
        self._started_processing_turn = True
        self._first_byte_received = False
        self._generation_start_time = time_iso()
        await self._queue.put(VoiceStreamEventLifecycle(event="turn_started"))

    def _set_task(self, task: asyncio.Task[Any]):
        self.text_generation_task = task

        def release_reader(producer: asyncio.Task[Any]) -> None:
            # Cancellation before the first step skips the producer's _cancel() call.
            if producer.cancelled() and not self._terminal_event_enqueued:
                self._completed_session = True
                self._queue.put_nowait(VoiceStreamEventLifecycle(event="session_ended"))
                self._terminal_event_enqueued = True

        task.add_done_callback(release_reader)

    async def _add_error(self, error: Exception):
        await self._queue.put(VoiceStreamEventError(error))

    def _finish_failed_turn(self, error_type: type[BaseException]) -> None:
        if self._tracing_span is not None:
            if any(not task.done() for task in self._tasks):
                # Keep the producer failure while stream cleanup cancels and joins siblings.
                self._turn_error_type = error_type
                return
            try:
                self._finish_turn(error_type)
            except (Exception, asyncio.CancelledError):
                # A synchronous observer failure must not replace the producer error or be retried.
                self._tracing_span = None

    def _record_segment_cancellation(
        self, group: Span[SpeechGroupSpanData] | None, error_type: type[asyncio.CancelledError]
    ) -> None:
        # A later segment can deliver turn_ended before _cancel runs.
        if group is not None and group is self._tracing_span and self._turn_error_type is None:
            self._turn_error_type = error_type

    def _enqueue_audio_segment(self, local_queue: asyncio.Queue[VoiceStreamEvent | None]) -> None:
        self._ordered_tasks.append(local_queue)
        self._dispatcher_event.set()

    async def _start_audio_segment(self, text: str, *, finish_turn: bool = False) -> None:
        gate = self._synthesis_gate
        if gate is not None:
            await gate.acquire()
        local_queue: asyncio.Queue[VoiceStreamEvent | None] = asyncio.Queue()
        self._enqueue_audio_segment(local_queue)
        group = self._tracing_span
        task = asyncio.create_task(self._stream_audio(text, local_queue, finish_turn))
        self._tasks.append(task)

        # A task cancelled before its coroutine starts cannot run _stream_audio's body. Complete
        # its queue from the done callback so the ordered dispatcher can always advance.
        def release_queue(completed: asyncio.Task[Any]) -> None:
            if completed.cancelled():
                self._record_segment_cancellation(group, asyncio.CancelledError)
            local_queue.put_nowait(None)
            if gate is not None:
                gate.finished(completed)

        task.add_done_callback(release_queue)

    def _transform_audio_buffer(
        self, buffer: list[bytes], output_dtype: npt.DTypeLike
    ) -> npt.NDArray[np.int16 | np.float32]:
        combined_buffer = b"".join(buffer)
        if len(combined_buffer) % 2 != 0:
            # np.int16 needs 2-byte alignment; pad odd-length chunks safely.
            combined_buffer += b"\x00"

        np_array = np.frombuffer(combined_buffer, dtype=np.int16)

        # Resolve the configured dtype the way NumPy does so that every spelling of a supported
        # dtype is accepted, including the strings that dictionary-based settings carry. NumPy
        # reports an unparseable dtype as either TypeError or ValueError. Both are answered with
        # the SDK-owned error, keeping the NumPy cause attached because it names the spelling
        # that failed to parse.
        try:
            resolved_dtype = np.dtype(output_dtype)
        except (TypeError, ValueError) as error:
            raise UserError("Invalid output dtype") from error

        if resolved_dtype == np.int16:
            return np_array
        elif resolved_dtype == np.float32:
            return (np_array.astype(np.float32) / 32767.0).reshape(-1, 1)
        else:
            raise UserError("Invalid output dtype")

    def _audio_event(self, pcm: bytes) -> VoiceStreamEventAudio:
        data = self._transform_audio_buffer([pcm], self.tts_settings.dtype)
        if self.tts_settings.transform_data is not None:
            data = self.tts_settings.transform_data(data)
        if self._synthesis_gate is not None:
            self._synthesis_gate.buffered(data)
        return VoiceStreamEventAudio(data=data)

    async def _stream_audio(
        self,
        text: str,
        local_queue: asyncio.Queue[VoiceStreamEvent | None],
        finish_turn: bool = False,
    ):
        group = self._tracing_span
        with speech_span(
            model=self.tts_model.model_name,
            input=text if self._voice_pipeline_config.trace_include_sensitive_data else "",
            model_config={
                "voice": self.tts_settings.voice,
                "instructions": (
                    self.instructions
                    if self._voice_pipeline_config.trace_include_sensitive_data
                    else None
                ),
                "speed": self.tts_settings.speed,
            },
            output_format="pcm",
            parent=group,
        ) as tts_span:
            try:
                first_byte_received = False
                buffer: list[bytes] = []
                full_audio_data: list[bytes] = []
                pending_byte = b""

                async for chunk in self.tts_model.run(text, self.tts_settings):
                    if not first_byte_received:
                        first_byte_received = True
                        tts_span.span_data.first_content_at = time_iso()

                    if chunk:
                        buffer.append(chunk)
                        if self._voice_pipeline_config.trace_include_sensitive_audio_data:
                            # Only read back to populate the span output, so retaining it when
                            # audio tracing is off would hold a whole segment of PCM for nothing.
                            full_audio_data.append(chunk)
                        if len(buffer) >= self._buffer_size:
                            combined = pending_byte + b"".join(buffer)
                            if len(combined) % 2 != 0:
                                pending_byte = combined[-1:]
                                combined = combined[:-1]
                            else:
                                pending_byte = b""

                            if combined:
                                await local_queue.put(self._audio_event(combined))
                            buffer = []
                if buffer:
                    combined = pending_byte + b"".join(buffer)
                else:
                    combined = pending_byte

                if combined:
                    await local_queue.put(self._audio_event(combined))

                if self._voice_pipeline_config.trace_include_sensitive_audio_data:
                    tts_span.span_data.output = _audio_to_base64(full_audio_data)
                else:
                    tts_span.span_data.output = ""

                if finish_turn:
                    await local_queue.put(VoiceStreamEventLifecycle(event="turn_ended"))
                else:
                    await local_queue.put(None)  # Signal completion for this segment
            except (Exception, asyncio.CancelledError) as e:
                # A different segment can free capacity before this task's done callback.
                if self._synthesis_gate is not None and self._synthesis_gate.error is None:
                    self._synthesis_gate.error = e
                if isinstance(e, asyncio.CancelledError):
                    self._record_segment_cancellation(group, type(e))
                    raise
                tts_span.set_error(
                    {
                        "message": get_trace_error(
                            trace_include_sensitive_data=(
                                self._voice_pipeline_config.trace_include_sensitive_data
                            ),
                            error_message=str(e),
                        ),
                        "data": {
                            "text": text
                            if self._voice_pipeline_config.trace_include_sensitive_data
                            else "",
                        },
                    }
                )
                log_model_action_error(logger, "Error streaming voice audio", e)

                # Signal completion for whole session because of error
                await local_queue.put(VoiceStreamEventLifecycle(event="session_ended"))
                raise

    async def _add_text(self, text: str):
        await self._start_turn()

        self._text_buffer += text
        self.total_output_text += text
        self._turn_text_buffer += text

        combined_sentences, self._text_buffer = self.tts_settings.text_splitter(self._text_buffer)

        if combined_sentences:
            await self._start_audio_segment(combined_sentences)
            if self._dispatcher_task is None:
                self._dispatcher_task = asyncio.create_task(self._dispatch_audio())

    async def _turn_done(self):
        turn_end_queue: asyncio.Queue[VoiceStreamEvent | None] | None = None
        if self._text_buffer:
            await self._start_audio_segment(self._text_buffer, finish_turn=True)
            self._text_buffer = ""
        elif self._started_processing_turn:
            local_queue: asyncio.Queue[VoiceStreamEvent | None] = asyncio.Queue()
            self._enqueue_audio_segment(local_queue)
            await local_queue.put(VoiceStreamEventLifecycle(event="turn_ended"))
            turn_end_queue = local_queue
        self._done_processing = True
        if self._dispatcher_task is None:
            self._dispatcher_task = asyncio.create_task(self._dispatch_audio())
        await asyncio.gather(*self._tasks)
        # Release completed tasks and their captured contexts. Keep one so a later
        # silent turn still awaits a nonempty gather (a cancellation point on Python 3.10/3.11).
        del self._tasks[1:]
        if turn_end_queue is not None:
            # Without final synthesis, gather can finish before the dispatcher closes the turn.
            # Also watch the dispatcher so a failure cannot strand the acknowledgement waiter.
            turn_closed = asyncio.create_task(turn_end_queue.join())
            try:
                await asyncio.wait(
                    (turn_closed, self._dispatcher_task), return_when=asyncio.FIRST_COMPLETED
                )
                if self._dispatcher_task.done():
                    await self._dispatcher_task
            finally:
                turn_closed.cancel()
                await asyncio.gather(turn_closed, return_exceptions=True)

    def _finish_turn(self, error_type: type[BaseException] | None = None) -> None:
        if self._tracing_span is not None:
            if self._voice_pipeline_config.trace_include_sensitive_data:
                self._tracing_span.span_data.input = self._turn_text_buffer
            else:
                self._tracing_span.span_data.input = ""

            if error_type is None:
                error_type = self._turn_error_type
            _report_span_exception(self._tracing_span, error_type)
            self._tracing_span.finish()
            self._tracing_span = None
        self._turn_error_type = None
        self._turn_text_buffer = ""
        self._started_processing_turn = False

    async def _done(self):
        self._completed_session = True
        self._dispatcher_event.set()
        # A session that produced no audio never started the dispatcher, so nothing would put
        # the terminal event on the queue and `stream()` would wait on it forever. Start the
        # dispatcher here so it observes the completed session and emits `session_ended`.
        if self._dispatcher_task is None:
            self._dispatcher_task = asyncio.create_task(self._dispatch_audio())
        await self._wait_for_completion()

    async def _cancel(self, reason: asyncio.CancelledError) -> None:
        """Cancel synthesis while preserving ordered terminal delivery."""
        # Cancelling the remaining calls must not replace the producer's cancellation reason.
        if self._synthesis_gate is not None and self._synthesis_gate.error is None:
            self._synthesis_gate.error = reason
        self._completed_session = True
        self._dispatcher_event.set()

        audio_tasks = [
            task for task in self._tasks if task is not self._dispatcher_task and not task.done()
        ]
        for task in audio_tasks:
            task.cancel()

        try:
            if audio_tasks:
                await self._await_cleanup(asyncio.gather(*audio_tasks, return_exceptions=True))

            # A cancellation delivered through _wait_for_completion() may already have cancelled
            # its dispatcher. Wait for that task to settle, then replace it if it did not publish
            # the terminal event.
            while not self._terminal_event_enqueued:
                dispatcher = self._dispatcher_task
                if dispatcher is None or dispatcher.done():
                    dispatcher = asyncio.create_task(self._dispatch_audio())
                    self._dispatcher_task = dispatcher
                await self._await_cleanup(asyncio.gather(dispatcher, return_exceptions=True))
        finally:
            # The producer still owns the enclosing trace while cancellation cleanup runs.
            self._finish_turn(type(reason))

    async def _await_cleanup(self, awaitable: Awaitable[Any]) -> None:
        """Wait for one cleanup future through repeated cancellation."""
        cleanup_task = asyncio.ensure_future(awaitable)
        while True:
            try:
                await asyncio.shield(cleanup_task)
            except asyncio.CancelledError:
                continue
            return

    async def _dispatch_audio(self):
        # Dispatch audio chunks from each segment in the order they were added
        while True:
            if len(self._ordered_tasks) == 0:
                if self._completed_session:
                    break
                self._dispatcher_event.clear()
                # Recheck state after clearing so a notification cannot be lost before waiting.
                if len(self._ordered_tasks) == 0 and not self._completed_session:
                    await self._dispatcher_event.wait()
                continue
            local_queue = self._ordered_tasks.popleft()
            while True:
                chunk = await local_queue.get()
                if chunk is None:
                    break
                await self._queue.put(chunk)
                if isinstance(chunk, VoiceStreamEventLifecycle):
                    local_queue.task_done()
                    if chunk.event == "turn_ended":
                        self._finish_turn()
                        break
                    if chunk.event == "session_ended":
                        self._terminal_event_enqueued = True
                        return
        await self._queue.put(VoiceStreamEventLifecycle(event="session_ended"))
        self._terminal_event_enqueued = True

    async def _wait_for_completion(self):
        tasks: list[asyncio.Task[Any]] = self._tasks
        if self._dispatcher_task is not None:
            tasks.append(self._dispatcher_task)
        await asyncio.gather(*tasks)

    async def _cleanup_tasks(self) -> None:
        current_task = asyncio.current_task()
        tasks: list[asyncio.Task[Any]] = []
        seen: set[asyncio.Task[Any]] = set()
        for task in [*self._tasks, self._dispatcher_task, self.text_generation_task]:
            if task is None or task is current_task or task in seen:
                continue
            seen.add(task)
            tasks.append(task)

        for task in tasks:
            if not task.done():
                task.cancel()

        try:
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
        finally:
            # An interrupted group can outlive its producer until sibling synthesis stops.
            error = self._stored_exception
            self._finish_turn(type(error) if error is not None else None)

    def _check_errors(self):
        if self._synthesis_gate is not None and self._synthesis_gate.error is not None:
            self._stored_exception = self._synthesis_gate.error
            return
        for task in self._tasks:
            if task.done() and not task.cancelled():
                error = task.exception()
                if error is not None:
                    self._stored_exception = error
                    break

    async def stream(self) -> AsyncIterator[VoiceStreamEvent]:
        """Stream the events and audio data as they're generated."""
        saw_session_end = False
        saw_terminal_event = False
        primary_exception: BaseException | None = None
        try:
            while True:
                event = await self._queue.get()
                if (
                    self._synthesis_gate is not None
                    and isinstance(event, VoiceStreamEventAudio)
                    and event.data is not None
                ):
                    self._synthesis_gate.consumed(event.data)
                if isinstance(event, VoiceStreamEventError):
                    self._stored_exception = event.error
                    saw_terminal_event = True
                    log_model_and_tool_action_error(
                        logger, "Error processing voice output", event.error
                    )
                    break
                if event is None:
                    break
                is_session_end = (
                    event.type == "voice_stream_event_lifecycle" and event.event == "session_ended"
                )
                if is_session_end:
                    saw_session_end = True
                    saw_terminal_event = True
                yield event
                if is_session_end:
                    break

            self._check_errors()
            if self._stored_exception is not None:
                raise self._stored_exception
        except BaseException as exc:
            primary_exception = exc
            raise
        finally:
            consumer_finalization_exception: BaseException | None = None
            producer_exception: BaseException | None = None
            cleanup_exception: BaseException | None = None

            # Let the producer finish gracefully after terminal event delivery so any active
            # trace context can emit `trace_end` before cleanup. Await completed tasks too so a
            # terminal producer failure cannot be hidden by the preceding lifecycle event.
            #
            # An error is a terminal event too. The producer reports it and then still has to
            # close the transcription session, so cancelling here instead of waiting would tear
            # that session down mid-close.
            if saw_terminal_event and self.text_generation_task is not None:
                try:
                    # asyncio.wait() completes without propagating the producer outcome. A
                    # cancellation raised by this shield therefore belongs to the consumer on
                    # every supported Python version.
                    await asyncio.shield(asyncio.wait((self.text_generation_task,)))
                except BaseException as exc:
                    consumer_finalization_exception = exc
                else:
                    try:
                        producer_exception = self.text_generation_task.exception()
                    except asyncio.CancelledError as exc:
                        producer_exception = exc

            try:
                await self._cleanup_tasks()
            except BaseException as exc:
                cleanup_exception = exc

            # A caller cancellation always wins. Otherwise preserve a consumer exception, except
            # that GeneratorExit after terminal delivery is only the control-flow signal from
            # aclose() and must not replace the producer's terminal outcome.
            preserve_primary_exception = primary_exception is not None and not (
                isinstance(primary_exception, GeneratorExit) and saw_session_end
            )
            exception_to_raise: BaseException | None = None
            if isinstance(primary_exception, asyncio.CancelledError):
                pass
            elif isinstance(consumer_finalization_exception, asyncio.CancelledError):
                exception_to_raise = consumer_finalization_exception
            elif isinstance(cleanup_exception, asyncio.CancelledError):
                exception_to_raise = cleanup_exception
            elif preserve_primary_exception:
                pass
            elif producer_exception is not None:
                exception_to_raise = producer_exception
            elif consumer_finalization_exception is not None:
                exception_to_raise = consumer_finalization_exception
            elif cleanup_exception is not None:
                exception_to_raise = cleanup_exception

            # `exc is not primary_exception` because the producer re-raises the same error it
            # queued, so on the error path it arrives here as both. That is the outcome being
            # preserved, not a second failure hidden behind it.
            finalization_exception_was_suppressed = any(
                exc is not None
                and not isinstance(exc, asyncio.CancelledError)
                and exc is not exception_to_raise
                and exc is not primary_exception
                for exc in (
                    consumer_finalization_exception,
                    producer_exception,
                    cleanup_exception,
                )
            )
            if finalization_exception_was_suppressed:
                try:
                    logger.warning(
                        "Voice stream finalization failed while preserving another exception"
                    )
                except Exception:
                    # Logging must not replace the selected exception.
                    pass

            if exception_to_raise is not None:
                raise exception_to_raise

        self._check_errors()
        if self._stored_exception is not None:
            raise self._stored_exception
