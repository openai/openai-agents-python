"""WAV recordings supplied as user input, retained in conversation history."""

from __future__ import annotations

import base64
import io
import struct
import wave
from dataclasses import dataclass, field

_MAX_WAV_CHUNKS = 128


def _check_wav_header(data: bytes) -> None:
    # wave.open walks every chunk up to the first data chunk, even empty ones.
    # Bound that work without copying or limiting the size of individual metadata.
    offset = 12  # RIFF, size, WAVE
    end = min(len(data), 8 + int.from_bytes(data[4:8], "little"))
    for _ in range(_MAX_WAV_CHUNKS):
        if offset + 8 > end:
            break
        name, size = struct.unpack_from("<4sI", data, offset)
        offset += 8 + size
        if offset > end:
            break
        if name == b"data":
            return
        offset += size % 2  # RIFF pads odd-sized chunks to an even boundary.
    else:
        raise ValueError(f"WAV audio must start within the first {_MAX_WAV_CHUNKS} chunks")
    raise ValueError("WAV input requires a complete PCM WAV recording")


@dataclass(frozen=True, kw_only=True)
class WavInput:
    """A text prompt and PCM WAV recording.

    Pass this object as ``input`` to Agent or Session run/stream. Read a local
    recording with ``WavInput(text="Transcribe this.", data=path.read_bytes())``.
    Use a ChatCompletionsProvider. The whole WAV file must be smaller than
    12 MiB. Its first audio data chunk must be among the first 128 RIFF chunks.
    The encoded audio, prompt, history and other request fields must fit
    within the 16 MiB request limit.
    Audio is saved in conversation state and sent again with replayed history.
    Text-only input guardrails cannot inspect this input and are rejected.
    Audio output and provider file references are outside this input API.
    """

    text: str
    data: bytes = field(repr=False)

    def __post_init__(self) -> None:
        if not isinstance(self.text, str) or not self.text.strip():
            raise ValueError("WAV input requires a text prompt")
        if not isinstance(self.data, bytes):
            raise TypeError("WAV input requires bytes")
        # Base64 expands 12 MiB to 16 MiB before any other request fields.
        if len(self.data) >= 12 * 1024 * 1024:
            raise ValueError("WAV input must be smaller than 12 MiB")
        _check_wav_header(self.data)
        try:
            with wave.open(io.BytesIO(self.data)) as recording:
                if recording.getnframes() == 0:
                    raise ValueError("WAV input requires audio frames")
        except (wave.Error, EOFError):
            raise ValueError("WAV input requires a PCM WAV recording") from None

    def _audio_url(self) -> str:
        return "data:audio/wav;base64," + base64.b64encode(self.data).decode("ascii")
