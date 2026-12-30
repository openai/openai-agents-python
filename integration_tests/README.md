# Packaged integration tests

These tests exercise the exact wheel produced by `uv build` after installing it into clean virtual environments. The `integration_tests/` directory, repository automation metadata, and local dependency/type-checking caches are excluded from published distributions.

Run the complete release-oriented matrix with:

    test "${OPENAI_API_KEY_SOURCE:-}" = service-account
    make integration-tests

`make integration-tests-release` runs the release-safe live matrix and the local Docker security contract in strict mode, so an unavailable daemon, image, credential, or required capability fails the release gate instead of becoming a skip. The focused `make integration-tests-security` target runs the same wheel and sdist security contract in strict mode without the live provider matrix; the security profile remains separate from the credential-free PR packaging job. The focused `make integration-tests-containers` target runs the packaged Docker sandbox security case together with the Dapr, Redis, and MongoDB service integrations once in a wheel environment. `make integration-tests-nightly` also includes extended capability and transport checks, while `make integration-tests-manual` includes checks reserved for an intentionally configured manual run. Focused entry points are `make integration-tests-packaging`, `make integration-tests-prospective-contract`, `make integration-tests-prospective-platform`, `make integration-tests-security`, `make integration-tests-containers`, `make integration-tests-mcp-v1`, `make integration-tests-core`, `make integration-tests-providers`, `make integration-tests-providers-external`, `make integration-tests-providers-all`, `make integration-tests-realtime`, `make integration-tests-voice`, `make integration-tests-hosted`, and `make integration-tests-extras`. The packaging profile validates the released public API manifest and historical `RunState` corpus from base wheel and sdist environments, then validates the public API again from wheel and sdist environments with the Cloudflare extra installed so dependency-conditional exports are required. The security profile installs the Docker extra for both distribution formats, checks packaged credential redaction, and runs model-controlled environment, filesystem, and process inspection inside a local Docker sandbox through the public `Runner` lifecycle. The containers profile installs the Dapr, Docker, and MongoDB extras plus the pinned Testcontainers dependency without an OpenAI API credential. The MCP v1 profile installs the built wheel with the supported security-patched v1 floor in a clean environment; the regular test job validates the locked MCP v2 dependency.

Release PR preparation updates the rolling API manifest locally rather than in a credentialed GitHub workflow. After the release branch version bump, run `make update-released-api-contract VERSION=<version>`, review and commit the manifest diff, then run `make check-released-api-contract VERSION=<version>` after subsequent rebases. Promotion fails before writing if the candidate breaks the committed released contract. The prospective release-contract job performs this source validation in one dedicated Python process so provider behavior tests cannot change its import graph. Inspectable top-level classes and functions are promoted automatically; documented properties, intended submodule paths, and canonical aliases remain explicit review decisions recorded in the manifest. The packaged profiles remain the artifact-level verification that the committed contract holds for core and policy-declared optional surfaces across wheel, sdist, and supported platforms.

Integration execution is available only through these Make targets and `.github/scripts/run_integration_tests.py`; there is no integration execution skill. When a release review also requires runnable examples, run the relevant `make examples-*` target manually, analyze its completed artifacts with `examples-run-analysis`, and then run the selected `make integration-tests-*` target.

Every integration profile has one credential class. Local-only profiles are `packaging`, `prospective-contract`, `prospective-platform`, `containers`, `security`, `mcp-v1`, and `extras`; the runner removes an inherited `OPENAI_API_KEY` before building distributions or starting child processes for these profiles. Live profiles are `core`, `providers`, `realtime`, `voice`, `hosted`, `full`, `release`, `nightly`, and `manual`; the runner refuses them before any build or child process unless `OPENAI_API_KEY_SOURCE=service-account`. Load the approved service-account environment before invoking a live Make target.

