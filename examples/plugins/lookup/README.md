# Add a record lookup

The `agents-example-lookup` package contributes a function tool. Supply an async function that takes your app's authenticated context and a record key. The model can provide only the key. The SDK pauses before each lookup so the app can approve or reject it.

Run these commands from the SDK repository root with Python 3.10 or later and `uv`. Use the private SDK wheel for plugin API 1. The published 0.28.0 SDK lacks that API.

```sh
uv run --no-project python examples/plugins/build_preview.py --out-dir dist/sdk
uv build examples/plugins/lookup --out-dir dist/lookup
uv run --no-project --with ./dist/sdk/openai_agents-0.28.1.dev1-py3-none-any.whl \
    --with ./dist/lookup/agents_example_lookup-1.0.0.post1-py3-none-any.whl \
    python -m unittest discover -s examples/plugins/lookup/tests
```

The [standalone test](tests/test_lookup.py) runs the tool with no other extensions. The [app](../combine.py) installs the same wheel after a cache and still checks approval on every call. Enforce access in the app before the handler runs. A wrapper can skip the handler.
