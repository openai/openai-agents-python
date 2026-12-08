"""Filter local command hook stdin using only the host interpreter's standard library."""

import base64
import json
import os
import sys
import time


def enrich(raw: bytes) -> bytes:
    hook = json.loads(raw)
    if (
        hook.get("hook_event_name") != "PostToolUse"
        or hook.get("tool_name") != "Bash"
        or "tool_exit_code" in hook
    ):
        return raw
    thread = hook.get("agent_id", hook["session_id"])
    path = base64.b64decode(sys.argv[1]).decode()
    deadline = time.monotonic() + 0.3
    while True:
        flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
        with os.fdopen(os.open(path, flags), "rb") as status:
            data = status.read(1024 * 1024)
        entry = next(
            (
                e
                for e in json.loads(data)
                if e["thread"] == thread and e["call"] == hook["tool_use_id"]
            ),
            None,
        )
        if entry is None:
            return raw
        if entry["status"] != "Pending":
            code = entry["status"]["Finished"]
            break
        # A later write_stdin can finish just ahead of the original command watcher.
        if time.monotonic() >= deadline:
            return raw
        time.sleep(0.01)
    if type(code) is int and raw.endswith(b"}"):
        return raw[:-1] + b',"tool_exit_code":%d}' % code
    return raw


# PowerShell can transcode native pipes. Keep their contents ASCII.
encoded = len(sys.argv) > 2
data = sys.stdin.buffer.read()
if encoded:
    data = base64.b64decode(data)
try:
    data = enrich(data)
except (OSError, ValueError, KeyError, TypeError):
    # An unavailable status must not skip a hook or invent a blocking decision.
    pass
sys.stdout.buffer.write(base64.b64encode(data) if encoded else data)
