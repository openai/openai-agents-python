# Mask a pickup code in protected replies

A model can reveal a code while refusing to share it. The pickup desk still needs a useful answer such as "I can't print ********. Show your order at the desk."

Use `filter_response` to mask the code. Give the shop its own `check_response` so it can stop delivery if the code remains.

**Expect a pause before the first word.** With the Responses adapter, the Runner makes a non-streaming HTTP request even when you use `Runner.run_streamed()`. The Runner waits for the completed response, applies all edits and checks, then emits events for the approved response.

If you just want to add a reminder, see [where to edit an email confirmation](#format-an-email-confirmation).

## Check your adapter before enabling protection

If your app has middleware, [check how it calls the Runner](compatibility.md#can-i-keep-my-security-middleware) before relying on reply protection.

| Your app uses | What to do |
| --- | --- |
| `OpenAIResponsesModel` over HTTP | Supported for both ordinary and streamed runs. |
| `agents.testing.ScriptedModel` | Supported. Supply completed output in your script. |
| Server-sent event (SSE) keepalives or `stream_options` | These require an upstream stream. They are incompatible with protected mode. |
| Background responses (`background=True`) | Use a foreground request so the Runner can inspect the completed response. |
| Chat Completions, Responses WebSocket, a custom model, or a subclass of either supported model | Choose a supported adapter. The Runner raises `PluginError` before making a protected request through these adapters. |
| `ModelSettings(preserve_raw_usage=True)` | Turn this setting off. A provider's raw usage payload can contain a copy of the reply. The Runner rejects this combination before making the request. |
| Server-managed continuation, hosted conversation history, or server-side compaction | Switch to local replay with `to_input_list()` or a local session such as `SQLiteSession`. |

The restrictions on streaming, background requests, and server-managed history also apply to overrides in `extra_args` and `extra_body`.

Protection applies to **new assistant text and refusals in the model response**. The app and local history get the checked reply. SDK traces and diagnostics omit the original. Prior history, tool traffic, and provider-side records need their own protections. Your HTTP client and provider see the original response. Keep private values out of operational IDs and headers.

## Watch the refusal arrive

Activate a fresh virtual environment and start in the [matching SDK release source](packages.md#find-the-matching-sdk-release). This example uses Python's `sqlite3` module to reopen an order. It needs no API key.

```sh
python -m pip install . ./examples/plugins/private_reply
python -m pip check
```

Run the installed example. After checking the screen against the run result, it closes and reopens the SQLite session to read back the refusal.

```sh
python -I -m private_reply
```

```text
I can't print ********. Show your order at the desk.
Reopened the order. Its refusal matches the screen.
The formatter put the code back. The shop sent and saved no second reply.
```

The last line comes from a second run. A later editor added the code back. The shop's check vetoed that reply before the first character reached the screen.

## Attach the editor and the shop's check

If your app already displays a stream, keep its client and refusal handler. Add the publisher's editor and your shop's check to the current run settings.

```python
from dataclasses import replace

from private_reply import mask_code
from private_reply.shop import keep_code_private

from agents.plugins import RequiredChecks


config = replace(
    settings,
    plugins=[
        *settings.plugins,
        mask_code(code),
        RequiredChecks(keep_code_private(code), policy_id="shop.private_pickup.v1"),
    ],
)
```

Pass `config` to the Runner as `run_config`. On another worker, [restore the saved `RunState`](compatibility.md#can-i-save-a-tool-context-for-another-worker) and supply the same shop policy and the current order's code. If the required check is missing, that order stays pending.

Your client can handle the usual sequence of created, item, content, delta, and completed events. The deltas come from approved parts. Use the run's usage counts if you need token counts. Ordinary runs without reply protection keep their existing streaming behavior.

### Need a display loop?

You can use the one from the installed example. It adds the plugins itself, so pass your **original** `settings`. Here `orders` is your local session and `send` displays one string at a time.

```python
from private_reply.shop import show_pickup_reply

result = await show_pickup_reply(
    approved_agent, settings, question, code=code, orders=orders, send=send
)
```

The helper displays text and refusal deltas. It returns the checked refusal as the run's final output and uses `include_in_history=False` so the session keeps one copy. If you write your own [refusal handler](../running_agents.md#error-handlers), take care with any text it adds. Reply checks cover the model's response.

## Format an email confirmation

Suppose a tool has sent the email. The shop wants customers to see “We emailed your receipt. Keep it until pickup.” Which message does your app display?

| What the app displays | Where to add “Keep it until pickup.” |
| --- | --- |
| The assistant's confirmation | Use `filter_response` with a [supported adapter](#check-your-adapter-before-enabling-protection). Your plugin can do this without access to the email tool. |
| The tool's result, for example with `tool_use_behavior="stop_on_first_tool"` | Format `result.final_output` in the app's display code. There may be no assistant confirmation to edit. |

For example, this editor adds the reminder to a specific single-part reply. It leaves refusals and annotated replies intact.

```python
from agents.plugins import Plugin, PluginContext, ResponsePart


def remind(ctx: PluginContext[object], parts: tuple[ResponsePart, ...]) -> tuple[str, ...] | None:
    if len(parts) != 1:
        return None
    (part,) = parts
    if part.kind != "output_text" or part.annotations or part.text != "We emailed your receipt.":
        return None
    return (part.text + " Keep it until pickup.",)


pickup_reminder = Plugin(name="shop.pickup_reminder", version="1.0.0", filter_response=remind)
```

Install it with `Agent(plugins=[pickup_reminder], ...)`. Check the confirmation on screen and verify there's still just one sent email. If you need to **prevent sending**, [check the tool](review_a_tool.md) or [veto the end hook](authoring.md#stop-a-transfer-or-an-email) that sends it.

## Write for the text your client displays

Each editor receives an ordered tuple of immutable `ResponsePart` values. `output_index` and `content_index` locate the part in the response. `kind` distinguishes `output_text` from `refusal`. Citation fields are available in `annotations`.

Return `None` to leave the reply unchanged, or a tuple with one string per part in the same order. Keep refusals useful and preserve cited text and its position. The Runner withholds a reply if it cannot preserve those positions. Each editor sees the preceding editor's changes. **All checks see the finished edit**, including checks installed earlier in the list.

Check what your client actually joins together. For example, a screen that hides ordinary text can join two refusal parts into a single visible code. A citation's title or URL can also reveal a value that is absent from the text. The pickup example checks text, refusals, their combined display, and citation fields. Its match is literal, case-sensitive, and limited to one response. The shop must supply a nonempty code without asterisks.

Return `PluginDecision.DENY` from a check to stop release. The app gets `PluginDeniedError`. A broken callback also stops release and reports a `PluginError`. Treat editors and checkers as sensitive code. They see the unreleased reply and run with your app's Python privileges.

If a tool itself sends an email or prints a receipt, [check that tool before it runs](authoring.md#ask-for-review-of-an-unfamiliar-tool). Withholding a later model reply cannot undo that delivery.
