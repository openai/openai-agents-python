# Build plugins for a private installation

Use this example when two SDK builds report the same version but support different plugin features. A package manager can accept the earlier SDK even though it lacks the assistant filter. The private build gives the SDK a local version, `0.28.0+plugins.d.2`. Each plugin requires that exact build. The independent lookup tool keeps its original dependency.

## Build and test

From the repository root, use Bash, uv and Python 3.10 or later. Choose a new output directory. Allow access to your approved source for build and SDK dependencies. The script installs private packages from the local wheel directory. It uses synthetic replies and a local trace processor. Run it in a test environment that allows local tracing. No API key is required.

```bash
out=$(mktemp -d)/plugins
bash examples/plugins/private/verify.sh "$out"
python3 -I examples/plugins/private/inspect_packages.py "$out/wheels"
```

The [build script](build.sh) changes the SDK and plugin versions in temporary copies. The [handoff plugin](author-kit/README.md) declares its own private requirement. The [verification script](verify.sh) installs six wheels in a temporary environment, runs the author and app tests, and checks that the handoff limit works with two model edits. It also checks that the SDK rejects an incompatible plugin API before calling the model.

| File in the output directory | What to check |
| --- | --- |
| `private-proof.json` | The assistant filter masks a split value in both text and refusals. The client, app and SQLite see the masked reply. The generation span omits model inputs and outputs. |
| `responses.jsonl` | Four Responses API cases cover ordinary and streaming replies and refusals. Without an app handler a refusal raises a masked error. |
| `client-only.json` | This separate example keeps the original synthetic value in the app and store. It records cache calls, provider requests, plugin changes and a conflict. |

Read the [app guide](../README.md) for the privacy boundary, configuration and upgrade example. Use the wheels from this private build when following its installation steps.

To work through the author example with the directory layout in its README, run `bash build.sh wheels` from `examples/plugins/private/`. Use a new directory so the installer cannot select a wheel left by an earlier build.

## Install one plugin in an existing app

In a disposable copy of your environment with the SDK dependencies installed, ask pip to find the redactor and its SDK in the same directory. First check the wheel metadata and source. Plugins run with your app's privileges.

```bash
python -m pip install --no-index --find-links "$out/wheels" 'demo-redact==1.1.0+plugins.d.2'
python -m pip check
python -I examples/plugins/private/responses_probe.py
```

With uv, use `uv pip install` and `uv pip check` in the active environment. If your lock file fixes the SDK to an incompatible build, update the lock after reviewing the dependency change.

To check how pip and uv handle an incompatible SDK, pass a trusted earlier SDK wheel as the second argument. For example, build the original wheel from this repository's history.

```bash
base=$(mktemp -d)
git archive b07ee0930a2a070d1cc4935478d049fd556e3b44 | tar -x -C "$base"
uv build --wheel "$base" --out-dir "$out/original"
bash examples/plugins/private/compatibility.sh "$out/wheels" "$out"/original/openai_agents-*.whl
```

Each installer should reject all four private plugins when only the earlier SDK is available. The script then makes the full wheel directory available, installs the redactor by name, and verifies the filtered results.

The script installs a private build of the broken turn plugin. Version `1.0.0+plugins.d.2` adds the instruction to the first turn. Version `1.0.1+plugins.d.2` fixes the bug and adds it to the requested second turn. The script checks the observed instructions and compares all other package versions after installation, upgrade and removal.

These versions identify this private snapshot. For another build, give changed distributions a fresh version and update the required SDK version in each dependent package. Keep private wheels on your own index or in an approved directory.
