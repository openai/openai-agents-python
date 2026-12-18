# Build a personal assistant with approved memory and checks

Use `agents.extensions.proactive.Assistant` to share approved context across channels and check a condition later. The extension stores state in a SQLite file on one host. Your app authenticates users, chooses which data to share with each model call, and runs any scheduler, audio devices, or delivery transport.

## Try the trip example

From the repository root, run the example with scripted responses and a local inbox. It uses synthetic bookings and needs no API key.

```sh
uv run python examples/proactive/train.py --watch --delay 17
uv run python examples/proactive/train.py --watch --delay 17 --revoked
```

The traveler approves a seat preference, a note for chat, and a check. Chat opens the same database and reads the approved context. The watch records two quiet readings. An authenticated service event stops the watch, and the duplicate event starts no work. Compare `Event: delivered` with `Event: denied` to see the effect of withdrawing permission to notify. The developer can follow the calls in [train.py](train.py).

The booking tool returns the current departure, even when chat uses a saved board reading. The reading is a record of what the board showed at the time. After the traveler removes the seat preference, the verified reading remains available until the app withdraws it.

For a single check, omit `--watch`. With `--delay 9`, the worker finishes with `Check: silent` and the inbox stays empty. [The dropped call example](dropped_call.py) shows the same handoff for a support call and uses structured model output to decide whether to send a message.

## Start a turn and share a note

Derive the `Scope` from authenticated tenant, user, and case IDs. Authorize that case on every call. Use an inbound event ID as the `request_id` and reuse it when retrying the same request. A committed retry with matching inputs and current context returns the stored receipt before it calls the model or the app's fact reader. A conflicting retry raises `Conflict`.

This script saves a fact that the app verified and approved for the case. It uses the ordinary Runner with a scripted model.

```python
import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory

from agents.extensions.proactive import Assistant, CaseNote, Scope
from agents.testing import ScriptedModel, assistant_message


async def main():
    scope = Scope(tenant="example", user="sam", case="support")
    with TemporaryDirectory() as directory:
        assistant = Assistant(Path(directory) / "support.sqlite")
        receipt = await assistant.run(
            "What should I try next?",
            model=ScriptedModel([[assistant_message("Try a call with Wi-Fi off.")]]),
            scope=scope,
            channel="voice",
            request_id="call-1",
            case_note=CaseNote(text="The caller restarted the phone.", independent=True),
        )
        assert receipt.case_note_saved
        print(receipt.output)
        print(await assistant.case_note(scope, receipt.request_id))


asyncio.run(main())
```

Pass `memory_keys=["contact"]` to let the model read and propose edits to that preference. With the default empty grant, the model receives no preferences. Pass `"all"` only when the app authorizes every preference. Restricted turns reuse model history from the same channel and preference grant. The app can also offer approved memory search with `allow_memory_search=True`.

Use `approve(scope, changes)` to accept or reject the model's full set of proposals. The outcome is in the receipt's `memory_keys`, `check_ids`, and `case_note_saved`. To let the model propose a note, set `allow_note_proposals=True` and review the text in `changes.case_note`. To give the model fresh facts, pass a `read_facts(scope)` callback. [The booking example](train.py) calls a separate Runner with the authenticated scope and passes only the tool's selected result.

Call `summarize(scope, model=model)` to build or refresh a structured handoff from approved notes. Another channel can use the summary and current notes on that case without access to the original channel's transcript. Authorize access to the handoff and check conditions separately from the preference grant.

## Correct a preference or withdraw a source

Read `profile(scope)` before calling `set_memory(scope, key, value, source_id=..., expected_revision=profile.revision)`. Pass `None` as the value to forget it. A correction invalidates derived context across that user's cases. An approved turn can combine a correction with a firsthand `CaseNote` whose `independent` flag is true. When the turn also proposes a derived note, the app must submit a fresh note in another turn. The SDK rejects the combined proposal before approval.