Set `OPENAI_API_KEY` to the approved service-account key and set `OPENAI_API_KEY_SOURCE=service-account` for live OpenAI calls. Override `OPENAI_AGENTS_INTEGRATION_MODEL`, `OPENAI_AGENTS_INTEGRATION_REALTIME_MODEL`, `OPENAI_AGENTS_INTEGRATION_ANY_LLM_MODELS`, and `OPENAI_AGENTS_INTEGRATION_LITELLM_MODELS` when testing different models or configured providers. Provider model lists contain comma-separated adapter model names and require the credentials matching each selected provider. Set `OPENAI_AGENTS_INTEGRATION_MCP_SERVER_URL` to use another trusted DeepWiki-compatible hosted MCP server that exposes the `ask_wiki_question` tool and can answer questions about the `openai/openai-agents-python` repository.

Default profiles use only `OPENAI_API_KEY` for live calls. External-provider cases are deselected, including in strict release runs. The runner ignores inherited external/direct-provider enable flags and removes the known OpenRouter, Anthropic, and Gemini/Google API keys before starting child processes. Non-OpenAI entries in `OPENAI_AGENTS_INTEGRATION_ANY_LLM_MODELS` or `OPENAI_AGENTS_INTEGRATION_LITELLM_MODELS` require explicit external-provider execution and otherwise fail before building artifacts. OpenAI model overrides remain supported; `OPENAI_AGENTS_INTEGRATION_MODEL` cannot route through `litellm/` or `any-llm/` in default runs.

Run `make integration-tests-providers-external` with `OPENROUTER_API_KEY` to exercise current OpenAI, Anthropic, and Google models through one provider gateway. This target passes `--external-providers` to the runner; setting an environment enable flag alone does not enable external coverage. To extend the matrix with separately configured direct-provider credentials, use `make integration-tests-providers-external -- --all` or `make integration-tests-providers-all`. Set `ANTHROPIC_API_KEY` and `GEMINI_API_KEY` or `GOOGLE_API_KEY` for the direct providers you want to include. Override `OPENAI_AGENTS_INTEGRATION_ANTHROPIC_MODEL`, `OPENAI_AGENTS_INTEGRATION_GEMINI_MODEL`, or the comma-separated `OPENAI_AGENTS_INTEGRATION_OPENROUTER_MODELS` to select provider models.

The default general model is `gpt-5.6`. LiteLLM function-tool tests default to `openai/gpt-6-luna` unless you set `OPENAI_AGENTS_INTEGRATION_LITELLM_MODELS`. The AnyLLM and LiteLLM token logprob tests always use `openai/gpt-6-luna` to exercise Chat Completions in both streaming and non-streaming runs.

When the host requires a SOCKS proxy, the runner installs `httpx[socks]` as a test-harness dependency without changing the SDK's published requirements. Set `OPENAI_AGENTS_INTEGRATION_DISABLE_PROXY=1` when the selected environment should connect without inherited proxy settings.

Set `OPENAI_AGENTS_INTEGRATION_STRICT=1` to fail rather than skip when a requested live feature is not configured. The containers, release, and security profiles enable strict mode unconditionally. Integration tests never run as part of ordinary `make tests`.

The security profile requires a reachable local Docker daemon and pulls `busybox:1.36.1` by default. Set `OPENAI_AGENTS_INTEGRATION_SECURITY_IMAGE` to use a pre-approved replacement image. An unavailable daemon or image is a failure for both focused security and release-candidate runs.

The containers profile requires a reachable local Docker daemon and the configured BusyBox, Redis, Dapr, and MongoDB images. The GitHub Actions job disables Testcontainers Ryuk because GitHub-hosted runners are ephemeral and the tests explicitly remove their containers. Local runs keep the default Testcontainers cleanup behavior. An unavailable daemon, dependency, or image fails the containers profile instead of becoming a skip.

The MongoDB tests start a digest-pinned `mongodb/mongodb-community-server:8.0-ubi9` container by default. To run just these tests without Docker, set `OPENAI_AGENTS_INTEGRATION_MONGODB_URI` to a disposable test deployment that allows creating indexes and creating and dropping databases named `agents_it_<uuid>`. Each test drops its own database during teardown. From the repository root, install a non-editable build into a separate environment and run the module with output capture disabled to see the benchmark. If your environment uses a SOCKS proxy, add `'httpx[socks]'` to the install command below.

