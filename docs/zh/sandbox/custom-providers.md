---
search:
  exclude: true
---
# 沙箱提供程序的构建

你可以通过自己的 Python 包分发沙箱客户端。应用导入你的客户端，并将其实例传递给 `SandboxRunConfig(client=...)`。SDK 无需导入你的包、将其添加到 `agents.extensions.sandbox` 或通过 Python 入口点发现它。

本指南介绍沙箱执行提供程序，而非模型提供程序。外层 `Runner` 仍负责管理模型轮次、审批、任务转移和运行历史。你的客户端和会话负责实现执行环境。

## 可运行的外部包入门示例 {#start-with-a-working-external-package}

[外部提供程序示例](https://github.com/openai/openai-agents-python/tree/main/examples/sandbox/external_provider)是一个可独立安装的发行包，拥有自己的 `pyproject.toml`、可导入的包和可运行的演示程序。它通过组合 SDK 的 `DockerSandboxClient` 来实现 `ExampleDockerClient`。该示例使用真实的 Docker 执行环境演示打包方式和客户端的职责边界，并未提供新的容器引擎或已发布的第三方服务。

安装示例包后，在应用代码中创建客户端：

```python
import docker
from example_docker_provider import ExampleDockerClient, ExampleDockerOptions

from agents import RunConfig
from agents.sandbox import SandboxRunConfig
from agents.sandbox.sandboxes.docker import DockerSandboxClient

connection = docker.from_env()
client = ExampleDockerClient(DockerSandboxClient(connection))
run_config = RunConfig(
    sandbox=SandboxRunConfig(
        client=client,
        options=ExampleDockerOptions(image="python:3.14-slim"),
    ),
)
# Pass run_config to Runner.run(...).
# Close connection after all runs using this client have finished.
```

[演示程序](https://github.com/openai/openai-agents-python/blob/main/examples/sandbox/external_provider/src/example_docker_provider/demo.py)展示了完整的 `try`/`finally` 连接生命周期。它将 `ScriptedModel` 与真实容器配合使用，因此无需模型 API 密钥，也无需发起模型请求。运行器负责创建和清理沙箱会话。应用负责关闭自己创建的 Docker 连接。

该示例要求提供指定类型的 `ExampleDockerOptions` 实例。传递给 `SandboxRunConfig` 的字典形式的选项会根据客户端的后端 ID 进行解析，这里的后端 ID 仍为 `docker`。适配器会在创建会话之前拒绝由此解析出的 Docker 选项。它也会拒绝自身选项模型中的未知字段。适配器必须保留所接受的设置，或在委托之前拒绝不支持的输入，尤其是控制隔离的设置。如需配置 Docker 网络和其他高级选项，请直接使用 `DockerSandboxClient`。

如果现有后端已经实现了你所需的运行时，请采用组合方式。原样返回被委托后端的 `SandboxSession`，并将序列化和恢复操作也委托给同一后端。该示例保留了 `backend_id = "docker"` 和 Docker 的状态类型，因为底层会话仍是 Docker 会话。它没有引入独立的持久化状态格式，也不声称提供额外的隔离保障。

## 新执行运行时的实现 {#implement-a-new-execution-runtime}

如果后端面向不同的运行时，例如微型虚拟机（micro-VM）服务，就需要实现自己的客户端和会话。相关接口由 `agents.sandbox.session` 导出：

| 接口 | 职责 |
| --- | --- |
| `BaseSandboxClient` | 创建、恢复和删除会话，对后端状态进行序列化和反序列化。 |
| `BaseSandboxClientOptions` | 验证提供程序特有的创建选项，并支持按类型解析 JSON。 |
| `BaseSandboxSession` | 执行命令、访问文件、管理运行时生命周期，以及持久化或还原工作区内容。 |
| `SandboxSessionState` | 表示恢复会话所需的提供程序标识和工作区状态。 |
| `SandboxSession` | 封装后端会话，接入 SDK 的插桩机制和依赖项生命周期管理。 |

在客户端上实现 `create`、`resume`、`delete` 和 `deserialize_session_state`。为全新的运行时分配一个独有且稳定的 `backend_id`，运行器在恢复已保存的沙箱状态时会检查此标识。凭据、SDK 连接以及可信可执行文件的选择应由运行中的客户端管理，不应放入模型可见的选项或序列化状态中。

`create` 接收 `manifest`、`snapshot` 和你的 `options` 对象。应遵循这些输入各自的语义，不要静默忽略它们。尽可能在分配资源之前检查是否存在不支持的选项，并在创建失败时清理资源。返回经过插桩的 `SandboxSession`，而非未经封装的后端会话。现有客户端使用基类客户端的 `_wrap_session` 钩子来保留依赖项克隆和插桩机制。委托给现有客户端的适配器应复用其返回的封装对象，避免再次封装。

新的 `BaseSandboxSession` 必须实现与命令、文件、状态和归档相关的抽象方法：`_exec_internal`、`read`、`write`、`running`、`persist_workspace` 和 `hydrate_workspace`。仅实现所有抽象方法并不足以构建可用的后端。会话还必须实现适合其运行时的启动和关闭钩子，支持已启用的功能和继承的辅助方法所使用的命令，并强制执行文件系统和进程的边界限制。在决定继承哪些操作之前，请参阅[会话实现](https://github.com/openai/openai-agents-python/blob/main/src/agents/sandbox/session/base_sandbox_session.py)和类似的后端。

使用以下划线开头的基类钩子会使你的包与具体实现耦合，因此请固定并测试包所支持的 SDK 版本。不要从其他后端复制私有辅助方法，也不要假设只更换命令执行器就能让你的运行时拥有与之相同的文件系统、持久化或隔离语义。尤其是对于虚拟机后端，从本地后端继承的宿主机文件系统访问能力需要单独进行信任边界评估。

明确说明后端支持哪些功能。对于不支持的 PTY 会话、用户、暴露端口、挂载或清单条目，应明确拒绝，不要回退到宿主机上执行相应操作。将提供程序的错误转换为 SDK 的沙箱错误类型，同时保留有用的错误代码和可重试性信息，避免泄露凭据或包含敏感信息的原始响应。

## 类型导入时的注册机制 {#registration-happens-when-types-are-imported}

客户端选择和序列化类型注册是两个独立的操作：

- 应用通过向 `SandboxRunConfig` 传递实例来选择客户端。SDK 没有全局客户端工厂，也没有入口点发现步骤。
- Python 在定义 `BaseSandboxClientOptions` 的子类时，会根据非空的 `type` 默认值自动注册该子类。
- 当 `SandboxSessionState` 子类的 `type` 字段带有 `Literal` 类型注解且默认值为非空字符串时，该子类会自动注册。

对于新的运行时，请定义由你的包管理的稳定类型标识符。以下声明演示了类型注册机制，并未实现可运行的后端：

```python
from typing import Literal

from agents.sandbox.session import BaseSandboxClientOptions, SandboxSessionState


class AcmeOptions(BaseSandboxClientOptions):
    type: Literal["acme_microvm"] = "acme_microvm"
    image: str


class AcmeState(SandboxSessionState):
    type: Literal["acme_microvm"] = "acme_microvm"
    provider_session_id: str
```

在每个需要解析这些类型的序列化值的进程中导入这些类，包括负责恢复的工作进程。例如，导入外部示例包后，`BaseSandboxClientOptions.parse({"type": "example_docker", "image": "python:3.14-slim"})` 会返回 `ExampleDockerOptions`。仅安装发行包不会执行这些导入操作。不要直接修改注册表。选择不会与 SDK 或其他包中的类型冲突的标识符，不要依赖冲突处理机制来验证你的包的身份。

外部 Docker 示例只需要一个新的选项类型。其会话状态仍为 `DockerSandboxSessionState`，被委托的后端会导入该类型并知道如何处理它。包的发行名称、导入名称、选项类型和执行后端 ID 各有用途，无需一致。

## 生命周期与恢复语义的保持 {#preserve-lifecycle-and-resume-semantics}

当应用提供 `client=` 时，运行器拥有其创建或恢复的会话。运行器会启动会话、使用其功能、在清理期间持久化基于快照的工作区内容，并调用后端的清理流程。你的客户端必须释放自己拥有的资源，同时避免删除调用方拥有的资源。清理过程必须能够处理启动未完全完成的情况，并支持重复调用。

当应用提供处于活动状态的 `session=` 时，该会话归应用所有。运行器可以使用该会话，但不会接管其整个生命周期。请在文档中说明调用方如何关闭会话以及如何关闭活动的提供程序连接。两种使用模式详见[会话生命周期](guide.md#sandbox-lifecycle)。

提供程序的会话状态与工作区快照是两个不同的概念。状态用于标识或描述可恢复的执行环境。快照包含可用于初始化新环境的工作区数据。恢复时，应尽可能重新连接到现有环境，或者在后端支持的情况下，根据已保存的快照重建环境。不要使用新建会话时的输入覆盖已注入或已恢复的工作区。

恢复后端会话时，请使用客户端的序列化和反序列化流程。通用的 `SandboxSessionState.parse` 用于选择已注册的类型，不会对远程会话进行身份验证，也不会授权使用宿主机路径、凭据、挂载或网络策略。保留 SDK 对持久化授权和挂载权限的处理逻辑，并在需要重新绑定权限时，要求使用可信的应用配置。在文档中说明哪些序列化字段在包升级后仍然有效，并通过测试确保受支持的已保存状态仍然可用。

对于每条命令使用独立虚拟机的运行时，请明确说明哪些文件会保留到下一条命令执行时、在客户机中安装的软件包是否会持久保留，以及后台进程能否继续运行。已预热的虚拟机镜像与 SDK 工作区快照不能互相替代。

## 集成的打包与测试 {#package-and-test-the-integration}

将提供程序代码放在你自己的导入命名空间下，并将 `openai-agents` 和所需的运行时客户端库声明为包依赖项。示例声明了 `openai-agents[docker]>=0.24.0,<0.25.0`。这是该示例的兼容性范围，并不保证每个提供程序都能在未经测试的情况下适用于该范围内的所有版本。不要将代码发布到 `agents` 命名空间，也不要仅为了公开你的客户端就要求使用 SDK 的分叉版本。

在分发提供程序之前：

1. 构建发行包并将其安装到干净的环境中。在源代码目录之外导入该包，并运行一个使用 `SandboxRunConfig(client=...)` 的应用。
2. 在全新的解释器中导入该包，然后测试选项解析和状态序列化。除了测试有效数据的往返转换，还要测试不支持的输入和格式错误的输入。
3. 使用 `ScriptedModel` 测试公开的 `Runner` 调用路径，覆盖由客户端拥有的新建会话、由应用拥有的活动会话，以及从持久化状态恢复 Runner 运行。验证成功、工具错误、超时、取消和启动未完全完成等情况下的资源清理。
4. 测试工作区快照恢复和受支持的文件操作。使用框架的模拟对象或 SDK 的脚本化测试辅助工具进行确定性的编排检查，同时保留真实运行时测试，以验证提供程序的行为。
5. 在每种受支持的运行时与平台组合上，对隔离、文件系统、网络和进程进行真实测试。模拟测试无法验证这些属性。对于采用委托方式的适配器，请复用底层运行时的契约，并测试适配器是否遵守该契约。

示例的 README 包含安装和运行演示程序的命令。该示例有意将新虚拟机的实现、安全策略以及特定运行时的兼容性承诺留给提供程序的开发者。