Use `case_note(scope, request_id)` and `observation(scope, occurrence_id)` to inspect the source you intend to withdraw. Call `retract_case_note(scope, request_id)` or `retract_observation(scope, occurrence_id)` with the same ID. A successful withdrawal returns `True` and invalidates derived context on that case. An absent or already withdrawn source returns `False`. Independently approved notes and readings survive other withdrawals and preference corrections. Their old transcripts and receipts stay out of model context.

The app can still read accepted messages with `history(scope, channel)`. Withdrawal controls future assistant use of the affected context. Treat copies already shown to users, sent to a provider, or saved in backups according to the app's data policy.

## Run checks and deliver messages

Schedule a one-off check with `schedule`. Set `interval_seconds` for a fixed cadence. A late scan evaluates the due check once and skips missed intervals when moving to the next one. If authorization is denied or delivery is suppressed, the series ends. Schedule a new check if the user wants to resume it. To check after an event, call `trigger` with an authenticated source and stable event ID. Use the check's revision when canceling or rescheduling.

Invoke `drain_due` from your scheduler or event handler. Supply three async callbacks.

1. `authorize(scope, check, candidate)` receives `None` before evaluation. After evaluation it receives the specific `Decision` or `Observation`, including quiet results. Return `True` only while the grant permits that result.
2. `evaluate(view)` fetches current facts. Return a `Decision` to stay quiet, notify, or ask the user for approval. Return an `Observation` to keep a quiet reading. Set `independent=True` only when the app verifies the reading independently of assistant context. To let a later turn use the reading, pass its occurrence ID as `observation_id` with current authorization.
3. `deliver(intent)` checks the destination's current consent and returns `"delivered"`, `"suppressed"`, or `"uncertain"`. Use `intent.occurrence_id` to deduplicate attempts at the destination. When a send might have succeeded, inspect `unresolved(scope)` after the hold expires and call `reconcile(scope, intent, delivered=...)` after checking the destination's record.

A check may lose its lease to a new turn or change while the worker awaits authorization. A stale result leaves the next scan to read current context. A reserved send has a durable record for recovery. If another turn holds the case when a reservation becomes stale, the worker may leave the record for reconciliation. Restore the whole SQLite database from one consistent snapshot.

[The Temporal recovery example](temporal_recovery.py) shows how to restart a worker. With the Temporal CLI on your PATH, run `uv run --extra temporal python examples/proactive/temporal_recovery.py`. Keep the timer and worker on a deployment that has access to the same local SQLite file.

## Connect voice and chat

[The support console](support.py) accepts typed input or captures one spoken turn. Use synthetic data and a model that supports tools and structured output. Set `OPENAI_API_KEY` and `MODEL`. These commands make billable calls. The voice command also requires a terminal, microphone, speaker, and PortAudio.

```sh
demo_dir=$(mktemp -d)
uv run --extra voice python -m examples.proactive.support --model "$MODEL" --db "$demo_dir/support.sqlite" voice call-1
uv run python -m examples.proactive.support --model "$MODEL" --db "$demo_dir/support.sqlite" chat text chat-1
```

Press the space bar to start and stop recording. Say “I restarted the phone. Share that step with chat.” Review the proposed note in the terminal and type `yes` to approve. In chat, ask which step you tried. To try without audio, replace `voice call-1` with `chat voice call-1` and type the same request.

Ask the console to check in two minutes if service stays offline and approve the proposed check. After the deadline, run `scan` with a service status file containing `offline` or `online`. Write `allow` to a separate consent file to grant delivery. Change the file to `deny` to withdraw permission. The console checks the grant again just before printing the notification.

```sh
printf 'offline\n' > "$demo_dir/status.txt"
printf 'allow\n' > "$demo_dir/consent.txt"
uv run python -m examples.proactive.support --model "$MODEL" --db "$demo_dir/support.sqlite" scan "$demo_dir/status.txt" "$demo_dir/consent.txt"
```

The console uses `openai_model(name, client=client)` with the app's client. If you supply another SDK `Model`, your app is responsible for its provider's completion, retry, and privacy behavior. The client sends audio to the provider for transcription and sends the reply for speech synthesis. In an app with multiple users, authenticate each request and authorize its scope before calling the extension.