```bash
uv venv .tmp/mongodb-tests
uv pip install --python .tmp/mongodb-tests/bin/python '.[mongodb]' pytest pytest-asyncio pytest-timeout
env -u OPENAI_API_KEY OPENAI_AGENTS_DISABLE_TRACING=1 uv run --no-project --python .tmp/mongodb-tests/bin/python python -I -m pytest -c integration_tests/pytest.ini -s integration_tests/containers/test_mongodb.py
```

The benchmark reports MongoDB commands per two-item turn after warm-up, mean read latency for all 401 items and the latest 50, and write throughput with one and four processes. Only correctness assertions affect the result. The full `containers` profile still needs Docker for the other services.

Each live test has a 75-second timeout so a stalled provider connection cannot block a release review indefinitely.

Each isolated environment writes a JUnit report to `.tmp/integration-tests/results/<profile>/`. The runner also prints pass, failure, error, skip, and deselection counts for every profile/environment pair. Pytest output and raw provider payloads are not attached to passing JUnit cases.

Set `OPENAI_AGENTS_INTEGRATION_PYTHON` to choose the Python interpreter used for isolated environments. For example, `OPENAI_AGENTS_INTEGRATION_PYTHON=3.10 make integration-tests-packaging` verifies the minimum supported Python package and import boundary; use Python 3.11 or newer for the full adapter matrix because the AnyLLM extra requires Python 3.11.

The release suite also covers canonical and supported legacy public-import identity, client-side handoffs, nested agents as tools, custom and shell tools, namespaced tool search, approval/rejection plus serialized `RunState` resume, durable SQLite sessions, explicit and server-managed conversation continuation, controlled retries, input/output and tool guardrails, explicit prompt caching, structured streaming output, provider token logprobs, hosted web search/MCP approval, hosted multi-agent streaming, programmatic-tool streaming/handoffs, multi-turn Realtime history, usage, handoffs, agent updates, voice failure propagation, and independent installation of each selected optional dependency group. The nightly profile adds extended approval matrices, parallel tool concurrency, stateless reasoning replay, reusable Responses WebSocket sessions, collected trace trees, streamed provider tool calls, Realtime audio/guardrails, and streamed-input voice pipelines.

## Measure skill selection and task completion

The core and nightly profiles check one explicit skill request against a simulated order service. Use `uv run pytest tests/skills tests/plugins` to check delivery and scoring offline. Live comparisons require the manual marker. Each trial creates a fresh agent with tracing and response storage disabled. The prompts, catalogs and local service records are synthetic. Only model requests incur API charges. A trial may use up to three model turns for selection or five for other tasks.

### Choose the comparison before collecting data

Set `OPENAI_AGENTS_SKILL_PANEL` to select one panel. Each arm pairs the same cases across Full and Compact. The `sdk` variant uses the installed SDK's actual guidance. The experimental `intent` variant replaces just that paragraph through a model input filter. It emphasizes the requested action, ambiguous intent and matching the exact skill name. Both variants use the SDK's catalog and tools. Block order and arm order use a fixed seed.

| Panel | Cases per arm | Variants | Trials per model |
| --- | --- | --- | ---: |
| `standard` (default) | 29 selection and 15 support | sdk | 88 |
| `dev` | Same as standard | sdk, intent | 176 |
| `transfer` | 96 English cases and 9 Japanese probes on 12 procedures | sdk, intent | 420 |
| `repeat` | Two more draws on 16 English cases and 2 Japanese probes | sdk, intent | 144 |
| `scale` | The same 18 requests with 39 extra catalog entries | sdk, intent | 72 |

Use English for the full set of intents. Add an optional final Japanese column to a fixture row only when it tests a specific behavior. Selection and support each include three such probes. Examples include an abbreviated product term, an omitted subject, and a quoted phrase that should be edited without running the named skill. Transfer also checks similar requests with different amounts of context and qualified tool arguments in Japanese text. These small samples help diagnose regressions. They cannot estimate performance across Japanese requests in general.

