# Read the catalog once and show today's pickup window

The second Harbor customer gets a later pickup time. The supplier still checks access and hides the warehouse bin, all on one catalog read. Run the installed example to see two plugins cooperate on the same supplier Agent.

Use this cache only for read-only tools whose raw arguments and answers you may retain. **Leave the tool uncached if any part of its body must run on every visit**, including a permission check or an audit.

**Upgrading from the 0.1.0 preview?** Install 0.2.0 and its matching SDK together. In your supplier's sandbox, have a second customer ask for the same item while the first read is still in progress. Each customer can now pay for a read. Check the bill before enabling the cache in your shop.

## Try the three visits offline

The cache requires [`openai-agents>=0.30.0,<1`](pyproject.toml). To try it before the release, [build the SDK from this PR](../README.md#try-this-pr-from-source). In the same shell, install the cache with the wheel you just built. You won't need an API key.

```sh
uv pip install --python "$trial/venv/bin/python" \
    "$trial"/wheels/openai_agents-*.whl "$trial/source/examples/plugins/tool_cache"
"$trial/venv/bin/python" -I -m agents_tool_cache
```

```text
Harbor | Sea blue mug | pickup 9 to 11 | 1 backend read
Harbor | Sea blue mug | pickup 2 to 4 | 1 backend read
Hill | Moss green mug | pickup 4 to 6 | 1 backend read
The supplier logged all 3 visits and hid the warehouse bin.
It validated the pickup time once per visit.
```

[This supplier](src/agents_tool_cache/__main__.py) logs successful visits in its outer callback. Try the same two Harbor visits in your supplier's sandbox. Check the bill for one catalog read and the service's access log for **both** visits. If the lookup body calls the audit service, the second visit can be missing even if the outer callback authenticated both customers.

## Build a wheel from a source tag

If you're reusing an app environment, run `python -I -c "from agents.plugins import ToolInvocation"` on the worker first. An earlier core preview can satisfy the version requirement and still lack `ToolInvocation`. If the import fails, explicitly install your app's approved SDK wheel for this extension and rerun the check. A fresh trial environment avoids that upgrade step.

Get your app's approved SDK wheel and matching source tag from your distributor. The installer stops if that wheel is outside the cache's supported range. You'll need Python 3.10–3.14, Git, and `uv`.

Set `SDK_TAG` to the approved tag name and `SDK_WHEEL` to the absolute path to the wheel. From a clone containing that tag, run these Linux or macOS shell commands.

```sh
set -eu
lab=$(mktemp -d)
mkdir "$lab/source"
git archive --format=tar --output="$lab/cache.tar" \
  "refs/tags/${SDK_TAG}:examples/plugins/tool_cache"
tar -xf "$lab/cache.tar" -C "$lab/source"

uv build --wheel "$lab/source" --out-dir "$lab/dist"
uv venv "$lab/venv"
py="$lab/venv/bin/python"
uv pip install --python "$py" "$SDK_WHEEL" "$lab"/dist/openai_agents_tool_cache-*.whl
"$py" -I -m agents_tool_cache
```

Look for the same three visits shown above. For a direct source install, replace the cache wheel path with `"$lab/source"`. Installation may download dependencies.

## Bring your own lookup

**Could the supplier bill you twice?** Try a cache miss in its sandbox. Let the service bill for the quote, then trigger the supplier's timeout before its wrapper receives the receipt. Compare charges with and without each grant. Even a formatter that just forwards the answer adds a wait there. The supplier's fallback can buy a second quote and show you the same price. Leave both grants off if the supplier can't prevent the second charge.

Start with the decorated `approved_lookup` you audited. Your app supplies two strings in its authenticated context. The tenant identifies the shop. The permission identifies who can see the same price and includes a revision, such as `wholesale-v2`.

Derive the key from the account the supplier actually priced for. The demo uses the same frozen `Visit` in its access check, lookup and cache. Suppose a formatter sets a login `ContextVar` to a shared printer account while the supplier is still quoting for Harbor. If you key the cache from that printer login, Hill can receive Harbor's price. Leave the tool uncached if you can't tell which account the supplier used.

```python
from agents_tool_cache import ReadScope, cache_reads


def readers(ctx, call):
    return ReadScope(ctx.context.tenant, ctx.context.permission)


cache = cache_reads(readers)
```

If you define the Agent, add the cache alongside your tool. Grant access in your run settings.

```python
from agents import Agent, RunConfig
from agents.plugins import ToolGrant

catalog = Agent(name="Catalog", tools=[approved_lookup], plugins=[cache])
settings = RunConfig(plugin_tool_grants=[ToolGrant(cache, approved_lookup)])
```

If a supplier already gave you an Agent, keep that Agent. Add both the cache and its grant to your existing run settings.

```python
from dataclasses import replace

from agents.plugins import ToolGrant

settings = replace(
    settings,
    plugins=[*settings.plugins, cache],
    plugin_tool_grants=[*settings.plugin_tool_grants, ToolGrant(cache, approved_lookup)],
)
```

In either setup, reuse the cache across requests and pass `run_config=settings` to the Runner. Only the exact plugin and tool pair can receive raw data through these hooks. A tool copy or a new plugin instance needs a fresh grant.

Runner selects wrappers after approval and input guardrails. If you remove the cache grant before then, an approved lookup can still reach the backend and incur a charge. To stop a lookup, return `PluginDecision.DENY` from `check_tool` or reject its approval request.

During a wrapped lookup, Runner checks the grant again before passing a raw result or exception to the plugin. Revocation cannot undo a completed read or erase the plugin's memory. Install only packages you trust with your app's Python privileges.

Check which inputs determine the result. For example, a supplier might apply a coupon inside its own callback. If the arguments and your scope function can't distinguish the discounted price, leave this lookup uncached.

## Decide who may share an answer

Two suppliers can both call their tool `lookup`. The example keeps their results separate using `(call.tool_key, reader, call.arguments)`. A copy of a tool gets a fresh key. Keep the actual `tool_key` in your worker's cache. Memory addresses can be reused, and two keys can have the same hash.

Use `ReadScope(tenant, permission)` for the reader. Include the user in `permission` if the price is personal. Change the revision to stop reusing an old entry.

Keep the authenticated account fixed for the whole visit. Supply it again on resume. Returning `None` from the scope function runs the body uncached.

If the scope differs when a cacheable lookup returns, the cache withholds the answer and Runner raises `PluginError`. Before retrying, verify the signed-in account and check whether the first lookup was billed.

Two simultaneous misses or recursive visits can each pay for a read. The last result stored for a key can be an older price. If the service reads a specific catalog revision, include it in the scope. Leave this lookup uncached if the customer always needs the latest price.

Use a raw return value that supports `copy.deepcopy`. The cache stores it before the supplier sanitizes the answer. It can retain a raw price even if validation fails. Each instance holds up to 128 entries and reuses them for 60 seconds after insertion. Set `max_entries` and `ttl_seconds` to change those limits. Expired entries can stay in memory until eviction or disposal.

## Add a formatter

Put a cache in `around_handler` and a formatter in `around_call`. Grant each access to the lookup. The example reverses their install order before Harbor's second visit. The formatter applies the new window to the same cached entry.

Both hooks run inside the decorated function, after input validation. Native approvals, supplier callbacks, validation, and tool guardrails still apply. Plugins add no validation pass. The Runner checks the supplier's final value again when it serializes the result. A Pydantic model-level validator can run at both stages, even without plugins.

If the supplier's callback never invokes the decorated function, these hooks never run. Provider-hosted tools have no local body to replace.

The supplier's async lookup stays in its original task, and a synchronous lookup uses the supplier's Python context in a worker thread. If a plugin sets its own timeout around `await next_()`, that timeout can expire while the supplier continues the lookup. Check the bill before retrying, even if Runner withholds the result.

## Check whether a supplier's wrapper supports a grant

Suppose a supplier copies one decorated price lookup to use for both menu prices and wholesale costs. During a menu call it forwards the SDK context to its wholesale invoker. With a grant on the menu tool, Runner raises `PluginError` before that lookup. The author sees no wholesale cost. Leave the grant off this tool unless the supplier can use separate decorated functions for the two lookups. Each can then have its own grant.

For a queued lookup, try your planned grant in the supplier's sandbox. The supplier needs to [forward the caller's Python context with each selected invoker](../README.md#if-your-supplier-queues-tool-calls). Your receipt logger can then attach the customer's account and trace to the lookup. If the supplier's queue cannot do this, leave that lookup uncached. Runner can still request finance review before calling the local tool.

Runner raises `PluginError` if another request tries to use the grant. Returning from the supplier's callback also closes the ticket. Check the supplier's records before retrying either error. For example, the supplier may have charged for a label before queueing the lookup. That charge can stand even if no cache event was emitted.

To test a shared queue with two shops, run `python -I tests/parcel_collection.py` from this example directory in your installed environment. [Hill's clerk handles Harbor's ticket](tests/parcel_collection.py) before Hill asks for its own collection code twice. Check that Hill receives its own code on both visits with one backend read.

On a second worker, import the supplier's tool and grant that exact object. A serialized tool cannot prove which decorated invoker its callback will use.

## Find which lookup hit the cache

Two parts can cost the same even if only one price came from the backend. When your native hooks see the lookups, you can tell them apart with tracing off.

1. In your app's `on_tool_start` hook, check that the context is an `agents.tool_context.ToolContext`. In app memory, record `calls[context.invocation_id] = context.tool_call_id`.
2. Collect `RunConfig.on_plugin_event` records separately. Match each cache `around_handler` event to a call using `event.invocation_id`.
3. Look at the action for that call. A hit reports `body_replaced`. A fresh read reports `body_returned` when the lookup function returns.

The supplier can still reject the value. On success, `on_tool_end` receives the final result. Each dispatch gets a fresh ID, including after resume. Approval decisions have no dispatch ID.

If you configure the specialist that performs the lookup, record the invoice in the hook you pass to `specialist.as_tool(..., hooks=...)`. With only the outer hook, you can receive the lookup event without seeing its invoice.

A resumed delegation skips the outer `on_tool_start`. A successful `on_tool_end` can identify that attempt. If the delegation pauses again or disconnects, you may have no matching native hook. Check the supplier's ledger before retrying.
