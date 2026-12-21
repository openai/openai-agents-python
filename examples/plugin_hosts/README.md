# Filter UI text from a sandbox agent and a Realtime session

Use the same [text filter](../plugins/redact) for two hosts. A sandbox agent runs through the SDK's `Runner`, which applies the filter when you read `result.stream_text()`. A Realtime app chooses which events reach the filter.

## Run the example

Use Python 3.10 or later and uv. From the root of a checkout that includes `agents.plugins` and `examples/plugins/redact`, run this command.

```sh
uv run --no-project --with-editable . --with ./examples/plugins/redact python examples/plugin_hosts
```

uv installs this checkout and the example plugin in a temporary environment. Setup can download dependencies. The example uses scripted models and an in-memory sandbox. It needs no API key and runs no shell command on your computer.

Both clients should display the same filtered answer.

```text
Sandbox For [redacted], use /workspace.
Realtime For [redacted], use /workspace.
```

## Connect your UI

[__main__.py](__main__.py) calls `redact("ticket-42")` once. Each host gives the filter a separate stream. In `render_ui`, the app encodes each filtered chunk as a JSON frame. The in-memory client reads the `text` field and appends it as plain text. For a WebSocket client, send that frame and append its decoded text to a text node. Keep raw events, tool output, errors, and `final_output` on the server. Sending the full answer again at the end would undo the mask.

### Sandbox

Pass the filter in `RunConfig(plugins=[mask], sandbox={"session": session})`. The app chooses the sandbox and its capabilities. The script checks the `pwd` request and confirms the app still sees the original answer. The borrowed session stays open until the app closes it. The plugin runs outside the sandbox with your app's privileges. Install only packages you trust.

Read the text stream to completion or close it if the client disconnects. The example uses `aclosing` for this. Text can arrive before output guardrails finish. If the UI requires a final guardrail decision, hold the filtered text until the run succeeds.

### Realtime

`RealtimeRunner` uses a separate configuration. The app checks the plugin API version and calls `mask.transform_text` directly. The script splits `ticket-42` between two text deltas and adds an unrelated event containing the full value. Only the text deltas enter the filter.

`response_text` expects one scripted response with an ID. It rejects overlapping responses and stops at the first matching `turn_ended`. If the stream ends earlier, it raises an error. For concurrent responses, route each ID to its own filter. A turn ending does not guarantee success or guardrail approval. Check those conditions separately if your UI depends on them. This filter cannot mask audio or change session history, traces, or data the client has already received.
