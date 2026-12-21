# Protect assistant text and change instructions by turn

The [offline app](__main__.py) uses two independently installed plugins. One changes the first request. The other masks a synthetic private value in answers and refusals before they reach the client, app, SQLite session or SDK traces. The provider sends the value across several chunks, then repeats it in a done event, an output item, the completed response and token usage details. Never put a real secret in this example.

## Build and run

Use Python 3.10 or later, `uv`, and a checkout that includes `agents.plugins` API v1, `Plugin.filter_assistant_text` and `stream_text()`. Both example packages pin the local SDK version, `openai-agents==0.28.0`. A PyPI package with the same version may lack this API. If the SDK changes live in a separate checkout, set `sdk` below to its path.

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

## Protect an existing agent

Install the policy on the starting agent. Supply the value from your app. The following function takes an existing agent and uses the example's synthetic value.

```python
from agents import Agent
from agents.plugins import install_plugins
from split_secret_redactor import protect_assistant_text


def protect(agent: Agent) -> Agent:
    return install_plugins(agent, protect_assistant_text("DEMO-SECRET"))
```

Use the returned agent with `Runner.run()` or `Runner.run_streamed()`. Keep the original so you can rebuild the configuration after an upgrade. Use the wheel built from this checkout and `example-split-secret-redactor` 1.1.0. Earlier builds lack the assistant filter.

## Read the output

The app uses `OpenAIResponsesModel` and `AsyncOpenAI`. An `httpx.MockTransport` reads each serialized request and returns local streaming responses. The gauge run takes two turns. The first calls the app's tool and the second reports its reading. Another run returns a refusal. Its app handler receives the filtered refusal and uses it as the final answer.

| JSON field | Expected observation |
| --- | --- |
| `request_bodies` | Both gauge requests as decoded at the HTTP transport. The app omits headers. |
| `wire_instructions` | The first request says `Read the gauge. Use metric units.` The second says `Help with the gauge. Use metric units.` The app adds the units to both. |
| `changes` and `conflict` | Only `turn-instructions` 1.0.0 changes turn 1. Two writers on the same turn cause an error naming both and zero sends. |
| `client_chunks`, `app_final_output` and `session_assistant_text` | All three show `Reading 21 C. [REDACTED].` |
| `refusal` | The refusal delta, completed response, app and store all show `I cannot share [REDACTED]. Try support.` |
| `trace` | The SDK disables model spans on all three calls despite the app requesting sensitive data. The processor still receives run traces and other spans. It checks for the private value in each export. |

## What changes during a protected run

The SDK waits for a clean end of the model turn. It joins the text parts of each assistant message before calling the filter. It joins and filters refusal parts separately. The policy replaces each exact, case-sensitive match. It runs before model-end hooks, output validation, error handlers and session writes. If a filter fails, the SDK stops the run without publishing that turn's original text. A malformed token count becomes zero. If the SDK cannot safely read the response, it raises a generic model error without the provider payload. A refusal must stay nonempty. Without an app handler it raises `ModelRefusalError` with the filtered reason.

**Retries.** The SDK still checks whether the request can safely run again. A protected run passes the app retry policy a generic error, status code, timing and retry flags. It omits provider messages, request IDs and detailed error codes. Use the normalized flags for retry decisions. The policy runs in a separate task so it cannot inherit the active provider exception. The model adapter remains trusted.

**Streaming trades token latency for privacy.** The SDK withholds the provider's raw event stream. After each turn, `stream_events()` can deliver a filtered text or refusal delta per message and a new `response.completed` event. Normal SDK item events use the same filtered data. The SDK validates completion metadata before publishing any deltas. It drops original text annotations, token probabilities and extra provider fields. The rebuilt completion shows an empty tool list and `tool_choice="none"` to omit the original request configuration. This does not change the request or the tool calls in the output. The SDK keeps normalized token counters and omits raw usage snapshots even if the app requests them. Use `stream_text()` for text only. Consume just one iterator per run. The older `redactor` export masks client text only and leaves app and stored copies unchanged.

The SDK skips automatic session compaction for protected responses. Compaction by response ID could restore unfiltered provider text to local history. Plan for longer histories. If you compact manually, use the filtered history and check the result before replacing stored messages.

The starting agent's policy follows handoffs. A destination's filters run first. Configure separate runs, including agents invoked as tools, independently. An exact match must fit within one message and one kind of content. If your UI concatenates messages or joins separate runs, protect the combined display too. A text change can invalidate structured output. Use a filter that preserves your schema.

**Trust and limits.** Install only trusted Python plugins and model adapters. The adapter must honor the SDK's model tracing setting. The model provider sees the original text. This policy does not rewrite remote conversation history or old session rows. It does not cover prompts, tool arguments or results, reasoning, audio, images, transport errors, provider logs or custom telemetry. Protect these separately. The app still owns credentials, permissions and approvals.