- Selection measures spontaneous use among 39 skills. Send the original request with the SDK skill instructions alone. The first read ends the run. A positive requires the correct first choice. A negative requires a completed turn without a read, regardless of the reply text. Browsing alone is neutral. This panel measures selection only. Collect a new baseline before comparing with runs that previously asked the model to route each request.
- Support and transfer do not instruct the agent to choose a skill in the task instructions. For positive cases the expected document must reach a later model input before any required lookup. The agent must read only that skill once and use the expected route. Negative cases require no reads or lookups. Outcome checks the answer code and simulated service calls independently of reads. Success requires both procedure and outcome.
- Transfer includes explicit and implicit requests, boundary values, missing facts, competing context, ambiguous intent and unrelated tasks that mention catalog terms. English includes 36 positives and 60 negatives. The Japanese probes include four positives and five negatives. Use repeat to measure stability against the matching first draws from transfer. Compare scale only to those same first draws. Check that added catalog entries are still distractors if the cases change.

### Collect and replay

After preparing the packaged core environment, run from the repository root with an approved service account. Use a fresh local log for each run. For example, in an interactive zsh with the account configured, select a model and panel and run the focused manual tests.

    /bin/zsh -ic '
      [[ "${OPENAI_API_KEY_SOURCE:-}" == "service-account" ]] || exit 78
      set -o pipefail
      export OPENAI_AGENTS_INTEGRATION_MODEL=gpt-6-luna OPENAI_AGENTS_SKILL_PANEL=transfer
      .tmp/integration-tests/core/bin/python -I -m pytest -c integration_tests/pytest.ini -q integration_tests/openai/test_skills.py -m manual | tee .tmp/transfer.log
    '

Use `-m nightly` for the single smoke test. Keep pytest logs private. The measurement lines start with `skill-eval` after any progress output and contain counts and scores without raw prompts, tool results or model output. Passing pytest confirms that measurements ran. Score them separately without any API calls.

    uv run python -m integration_tests.skill_report .tmp/transfer.log --panel transfer --model gpt-6-luna > .tmp/transfer.json

Supply `--prices INPUT CACHED OUTPUT` in USD per million tokens at the time of the run for estimated costs. Add `--baseline .tmp/earlier.log` to compare each arm with the same arm from a previous run. Record the SDK revision, fixture hashes, model snapshot, rates and run conditions with each log. Use identical cases and labels for comparisons. The scorer checks assignment IDs and positive labels but cannot detect rewritten prompts with the same IDs. Duplicate assignments are rejected. Repeat panels have distinct attempt IDs. Keep separate model and panel reports.

### Interpret a change

Report per-language positive first hits, unwanted reads on negatives, delivery, procedure, outcome, joint success, input and output tokens, cost per success and p95 elapsed time. Turn exhaustion counts as failure for success and retains usage. Missing trials stay in the assignment counts. The scorer also flags any scored trials with missing token usage on a turn. In either case it reports only the observed cost and withholds cost per success. Inspect the missing IDs and the worst and best possible deltas before drawing conclusions.

Paired differences are candidate minus control. The scorer resamples complete intent families 2,000 times, giving each intent equal weight and keeping its language variants and draws together. The sensitivity range uses the same weights. The lower and upper limits are separate one-sided 95% percentile bounds. The per-language false-read upper limit uses an exact binomial calculation on complete panels with one draw per case. Even zero errors in five negatives allows a rate near 45%. Zero in 60 yields about 4.9% under independence. Similar prompts can be correlated, and a bootstrap with no observed differences cannot establish equivalence.

For a shared change, preselect the primary comparison, acceptable losses in recall and outcome, false-read limit and cost tradeoff. Check each model separately. Keep routing, application success, repeatability and catalog size effects separate. Once a panel has guided prompt tuning, keep it for regression testing and use fresh tasks to confirm the next change.

## Compare the SDK with Codex

From the repository root, run `integration_tests.skill_benchmark` to measure the working SDK checkout and native Codex on the same service cases. This standalone benchmark is outside all automatic pytest and Make profiles. It uses the same workload and SDK scorer as the packaged transfer panel. Use the packaged tests above to validate a wheel.

### Run a comparison

First preview the assignments. This does not require credentials, install a CLI or contact a provider.

```sh
uv run python -m integration_tests.skill_benchmark run --models gpt-6-luna gpt-6.2-sol --dry-run
```

For a small live run, use a service account with model access. The runner refuses live work unless the service-account marker and API key are present. The example assumes an interactive zsh configured to load those credentials. Use a trusted checkout, npm registry and machine. The native mode requires a POSIX host, Node.js, npm, and a Codex version compatible with the isolation settings and JSON events.

