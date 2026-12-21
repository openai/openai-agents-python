# Add a record lookup

The `agents-example-lookup` package contributes a function tool. Supply an async function that takes your app's authenticated context and a record key. The model can provide only the key. The SDK pauses before each lookup so the app can approve or reject it.

Run these commands from the SDK repository root with Python 3.10 or later and `uv`. Install this checkout for plugin API 1. The published SDK with the same version lacks that API.

```sh
uv build examples/plugins/lookup --out-dir dist/lookup
uv run --no-project --with . --with ./dist/lookup/agents_example_lookup-1.0.0-py3-none-any.whl \
    python -m unittest discover -s examples/plugins/lookup/tests
```

The [standalone test](tests/test_lookup.py) runs the tool with no other extensions. The [app](../combine.py) installs the same wheel after a cache and still checks approval on every call. Enforce access in the app before the handler runs. A wrapper can skip the handler.
