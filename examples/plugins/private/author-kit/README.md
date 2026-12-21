# Limit agent transfers

Use this plugin when an agent can route a request back to a previous agent. The app sets a limit for each call to the runner. The plugin raises `PluginError` before the next transfer would exceed that limit. The previous model call has already run. Use the SDK's `max_turns` to bound model turns.

Start in `author-kit/` with an active, clean Python 3.10 or newer environment. Use the matching SDK and plugin wheels from the private bundle.

```sh
uv pip install ../wheels/openai_agents-*.whl
uv pip install --no-index ../wheels/example_agents_handoff_limit-*.whl
python -I test_installed.py -v
```

Pass the config to the app's existing call to `Runner.run` or `Runner.run_streamed`.

```python
from agents import RunConfig
from handoff_limit import limit_handoffs

config = RunConfig(plugins=[limit_handoffs(2)])
```

The factory captures the limit. The callback keeps its counter in `ctx.state` so concurrent requests do not share a count. Resume starts another invocation with a fresh counter. Keep durable quotas and approval decisions in the app. This plugin counts selected transfers, including any that later fail. It cannot undo previous tool calls.

To adapt it, change the distribution name and entry point in `pyproject.toml`, the package import and the name passed to `version()`, then give your plugin a unique name. Update the test to assert what a caller sees. The entry point allows metadata inspection without executing other packages. Install only code you trust.

## Build your own wheel

The private manifest pins the SDK because earlier builds lack required APIs. From this directory, run these commands in a clean environment that has the SDK installed.

```sh
uv build --wheel --out-dir release
uv pip install --no-index release/*.whl
uv pip check
python -I test_installed.py -v
```

Use an empty release directory for each build. Test the wheel in an environment without your source directory on the import path. To rebuild the SDK and all the examples together, run `bash build.sh rebuilt` from the bundle root.
