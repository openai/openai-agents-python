# Cache a catalog lookup

A customer looks up Harbor's sea blue mug. The first time, the pickup window is 9 to 11. On their next visit, it's 2 to 4. Cache the catalog lookup and let a second plugin add the current pickup time on each visit.

**Which parts of your lookup can the shop skip?** A hit skips the whole function body, including any private calls it makes. Leave the tool uncached if its body authorizes the customer or writes a required audit record. A native tool input guardrail can check access on every visit.

If you're here to format a receipt, [check which reply the customer sees](protected_replies.md#format-an-email-confirmation) before granting a plugin access to the lookup.

## Try the cache

Activate a fresh virtual environment and start in the [matching SDK release source](packages.md#find-the-matching-sdk-release).

```sh
python -m pip install . ./examples/plugins/tool_cache
python -m pip check
```

The installed example makes two visits for the Harbor shop and one for the Hill shop. It runs locally without an API key.

```sh
python -I -m agents_tool_cache
```

```text
Harbor | Sea blue mug | pickup 9 to 11 | 1 backend read
Harbor | Sea blue mug | pickup 2 to 4 | 1 backend read
Hill | Moss green mug | pickup 4 to 6 | 1 backend read
The supplier logged all 3 visits and hid the warehouse bin.
It validated the pickup time once per visit.
```

The last column counts reads for that shop. Harbor's two visits cost one catalog read. Hill made its own read and showed its own mug.

Try the same two successive visits in your supplier's sandbox. Check the bill for one catalog read and the service's access log for both visits. If the audit happens inside the lookup body, the second visit can be missing even when the supplier's outer wrapper authenticated you both times.

These visits are consecutive. The cache shares completed answers. If another customer asks for the mug while the first lookup is running, **the backend can bill for both reads**.

**Could a timeout double your bill?** Try a miss where the service charges a 35p fee for a quote just before the supplier's deadline. Granting the cache or a formatter adds a wait before the supplier gets the receipt. If the supplier times out and buys a backup quote, the displayed price can stay the same while your fees rise to 70p. Compare invoices with and without each grant. Leave the tool ungranted if the supplier can't prevent the second charge.

## Use it with your tool

### Do you need to grant access?

If you're adding “Keep this until pickup” to an assistant's confirmation, [edit the reply](protected_replies.md#format-an-email-confirmation). If your app displays the tool result directly, format that display in the app. Both options leave the tool unwrapped.

Grant access when you've audited what a specific wrapper can read, store and skip. It can see raw arguments and results, including private fields that validation later strips.

**Check the supplier's deadline.** Even a wrapper that just awaits `call_next()` can delay a tool's return. Suppose a vendor buys postage, but its supplier times out waiting for the receipt. The supplier's retry can buy postage a second time. Try this case against the service's test ledger before enabling a grant.

### Try it on an audited lookup

Use the exact decorated lookup the shop audited as `catalog_lookup`. In this example, the shop's authenticated context supplies the tenant and permission revision. Both are nonblank strings.

Use the account the supplier actually priced for. A formatter can set a login `ContextVar` to its printer account while the supplier still sees Harbor's login. A cache keyed on that shared printer account can show Harbor's price to Hill. The installed demo takes its key from the same frozen `Visit` as the supplier's access check. Leave the tool uncached if you can't identify that account.

```python
from dataclasses import replace

from agents.plugins import ToolGrant
from agents_tool_cache import ReadScope, cache_reads


def scope(ctx, call):
    return ReadScope(tenant=ctx.context.tenant, permission=ctx.context.permission_revision)


cache = cache_reads(scope, ttl_seconds=60)
config = replace(
    settings,
    plugins=[*settings.plugins, cache],
    plugin_tool_grants=[*settings.plugin_tool_grants, ToolGrant(cache, catalog_lookup)],
)
```

Reuse this cache instance across visits. Pass `config` on the outer run. Each grant names one plugin instance and one tool. A delegated agent's settings cannot widen it.

If your supplier forwards calls to a worker queue, [check that the plugin runs on behalf of the right caller](authoring.md#what-if-the-supplier-queues-calls) before granting access.

Give callers the same scope only if they may share the answer. Include the user if the price is personal. Return `None` from `scope` to run the lookup without reading or updating the cache. Test a second tenant and a customer whose access you've revoked.

Give the cache and the service the same authenticated tenant and permission revision for the whole lookup. The cache checks the scope again before returning a cacheable answer. If the two scopes differ, it withholds the answer even if the service has already billed the read.

Two simultaneous misses or recursive visits can each pay for a read. The last lookup to store its answer can cache an older price. If your service reads a specific catalog revision, include it in the scope. Leave the tool uncached if the customer always needs the latest price.

### Can two suppliers both name their tool `quote`?

Yes. Switch from one audited lookup to the other. You should see a new read on the second supplier's bill, even if the caller and the inputs are the same. A copy of a tool also needs its own grant and makes its own read.

The example keys each answer by `(call.tool_key, reader, call.arguments)`. To write your own cache, use the [tool key](../ref/plugins.md#agents.plugins.ToolInvocation.tool_key) itself as part of the dictionary key. It's only meaningful in this process. Keeping it doesn't keep the tool alive or grant access to it.

If a supplier changes an existing tool in place, its key and your grant can both stay valid. Audit the changed lookup and start with a fresh cache.

### What happens if a worker forgets the grant?

Without an exact grant, the Runner skips that plugin's `around_handler` and `around_call` for the tool. This also applies to a plugin in `RequiredChecks`. Its checks still run. Supply the grants again on each worker.

Suppose your own lookup returns `Blue mug in warehouse bin A7`. You installed a formatter to hide the bin. If the worker forgets its grant, the caller's tool output and the next model request can both include `A7`, even if the final answer just says “Mug found.”

To keep the bin out of the tool reply, attach a [native tool output guardrail](../guardrails.md#tool-guardrails) to the lookup. The linked `redact_output` example looks for `sk-`, so it would let `A7` through. If this lookup should return only the string `Blue mug`, use `if text != "Blue mug":` as the condition. The public label passes, and `reject_content(...)` supplies a safe message for any other result, including on a cache hit.

If even the cache must never see the bin, have the catalog service omit it from its response.

## Why the pickup time still changes

| Wrapper | What runs on a hit |
| --- | --- |
| `around_handler` | The cache returns its stored answer. On a miss it awaits `call_next()` once. Only one plugin per tool can replace the body. |
| `around_call` | The pickup formatter awaits `call_next()` exactly once, then formats the answer. It needs its own grant. These wrappers run outside the cache in either installation order. |

The Runner awaits both hooks, even on a hit. To return a stored value directly, use `async def`. A plain `def` must return an awaitable. For a working formatter and its grant, open `examples/plugins/tool_cache/src/agents_tool_cache/__main__.py` in your release source.

Multiple `around_call` wrappers enter in list order and return in reverse order. Await `call_next()` in the wrapper's own task. For example, if you acquire a permit before the lookup, you can release it in `finally` even when the lookup fails. Catching a supplier exception and returning a fallback won't clear the failure.

!!! note "Where do these wrappers run?"

    They run inside an inspectable decorated function. The wrappers run in a separate task. An async lookup keeps its usual task. If a plugin opens a trace span around `call_next()`, it can time the lookup. The supplier's database span keeps its original parent.

If the plugin sets its own timeout around `await call_next()`, that timeout can expire while the supplier continues its work. Check its ledger before retrying.

The supplier's wrappers, approvals, and guardrails still run. Native validation applies on hits too, with no extra validation due to plugins.

Raw arguments and results can contain fields validation removes. This cache can retain an answer that later fails validation. Enable it only where that retention is acceptable. A cache author owns tenant isolation and invalidation.

## Build a wheel to deploy

Build from the same release directory.

```sh
python -m pip wheel --no-deps --wheel-dir dist ./examples/plugins/tool_cache
```

The `openai_agents_tool_cache` wheel in `dist/` is ready to install on another compatible worker. Keep your [app's SDK pin](packages.md#install-in-an-existing-app) when installing it.
