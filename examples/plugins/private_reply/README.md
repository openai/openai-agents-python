# Keep a pickup code off a public screen

A supplier's Agent refuses to print a pickup code, but quotes the code in its refusal. This package masks the code. The shop checks the finished reply before Runner displays it or saves it to the order.

## Protect one order

If your app defines the Agent, install the [publisher's mask](src/private_reply/__init__.py) and the [shop's check](src/private_reply/shop.py) together. Create this Agent for the order whose code it protects.

```python
from agents import Agent
from agents.plugins import RequiredChecks
from private_reply import mask_code
from private_reply.shop import keep_code_private


def pickup_desk(code: str) -> Agent[None]:
    return Agent(
        name="Pickup desk",
        plugins=[
            mask_code(code),
            RequiredChecks(keep_code_private(code), policy_id="shop.private_pickup.v1"),
        ],
    )
```

A final refusal raises `ModelRefusalError` by default. Its `refusal` contains the edited reason.

If a supplier already gave you an Agent, pass it to the shop's handler. The handler adds both plugins to your run settings and displays the edited refusal.

```python
from private_reply.shop import show_pickup_reply

result = await show_pickup_reply(agent, settings, question, pickup_code, orders, screen.write)
```

Check the [supported models and settings](#before-you-enable-protection) before trying this in your app.

## Try it offline

Use uv and Python 3.10–3.14.

- To try this PR, [build the preview SDK](../README.md#try-this-pr-from-source). In the same shell, activate the trial environment with `. "$trial/venv/bin/activate"`.
- If your index has a [compatible SDK release](pyproject.toml), activate a fresh virtual environment. Installing the plugin will install the SDK too.

If you're reusing an app environment, run `python -I -c "from agents.plugins import ResponsePart"` on the worker first. An earlier core preview can satisfy the version requirement and still lack `ResponsePart`. If the import fails, explicitly install your app's approved SDK wheel for this extension and rerun the check. A fresh trial environment avoids that upgrade step.

From the SDK repository root, build and install the plugin wheel, then run the shop.

```sh
uv build examples/plugins/private_reply --wheel --out-dir dist
uv pip install ./dist/example_private_reply-1.0.0-py3-none-any.whl
python -I -m private_reply
```

The shop uses a scripted supplier and a temporary SQLite order. After installation, it needs no network access or API key. You should see three lines.

```text
I can't print ********. Show your order at the desk.
Reopened the order. Its refusal matches the screen.
The formatter put the code back. The shop sent and saved no second reply.
```

## What the shop checks

Your app owns the check. Install it with the current pickup code on every new run, even when you reuse a SQLite session.

The required check follows SDK handoffs and agents called as tools. A worker resuming a paused `RunState` must supply that check under `shop.private_pickup.v1`. It can leave out the mask. If the reply then contains the code, the shop blocks it.

The mask handles a code split across parts. Matching is literal and case-sensitive. Use a nonempty code with no asterisk. If your screen decodes JSON or joins several replies, check what it displays after those steps too.

The shop reads the last edit and its citations. If the code appears even in a URL or source title, it denies release with `PluginDeniedError`.

Runner raises `PluginError` if the mask would move or change cited words. For a file citation with only an insertion point, leave the text before that point intact. For a range in non-ASCII text, leave the prefix through the end of the range intact. If a check or edit fails, the shop sends and saves no reply.

## Before you enable protection

| Setting | What to use |
| --- | --- |
| Model | `OpenAIResponsesModel` over HTTP or `ScriptedModel`. Runner rejects other adapters and subclasses before it calls the model. |
| History | Local replay or a local session. Turn off hosted continuation and compaction. |
| Provider request | Completed JSON within your timeout. Leave streaming, background and `preserve_raw_usage` options off. |
| Script | A list of output items. If you use `ModelStep.stream`, give it a nonempty `output=`. |

Even in `run_streamed`, Runner requests a complete response. After all checks pass, readers get Responses events from creation through completion. They get one delta per text or refusal part. New assistant items in hooks, results and local history match the stream.

A retry policy sees `stream=False`. Use `ctx.normalized.status_code` to detect a rate limit. Runner withholds the provider's error details and reports numeric usage.

Cancellation stops further Runner attempts. An HTTP client may retry a stateless request it already owns if a connection fails during close. Use `AsyncOpenAI(max_retries=0)` if you want only Runner to schedule retries.

## Who sees the original

Reply plugins, the HTTP client and the provider can see the original. Use packages you trust. Choose a provider that encrypts replay data and keeps private text out of protocol IDs and headers. It may keep its own records.

Runner keeps unchecked replies out of SDK logs, traces and exceptions. It omits log probabilities, reasoning summaries and extra provider fields. It keeps encrypted reasoning for replay. Protect prior history, tool arguments and tool results separately.

If Runner can't inspect an item, such as a configuration update, it raises `ModelBehaviorError` and withholds the whole reply. Check which output types your model returns.