```sh
/bin/zsh -ic '
  [[ "${OPENAI_API_KEY_SOURCE:-}" == "service-account" ]] || exit 78
  uv run python -m integration_tests.skill_benchmark run --models gpt-6.2-sol --suite smoke
'
```

The installer runs outside the project and uses npm user and global settings, including registry and configuration file environment overrides. It does not load the checkout's local `.npmrc`. The default resolves the configured npm registry's `@openai/codex@latest` tag once per run, installs that exact release and optional platform package under a temporary prefix with installation scripts disabled, and checks the executable version. It leaves global installations alone. Use `--codex-version 0.178.0` for a specific release. There is no fallback to another version. Check the reported version before interpreting the scores. A CLI needs strict configuration, permission profiles, disabled subagents and apps, ephemeral sessions, local MCP and compatible JSON events. Incompatible versions can fail at preflight or produce failed trials.

Each native trial uses a temporary home and workspace, a read-only shell profile with network disabled, the same skill documents and business instructions in `AGENTS.md`, and a local MCP lookup with a separate record of actions. The Codex client still contacts the model provider. The SDK uses a function tool for the same simulated service. Native execution includes client startup, its own system instructions, tools and model settings. These measurements compare complete clients. They cannot isolate the effect of a single prompt. Requested model IDs need not identify immutable snapshots.

| Option | Effect |
| --- | --- |
| `--models MODEL [MODEL ...]` | Supply distinct OpenAI model IDs. All clients use the same list. |
| `--suite smoke` | Run three English and two Japanese requests per model per arm. The default `all` runs 105 service prompts per model per arm. |
| `--matrix` | Run all four SDK variants. The default runs Full SDK only. Codex runs once per prompt in either mode. |
| `--jobs N` | Bound concurrent tasks across clients. The default is four. |
| `--sdk-only` | Skip Codex. |
| `--reuse-codex RUN` | Reuse all matching native measurements from a complete saved reference. This incurs only SDK model charges. |
| `--baseline RUN` | Pair each SDK arm with an earlier run. Compare native versions too when both runs include Codex and the new one ran it live. |
| `--root PATH` | Save a new UTC-stamped directory below this path. The default is `.tmp/skill-benchmarks`. |
| `--prices PATH` | Use a JSON mapping of model IDs to three USD rates per million tokens in uncached input, cached input and output order. |

A default full run makes 105 SDK and 105 Codex trials per model. Trials may involve multiple requests. The command has no spending cap. Use `--dry-run` to check the counts. The SDK disables client retries. Codex may retry internally. The runner stops scheduling new work after five trial errors, finishes outstanding tasks and exits nonzero for execution errors. An incorrect answer is a scored outcome. Repeated runs get separate directories and may yield different scores.

### Compare versions and replay without charges

Keep each run's `manifest.json` and `trials.jsonl` together. The manifest records the requested and resolved Codex version, the Git revision, a hash of the loaded SDK skill implementation, fixture identity, models and pricing assumptions. The runner records scores and usage after each trial. Keep these local files private and use only trusted run directories. For a new SDK checkout, use the previous directory with both `--reuse-codex` and `--baseline` to compare the new SDK against both references without starting Codex. For a fresh Codex version comparison, use `--baseline` alone or with `--codex-version`. Compare identical workloads and use a baseline containing all requested models and SDK arms.

```sh
uv run python -m integration_tests.skill_benchmark history
uv run python -m integration_tests.skill_benchmark report "$NEW_RUN" --baseline "$OLD_RUN"
```

