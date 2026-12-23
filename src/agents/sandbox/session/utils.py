from __future__ import annotations

import io
import json
import zipfile
from contextlib import suppress

from .events import SandboxSessionEvent

# Seeking to the end can consume a decoder and hide its integrity error from the next read.
_DECODING_STREAMS: tuple[type, ...] = (zipfile.ZipExtFile,)
with suppress(ImportError):
    import gzip

    _DECODING_STREAMS += (gzip.GzipFile,)
with suppress(ImportError):
    import bz2

    _DECODING_STREAMS += (bz2.BZ2File,)
with suppress(ImportError):
    import lzma

    _DECODING_STREAMS += (lzma.LZMAFile,)


def _safe_decode(b: bytes, *, max_chars: int) -> str:
    # Decode bytes as UTF-8 with replacement to keep event JSON valid.
    # Truncation is on decoded string length, not raw bytes.
    s = b.decode("utf-8", errors="replace")
    if len(s) > max_chars:
        return s[:max_chars] + "…"
    return s


def _is_decoding_stream(stream: object) -> bool:
    # Buffered readers delegate end seeks to the underlying stream.
    while isinstance(stream, io.BufferedReader):
        stream = stream.raw
    return isinstance(stream, _DECODING_STREAMS)


def _best_effort_stream_len(stream: io.IOBase) -> int | None:
    if _is_decoding_stream(stream):
        return None
    try:
        pos = stream.tell()
        stream.seek(0, io.SEEK_END)
        end = stream.tell()
        stream.seek(pos, io.SEEK_SET)
        return int(end - pos)
    except Exception:
        return None


def event_to_json_line(event: SandboxSessionEvent) -> str:
    payload = event.model_dump(mode="json")
    return json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n"
