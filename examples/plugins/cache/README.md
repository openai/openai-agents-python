# Cache authorized reads

`openai-agents-read-cache` is a first-party example for Python plugin API 1. Use it for small, pure function-tool reads on one event loop. The cache uses only the public SDK. Install this checkout's SDK and cache wheels before the following setup.

```python
from openai_agents_read_cache import Scope, read_cache

from agents import RunConfig

reads = []
cache = read_cache(
    reads,
    authorize=lambda call: call.context.scope(),
    is_success=lambda value: value.startswith("item:"),
)
config = RunConfig(plugins=[cache])
```

Give each run an authenticated context. Implement `scope()` in your app: return `Scope(tenant, access)` or `None` to deny. Use a stable, nonempty tenant ID from the app, never from tool arguments. Include the principal, current grants and data revision in `access` whenever they affect the result. Include any other context the tool reads. If you cannot determine the complete scope, do not cache the tool.

Append the exact same tool object to both `agent.tools` and `reads` before the run. The cache passes other tools through unchanged. Keep the allowlist and each call's authenticated identity stable while running. Authorize at the backend as well: uninstalling a cache must not grant access.

Use an immutable grant snapshot for both the backend read and the cache key. If the backend checks live grants instead, include a never-reused grant revision in `access`. Change that revision on every permission change, even when restoring a previous role. Otherwise a reader could gain admin access and lose it during one read. The cache would see the same reader scope twice, despite receiving admin data. Skip caching if neither guarantee is available.

The SDK checks approvals and input guardrails first. The cache checks the scope on every call. It checks again after waiting for another read or the backend. A denial or change fails the call. The cache neither stores nor returns the new value.

Entries use tool identity, scope and the original argument string. Different JSON formatting can cause misses. The first wrapper is outermost. Put this cache last among tool wrappers so a hit does not skip other checks.

Only successful strings belong in the cache. Set `is_success` to recognize your backend's positive result format. Prefer tools that raise on failure instead of returning error text. The SDK runs output guardrails after the cache, even for hits. An output denied by a guardrail can still be in memory. Never cache data you cannot retain there.

Each instance holds up to `max_entries=128` results and reuses them for `ttl_seconds=30` by default. Expiry prevents reuse, not immediate deletion. Drop the instance to discard its entries. Create a new instance when changing a tool's behavior or access policy. There is no shared store across event loops, processes or machines.