Set `NEW_RUN` and `OLD_RUN` to directories from history. Both commands work offline. The report command regenerates `index.html` and `report.json` in the selected directory. It leaves trial records unchanged. Missing assignments count separately. The report suppresses cost for incomplete arms, incomplete token usage or unknown prices. The built-in rates are a dated standard short-context snapshot for GPT-6 Luna, GPT-6.1 Terra, GPT-6.2 Sol and GPT-6.3 Astra. Check [current rates](https://developers.openai.com/api/docs/pricing/) before a study. An override such as `{"gpt-6.2-sol": [2, 0.1, 10]}` replaces the entire price table. Reports apply the current run's rates to reused tokens for comparison. Historical costs do not represent new charges.

The common outcome requires the exact answer code and lookup sequence. SDK joint success additionally checks the procedure. A body visible in Codex command output is only an observation. An unobserved body does not establish that the skill was unused. The paired delta averages the outcome differences within each fully observed intent, then weights all complete intents equally. Win and loss counts refer to individual prompts. For a conservative one-sided 95% lower limit, group translations by intent. Credit a win only if all prompts for the intent win. Count any loss or missing measurement as a family loss. Subtract a 97.5% exact upper bound on the loss rate from a 97.5% exact lower bound on the win rate. With complete coverage, a lower limit above zero indicates superiority and one above -0.02 supports non-inferiority at a two-point margin. A tie can be inconclusive. The calculation assumes independent families. Similar tasks, exploratory comparisons and shared templates limit generalization.

### Multi-step comparisons

Use `--suite p0` in the guarded command above for the short regression panel. Run `--suite p0-extended` for broader coverage and reserve `--suite p0-holdout` for confirmation after fixing the candidate and scoring rules. Each run supports the same versions, arms, saved controls and reports. The default `all` remains the original single-turn transfer benchmark. Baselines must match the selected panel.

| Suite | English | Japanese | Domains |
| --- | ---: | ---: | ---: |
| `p0` | 60 | 3 | 6 |
| `p0-extended` | 180 | 0 | 18 |
| `p0-holdout` | 60 | 1 | 6 |

Each group of six domains has 18 skills. The ten requests per domain combine two skills in sequence, reuse or switch context in a follow-up, distinguish similar descriptions, choose a direct lookup or skip an unrelated task, and apply a conditional waiver procedure. The Japanese probes exercise omitted subjects, corrections and contrast. Domains are disjoint. The same ten patterns recur across domains, so the report shows descriptive differences without independence-based confidence limits or parity claims. After inspecting a holdout, treat it as regression evidence for future changes.

One trial covers a whole conversation. The SDK replays the actual history via `to_input_list()`. Multi-turn Codex trials need `exec resume`, a stable thread UUID and cumulative thread usage. Only these trials retain a session inside their temporary home until cleanup. The scorer uses the last cumulative token count once. It suppresses cost if counters regress or output counts stop advancing. Verify the CLI's usage semantics when changing versions.

Every turn must produce exactly the requested code or ordered comma-separated codes and the expected sequence of service calls. Joint SDK success also requires the relevant documents in model input before dependent calls, no unrelated or duplicate reads within a turn, and the exception decision before looking up a waiver quote. A later turn may use a document already in context. Codex observations cannot prove this ordering. See `turns` in `trials.jsonl` for per-turn results and the category table for failure patterns.

## Score SDK selection with Google Skill Reach

Use the optional [Skill Reach evaluation adapter](skill_reach.py) to measure which skill the SDK agent selects. This study uses 39 synthetic skills and 29 labeled requests, including three Japanese probes. The model sees the request and the agent's catalog. Only the scorer receives the expected label. The study does not execute the requested business actions.

Use Python 3.12 or newer with [Skill Reach 0.1.0 at the tested revision](https://github.com/google/skill-reach/tree/aa9bd3cc847827bc29963320ce227c9ee7c23d72). If your environment requires a SOCKS proxy, add `--with socksio` to the optional commands. From the repository root, run the offline checks first. The final command makes billable requests and requires an interactive shell configured for the service account.

```bash
uv run pytest -q tests/skills/test_skill_reach.py
export REACH_PACKAGE='skill-reach @ https://github.com/google/skill-reach/archive/aa9bd3cc847827bc29963320ce227c9ee7c23d72.tar.gz'
uv run --with "$REACH_PACKAGE" pytest -q tests/skills/test_skill_reach.py
/bin/zsh -ic '[[ "${OPENAI_API_KEY_SOURCE:-}" == "service-account" ]] || exit 78; uv run --with "$REACH_PACKAGE" python -m integration_tests.skill_reach --model gpt-6.2-sol --catalog full'
```

Use the original requests as the primary measure of selection. The default passes each request unchanged. To reproduce the earlier directed stress test, add `--stress` or pass `stress=True` to `sdk_runtime`. This prepends a request to consult an applicable skill and skip the underlying task. Record the mode with each report and compare only runs from the same mode.

Choose `--catalog compact` for a separate run. The official disclosure state for a target describes the initial listing. Compact shows all names and withholds descriptions until requested. Use the trace to see later browsing and reads. The adapter allows five model turns per request with no early exit on a read and no retries. The command prints the official classification report and exits with a failure status on probe errors. Check `scored` and `errors` against the planned count. Entrypoint accuracy scores the first selection. Trajectory reachability also credits a later correct selection. Both count correct abstention on out-of-scope queries. Each ordered `read_skill` attempt counts, even when the name is unknown. A `list_skills` call alone leaves the agent uncommitted.

For a custom study, pass `sdk_runtime(model_name, record=callback)` to `reach.run.evaluate(runtime=...)` with a trusted catalog of uniquely named local skills. Set `config.runtime.agent` to `runtime.name` so the study identifies both the catalog and the request mode. Use a fresh output file when switching modes or moving from the previous adapter. Otherwise Reach may resume from results collected with different instructions. Keep the study's turn limit aligned with the runtime and disable early exit. With Compact, pass `allow_truncation=True` to `evaluate` to accept the intentional names-only listing. The callback receives the query and a trace with separate flags for a successful read and inclusion of the exact result in a subsequent model input. A last-turn read can succeed without delivery. Exhausted runs are probe errors. Model or setup failures can leave no trace, so count missing results separately from abstentions. The adapter and scorer are optional and the standard test suite uses scripted responses.

## Run isolated SkillsBench and Skill-Use tasks

The optional [task adapters](skill_tasks.py) accept a model and an asynchronous `execute(command: str) -> str` callback. Run `uv run pytest tests/skills/test_skill_tasks.py` to exercise both without a model service, a container or benchmark downloads.

The caller owns isolation. Provision a fresh disposable task environment with the official inputs, restrict network access, set time and output limits and keep credentials, the verifier, oracle and rubrics outside it. Treat commands as untrusted. Never connect this callback to a host shell. Pass a model with storage disabled and keep traces private because they include file contents.

For [SkillsBench](https://github.com/benchflow-ai/skillsbench/tree/c4fd665ad7221c9071263668fd77adf6ad3703d7), check the oracle first. Use the pinned task's `task.md` and load its procedures with `Skill.from_file`. Stage associated files in the workspace at the paths the procedures expect, without a second discoverable copy of the procedures. Use `catalog=None` with a workspace containing **no** skill files for the control. Run the task's verifier against the resulting workspace. Retain its fractional reward and count full passes separately.

```python
from integration_tests.skill_tasks import run_skillsbench

trial = await run_skillsbench(
    task_markdown, skills=procedures, catalog="full", model=model, execute=execute
)
```

For [Skill-Use](https://github.com/JinyiHan99/Skill-Use-Bench/tree/1a80e93479e1a9f5ce4be2e27550edaf7f9d6ffc), pass the prompt generated by `evaluation/tasks/_build_prompt_from_task.py` and a single target. Use the same assets, prompt and judge for `"full"` and `"compact"`.

```python
import json

from integration_tests.skill_tasks import run_skill_use, skill_use_trace

trial = await run_skill_use(prompt, skill=target, catalog="compact", model=model, execute=execute)
with trace_path.open("x", encoding="utf-8") as stream:
    for event in skill_use_trace(trial, model=model_name):
        print(json.dumps(event), file=stream)
```

Pass the JSONL file, matching rubric, final workspace and target name to the pinned `benchmark/_scripts/score_trace.py` module's `score` function in an isolated grader. Supply a controlled judge through `judge_call_fn`. The adapter uses the scorer's stream format, maps `read_skill` to `Skill` and `bash` to `Bash`, and keeps `list_skills` distinct. A trigger can count even if a read fails. Check `step.delivered` on each `read_skill` for the complete static document in a subsequent request. Use unique names and eagerly loaded procedures for this diagnostic. Record missing results and turn-limit exceptions separately from completed runs with no reads.
