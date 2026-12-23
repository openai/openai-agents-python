---
search:
  exclude: true
---
# 发布流程与变更日志

本项目采用略有调整的语义化版本规则，版本格式为 `0.Y.Z`。开头的 `0` 表示 SDK 仍在快速演进。各版本号组成部分按以下规则递增：

## 次版本（`Y`） {#minor-y-versions}

对于任何未标记为 beta 的公共接口，如果发生**破坏性变更**，我们会递增次版本号 `Y`。例如，从 `0.0.x` 升级到 `0.1.x` 时，可能会遇到破坏性变更。

如果希望避免破坏性变更，建议在项目中将版本锁定在 `0.0.x` 系列。

## 补丁版本（`Z`） {#patch-z-versions}

对于非破坏性变更，我们会递增补丁版本号 `Z`：

- 修复缺陷
- 新增功能
- 调整私有接口
- 更新 beta 功能

## 破坏性变更日志 {#breaking-change-changelog}

### 0.28.0 {#0280}

- SDK 现在要求 `openai` Python 包的版本不低于 `3.48.0`，且低于 `4.0.0`。
- [语音流水线](voice/pipeline.md#configure-openai-speech-models)现在默认使用 `gpt-realtime-2.1-mini` 进行语音合成。升级时请检查音色和语速设置。
- [Realtime 会话](realtime/guide.md#input-transcription-settings)现在默认使用 `gpt-live-transcribe` 进行输入转录。

### 0.22.0 {#0220}

0.22.0 版强化了多个现有 API 的故障处理和数据隔离。如果应用使用显式提供的客户端构造 `OpenAIProvider`，同时还向提供程序传入 `organization` 或 `project`，则必须移除这些重复参数。

主要变更：

- 当智能体级输出安全防护措施拦截由终止运行的函数工具直接生成的最终输出时，SDK 仅在已验证的字段足以安全重建的情况下，才会保留可有效重放的调用与输出对。在会话历史、`RunState` 和流式传输结果状态中，原始 `function_call_output` 载荷会被替换为固定文本 `"Output withheld by an output guardrail."`，当前响应中包含载荷的安全防护措施元数据也会被清除或替换。如果当前响应包含推理内容或采用其他不受支持的结构，SDK 会丢弃当前响应对应的整个尾部。此前已接受的轮次及安全防护措施结果仍然可用。参见[输出安全防护措施](guardrails.md#output-guardrails)。
- 对于非流式 OpenAI Responses 调用，如果返回的响应处于 `failed` 或 `incomplete` 终止状态，现在会抛出 `ModelBehaviorError`，与现有的流式传输终止事件处理方式一致。此变更适用于 `OpenAIResponsesModel` 以及 `AnyLLMModel` 中的 Responses 路径。参见[异常](running_agents.md#exceptions)。
- 当 `openai_client` 与 `organization` 或 `project` 一起使用时，[`OpenAIProvider`][agents.models.openai_provider.OpenAIProvider] 现在也会抛出 `UserError`。与 `api_key`、`base_url` 和 `websocket_base_url` 的现有冲突规则不变。请改在显式提供的 `AsyncOpenAI` 客户端上配置这些值。参见[API 密钥和客户端](config.md#api-keys-and-clients)。
- 每个 `RunResult.to_state()` 检查点现在都拥有独立的用量快照。恢复后的结果以检查点记录的总用量为起点，累加自身模型调用的用量，不会修改源结果或同级检查点。通过嵌套的 `Agent.as_tool()` 恢复时，恢复后的用量仍会计入当前活动的外层运行。参见[RunState 检查点中的用量](usage.md#usage-in-runstate-checkpoints)。
- 智能体可视化现在会递归展开通过 `handoff(agent)` 注册的目标所包含的工具、MCP服务器及下游任务转移，与直接列在智能体 `handoffs` 列表中的 `Agent` 条目的处理方式一致。参见[图形生成](visualization.md#generating-a-graph)。
- `Agent.clone()` 和 `RealtimeAgent.clone()` 的 API 指南现在准确说明了现有的浅拷贝行为：未被覆盖的列表属性仍引用同一个列表对象。如果副本需要独立的列表容器，请传入新列表。参见[智能体的克隆与复制](agents.md#cloningcopying-agents)。

### 0.21.0 {#0210}

0.21.0 版要求使用 `openai` v3，并将 Agents SDK 的 OpenAI HTTP 集成迁移到 HTTPX2。使用默认 OpenAI 客户端的应用无需调整客户端设置，但自定义 OpenAI HTTP 层的应用可能需要迁移与传输层相关的代码。

主要变更：

- 现在要求的 OpenAI 依赖项为 `openai>=3.0.0,<4`。全新安装核心包时会使用 HTTPX2，不再将旧版 `httpx` 作为直接依赖安装。
- 默认 OpenAI 提供程序、语音提供程序、Responses WebSocket 支持、追踪导出器以及提供程序重试归一化逻辑现在均使用 HTTPX2。它们在 Agents SDK 中现有的公开配置和运行时行为保持不变。
- 向 `AsyncOpenAI` 传入 `http_client=` 的应用，应将自定义客户端、传输实现、身份验证、事件钩子、模拟传输实现、超时值、URL、请求、响应以及传输异常处理从 `httpx` 迁移到 `httpx2`。如果应用既需要保留 OpenAI 客户端的默认设置，又需要自定义 HTTP 选项，请优先使用 OpenAI Python SDK 的 `DefaultAsyncHttpx2Client`。参见[在 `openai` v3 中使用自定义 HTTP 客户端](config.md#custom-http-clients-with-openai-v3)。
- Agents SDK 不会将任意旧版 HTTPX 对象转换为 HTTPX2 对象。OpenAI Python SDK 提供的临时旧版客户端兼容方案需要显式安装 `httpx`，且只应作为迁移期间的过渡方案。
- 本地 MCP 的 HTTP 自定义方式仍取决于已安装的 MCP 包：MCP Python SDK v1 提供并使用旧版 `httpx`，而 MCP Python SDK v2 使用 `httpx2`。普通 MCP 连接无需修改应用。参见[MCP Python SDK v1 和 v2](mcp.md#mcp-python-sdk-v1-and-v2)。
- 公开的、与提供程序无关的测试工具现已覆盖智能体模型、沙盒会话、Realtime 会话和语音流水线工作流，无需依赖实际提供程序或进程。参见[测试](testing.md)，其中提供了实用示例，并说明何时应保留实际提供程序适配器或集成边界。

### 0.20.0 {#0200}

对于自定义本地 MCP HTTP 传输的应用，0.20.0 版中的 MCP 依赖迁移可能带来破坏性变更。此版本还更新了智能体或运行未显式指定模型时使用的 SDK 默认模型。

主要变更：

- SDK 默认模型已从 `gpt-5.4-mini` 改为 `gpt-5.6-luna`。默认的 `reasoning.effort="none"` 和 `verbosity="low"` 设置保持不变。
- 智能体显式指定的模型、运行级模型覆盖设置以及 `OPENAI_DEFAULT_MODEL` 环境变量的优先级仍高于 SDK 默认值。
- Realtime 输入转录设置现在支持 `gpt-transcribe`、`gpt-live-transcribe` 和 `gpt-realtime-whisper`。对于低延迟的 `gpt-live-transcribe` 会话，可以在嵌套的 `audio.input.transcription` 设置中提供 `prompt`、`keywords` 和多个预期的 `languages`。此 SDK 锁定的 OpenAI 客户端版本仅在使用 `gpt-realtime-whisper` 时支持 `delay` 延迟与准确率档位。如需在提交音频轮次后进行转录，或输出检测到的语言，请通过 WebSocket 使用 `gpt-transcribe`。显式设置 `audio.input.turn_detection=None` 会禁用自动轮次检测。参见[输入转录设置](realtime/guide.md#input-transcription-settings)。
- Agents SDK 创建的本地 MCP 连接现已支持 MCP Python SDK v2，同时通过 `mcp>=1.19.0,<3` 保留对 v1 的兼容性。Agents SDK 会自动适配普通的 stdio、SSE 和 Streamable HTTP 连接。安装 MCP v2 后，这些连接会使用 `mcp.Client(mode="auto")` 探测受支持的最新协议，并在连接旧版服务器时回退到旧版 `initialize` 握手方式。如果依赖解析选中了 MCP v2，提供自定义 `httpx.Auth` 对象或 `httpx.AsyncClient` 工厂的应用必须将这些值迁移到 `httpx2`，或者锁定 `mcp<2` 以保留 v1 HTTP 技术栈。`MCPServerStreamableHttp` 的 `params["ignore_initialized_notification_failure"] = True` 选项也仍仅适用于 v1。迁移详情参见[MCP Python SDK v1 和 v2](mcp.md#mcp-python-sdk-v1-and-v2)。
- 沙盒挂载验证现在会在沙盒或挂载辅助程序产生副作用之前，拒绝不安全的凭据放置方式。受信任的应用可以针对容器内的确切挂载路径，显式确认接受限于挂载范围或更广范围的凭据暴露，而无需更改存储能力表。这些确认仅在运行时有效，序列化的沙盒状态本身绝不会授予凭据使用权限。在受保护的挂载边界，SDK 会返回新建的脱敏异常。如果源异常的类型与 SDK 能识别的某个沙盒错误类型完全一致，且其获准保留的结构化字段通过验证，则替换异常会保留该子类型和已验证的安全字段。能识别的 `MountConfigError` 也可以保留由 SDK 生成的安全验证消息。否则，SDK 会返回新建的通用脱敏错误。由提供程序控制或未经批准的消息、命令数据、附注、上下文、异常原因和源异常的回溯状态均不会保留。参见[挂载与远程存储](sandbox/clients.md#mounts-and-remote-storage)和[从会话状态恢复](sandbox/guide.md#resume-from-session-state)。
- 重试策略可以检查稳定的重放安全性信息，并为提供程序标记为不安全的非流式请求显式设置 `RetryDecision(approve_unsafe_replay=True)`。此批准无法绕过中止操作、已经发出的流式输出所带来的限制，或因本地副作用而设立的独立否决条件（例如程序化工具调用）。参见[由 Runner 管理的重试](models/index.md#runner-managed-retries)。
- 可恢复的 `RunState` 对象现在可以在下一次模型调用前使用 `add_input()` 暂存持久化用户输入。暂存的输入在序列化后仍会保留，会经过输入安全防护措施检查，并且无论使用本地会话还是由服务器管理的对话，SDK 都只会持久记录一次该输入。不过，如果显式批准不安全重放，输入仍可能被重新发送给提供程序，导致提供程序端重复执行。参见[恢复前添加输入](results.md#add-input-before-resuming)。
- 运行时可靠性修复统一了流式和非流式运行中的[输出安全防护措施会话持久化行为](guardrails.md#output-guardrails)，在复制和命名空间处理时保留 `FunctionTool` 的子类，并在遇到[不受支持的 Chat Completions 音频输出](models/index.md#chat-completions-compatibility-options)时显式报错，而不是悄然结束一个空流。`OpenAIResponsesCompactionSession` 包装器会先尝试[恢复压缩前的历史记录](sessions/index.md#auto-compaction-can-block-streaming)并等待该操作结束，再将取消传递给调用方。[`VoicePipeline`](voice/pipeline.md#results) 的使用方现在会在运行正常完成后收到转录会话关闭失败的错误；如果此前已有轮次失败，则优先报告较早的轮次错误，而不是后续的关闭错误。`RunState` 往返转换现在会保留本地 shell 输出、已确认的计算机操作安全检查、值为默认值的工具输出字段，以及遍历字典、列表或元组时遇到的 Pydantic 模型或数据类输出。MCP 转换会保留自由格式的对象架构和图像输出，并将音频、资源等其他原始内容块序列化为有效的 JSON 文本。`MCPServerManager` 会将相互重叠的生命周期操作按顺序执行，并为连接和清理设置有限的默认超时。模型重放会先从输出项中移除由服务器管理的 `created_by` 元数据，再将这些输出项用作输入。

### 0.19.0 {#0190}

此次次版本发布**未**引入破坏性变更。提升次版本号是因为 OpenAI Responses 增加了一个重要的功能领域：程序化工具调用。

主要变更：

- 新增 [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool]，使受支持的 OpenAI Responses 模型能够生成 JavaScript，以协调可用于程序化工具调用的工具。它支持为各工具分别配置 `allowed_callers`，支持 `FunctionTool` 实例返回的 structured outputs，并可与 Runner 的流式传输、安全防护措施、审批、会话以及 `RunState` 集成。有关设置和限制，参见[程序化工具调用](tools.md#programmatic-tool-calling)。
- 新增公共模块 `agents.decorators`，并在现有安全防护措施装饰器之外，新增 `@tool` 作为现有 `@function_tool` 装饰器的简短别名。`FunctionTool` 实例现在也支持异步可调用对象。
- SDK 在智能体、运行、模型、会话、沙盒和语音流水线中统一接受带类型的设置对象或字典，并会检查是否存在未知设置项。
- 强化了模型、工具、MCP、Realtime、会话、沙盒和追踪中的错误日志和诊断日志处理，避免泄露原始敏感载荷，同时保留有用的调试上下文。
- 改善了与 AnyLLM、LiteLLM 和 Chat Completions 的兼容性，在模型重试过程中保留会话历史，并针对响应开始前发生的 WebSocket 过载提供了提供程序重试指引，让主动启用的 Runner 重试策略能在允许时重放失败的尝试。
- 新增通过 `VercelCloudBucketMountStrategy` 配置的 [S3 挂载，仅可在创建 Vercel 沙盒时配置](sandbox/clients.md#mounts-and-remote-storage)。在持久化已挂载会话的工作区时，不会保存存储桶内容；此类会话有意不支持动态修改挂载或恢复会话。

### 0.18.0 {#0180}

此次次版本发布**未**引入破坏性变更。提升次版本号仅是因为更新了 Realtime 智能体的默认模型。

主要变更：

- Realtime 智能体现在默认使用 `gpt-realtime-2.1`，因此新建 Realtime 配置无需额外设置即可使用最新推荐的模型。

### 0.17.0 {#0170}

在此版本中，沙盒在将本地源具体化时，会将 `LocalFile.src` 和 `LocalDir.src` 限制在具体化操作的 `base_dir` 内，除非源路径处于 `Manifest.extra_path_grants` 的授权范围内。`base_dir` 是应用清单时 SDK 进程的当前工作目录；相对源路径以该目录为基准解析，绝对源路径必须已位于该目录内或处于显式授权范围内。这修复了一个本地产物的边界问题，但可能会影响有意将该基准目录之外的受信任主机文件或目录复制到沙盒工作区的应用。

如需迁移，请在清单级别通过 `SandboxPathGrant` 授权访问受信任的主机根路径。如果沙盒只需读取这些文件，建议授予只读权限：

```python
from pathlib import Path

from agents.sandbox import Manifest, SandboxPathGrant
from agents.sandbox.entries import Dir, LocalDir

# This is an absolute host path outside the SDK process base_dir.
TRUSTED_DOCS_ROOT = Path("/opt/my-app/docs")

manifest = Manifest(
    extra_path_grants=(
        # This host root is outside the SDK process base_dir, so the manifest must grant it.
        SandboxPathGrant(path=str(TRUSTED_DOCS_ROOT), read_only=True),
    ),
    entries={
        # No grant is needed for local sources that stay under the SDK process base_dir.
        "fixtures": LocalDir(src=Path("fixtures"), description="Local test fixtures."),
        # This entry reads from the granted host root and copies it into the sandbox workspace.
        "docs": LocalDir(src=TRUSTED_DOCS_ROOT, description="Trusted local documents."),
        # Dir creates a sandbox workspace directory; it does not read from the host filesystem.
        "output": Dir(description="Generated artifacts."),
    },
)
```

请将 `extra_path_grants` 视为受信任的应用配置。除非应用已批准相关主机路径，否则不要根据模型输出或其他不受信任的清单输入添加授权。

### 0.16.0 {#0160}

在此版本中，SDK 默认模型已从 `gpt-4.1` 改为 `gpt-5.4-mini`。这会影响未显式指定模型的智能体和运行。由于新的默认模型属于 GPT-5 系列，隐式应用的默认模型设置现在包含 `reasoning.effort="none"` 和 `verbosity="low"` 等 GPT-5 默认值。

如果需要保留此前默认模型的行为，请在智能体或运行配置中显式指定模型，或设置 `OPENAI_DEFAULT_MODEL` 环境变量：

```python
agent = Agent(name="Assistant", model="gpt-4.1")
```

主要变更：

- `Runner.run`、`Runner.run_sync` 和 `Runner.run_streamed` 现在接受 `max_turns=None`，用于禁用轮次限制。
- 在填充沙盒工作区时，本地、Docker 和提供程序支持的沙盒实现现在都会拒绝包含指向归档根目录之外的符号链接的 tar 归档，包括指向绝对路径的符号链接。

### 0.15.0 {#0150}

在此版本中，模型拒绝现在会以 `ModelRefusalError` 的形式显式报告，不再被视为空文本输出，也不会在使用 structured outputs 时导致运行循环不断重试，直至达到 `MaxTurnsExceeded`。

如果代码此前预期仅包含拒绝内容的模型响应以 `final_output == ""` 结束，就会受到此变更影响。若要在不抛出异常的情况下处理拒绝，请提供 `model_refusal` 运行错误处理程序：

```python
result = Runner.run_sync(
    agent,
    input,
    error_handlers={"model_refusal": lambda data: data.error.refusal},
)
```

对于使用 structured outputs 的智能体，处理程序可以返回符合智能体输出架构的值。SDK 会像验证其他运行错误处理程序返回的最终输出一样验证该值。

### 0.14.0 {#0140}

此次次版本发布**未**引入破坏性变更，但新增了一个重要的 beta 功能领域：沙盒智能体，同时提供了在本地、容器化和托管环境中使用此功能所需的运行时、后端和文档支持。

主要变更：

- 新增以 `SandboxAgent`、`Manifest` 和 `SandboxRunConfig` 为核心的 beta 沙盒运行时接口，让智能体能够在持久化的隔离工作区中使用文件、目录、Git 仓库、挂载和快照，并支持恢复。
- 通过 `UnixLocalSandboxClient` 和 `DockerSandboxClient` 新增适用于本地和容器化开发的沙盒执行后端，并通过 Python 包的可选依赖 extras 提供与 Blaxel、Cloudflare、Daytona、E2B、Modal、Runloop 和 Vercel 等托管提供程序的集成。
- 新增沙盒记忆支持，让后续运行能够复用此前运行积累的经验，并支持渐进式披露、多轮分组以及可配置的隔离边界。另提供记忆持久化示例，其中包括以 S3 为后端的工作流。
- 扩展了工作区和恢复机制，包括本地和合成工作区条目、S3/R2/GCS/Azure Blob Storage/S3 Files 远程存储挂载、可移植快照，以及通过 `RunState`、`SandboxSessionState` 或已保存的快照恢复的流程。
- 在 `examples/sandbox/` 下新增了大量沙盒代码示例和教程，涵盖使用技能的编码任务、任务转移、记忆、特定提供程序的设置，以及代码审查、数据室问答和网站克隆等端到端工作流。
- 扩展了核心运行时和追踪技术栈，加入针对沙盒的会话准备、能力绑定、状态序列化、统一追踪和提示词缓存键默认值，并让敏感 MCP 输出的脱敏处理更加安全。

### 0.13.0 {#0130}

此次次版本发布**未**引入破坏性变更，但更新了 Realtime 的一项重要默认设置，增加了 MCP 功能，并修复了运行时稳定性问题。

主要变更：

- WebSocket Realtime 默认模型现为 `gpt-realtime-1.5`，因此新建的 Realtime 智能体无需额外配置即可使用更新的模型。
- `MCPServer` 现在公开 `list_resources()`、`list_resource_templates()` 和 `read_resource()`，而 `MCPServerStreamableHttp` 现在公开 `session_id`，使使用 MCP Streamable HTTP 传输的会话可在重新连接后或跨无状态工作进程恢复。
- Chat Completions 集成现在可以通过 `should_replay_reasoning_content` 主动启用现有推理内容的重新发送，从而改善 LiteLLM/DeepSeek 等适配器在特定提供程序上的推理和工具调用连续性。
- 修复了多个运行时和会话边界问题，包括 `SQLAlchemySession` 中的并发首次写入问题、移除推理内容后压缩请求中残留孤立的助手消息 ID、`remove_all_tools()` 遗留 MCP 和推理条目，以及 `FunctionTool` 实例的批量执行器中的竞态条件。

### 0.12.0 {#0120}

此次次版本发布**未**引入破坏性变更。主要新增功能参见[发布说明](https://github.com/openai/openai-agents-python/releases/tag/v0.12.0)。

### 0.11.0 {#0110}

此次次版本发布**未**引入破坏性变更。主要新增功能参见[发布说明](https://github.com/openai/openai-agents-python/releases/tag/v0.11.0)。

### 0.10.0 {#0100}

此次次版本发布**未**引入破坏性变更，但为 OpenAI Responses 用户新增了一项重要功能：Responses API 的 WebSocket 传输支持。

主要变更：

- 为 OpenAI Responses 模型新增 WebSocket 传输支持（需主动启用，默认仍使用 HTTP 传输）。
- 新增 `responses_websocket_session()` 辅助工具 / `ResponsesWebSocketSession`，用于在多轮运行中复用同一个支持 WebSocket 的提供程序和 `RunConfig`。
- 新增 WebSocket 流式传输代码示例（`examples/basic/stream_ws.py`），涵盖流式传输、工具、审批和后续轮次。

### 0.9.0 {#090}

从此版本起，不再支持 Python 3.9，因为该主要版本已于三个月前结束维护。请升级到较新的运行时版本。

此外，`Agent#as_tool()` 方法的返回值类型注解已从 `Tool` 收窄为 `FunctionTool`。此变更通常不会导致兼容性问题，但如果代码依赖范围更广的联合类型，可能需要做一些调整。

### 0.8.0 {#080}

此版本有两项运行时行为变更，可能需要进行迁移：

- 封装**同步** Python 可调用对象的 `FunctionTool` 实例现在通过 `asyncio.to_thread(...)` 在工作线程上执行，而不是在事件循环线程上执行。如果工具逻辑依赖线程局部状态或绑定到特定线程的资源，请迁移到异步工具实现，或在工具代码中显式指定线程亲和性。
- 本地 MCP 工具的故障处理方式现在可以配置，默认行为可能会返回模型可见的错误输出，而不是让整个运行失败。如果依赖快速失败语义，请设置 `mcp_config={"failure_error_function": None}`。服务器级别的 `failure_error_function` 值会覆盖智能体级别的设置，因此请在所有显式配置了处理程序的本地 MCP 服务器上设置 `failure_error_function=None`。

### 0.7.0 {#070}

此版本包含几项可能影响现有应用的行为变更：

- 嵌套式任务转移历史记录现在需要**主动启用**（默认禁用）。如果依赖 v0.6.x 中默认启用的嵌套行为，请显式设置 `RunConfig(nest_handoff_history=True)`。
- `gpt-5.1` / `gpt-5.2` 的默认 `reasoning.effort` 已从 SDK 此前配置的默认值 `"low"` 改为 `"none"`。如果提示词或质量与成本的取舍依赖 `"low"`，请在 `model_settings` 中显式设置。

### 0.6.0 {#060}

在此版本中，默认会将任务转移历史记录打包为一条助手消息，而不是分别传递用户轮次和助手轮次，以便下游智能体获得简洁且格式可预期的回顾。
- 现有的单消息任务转移记录现在默认以确切的字面文本 `For context, here is the conversation so far between the user and the previous agent:` 开头，随后是 `<CONVERSATION HISTORY>` 块，以便下游智能体获得标记清晰的回顾。

### 0.5.0 {#050}

此版本没有引入任何可见的破坏性变更，但包含新功能和几项重要的内部更新：

- `RealtimeRunner` 新增了对 [SIP 协议连接](https://platform.openai.com/docs/guides/realtime-sip)的处理支持。
- 大幅调整了 `Runner#run_sync` 的内部逻辑，以兼容 Python 3.14。

### 0.4.0 {#040}

从此版本起，不再支持 [openai](https://pypi.org/project/openai/) 包的 v1.x 版本。请将 openai v2.x 与此 SDK 搭配使用。

### 0.3.0 {#030}

在此版本中，Realtime API 支持迁移至 gpt-realtime 模型及其 API 接口（正式发布版本）。

### 0.2.0 {#020}

在此版本中，少数原先接受 `Agent` 作为参数的地方，现在改为接受 `AgentBase`。例如，MCP 服务器的 `list_tools()` 方法签名就有此变更。这只是类型变更，实际收到的仍是 `Agent` 对象。更新时，只需将 `Agent` 替换为 `AgentBase`，修复类型错误即可。

### 0.1.0 {#010}

在此版本中，[`MCPServer.list_tools()`][agents.mcp.server.MCPServer] 新增了两个参数：`run_context` 和 `agent`。您需要在 `MCPServer` 子类中每个重写的 `MCPServer.list_tools()` 方法里添加这两个参数。