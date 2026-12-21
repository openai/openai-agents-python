# Cache a tool result and check access on every read

An inventory app can reuse a stock count and still control who can see it. The [cache plugin](cache_plugin/src/agents_read_cache/__init__.py) and the warehouse team's [lookup plugin](lookup_plugin/src/warehouse_lookup/__init__.py) build as separate wheels. Each depends only on the Agents SDK. The lookup tool works unchanged with or without the cache.

## Run the example

Use Python 3.10 or later, `uv`, and an SDK checkout that includes `agents.plugins` API version 1. Both wheels pin `openai-agents==0.28.0` to match this checkout. That version number alone does not guarantee that a PyPI build includes the plugin API.

From the repository root, build all three wheels and install them in a temporary environment. These commands use the repository lockfile for SDK dependencies. Setup may need network access. The app and tests use synthetic data, run `ScriptedModel` through the real `Runner`, and disable tracing. They need no credentials or network access.

```sh
unset OPENAI_API_KEY
work=$(mktemp -d)
example=examples/plugins/cache
UV_PROJECT_ENVIRONMENT="$work/venv" uv sync --frozen --no-dev --no-install-project
uv build --wheel --out-dir "$work" .
uv build --wheel --out-dir "$work" "$example/cache_plugin"
uv build --wheel --out-dir "$work" "$example/lookup_plugin"
py="$work/venv/bin/python"
uv pip install --python "$py" --no-deps "$work"/*.whl
uv pip check --python "$py"
uv run --no-project --python "$py" python "$example/app.py"
uv run --no-project --python "$py" python -m unittest discover -s "$example" -p checks.py -v
```

The first two requests share one backend read. The next request comes from another tenant. Revoking the first user's access blocks the next request even though the cache still holds the value.

```text
First read {'available': 7}
Repeat {'available': 7}
2 authorization checks, 1 backend read
Other tenant {'available': 19}
After revocation Access denied.
4 authorization checks, 2 backend reads
Cache removed {'available': 21}
```

## Adapt the cache to your app

In [app.py](app.py), `build_agents` installs the cache before the lookup with `with_cache = install_plugins(original, cache)`. It then adds the tool with `install_plugins(with_cache, lookup)`. To remove the cache, the app calls `install_plugins(original, lookup)`. Both calls leave the original agent unchanged. The backend enforces the app's permissions even when the cache is absent.

- Select read-only tools by exact `(namespace, name)` pairs. For a bare tool use `(None, "lookup_stock")`. For an explicit namespace use a pair like `("warehouse", "lookup_stock")`. For a top-level tool with `defer_loading=True`, repeat its name as the namespace, as in `("lookup_stock", "lookup_stock")`. A bare tool with the same name needs its own entry. The cache rejects `*`. It passes unmatched calls through without calling `authorize`. Never cache a write or a tool that must run on every call.
- Pass an async `authorize(call)` callback. It checks current permissions and returns a `CacheScope` with the tenant, principal, and policy version. Return `None` to deny access before the cache lookup or backend read. The model supplies only the product code. The app gets the user's identity from trusted run context and controls credentials and approvals.
- Include every permission that affects the result in the scope. Change the policy version when access changes. The key also includes the agent name, namespace, tool name, and exact JSON argument string. Different JSON formatting causes a miss.
- Supply an `is_success(value)` predicate for the tool's result format. The example accepts a stock count of zero or more. Tool-specific error strings can look like normal values. The cache skips results with `is_error=True`, exceptions, and values the predicate rejects. Only accept values that are safe to copy and retain in memory. The cache deep-copies values on storage and on each hit.

Keep the tenant and principal stable throughout the invocation. Use an immutable user object like the example. The SDK rejects a replaced tool context or changed call arguments, but it cannot detect edits inside a mutable object. Never switch a context between users during a run.

Use one cache instance per agent configuration and event loop. A cache hit skips later wrappers. Keep mandatory checks in app guardrails or the authorization callback. Concurrent reads for the same key wait for the first read and check access again before reusing its result. If that read fails or gets cancelled, a waiting caller can retry.

The cache holds up to `max_entries` results (128 by default) and evicts the least recently used entry. Entries have no time limit. When stock changes, create a new cache instance or use the uncached agent for a fresh count.
