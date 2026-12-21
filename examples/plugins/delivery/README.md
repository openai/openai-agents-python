# Change instructions by turn and mask client text

The [offline app](__main__.py) shows how two plugins change a run. One changes instructions on the first turn. The other hides `DEMO-SECRET` in the client stream. The app uses a dummy key and prints the raw answer for comparison. Never use a real secret here.

## Build and run

Use Python 3.10 or later, `uv`, and a checkout that includes `agents.plugins` API v1 and `stream_text()`. Both example packages pin the local SDK version, `openai-agents==0.28.0`. A PyPI package with the same version may lack this API. If the SDK changes live in a separate checkout, set `sdk` below to its path.

Run these commands from the repository root in a POSIX shell. The initial setup and wheel builds may need to download dependencies. The app and tests run offline.

```sh
unset OPENAI_API_KEY
make sync
example=examples/plugins/delivery
sdk=.
build=$(mktemp -d)
uv build --wheel "$sdk" --out-dir "$build"
uv build --wheel "$example/turn_instructions" --out-dir "$build"
uv build --wheel "$example/split_secret_redactor" --out-dir "$build"
uv pip install --no-index --no-deps --target "$build/packages" "$build"/*.whl
PYTHONPATH="$build/packages" uv run --offline --no-sync python "$example"
PYTHONPATH="$build/packages" uv run --offline --no-sync python -m pytest -q "$example/test_delivery.py"
```

`make sync` supplies the dependencies. The temporary directory holds the three wheels and their installed packages. Setting `PYTHONPATH` for each command loads those packages without adding the plugins to the project's environment.

## Read the output

The app uses `OpenAIResponsesModel` and `AsyncOpenAI`. An `httpx.MockTransport` reads the serialized requests and returns local streaming responses. On turn 1 the model requests the app's `read_gauge` tool. On turn 2 it reports the reading. The app checks each observation before printing JSON.

| JSON field | Expected observation |
| --- | --- |
| `request_bodies` | Both serialized JSON request bodies, decoded at the HTTP transport. The example omits headers and uses synthetic input. |
| `wire_instructions` | The plugin sets `Read the gauge.` on turn 1. Turn 2 keeps the original `Help with the gauge.` The app's final input filter adds `Use metric units.` to both. |
| `changes` | The synchronous `on_change` callback credits `turn-instructions` version `1.0.0` with changing `instructions` on turn 1 only. The app's filter can still change the request after that callback. |
| `conflict` | A separate run names both competing plugins and the field. It sends zero requests. |
| `client_chunks` | Joining the chunks from `stream_text()` gives `Reading 21 C. [REDACTED].` |
| `app_final_output` and `session_assistant_text` | Both `result.final_output` and the message read back from `SQLiteSession` contain `Reading 21 C. DEMO-SECRET.` |
| `trace` | The local processor sees two response spans. Both omit model input and response data. The trace and span exports contain no `DEMO-SECRET`. |

## What each plugin can change

Aster's [turn instructions](turn_instructions/src/turn_instructions/__init__.py) use the runner's one-based turn number. The callback returns a replacement string for a configured turn and `None` otherwise. `install_plugins()` returns a new agent. To remove or upgrade a plugin, start from the original agent again.

Birch's [redactor](split_secret_redactor/src/split_secret_redactor/__init__.py) matches only the exact, case-sensitive text `DEMO-SECRET`. It holds the longest suffix that could start a match and sends the rest immediately. For example, when a chunk ends in `DEMO-`, the client waits only for that part. A clean end releases any incomplete match. If the source raises, the redactor drops the pending text and propagates the error. Each stream has its own buffer. If you join text across separate runs or approval pauses, apply one transform to the combined stream. Never fall back to forwarding raw events on failure.

**The redactor changes only client text.** Choose `stream_text()` or `stream_events()` for a run. Consume the iterator to completion or close it if you stop early. Raw events, app results, and session history can expose the original text. Protect stored history, logs, errors, and any other copies separately. The app sets `trace_include_sensitive_data=False` and uses only a local trace processor. This setting controls SDK span payloads and cannot sanitize every error or log.

Plugins run with the app's privileges. Install only trusted code. Keep credentials, tool approvals, and storage policy in the app.
