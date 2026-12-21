# Cache authorized tool reads

Use `openai-agents-tool-cache` for read-only functions that return plain strings. Two calls can share a result only when the tool object, exact argument string, tenant, and permission match. The SDK checks approvals and tool input guardrails before each cache lookup. It checks output guardrails even on hits.

## Install and test

Use Python 3.10 or later and `uv`. Run these commands from the SDK repository root on this branch. The cache requires the private 0.28.1.dev1 SDK wheel. The PyPI release at 0.28.0 lacks the plugin API. Before publishing, require the first SDK release that supports plugin API 1.

```sh
uv run --no-project python examples/plugins/build_preview.py --out-dir .tmp/cache-dist
uv build examples/plugins/tool_cache --out-dir .tmp/cache-dist
uv venv .tmp/cache-test
uv pip install --python .tmp/cache-test/bin/python \
    .tmp/cache-dist/openai_agents-0.28.1.dev1-py3-none-any.whl \
    .tmp/cache-dist/openai_agents_tool_cache-0.1.0.post1-py3-none-any.whl pytest pytest-asyncio
uv run --no-project --python .tmp/cache-test/bin/python python -m pytest -q examples/plugins/tool_cache/tests
```

The tests use a scripted model and synthetic data. They need no API key. They check that repeated reads share one backend call, even when they overlap. A different tenant must get its own result. See the [app example](../README.md) to combine the cache with other plugins. The `openai.tool-cache` entry in `openai_agents.plugins.v1` identifies the factory.

## Add the cache to an existing agent

Pass this helper your agent, its `lookup` tool, and a `current_identity` callback. The callback returns the caller's tenant and permission. Create the plugin once and reuse the returned agent across runs.

```python
from agents_tool_cache import ReadScope, cache_reads


def with_cache(agent, lookup, current_identity):
    def scope(ctx, call):
        if not call.matches(lookup):
            return None
        tenant, permission = current_identity()
        return ReadScope(tool=lookup, tenant=tenant, permission=permission)

    return agent.clone(plugins=[*agent.plugins, cache_reads(scope)])
```

Bind the authenticated tenant and permissions to each request, including when you resume a run. Never trust tool arguments or saved state for identity. Include the user ID in `permission` for user-specific data and change it when access changes. Keep the scope callback free of side effects. The cache checks it again after waiting for another read and before saving a result. If the scope changes during a read, the cache returns the fresh result without saving it.

The app must enforce access before the cache, for example with a tool input guardrail. Returning `None` skips caching and runs the tool. Hits skip the tool body and any inner wrappers. Only cache tools without side effects. The key must cover every input that affects the result. Avoid tools that turn errors into ordinary strings. The cache skips SDK error results but cannot identify a custom error message.

Each plugin instance keeps up to 128 results in memory for reuse within 60 seconds. Set `max_entries` and `ttl_seconds` in `cache_reads` to change those limits. The cache stores arguments and raw results before output guardrails run. Only opt in if the app can retain that data, even if a guardrail blocks delivery. Expiration stops reuse. Entries can remain in memory until the cache replaces them or you discard the plugin.
