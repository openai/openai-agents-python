# Cloud Sandbox Extension Examples

These examples are for manual verification of the cloud sandbox backends that live under `agents.extensions.sandbox`.

They intentionally keep the flow simple:

1. Build a tiny manifest in memory.
2. Create a `SandboxAgent` that inspects that workspace through one shell tool.
3. Run the agent against E2B, Modal, Daytona, Cloudflare, Blaxel, or Vercel.

All of these examples require `OPENAI_API_KEY`, because they call the model through the normal `Runner` path. Each cloud backend also needs its own provider credentials.

## Migrating from Runloop

Runloop support has been removed from `openai-agents`. Imports from `agents.extensions.sandbox.runloop` and Runloop exports from `agents.extensions.sandbox`, including `RunloopSandboxClient`, no longer work. Applications that still need Runloop can stay on a previously released compatible version while migrating.

The [Modal example](#modal) uses `ModalSandboxClient` and `ModalSandboxClientOptions` from `agents.extensions.sandbox`. Install `openai-agents[modal]`, configure Modal authentication, and set an app name. Replace the client and options in `SandboxRunConfig`, and adapt provider-specific mounts and platform operations. `ModalCloudBucketMountStrategy` provides native cloud bucket mounts; review and test its provider-specific behavior and credentials for your workload.

Before switching, preserve any data you need from existing Runloop sandboxes. Runloop sandbox IDs, snapshots, and session state are provider-specific; do not assume Modal can resume them. Create a new Modal sandbox and restore the data through a supported mechanism.

## E2B

### Setup

Install the repo extra:

```bash
uv sync --extra e2b
```

Create an E2B account, create an API key, and export it as `E2B_API_KEY`.
The official setup docs are:

- <https://e2b.dev/docs/api-key>
- <https://e2b.dev/docs/quickstart>

Export the required environment variables:

```bash
export OPENAI_API_KEY=...
export E2B_API_KEY=...
```

### Run

```bash
uv run python examples/sandbox/extensions/e2b_runner.py --stream
```

Useful flags:

- `--sandbox-type e2b_code_interpreter`
- `--template <template-name>`
- `--timeout 300`
- `--pause-on-exit`

The example defaults to `e2b`, which provides a bash-style interface. Use `e2b_code_interpreter` for a Jupyter-style interface.

## Modal

If you want the same explicit session lifecycle shown in `examples/sandbox/basic.py`, that example now accepts
`--backend modal` and reuses the same streamed tool-output flow:

```bash
uv run python examples/sandbox/basic.py \
  --backend modal
```

The dedicated script below stays as the smaller extension-specific example.

### Setup

Install the repo extra:

```bash
uv sync --extra modal
```

Authenticate Modal with either CLI token setup or environment variables. The
official references are:

- <https://modal.com/docs/reference/cli/token>
- <https://modal.com/docs/reference/modal.config>
- <https://modal.com/docs/guide/sandbox>

If you want to configure credentials directly from the CLI:

```bash
uv run modal token set --token-id <token-id> --token-secret <token-secret>
```

Or export environment variables for the current shell:

```bash
export OPENAI_API_KEY=...
export MODAL_TOKEN_ID=...
export MODAL_TOKEN_SECRET=...
```

### Run

```bash
uv run python examples/sandbox/extensions/modal_runner.py \
  --app-name openai-agents-python-sandbox-example \
  --stream
```

Useful flags:

- `--workspace-persistence tar`
- `--workspace-persistence snapshot_filesystem`
- `--workspace-persistence snapshot_directory`
- `--sandbox-create-timeout-s 60`
- `--native-cloud-bucket-secret-name my-modal-secret`

`app_name` is required by `ModalSandboxClientOptions`, so the example makes it an explicit CLI flag instead of hiding it.

Modal sandboxes also support native cloud bucket mounts through `ModalCloudBucketMountStrategy` on `S3Mount`, `R2Mount`, and HMAC-authenticated `GCSMount`.

For native cloud bucket testing, you can either export raw credential environment variables or pass `--native-cloud-bucket-secret-name` to reuse an existing named Modal Secret instead.

## Cloudflare

### Setup

Install the repo extra:

```bash
uv sync --extra cloudflare
```

Export the required environment variables:

```bash
export OPENAI_API_KEY=...
export CLOUDFLARE_SANDBOX_WORKER_URL=...
```

If your Cloudflare Sandbox Service worker requires bearer auth, also export:

```bash
export CLOUDFLARE_SANDBOX_API_KEY=...
```

### Run

```bash
uv run python examples/sandbox/extensions/cloudflare_runner.py --stream
```

Useful flags:

- `--stream` -- stream model output to the terminal.
- `--demo pty` -- run a PTY demo (interactive Python session with `tty=true`).
- `--skip-snapshot-check` -- skip the stop/resume snapshot round-trip verification.
- `--native-cloud-bucket-name <bucket>` -- mount an R2/S3 bucket via `CloudflareBucketMountStrategy`.
- `--native-cloud-bucket-endpoint-url <url>` -- optional S3 endpoint URL.
- `--api-key <key>` -- bearer token for the worker (or set `CLOUDFLARE_SANDBOX_API_KEY`).


Cloudflare sandboxes support native cloud bucket mounts through `CloudflareBucketMountStrategy` on `S3Mount`, `R2Mount`, and HMAC-authenticated `GCSMount`.

## What to expect

Each script asks the model to inspect a small workspace and summarize it. A
successful run should:

1. Start the chosen cloud sandbox backend.
2. Materialize the manifest into the sandbox workspace.
3. Call the shell tool at least once.
4. Print either streamed text or a final short answer about the workspace.

These examples are not live-validated in CI because they depend on external cloud credentials, but they are shaped so contributors can verify backend behavior locally with one command per provider.

## Vercel

### Setup

Install the repo extra:

```bash
uv sync --extra vercel
```

Export the required environment variables:

```bash
export OPENAI_API_KEY=...
export VERCEL_OIDC_TOKEN=...
```

Or use explicit token and scope variables:

```bash
export OPENAI_API_KEY=...
export VERCEL_TOKEN=...
export VERCEL_PROJECT_ID=...
export VERCEL_TEAM_ID=...
```

### Run

```bash
uv run python examples/sandbox/extensions/vercel_runner.py --stream
```

Useful flags:

- `--workspace-persistence tar`
- `--workspace-persistence snapshot`
- `--runtime node22`
- `--timeout-ms 120000`

The Vercel example stays on the non-PTY path on purpose. It covers command execution, workspace materialization, and persistence verification without depending on interactive websocket support.

## Daytona

### Daytona Cloud v2

For CPU sandboxes on new Daytona accounts, install the base Agents SDK and `daytona>=2.20,<3` in a separate environment. The `daytona` extra pins the incompatible 0.x package. Set `DAYTONA_API_KEY` and `OPENAI_API_KEY` in the environment.

Use one client per event loop. Set `timeout_seconds` long enough for the run and workspace persistence. The inherited wall-clock lifetime can be as short as five minutes. Expiry can interrupt the run before the workspace is saved. The idle timeout (`auto_stop_interval`, in minutes) does not extend this lifetime.

```python
from agents import RunConfig, Runner
from agents.extensions.sandbox.daytona import DaytonaV2SandboxClient, DaytonaV2SandboxClientOptions
from agents.sandbox import SandboxAgent, SandboxRunConfig


async def run_on_daytona(agent: SandboxAgent, question: str):
    async with DaytonaV2SandboxClient() as client:
        options = DaytonaV2SandboxClientOptions(timeout_seconds=1800)
        config = SandboxRunConfig(client=client, options=options)
        return await Runner.run(agent, question, run_config=RunConfig(sandbox=config))
```

The client uses the platform default Linux image unless you supply a registry reference in `image` or a registered image name in `sandbox_snapshot_name`. By default the runner deletes the sandbox on exit. Set `pause_on_exit=True` to retain its disk across stop and start. Retained resources can incur charges. Use the original client for custom API URLs, existing v0 sessions and `DaytonaCloudBucketMountStrategy`.

Serialize runs that resume the same saved session. Each returned session owns the sandbox and can stop or delete it. Concurrent starts can raise a Daytona conflict. To manage the lifecycle yourself, pass a live session through `SandboxRunConfig(session=...)`.

Daytona v2 buffers up to 1 MiB of unread output per shell process, including output received while a tool call waits. If the next chunk would exceed that limit, the SDK stops reading and attempts to delete the process. Direct PTY calls raise a non-retryable `ExecTransportError`. The `exec_command` and `write_stdin` tools report the limit to the model without automatically repeating the command. `max_output_tokens` only limits the text returned to the model.

For large results, redirect output to a file and read it in smaller portions. Daytona's process log can discard the oldest output, so even a successful `session.exec()` can return only the tail.

### Daytona v0 setup

Install the repo extra:

```bash
uv sync --extra daytona
```

Export the required environment variables:

```bash
export OPENAI_API_KEY=...
export DAYTONA_API_KEY=...
```

### Run the v0 example

```bash
uv run python examples/sandbox/extensions/daytona/daytona_runner.py --stream
```

## Blaxel

### Setup

Install the repo extra:

```bash
uv sync --extra blaxel
```

Create a Blaxel account and get an API key. The official docs are:

- <https://docs.blaxel.ai>
- <https://app.blaxel.ai>

Export the required environment variables:

```bash
export OPENAI_API_KEY=...
export BL_API_KEY=...
export BL_WORKSPACE=...
```

### Run

```bash
uv run python examples/sandbox/extensions/blaxel_runner.py --stream
```

Useful flags:

- `--image blaxel/py-app`
- `--region us-pdx-1`
- `--memory 4096`
- `--ttl 1h`
- `--pause-on-exit`
- `--skip-snapshot-check`

The runner also includes standalone demos for individual features. Pass
`--demo <name>` to run one:

- `pty` -- agent-driven interactive Python session via PTY
- `drive` -- [Blaxel Drive mount](https://docs.blaxel.ai/Agent-drive/Overview) (persistent storage, requires `--drive-name`)

Blaxel sandboxes support cloud bucket mounts (S3, R2, GCS) through `BlaxelCloudBucketMountStrategy` and persistent drive mounts through `BlaxelDriveMountStrategy`. See the [Blaxel Drive docs](https://docs.blaxel.ai/Agent-drive/Overview) for details.

## Author an external provider

The [external provider package](../external_provider/README.md) demonstrates a separately installable Docker-backed client and a deterministic Runner demo. It shows client injection and options registration without adding the package to the SDK.
