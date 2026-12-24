---
search:
  exclude: true
---
# モデル

ほとんどのエージェントでは、まずデフォルトの OpenAI プロバイダーと Responses API を使用してください。[デフォルトモデル](#default-model)を使用するには `model` を省略します。特定のエージェントで使用するモデルを選ぶには、[`Agent`][agents.agent.Agent] にモデル名を渡します。

```python
from agents import Agent

assistant = Agent(name="Assistant")
researcher = Agent(name="Researcher", model="gpt-6.2-sol")
```

## モデル構成の選択 {#choosing-a-model-setup}

| 目的 | 参照先 |
| --- | --- |
| エージェント、実行、またはアプリケーション単位でモデルを設定する | [OpenAI モデル](#openai-models) |
| 別のプロバイダーに接続する | [OpenAI 以外のモデル](#non-openai-models)と[サードパーティーアダプター](#third-party-adapters) |
| エージェントごとに異なるモデルを使う | [単一ワークフローでのモデルの併用](#mixing-models-in-one-workflow) |
| 複数の Responses API 呼び出しで接続を再利用する | [Responses WebSocket トランスポート](#responses-websocket-transport) |
| OpenAI のインフラストラクチャ上でサブエージェントを実行する | [ホスト型マルチエージェント](#hosted-multi-agent-experimental) |
| 推論を調整する、またはモデルが回答を検証する時間を増やす | [OpenAI Responses の詳細設定](#advanced-openai-responses-settings)と[永続的な推論](../running_agents.md#persistent-reasoning) |
| モデル呼び出しの所要時間を制限する、または失敗時に再試行する | [モデル呼び出しのタイムアウト](#model-call-timeouts)と[ランナーによる再試行](#runner-managed-retries) |

## OpenAI モデル {#openai-models}

デフォルトでは、SDK は OpenAI のモデル名を、[Responses API](https://platform.openai.com/docs/api-reference/responses) を使用する [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] に解決します。アプリケーションで [Chat Completions API](https://platform.openai.com/docs/api-reference/chat) が必要な場合は、[`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] を使用するか、[`set_default_openai_api("chat_completions")`][agents.set_default_openai_api] を呼び出してください。

### デフォルトモデル {#default-model}

デフォルトの OpenAI プロバイダーを使用する場合、SDK は次の順序で設定を確認し、最初に値が設定されているものを使用します。

1. **実行全体**では、`RunConfig.model` がその実行内のすべてのエージェントのモデル設定を上書きします。
2. **個々のエージェント**では、`Agent.model` がそのエージェントのモデルを設定します。
3. **アプリケーション全体**では、実行にもエージェントにもモデルが指定されていない場合に、`OPENAI_DEFAULT_MODEL` がデフォルトを設定します。

3 つとも未設定の場合、SDK は [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) を `reasoning.effort="none"` と `verbosity="low"` で使用します。

アプリケーションのデフォルトを変更するには、アプリケーションを起動する前に環境変数を設定してください。

```bash
export OPENAI_DEFAULT_MODEL=gpt-6.2-sol
python3 my_awesome_agent.py
```

1 回の実行に限ってエージェントのモデルを上書きするには、`RunConfig` を `Runner.run()` に渡します。この例では、その実行で `gpt-6.2-sol` を使用します。以降の実行では、エージェントは元のモデルを使用します。

```python
from agents import Agent, RunConfig, Runner

agent = Agent(name="Assistant", model="gpt-5.6-luna")

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model="gpt-6.2-sol"),
)
```

以前は保存済みの OpenAI プロンプトを使ってモデルを選択したり、モデル設定を行ったりしていた場合は、`Agent.model` と `Agent.model_settings` を明示的に設定してください。instructions と実行時の入力は、アプリケーションコードで組み立てます。[保存済みプロンプトからの移行](../agents.md#prompt-templates)を参照してください。

<a id="gpt-5-models"></a>
<a id="non-gpt-5-models"></a>

### 推論と出力の詳しさ {#reasoning-and-verbosity}

まずは選択したモデルのデフォルト設定を使用してください。たとえば、[GPT-6.2 Sol](https://developers.openai.com/api/docs/models/gpt-6.2-sol) では、SDK はテキスト出力の詳しさを低く設定し、推論の労力は API に委ねます。SDK は組み込みのデフォルトモデルに `effort="none"` を使用しますが、GPT-6.2 Sol はこの値を受け付けません。

推論時間を短くするには、モデルがサポートする、より低い労力レベルを試してください。[`ModelSettings`][agents.model_settings.ModelSettings] を使用すると、推論の労力とテキスト出力の詳しさを個別に調整できます。

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model="gpt-6.2-sol",
    model_settings=ModelSettings(reasoning=Reasoning(effort="low"), verbosity="low"),
)
```

各モデルと API がサポートする労力レベルについては、[推論ガイド](https://developers.openai.com/api/docs/guides/reasoning)を確認してください。ターンをまたぐモデルの推論を細かく制御する方法については、[推論モードとコンテキスト](#reasoning-mode-and-context)を参照してください。

### ComputerTool のモデル選択 {#computertool-model-selection}

ブラウザー操作タスクでは、スクリーンショットの解釈とアクションの選択に [GPT-6.1 Terra](https://developers.openai.com/api/docs/models/gpt-6.1-terra) をお試しください。エージェントに `model="gpt-6.1-terra"` を設定し、[`ComputerTool`][agents.tool.ComputerTool] を登録します。

[組み込みのデフォルトモデル](#default-model)である [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) も、コンピュータ操作をサポートしています。

Responses リクエストで指定されたモデルによって、SDK が送信するペイロードが決まります。GPT-6.1 Terra と GPT-5.6 Luna は、組み込みの `computer` ツールを使用します。`computer-use-preview` を明示的に指定したリクエストでは、従来の `computer_use_preview` ペイロードが引き続き使用されます。

[`ComputerTool`][agents.tool.ComputerTool] が登録されている場合、`tool_choice="computer"`、`"computer_use"`、`"computer_use_preview"` は、実際にリクエストで使用されるモデルに対応した組み込みのセレクターに正規化されます。`ComputerTool` が登録されていない場合、これらの文字列は引き続き通常の関数名として扱われます。

コンピュータ操作ツールのペイロードとプロバイダーファクトリーの詳細については、[ツール](../tools.md#computertool-and-the-responses-computer-tool)を参照してください。

### Responses 専用のツール機能 {#responses-only-tool-features}

次のツール機能は、OpenAI Responses モデルでのみサポートされています。

- [`ToolSearchTool`][agents.tool.ToolSearchTool]
- [`tool_namespace()`][agents.tool.tool_namespace]
- `@function_tool(defer_loading=True)` など、遅延読み込みに対応する Responses のツールインターフェース
- [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool]、`allowed_callers`、`tool_choice="programmatic_tool_calling"`

Chat Completions モデルや Responses 以外のバックエンドでは、これらの機能を使用できません。遅延読み込みツールを使用する場合は、エージェントに `ToolSearchTool()` を追加し、名前空間名だけを指定したり、遅延読み込み専用の関数名を強制したりせず、ツール選択に `auto` または `required` を指定してモデルにツールを読み込ませてください。設定の詳細と現在の制約については、[ホスト型ツール検索](../tools.md#hosted-tool-search)と[プログラムによるツール呼び出し](../tools.md#programmatic-tool-calling)を参照してください。

### Responses WebSocket トランスポート {#responses-websocket-transport}

デフォルトでは、Responses API リクエストは HTTP トランスポートを使用します。OpenAI Responses のプロバイダー経路を使用する場合は、WebSocket トランスポートを明示的に有効にできます。

#### 基本設定 {#basic-setup}

```python
from agents import set_default_openai_responses_transport

set_default_openai_responses_transport("websocket")
```

この設定は、デフォルトの OpenAI プロバイダーがモデル名を解決して得られる OpenAI Responses モデルに適用されます。`"gpt-6.2-sol"` のような文字列のモデル名も対象です。

トランスポートは、SDK がモデル名をモデルインスタンスに解決する際に選択されます。具体的な [`Model`][agents.models.interface.Model] オブジェクトを渡した場合、そのトランスポートはすでに決まっています。[`OpenAIResponsesWSModel`][agents.models.openai_responses.OpenAIResponsesWSModel] は WebSocket、[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] は HTTP を使用し、[`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] は引き続き Chat Completions を使用します。`RunConfig(model_provider=...)` を渡した場合は、グローバルのデフォルト設定ではなく、そのプロバイダーがトランスポートを選択します。

#### プロバイダー単位または実行単位の設定 {#provider-or-run-level-setup}

WebSocket トランスポートは、プロバイダー単位または実行単位でも設定できます。

```python
from agents import Agent, OpenAIProvider, RunConfig, Runner

provider = OpenAIProvider(
    use_responses_websocket=True,
    # Optional; if omitted, OPENAI_WEBSOCKET_BASE_URL is used when set.
    websocket_base_url="wss://your-proxy.example/v1",
    # Optional low-level websocket keepalive settings.
    responses_websocket_options={"ping_interval": 20.0, "ping_timeout": 60.0},
)

agent = Agent(name="Assistant")
result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

SDK の OpenAI インテグレーションを経由するプロバイダーでは、オプションでエージェント登録設定も指定できます。これは、ハーネス ID などのプロバイダーレベルの登録メタデータを OpenAI 側の構成で必要とする場合に使う高度なオプションです。

```python
from agents import (
    Agent,
    OpenAIAgentRegistrationConfig,
    OpenAIProvider,
    RunConfig,
    Runner,
)

provider = OpenAIProvider(
    use_responses_websocket=True,
    agent_registration=OpenAIAgentRegistrationConfig(harness_id="your-harness-id"),
)

agent = Agent(name="Assistant")
result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

#### `MultiProvider` による高度なルーティング {#advanced-routing-with-multiprovider}

プレフィックスに基づくモデルルーティングが必要な場合（たとえば、1 回の実行で `openai/...` と `any-llm/...` のモデル名を併用する場合）は、代わりに [`MultiProvider`][agents.MultiProvider] を使用し、そこで `openai_use_responses_websocket=True` を設定してください。

`MultiProvider` は、従来の 2 つのデフォルト動作を維持します。

- `openai/...` は OpenAI プロバイダーのエイリアスとして扱われるため、`openai/gpt-6.2-sol` はモデル `gpt-6.2-sol` としてルーティングされます。
- 不明なプレフィックスはそのまま転送されず、`UserError` が発生します。

名前空間付きモデル ID をそのまま受け取る OpenAI 互換エンドポイントを OpenAI プロバイダーの接続先にする場合は、そのまま転送する動作を明示的に有効にしてください。WebSocket を有効にしている構成では、`MultiProvider` の `openai_use_responses_websocket=True` も維持してください。

```python
from agents import Agent, MultiProvider, RunConfig, Runner

provider = MultiProvider(
    openai_base_url="https://openrouter.ai/api/v1",
    openai_api_key="...",
    openai_use_responses_websocket=True,
    openai_prefix_mode="model_id",
    unknown_prefix_mode="model_id",
)

agent = Agent(
    name="Assistant",
    instructions="Be concise.",
    model="openai/gpt-6.2-sol",
)

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

バックエンドが文字列 `openai/...` をそのまま必要とする場合は、`openai_prefix_mode="model_id"` を使用します。`openrouter/openai/gpt-6.2-sol` のようなほかの名前空間付きモデル ID をバックエンドが必要とする場合は、`unknown_prefix_mode="model_id"` を使用します。これらのオプションは、WebSocket トランスポートを使用しない場合でも `MultiProvider` で機能します。この例では、このセクションで説明しているトランスポート設定の一部として WebSocket を有効にしています。同じオプションは [`responses_websocket_session()`][agents.responses_websocket_session] でも使用できます。

`MultiProvider` 経由でルーティングする際に同じプロバイダーレベルの登録メタデータが必要な場合は、`openai_agent_registration=OpenAIAgentRegistrationConfig(...)` を渡すと、基盤となる OpenAI プロバイダーに転送されます。

カスタムの OpenAI 互換エンドポイントやプロキシを使用する場合、WebSocket トランスポートには、互換性のある WebSocket の `/responses` エンドポイントも必要です。このような構成では、`websocket_base_url` を明示的に設定する必要がある場合があります。

#### 注意事項 {#notes}

- これは WebSocket トランスポートを使った Responses API であり、[Realtime API](../realtime/guide.md) ではありません。Chat Completions には適用されません。OpenAI 以外のプロバイダーには、Responses の WebSocket `/responses` エンドポイントをサポートしている場合にのみ適用されます。
- 環境に `websockets` パッケージがない場合は、インストールしてください。
- WebSocket トランスポートを有効にしたら、[`Runner.run_streamed()`][agents.run.Runner.run_streamed] を直接使用できます。複数のターンやネストされたエージェントのツール呼び出しで同じ WebSocket 接続を再利用するワークフローには、ヘルパー関数 [`responses_websocket_session()`][agents.responses_websocket_session] を推奨します。[エージェントの実行](../running_agents.md)ガイドと [`examples/basic/stream_ws.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/stream_ws.py) を参照してください。
- 推論に時間がかかるターンや、一時的に遅延が大きくなるネットワークでは、`responses_websocket_options` で WebSocket のキープアライブ動作を調整してください。pong フレームの遅延を許容するには `ping_timeout` を増やします。ping を有効にしたままハートビートのタイムアウトを無効にするには、`ping_timeout=None` を設定します。WebSocket の低遅延よりも信頼性を重視する場合は、HTTP/SSE トランスポートを優先してください。
- デフォルトでは SDK は受信メッセージのサイズ上限を無効にします（`max_size=None`）。プロキシの背後で長時間稼働するエージェントプロセスや、メモリに制約のあるコンテナでは、`responses_websocket_options={"max_size": 8 * 1024 * 1024}` を設定してメッセージごとのメモリ使用量を制限してください。
- [Responses API WebSocket サービス](https://developers.openai.com/api/docs/guides/websocket-mode)は、接続ごとに一度に 1 つのレスポンスを処理し、各接続を 60 分に制限します。制限に達したら新しい接続を開いてください。複数の実行を並行して処理するには、複数の接続を使います。
- サービスは最新のレスポンスのみを接続ローカルのメモリに保持します。`4xx` または `5xx` のターンが失敗すると、`previous_response_id` が参照するレスポンスがそのメモリから除去されます。再接続後も、保存済みのレスポンスが利用可能であれば、そこから続行できます。ただし、`store=False` や ZDR のフローでは、永続化されたフォールバックはありません。`previous_response_id=None` で新しいチェーンを開始して入力コンテキスト全体を送信するか、ローカルで管理しているセッション状態からコンテキストを再構築してください。

### ホスト型マルチエージェント（実験的機能） {#hosted-multi-agent-experimental}

[Responses API のマルチエージェントベータ](https://developers.openai.com/api/docs/guides/responses-multi-agent)では、対応モデルが OpenAI のインフラストラクチャ上でサブエージェントを作成し、連携させることができます。エージェントの実行には引き続き `Runner` を使い、定義した関数ツールはアプリケーションが実行します。

このインテグレーションは実験的機能です。Responses WebSocket トランスポートを使用することで、ローカル関数の出力を `response.inject` で処理中のホスト型エージェントに返せます。`client.beta.responses.connect` を公開する `openai[realtime]` バージョン 2.45.0 以降のビルドが必要です。インターフェースとベータ版のアイテムスキーマは、一般提供までに変更される場合があります。

#### モデルの設定 {#configure-the-model}

実験的モジュールからモデルをインポートし、SDK の `Agent` に割り当てます。

```python
from agents import Agent
from agents.extensions.experimental.hosted_multi_agent import OpenAIHostedMultiAgentModel

agent = Agent(
    name="Research coordinator",
    instructions="Delegate independent research tasks, then synthesize the findings.",
    model=OpenAIHostedMultiAgentModel(model="gpt-6.2-sol", config={"max_concurrent_subagents": 3}),
)
```

`OpenAIHostedMultiAgentModel` をインスタンス化すると、`multi_agent.enabled` が有効になり、WebSocket ヘッダー `OpenAI-Beta: responses_multi_agent=v1` が送信されます。`openai_client` を指定しない限り、モデルはデフォルトの OpenAI クライアントを使用します。`max_concurrent_subagents` を省略すると、サービスのデフォルトが使用されます。

#### ローカルの関数ツール {#local-function-tools}

すべてのホスト型エージェントは、リクエストに設定されたモデルとツールを共有します。どのホスト型エージェントが関数を呼び出すかは、Responses API が決定します。通常の SDK ランナーが関数をローカルで実行し、同じ呼び出し ID を持つ `function_call_output` を進行中の WebSocket レスポンスに挿入します。これにより、サービスは呼び出し元のホスト型エージェントの処理を再開できます。関数の実行には、引き続きランナーの通常のガードレール、フック、失敗時の変換処理が適用されます。SDK のツール承認による中断はサポートされていません。`needs_approval` の設定が `False` ではない関数ツールは、リクエストの送信前に拒否されます。

呼び出し元に応じたログ記録や認可が必要なツールでは、`get_hosted_agent_metadata()` を使用します。

```python
from typing import Any

from agents.decorators import tool
from agents.extensions.experimental.hosted_multi_agent import get_hosted_agent_metadata
from agents.tool_context import ToolContext


@tool
def lookup_document(ctx: ToolContext[Any], section: str) -> str:
    metadata = get_hosted_agent_metadata(ctx)
    caller = metadata.agent_name if metadata else "unknown"
    print(f"tool caller: {caller}; call ID: {ctx.tool_call_id}")
    return f"Contents for {section}"
```

ホスト型エージェント名は観測用のメタデータであり、ローカルルーティングには使用しません。出力は、SDK が提供する呼び出し ID でルーティングしてください。副作用のあるツールでは、その呼び出し ID を冪等性キーとして使い、必要な認可はツールの実行前または実行中にアプリケーションコードで適用してください。このモデルでは `needs_approval` を使用しないでください。ツールの引数と出力は、Responses API の境界を越えてやり取りされます。

#### 出力とストリーミングの動作 {#output-and-streaming-behavior}

`/root` に帰属し、フェーズが `final_answer` のメッセージのみが、通常の最終メッセージになります。実験的アダプターは、サブエージェントのメッセージとホスト側のオーケストレーションレコードを高レベルの `RunResult` から除外します。SDK がそれらのレコードをローカル関数として実行することはありません。

raw ストリーミングでは、ホスト側の出力アイテムや `response.inject.created` の確認応答を含むベータ版 Responses イベントが引き続き公開されます。関数呼び出しの準備ができると、アダプターは進行中の 1 つのプロバイダーレスポンスを SDK が認識できる論理的なモデルターンに分割し、ランナーが出力を生成した後に同じプロバイダーレスポンスを再開します。アイテムやツール呼び出しがどのホスト型エージェントに帰属するかを特定するには、raw のホスト側アイテムまたは `ToolContext` に対して `get_hosted_agent_metadata()` を使用します。

#### SDK のオーケストレーションとの関係 {#relationship-to-sdk-orchestration}

ホスト型マルチエージェントは、SDK のハンドオフや Agents-as-tools とは別の仕組みです。

- ホスト型マルチエージェントは、OpenAI のサービス上にサブエージェントを作成します。アプリケーションがそれらのサブエージェントを作成したり、スケジューリングしたりすることはありません。
- SDK のハンドオフは、ローカル SDK でアクティブな `Agent` を切り替えます。この実験的モデルを使用すると、すべてのホスト型エージェントに同じハンドオフツールが渡され、処理の担当が競合するため、ハンドオフは拒否されます。
- Agents-as-tools は引き続き利用できますが、使用するとクライアント側とサーバー側のオーケストレーションが入れ子になります。追加のレイテンシー、コスト、ツールの公開範囲を十分に検討してください。

#### 現在の制限事項 {#current-limitations}

この実験的モデルは、`reasoning.summary`、`max_tool_calls`、および呼び出し元が指定した `multi_agent` または `betas` による上書きを受け付けません。ベータ版は Responses の `/compact` エンドポイントをサポートしていません。ただし、サービスがホスト型エージェントごとのコンテキストを個別に自動圧縮するため、`context_management.compact_threshold` を明示的に指定できます。

1 つの `OpenAIHostedMultiAgentModel` インスタンスが同時に保持できるアクティブなホスト側レスポンスは、最大 1 つです。ローカル関数の出力を待っている途中で実行を打ち切った場合は、`await model.close()` を呼び出して、その WebSocket を解放してください。処理中のホスト側レスポンスを別のプロセスやイベントループで復元することは、現在サポートされていません。

ベータ版 Responses API の動作については、[OpenAI マルチエージェントガイド](https://developers.openai.com/api/docs/guides/tools-multi-agent)を参照してください。SDK の非ストリーミングとストリーミングでの使い方については、[`examples/agent_patterns/hosted_multi_agent_beta.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/hosted_multi_agent_beta.py) を参照してください。

## OpenAI 以外のモデル {#non-openai-models}

OpenAI 以外のプロバイダーが必要な場合は、まず SDK 組み込みのプロバイダー連携機能を使用してください。多くの構成では、サードパーティーアダプターを追加する必要はありません。各パターンのコード例は [examples/model_providers](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/) にあります。

### OpenAI 以外のプロバイダーとの連携方法 {#ways-to-integrate-non-openai-providers}

| 方法 | 使用する場面 | 適用範囲 |
| --- | --- | --- |
| [`set_default_openai_client`][agents.set_default_openai_client] | ほとんど、またはすべてのエージェントで、1 つの OpenAI 互換エンドポイントをデフォルトにする場合 | グローバルのデフォルト |
| [`ModelProvider`][agents.models.interface.ModelProvider] | 1 つのカスタムプロバイダーを特定の実行に適用する場合 | 実行単位 |
| [`Agent.model`][agents.agent.Agent.model] | エージェントごとに異なるプロバイダーや具体的なモデルオブジェクトが必要な場合 | エージェント単位 |
| サードパーティーアダプター | 組み込みの連携方法にはないプロバイダー対応やルーティング機能が必要な場合 | [サードパーティーアダプター](#third-party-adapters)を参照 |

次の組み込み機能を使って、ほかの LLM プロバイダーと連携できます。

1. [`set_default_openai_client`][agents.set_default_openai_client] は、`AsyncOpenAI` のインスタンスをグローバルの LLM クライアントとして使用する場合に便利です。LLM プロバイダーに OpenAI 互換 API エンドポイントがあり、`base_url` と `api_key` を設定できる場合に使います。設定を変更できるコード例については、[examples/model_providers/custom_example_global.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_global.py) を参照してください。
2. [`ModelProvider`][agents.models.interface.ModelProvider] は `Runner.run` レベルで設定します。特定の実行に含まれるすべてのエージェントに、カスタムモデルプロバイダーを適用できます。設定を変更できるコード例については、[examples/model_providers/custom_example_provider.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_provider.py) を参照してください。
3. [`Agent.model`][agents.agent.Agent.model] では、特定のエージェントインスタンスにモデルを指定できます。これにより、エージェントごとに異なるプロバイダーを組み合わせて使用できます。設定を変更できるコード例については、[examples/model_providers/custom_example_agent.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_agent.py) を参照してください。

プロバイダーが[ライブ入力](../running_agents.md#send-input-to-an-active-run)を受け付ける場合、[`Model.get_live_input_mode()`][agents.models.interface.Model.get_live_input_mode] は、どのタイミングで入力を渡すかをランナーに伝えます。デフォルトの `"steer"` では、ツールと会話の設定を確認した後に、ランナーがリクエストを中断できます。リクエストをキャンセルしてもリモート側の処理が継続する可能性がある場合は、`"queue"` を返してください。プロバイダーがツールの実行結果など、別の入力を先に必要としている間は、`"defer"` を返してください。

`platform.openai.com` の API キーをお持ちでない場合は、`set_tracing_disabled()` でトレーシングを無効にするか、[別のトレーシングプロセッサー](../tracing.md)を設定することを推奨します。

``` python
from agents import Agent, AsyncOpenAI, OpenAIChatCompletionsModel, set_tracing_disabled

set_tracing_disabled(disabled=True)

client = AsyncOpenAI(api_key="Api_Key", base_url="Base URL of Provider")
model = OpenAIChatCompletionsModel(model="Model_Name", openai_client=client)

agent = Agent(name="Helping Agent", instructions="You are a Helping Agent", model=model)
```

!!! note

    多くの LLM プロバイダーがまだ Responses API をサポートしていないため、これらのコード例では Chat Completions API とモデルを使用しています。お使いの LLM プロバイダーが Responses API をサポートしている場合は、Responses の使用を推奨します。

### 進捗の報告と実行の一時停止 {#report-progress-or-pause-a-run}

カスタムの [`Model`][agents.models.interface.Model] を実装する場合、進捗メッセージの後に次のターンを要求するには、[`ModelResponse`][agents.items.ModelResponse] の `end_turn=False` を設定します。次のモデル呼び出しの前に一時停止するには、アプリケーションが処理できる理由を `checkpoint_reason` に設定します。出力を再現でき、実行待ちのアクションがない場合にのみ、チェックポイントを返してください。

ストリーミングの場合は、終端イベントを検証し、[`Model.with_turn_decision()`][agents.models.interface.Model.with_turn_decision] が返すコピーを yield してください。ランナーはアダプターの判断を使用します。raw イベントに同名のフィールドがあっても、そのフィールドで実行を制御することはできません。

## サードパーティーアダプター {#third-party-adapters}

サードパーティーアダプターは、SDK 組み込みのプロバイダー連携機能では不十分な場合にのみ使用してください。この SDK で OpenAI モデルのみを使用する場合は、Any-LLM や LiteLLM ではなく、組み込みの [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] の利用を優先してください。サードパーティーアダプターは、OpenAI モデルと OpenAI 以外のプロバイダーを組み合わせる場合や、アダプターでしか利用できないプロバイダー対応やルーティング機能が必要な場合に適しています。アダプターは SDK と上流のモデルプロバイダーの間に互換性レイヤーを追加するため、対応機能やリクエストの意味はプロバイダーによって異なる場合があります。SDK は現在、Any-LLM と LiteLLM のアダプター連携をベストエフォートのベータ機能として提供しています。

### Any-LLM {#any-llm}

Any-LLM によるプロバイダー対応やルーティングが必要な場合に向け、Any-LLM のサポートをベストエフォートのベータ機能として提供しています。

上流のプロバイダーへの接続経路に応じて、Any-LLM は Responses API、Chat Completions 互換 API、またはプロバイダー固有の互換性レイヤーを使用します。

Any-LLM アダプターには Python 3.11 以降が必要です。Python 3.10 では、pip は基本の SDK をインストールしますが、`any-llm` extra の依存関係はインストールしません。

Any-LLM が必要な場合は、`openai-agents[any-llm]` をインストールし、[`examples/model_providers/any_llm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_auto.py) または [`examples/model_providers/any_llm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_provider.py) を参考にしてください。[`MultiProvider`][agents.MultiProvider] で `any-llm/...` のモデル名を指定する方法、`AnyLLMModel` を直接インスタンス化する方法、実行単位で `AnyLLMProvider` を使う方法があります。使用するモデル API を明示的に固定する必要がある場合は、`AnyLLMModel` をインスタンス化するときに `api="responses"` または `api="chat_completions"` を渡します。

Any-LLM の Chat Completions 経路では、[`ModelSettings.extra_body`][agents.model_settings.ModelSettings.extra_body] はネストされた引数 `extra_body` のままです。Agents SDK は、このマッピングを Any-LLM 呼び出しのトップレベルの引数にはマージしません。プロバイダー固有のリクエストボディフィールドは `extra_body` のマッピング内に含めてください。

Any-LLM はサードパーティーのアダプターレイヤーであるため、プロバイダーの依存関係や機能の制約は、SDK ではなく上流で決まります。上流のプロバイダーが使用量メトリクスを返す場合、SDK に自動で引き継がれます。ただし、ストリーミング対応の Chat Completions バックエンドでは、使用量を含むチャンクを出力するために `ModelSettings(include_usage=True)` が必要な場合があります。structured outputs、ツール呼び出し、使用量のレポート、または Responses 固有の動作に依存する場合は、実際にデプロイする予定のプロバイダーバックエンドで検証してください。

### LiteLLM {#litellm}

LiteLLM 固有のプロバイダー対応やルーティングが必要な場合に向け、LiteLLM のサポートをベストエフォートのベータ機能として提供しています。

LiteLLM が必要な場合は、`openai-agents[litellm]` をインストールし、[`examples/model_providers/litellm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_auto.py) または [`examples/model_providers/litellm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_provider.py) を参考にしてください。`litellm/...` のモデル名を使うか、[`LitellmModel`][agents.extensions.models.litellm_model.LitellmModel] を直接インスタンス化できます。

LiteLLM アダプター経由でアクセスするプロバイダーの中には、デフォルトでは SDK の使用量メトリクスに値を設定しないものもあります。使用量のレポートが必要な場合は `ModelSettings(include_usage=True)` を渡してください。また、structured outputs、ツール呼び出し、使用量のレポート、またはアダプター固有のルーティング動作に依存する場合は、実際にデプロイする予定のプロバイダーバックエンドで検証してください。

LiteLLM がレスポンスオブジェクトについて Pydantic のシリアライザー警告を出す場合は、LiteLLM アダプターをインポートする前に、SDK の互換性パッチを有効にできます。

```bash
export OPENAI_AGENTS_ENABLE_LITELLM_SERIALIZER_PATCH=true
```

このパッチはデフォルトで無効で、値が `1` または `true` の場合にのみ有効になります。LiteLLM の非公開のログ用ヘルパーをラップして、特定の種類のレスポンスシリアライズ警告を抑制します。そのため、一般的なシリアライズ設定ではなく、特定の問題に対する回避策として扱ってください。LiteLLM の非公開 API に依存するため、LiteLLM をアップグレードする際は再検証し、上流で警告が出なくなったら環境変数を削除してください。

## 単一ワークフローでのモデルの併用 {#mixing-models-in-one-workflow}

振り分け用のエージェントに高速なモデルを使用し、複雑なリクエストは、より高性能なモデルを使うエージェントにハンドオフできます。ランナーが各エージェントの選択を尊重するように、それぞれのエージェントに `model` を設定し、`RunConfig.model` は未設定のままにします。

リクエストに応じて最初のモデルを選択する場合は、[Decisions API による分類（オプション）](#decisions-api)を参照してください。

デフォルトプロバイダーを使用するにはモデル名を渡します。ワークフロー内のモデル名を解決するには、`RunConfig.model_provider` に [`ModelProvider`][agents.models.interface.ModelProvider] を設定します。[`Model`][agents.models.interface.Model] のインスタンスを、エージェントに直接渡すこともできます。

以下の例では、モデルを指定する 2 つの方法を示すために、Responses と Chat Completions の両方を使用します。ほとんどのワークフローでは、すべてのエージェントで同じ API を使用してください。異なる API を併用する場合は、ワークフローで必要なツールや機能が両方でサポートされていることを確認してください。

```python
import asyncio

from agents import Agent, Runner, AsyncOpenAI, OpenAIChatCompletionsModel

spanish_agent = Agent(
    name="Spanish agent",
    instructions="You only speak Spanish.",
    model="gpt-6.2-sol",  # (1)!
)

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model=OpenAIChatCompletionsModel(  # (2)!
        model="gpt-6.2-sol", openai_client=AsyncOpenAI()
    ),
)

triage_agent = Agent(
    name="Triage agent",
    instructions="Handoff to the appropriate agent based on the language of the request.",
    handoffs=[spanish_agent, english_agent],
    model="gpt-6-luna",
)


async def main():
    result = await Runner.run(triage_agent, input="Hola, ¿cómo estás?")
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

1. OpenAI モデルの名前を直接指定します。
2. [`Model`][agents.models.interface.Model] の実装を渡します。

エージェントごとに設定を調整することもできます。たとえば、`gpt-6-luna` でカスタムの temperature を使用するには、推論の労力を `"none"` に設定します。

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model="gpt-6-luna",
    model_settings=ModelSettings(temperature=0.1, reasoning=Reasoning(effort="none")),
)
```

### プロバイダーをまたいだモデルの併用 {#mixing-models-across-providers}

エージェント間で会話履歴やツールを渡す前に、各プロバイダーが何をサポートしているか確認してください。サポートされていないツールは除外し、テキスト専用モデルに渡す入力からはマルチモーダル入力を除外してください。プロバイダーが構造化出力のスキーマを強制できない場合は、出力を検証してください。

## OpenAI Responses の詳細設定 {#advanced-openai-responses-settings}

### 推論モードとコンテキスト {#reasoning-mode-and-context}

難しいタスクでは、`reasoning.mode="pro"` を使うことで、対応モデルが回答により多くの時間をかけられます。モデルが以前のターンの推論を利用できるかどうかは、`reasoning.context` で制御します。各設定の対応状況は個別に確認してください。たとえば、以下の組み合わせは Responses API の GPT-5.6 Sol で動作します。

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

agent = Agent(
    name="Deep research agent",
    model="gpt-5.6-sol",
    model_settings=ModelSettings(
        reasoning=Reasoning(
            mode="pro",
            effort="max",
            context="all_turns",
        ),
    ),
)
```

この 3 つの設定のうち、Chat Completions アダプターが転送するのは `reasoning.effort` のみです。`mode` と `context` は、警告を出して無視します。その警告をエラーにするには、OpenAI プロバイダーで `strict_feature_validation=True` を設定してください。

`context="all_turns"` を使用する場合は、`previous_response_id` やサーバー側の Responses API の会話機能で会話を保持するか、以前の推論アイテムを次のリクエストに含めてください。ステートレスな `store=False` の呼び出しでは、レスポンスに `reasoning.encrypted_content` を含めるように要求し、得られた推論アイテムを次のリクエストの入力に含めます。

### 推論の期限 {#reasoning-deadlines}

複数回の呼び出しにわたり、モデルが自身の回答を確認する時間を確保するには、[永続的な推論](../running_agents.md#persistent-reasoning)を使用します。モデルが 1 回のリクエストで行う推論量を制御するには、代わりに `reasoning.effort` を設定します。この 2 つの設定は併用できません。

トップレベルのエージェントで、標準の OpenAI Responses モデルを使用します。親エージェントは、[ツールとして使用されるエージェント](../agents.md#manager-agents-as-tools)のチェックポイントから再開できません。そのエージェントを個別に実行するか、子エージェントには期限を設定しないでください。期限を設定したトップレベルのエージェントでも、通常のツールは呼び出せます。

`truncation` は未設定のままにしてください。SDK は `clock` 名前空間をホスト型ツール用に予約しています。永続的な推論は、Chat Completions、`conversation_id`、`OpenAIConversationsSession`、[ホスト型マルチエージェント](#hosted-multi-agent-experimental)をサポートしていません。ローカルの履歴を使用するか、`previous_response_id` で[保存済みのレスポンスをチェーン化](../results.md#server-managed-continuation)できます。

承認済みツールの実行を再開する前に、ワーカーの期限設定を確認してください。期限によるチェックポイントの後、または期限更新が次回に向けて設定されている場合に、[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] のインスタンスを使用すると、SDK はツールを実行する前にその設定を確認できます。モデル名またはデフォルトモデルを使用していると、ツールが先に実行される場合があります。その後、SDK から設定が不足していると報告された場合は、設定を修正し、更新された `RunState` から再開して、ツールの実行結果を保持してください。

### 主な `ModelSettings` の詳細オプション {#common-advanced-modelsettings-options}

OpenAI Responses API を使用する場合、いくつかのリクエストフィールドには `ModelSettings` に対応する直接指定用のフィールドがあるため、`extra_args` は不要です。

- `parallel_tool_calls`: 同じターンで複数のツール呼び出しを許可するかどうかを指定します。
- `truncation`: `"auto"` を設定すると、コンテキストが上限を超える場合に、Responses API はエラーを返す代わりに、会話の最も古いアイテムを削除します。
- `store`: 生成されたレスポンスを、後で取得できるようにサーバー側に保存するかどうかを制御します。これは、レスポンス ID を使って続行するワークフローや、`store=False` の場合にローカル入力への切り替えが必要になるセッション圧縮フローに影響します。
- `context_management`: `compact_threshold` による Responses の圧縮など、サーバー側のコンテキスト処理を設定します。
- `prompt_cache_retention`: 以前のモデルファミリーの保持期間を延長する設定です。たとえば、`"24h"` を指定できます。
- `prompt_cache_options`: 暗黙的なプロンプトキャッシュと明示的なプロンプトキャッシュのどちらを使用するか選択します。明示的なキャッシュをサポートする GPT-5.6 以降のモデルでは、キャッシュの TTL を `"30m"` に設定できます。
- `response_include`: `web_search_call.action.sources`、`file_search_call.results`、`reasoning.encrypted_content` など、より多くの情報を含むレスポンスペイロードを要求します。
- `top_logprobs`: 上位トークンの対数確率を要求するには、推論を無効にできるモデルを選び、`reasoning={"effort": "none"}` を設定します。SDK は `message.output_text.logprobs` も自動的に追加します。
- `retry`: モデル呼び出しに対するランナーの再試行設定を有効にします。[ランナーによる再試行](#runner-managed-retries)を参照してください。

```python
from agents import Agent, ModelSettings

research_agent = Agent(
    name="Research agent",
    model="gpt-6.1-terra",
    model_settings=ModelSettings(
        parallel_tool_calls=False,
        truncation="auto",
        store=True,
        context_management=[{"type": "compaction", "compact_threshold": 200000}],
        prompt_cache_options={"mode": "explicit", "ttl": "30m"},
        response_include=["web_search_call.action.sources"],
        reasoning={"effort": "none"},
        top_logprobs=5,
    ),
)
```

明示的なプロンプトキャッシュでは、再利用可能なプレフィックスの末尾にあたるコンテンツパートにブレークポイントを追加します。Responses と Chat Completions の両方のリクエストで、同じ `ModelSettings.prompt_cache_options` フィールドがそのまま渡されます。Chat Completions の変換処理では、テキスト、画像、音声、ファイルの各コンテンツパートに設定されたブレークポイントが維持されます。

```python
from agents import Runner

result = await Runner.run(
    research_agent,
    [
        {
            "role": "user",
            "content": [
                {
                    "type": "input_text",
                    "text": "Reusable background material...",
                    "prompt_cache_breakpoint": {"mode": "explicit"},
                },
                {
                    "type": "input_text",
                    "text": "Analyze the latest question.",
                },
            ],
        }
    ],
)
```

従来の保持期間設定を使用する以前のモデルファミリーでは、引き続き `prompt_cache_retention` を利用できます。直接指定する `ModelSettings` フィールドと、`extra_args` 内の同じキーを併用しないでください。

`store=False` を設定すると、Responses API はそのレスポンスを後からサーバー側で取得できるようには保持しません。これはステートレスまたはゼロデータ保持方式のフローで役立ちますが、通常はレスポンス ID を再利用する機能も、代わりにローカルで管理する状態に依存することになります。たとえば、[`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] は、直前のレスポンスが保存されていない場合、デフォルトの `"auto"` の圧縮処理を入力ベースの圧縮に切り替えます。[セッションガイド](../sessions/index.md#openai-responses-compaction-sessions)を参照してください。

サーバー側の圧縮と [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] は異なります。`context_management=[{"type": "compaction", "compact_threshold": ...}]` は Responses API のリクエストごとに送信され、組み立てられたコンテキストがしきい値を超えると、API はレスポンスの一部として圧縮アイテムを返すことができます。`OpenAIResponsesCompactionSession` はターンの間に独立した `responses.compact` エンドポイントを呼び出し、ローカルのセッション履歴を書き換えます。

### `extra_args` の指定 {#passing-extra_args}

プロバイダー固有のリクエストフィールドや、SDK がまだトップレベルで直接公開していない新しいリクエストフィールドが必要な場合は、`extra_args` を使用します。

OpenAI モデルを使用する場合、`extra_args` を使って、オプションのパラメーター（たとえば `user` や `service_tier`）を Responses API と Chat Completions API の両方に渡せます。対応モデルで[高速モード](https://developers.openai.com/api/docs/guides/fast-mode)を使うには、`extra_args={"service_tier": "fast"}` を設定します。`"priority"` も引き続き同等です。同じリクエストフィールドを、`ModelSettings` の直接指定用フィールドでも設定しないでください。

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model="gpt-6-luna",
    model_settings=ModelSettings(
        temperature=0.1,
        reasoning=Reasoning(effort="none"),
        extra_args={"service_tier": "flex", "user": "user_12345"},
    ),
)
```

[バックグラウンドモード](https://developers.openai.com/api/docs/guides/background)では、Responses API を直接使用してください。`OpenAIResponsesModel` は `extra_args={"background": True}` を転送しますが、`Runner.run()` は完了をポーリングしません。API が `queued` または `in_progress` を返すと、リクエストがまだ進行中でも、実行から空の `final_output` が返されることがあります。

すでにバックグラウンドのレスポンスを開始しており、実行から [`result.last_response_id`][agents.result.RunResultBase.last_response_id] が返された場合は、新しいリクエストを送信する前に、レスポンスのステータスを確認してください。同じ `AsyncOpenAI` クライアントで `await client.responses.retrieve(result.last_response_id)` を呼び出します。レスポンスを取得しても、エージェントの実行は再開されません。

## モデル呼び出しのタイムアウト {#model-call-timeouts}

[`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] に正の秒数を指定すると、モデル呼び出しの各試行に時間制限を設けられます。タイムアウトはストリーミングと非ストリーミングの両方の呼び出しに適用され、トランスポートでの待機時間を含む試行全体が対象です。エージェントの実行全体、関数ツールの実行、再試行時のバックオフには適用されません。

```python
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(timeout=30.0),
)
```

試行が制限時間を超えると、SDK はその試行をキャンセルし、クリーンアップの完了を待ってから [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError] を送出します。ランナーによる再試行が有効な場合、SDK は `context.normalized.is_timeout` を `True` に設定し、タイムアウトの失敗を再試行ポリシーに渡します。たとえば、`retry_policies.network_error()` はこの分類に一致します。許可された再試行には、その試行用のタイムアウトが改めて適用されます。SDK は再試行の前に、引き続き通常の[再実行の安全性ルール](#safety-boundaries)を適用します。

## ランナーによる再試行 {#runner-managed-retries}

失敗したモデル呼び出しをランナーが再試行できるようにするには、`ModelSettings(retry=...)` でポリシーを設定します。このポリシーは実行時にのみ適用されます。[安全に再試行できる](#safety-boundaries)場合、ランナーは以前のターンのツールを再実行せずに、その呼び出しをやり直せます。

[OpenAI Python クライアント](https://github.com/openai/openai-python#retries)も、レート制限エラー（429）が発生したリクエストなど、一部の HTTP リクエストをデフォルトで再試行します。ステートレスなモデル呼び出しの初回試行では、エラーがランナーに届く前にクライアントが再試行する場合があります。これらのリクエストは `ModelRetrySettings.max_retries` にカウントされません。

これらのエラーに対する再試行をランナーだけで制御するには、モデルに渡す `AsyncOpenAI` または `AsyncAzureOpenAI` クライアントで `max_retries=0` を設定してください。以下の例では `retry_policies.retry_after()` を使い、サーバーが指定した待機時間に従い、指定がないレスポンスにはバックオフを適用します。

Responses WebSocket トランスポートでは、`retry_policies.provider_suggested()` はレスポンス前の過負荷フレームと、コードを持たない `server_error` フレームを再試行の提案として認識します。これだけでは再試行は有効になりません。引き続き `ModelRetrySettings` が必要で、通常の再実行の安全性チェックも適用されます。レスポンスイベントが 1 つでも到着している場合、SDK はリクエストを再実行しません。

```python
from agents import Agent, ModelRetrySettings, ModelSettings, retry_policies

agent = Agent(
    name="Assistant",
    model="gpt-6.2-sol",
    model_settings=ModelSettings(
        retry=ModelRetrySettings(
            max_retries=4,
            backoff={
                "initial_delay": 0.5,
                "max_delay": 5.0,
                "multiplier": 2.0,
                "jitter": True,
            },
            policy=retry_policies.any(
                retry_policies.provider_suggested(),
                retry_policies.retry_after(),
                retry_policies.network_error(),
                retry_policies.http_status([408, 409, 429, 500, 502, 503, 504]),
            ),
        )
    ),
)
```

`ModelRetrySettings` には 3 つのフィールドがあります。

<div class="field-table" markdown="1">

| フィールド | 型 | 備考 |
| --- | --- | --- |
| `max_retries` | `int | None` | 初回リクエストの後に許可する再試行回数です。 |
| `backoff` | `ModelRetryBackoffSettings | dict | None` | ポリシーが明示的な待機時間を返さずに再試行する場合の、デフォルトの待機戦略です。`backoff.max_delay` が制限するのは、計算されたバックオフの待機時間だけです。ポリシーが明示的に返した待機時間や retry-after ヒントには上限を適用しません。 |
| `policy` | `RetryPolicy | None` | 再試行するかどうかを判断するコールバックです。このフィールドは実行時専用で、シリアライズされません。 |

</div>

再試行ポリシーには、次の情報を含む [`RetryPolicyContext`][agents.retry.RetryPolicyContext] が渡されます。

- `attempt` と `max_retries`。試行の状況に応じた判断に使用できます。
- `stream`。ストリーミングと非ストリーミングで処理を分岐できます。
- `error`。未加工の情報を検査できます。
- `normalized` の情報。たとえば、`status_code`、`retry_after`、`error_code`、`is_network_error`、`is_timeout`、`is_abort` などです。
- 基盤となるモデルアダプターが再試行の指針を提供できる場合の `provider_advice`。
- ポリシーの実行前に確定された、再実行の安全性に関する情報である `response_started`、`replay_safety`、`stateful_request`。`replay_safety` は `"safe"`、`"unsafe"`、`"unknown"` のいずれかです。`stateful_request` は、リクエストが `previous_response_id` または `conversation_id` を使用する場合に true になります。

ポリシーは、次のいずれかを返すことができます。

- `True` または `False`。単純に再試行の可否を決める場合に使います。
- [`RetryDecision`][agents.retry.RetryDecision]。待機時間の上書き、診断用の理由の付与、または対象を限定した安全でない再実行の明示的な承認を行う場合に使います。

SDK は `retry_policies` に、すぐに使えるヘルパーを公開しています。

| ヘルパー | 動作 |
| --- | --- |
| `retry_policies.never()` | 常に再試行しません。 |
| `retry_policies.provider_suggested()` | プロバイダーから再試行の指針が得られる場合は、それに従います。 |
| `retry_policies.network_error()` | 一時的なトランスポート障害やタイムアウトに一致します。 |
| `retry_policies.http_status([...])` | 指定された HTTP ステータスコードに一致します。 |
| `retry_policies.retry_after()` | retry-after ヒントがある場合に限り、その待機時間を使用して再試行します。このヘルパーは retry-after の値を明示的なポリシーの待機時間として扱うため、`backoff.max_delay` による上限は適用されません。 |
| `retry_policies.any(...)` | 内部のポリシーが 1 つでも再試行を許可すると、再試行します。 |
| `retry_policies.all(...)` | 内部のすべてのポリシーが再試行を許可した場合にのみ、再試行します。 |

ポリシーを組み合わせる際は、最初の構成要素として `provider_suggested()` を使うのが最も安全です。プロバイダーが再実行の拒否と安全性の承認を区別できる場合、どちらの判断も維持するためです。

### 安全性の境界 {#safety-boundaries}

一部の失敗は再試行されません。

- 中断エラー。
- ストリーミング実行で、安全に再実行できなくなる形で出力がすでに始まっている場合。
- プログラムによるツール呼び出しのリクエストなど、ローカルの副作用を理由に別途再実行が拒否されているリクエスト。ただし、プロバイダーが独立に再実行を安全と判定した場合を除きます。

プロバイダーが安全でないと判定した失敗も、デフォルトでは再試行できません。ローカルの副作用を理由とする別個の拒否がない非ストリーミングリクエストでは、アプリケーションが `RetryDecision(retry=True, approve_unsafe_replay=True)` を返すことで、プロバイダー側の再実行リスクを受け入れられます。この承認を与える前に `context.response_started`、`context.replay_safety`、`context.stateful_request` を確認し、プロバイダー側の処理が繰り返されても問題がない場合にのみ承認してください。通常の `RetryDecision(retry=True)` では再実行保護を回避できません。また、`approve_unsafe_replay=True` ではストリーミングの再試行やローカルの副作用を承認できません。

`previous_response_id` または `conversation_id` を使用するステートフルな後続リクエストでは、再実行の安全性が不明な場合、安全側に倒して再試行しません。このようなリクエストでは、`network_error()` や `http_status([500])` のような、プロバイダーの判断に基づかない条件だけでは不十分です。通常は `retry_policies.provider_suggested()` を使用して、プロバイダーからの安全な再実行の承認を含めてください。または、上記のとおり、プロバイダーが安全でないと判定した非ストリーミングの失敗について、再実行を明示的に承認してください。

### ランナー設定とエージェント設定のマージ動作 {#runner-and-agent-merge-behavior}

`retry` と `retry.backoff` はフィールド単位でマージされます。`RunConfig.model_settings` の各フィールドが `None` でない場合は、`Agent.model_settings` の同じフィールドより優先されます。対応する実行レベルのフィールドが未設定の場合は、エージェントのフィールドが引き続き有効です。

- エージェントごとの再試行上限を維持しながら、再試行ポリシーを共有するには、`RunConfig.model_settings.retry` で `policy` を設定し、その `max_retries` は未設定にしてください。各エージェントでは `max_retries` を設定します。
- 実行レベルで `max_retries=0` を明示すると、エージェント側で正の再試行上限を設定していても、ランナーによる再試行は無効になります。
- エージェントで `backoff.initial_delay=0` を設定し、`RunConfig` では `backoff.max_delay=0.2` のみを設定した場合、マージ後のバックオフ設定では両方の値が使用されます。
- `policy` は実行時専用です。そのため、シリアライズされた `ModelSettings` には `max_retries` と `backoff` が残りますが、コールバック自体は含まれません。

より詳しいコード例については、[`examples/basic/retry.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry.py) と[アダプターを使った再試行のコード例](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry_litellm.py)を参照してください。

## OpenAI 以外のプロバイダーのトラブルシューティング {#troubleshooting-non-openai-providers}

### トレーシングクライアントの 401 エラー {#tracing-client-error-401}

トレーシング関連のエラーが発生する場合は、トレースのアップロード先が OpenAI のサーバーであるにもかかわらず、OpenAI API キーが設定されていないことが原因です。解決方法は 3 つあります。

1. トレーシングを完全に無効にします: [`set_tracing_disabled(True)`][agents.set_tracing_disabled]。
2. トレーシング用の OpenAI キーを設定します: [`set_tracing_export_api_key(...)`][agents.set_tracing_export_api_key]。この API キーはトレースのアップロードにのみ使用されます。[platform.openai.com](https://platform.openai.com/) で発行されたキーを使用してください。
3. OpenAI 以外のトレースプロセッサーを使用します。[トレーシングのドキュメント](../tracing.md#custom-tracing-processors)を参照してください。

### Responses API のサポート {#responses-api-support}

SDK はデフォルトで Responses API を使用しますが、ほかの多くの LLM プロバイダーはまだこれをサポートしていません。そのため、404 などのエラーが発生する場合があります。解決方法は 2 つあります。

1. [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api] を呼び出します。この方法は、`OPENAI_API_KEY` と `OPENAI_BASE_URL` を環境変数で設定している場合に使用できます。
2. [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] を使用します。[こちらのコード例](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)を参照してください。

### Chat Completions の互換性オプション {#chat-completions-compatibility-options}

Chat Completions の実行を開始するときは、`conversation_id` と `previous_response_id` を省略し、`auto_previous_response_id=False` はそのままにしてください。そうしないと、ランナーは対応する呼び出しがないままツールの実行結果を送信する場合があります。実行の再開時には、これらのデフォルト設定によって、`RunState` に保存された設定がそのまま維持されます。

[実行をまたいで履歴を保持する](../running_agents.md#choose-a-memory-strategy)には、セッションを使用するか、次のユーザーメッセージとともに `result.to_input_list()` を渡してください。`call_model_input_filter` でデータを伏せる場合は、ランナーが以前のアイテムを含めるたびに、その内容を確認してください。

OpenAI Chat Completions アダプターは、明示的な会話 ID、レスポンス ID、または従来の `prompt` 設定を無視するときに警告を出します。また、テキストのないツールの実行結果を置き換える場合にも警告を出します。これらの場合にエラーを発生させるには、`strict_feature_validation=True` を設定してください。`auto_previous_response_id=True` のみを指定した新規実行には、検証対象のレスポンス ID がありません。

```python
from agents import Agent, OpenAIProvider, RunConfig, Runner

provider = OpenAIProvider(
    use_responses=False,
    strict_feature_validation=True,
)

agent = Agent(name="Assistant")
result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

[`MultiProvider`][agents.MultiProvider] を使用する場合は、代わりに `openai_strict_feature_validation=True` を渡してください。

OpenAI Chat Completions API は音声出力を返せますが、[`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] は現在、音声出力を Agents SDK の実行アイテムに変換しません。非ストリーミングのメッセージやストリーミングの差分に音声出力が含まれる場合、アダプターは部分的または空の実行結果を返す代わりに、`AgentsException("Audio is not currently supported")` を送出します。SDK で音声ワークフローを管理するには、[Realtime エージェント](../realtime/guide.md)または[音声エージェント](../voice/quickstart.md)を使用してください。

ストリーミングまたは非ストリーミングの Chat Completions レスポンスが、アシスタントのテキスト、ツール呼び出し、拒否のいずれも生成せずに `finish_reason="length"` で終了すると、アダプターは [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError] を送出します。SDK はこの空の実行結果をコンテンツポリシーによる拒否ではなく、トークンまたは推論の予算切れとして扱います。そのため、モデルの拒否ハンドラーは実行されません。

一部のプロバイダーは、テキスト、拒否、ツール呼び出しを含まない `finish_reason="content_filter:<reason>"` を返します。このようなレスポンスを拒否として認識するには、`OpenAIChatCompletionsModel` に `recognize_extended_content_filter=True` を設定します。この設定は、メッセージが欠けている `content_filter` 単独のレスポンスにも対応し、バッファリングされたストリームを含むストリーミングにも適用されます。デフォルトでは、アダプターが拒否を補うのは、空のメッセージまたは空のストリームを伴う `content_filter` 単独のレスポンスの場合に限られます。

SDK が関数呼び出しを出力する前に、引数がすべて揃うまで待機するには、`buffer_streamed_tool_calls=True` を設定します。これにより、SDK は Chat Completions ストリームの終了時に呼び出しを出力します。

```python
from agents import OpenAIProvider

provider = OpenAIProvider(
    use_responses=False,
    buffer_streamed_tool_calls=True,
)
```

[`MultiProvider`][agents.MultiProvider] では、`openai_buffer_streamed_tool_calls=True` を使用してください。

SDK は、各ツール呼び出しの `index` を使い、引数の断片を対応する呼び出しと照合します。プロバイダーがインデックスを省略すると、SDK が別々の呼び出しの引数を結合してしまう場合があります。バッファリングを有効にすると、代わりにレスポンスを拒否できます。プロバイダーが非ストリーミングでは完全な呼び出しを返す場合は、同じモデルで `await Runner.run(agent, prompt)` を使用してください。

### 後続ターンでのツールの実行結果の欠落 {#missing-tool-results-on-later-turns}

Chat Completions リクエストに保存済みのツールの実行結果が含まれない場合は、`await session.get_items()` を使い、`function_call` アイテムの `call_id` の値を比較してください。異なる呼び出しが複数のターンで同じ ID を共有していると、ランナーが以前の実行結果を省略し、誤ったユーザーメッセージに紐づけて最新の呼び出しを送信する場合があります。

プロバイダーまたはゲートウェイは、会話内の新しい呼び出しごとに一意の ID を割り当て、同じ呼び出しを再実行する際には元の ID を維持する必要があります。プロバイダーやゲートウェイを更新しても、既存のセッション履歴は変わりません。

### structured outputs のサポート {#structured-outputs-support}

一部のモデルプロバイダーは [structured outputs](https://platform.openai.com/docs/guides/structured-outputs) をサポートしていません。このため、次のようなエラーが発生することがあります。

```

BadRequestError: Error code: 400 - {'error': {'message': "'response_format.type' : value is not one of the allowed values ['text','json_object']", 'type': 'invalid_request_error'}}

```

これは一部のモデルプロバイダーの制約です。JSON 出力には対応していても、その出力に使用する `json_schema` を指定できません。現在、この問題の修正に取り組んでいますが、JSON Schema に基づく出力をサポートするプロバイダーの使用を推奨します。そうでない場合、不正な形式の JSON によってアプリケーションに頻繁に障害が発生するおそれがあります。

## Decisions API（オプション） {#decisions-api}

モデルを選択する前にリクエストを分類する必要があるアプリケーションでは、[OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions) を別途呼び出せます。たとえば、[モデルルーター](https://github.com/openai/openai-agents-python/blob/main/examples/decisions/model_router.py)は分類結果を許可済みのモデル名に対応付け、`agent.clone(model=...)` をランナーに渡します。分類器が回答を拒否した場合は、アプリケーションがフォールバックを選択します。

Decisions API は SDK の `Model` インターフェースを実装していません。アプリケーションから `AsyncOpenAI.decisions.create()` を直接呼び出してください。[実行可能なコード例](https://github.com/openai/openai-agents-python/tree/main/examples/decisions)では、ほかに次の 2 つの場面でも結果を利用する方法を示しています。

- **エージェントの起動前**に、[ブロッキング入力ガードレール](https://github.com/openai/openai-agents-python/blob/main/examples/decisions/classify.py)が `@input_guardrail(run_in_parallel=False)` を使い、テキストのリクエストが対象範囲内かどうかを確認します。
- **関数ツールの実行前**に、[コンテンツレビューのチェック](https://github.com/openai/openai-agents-python/blob/main/examples/decisions/tool_risk_gate.py)が `@tool_input_guardrail` を使って呼び出しを拒否するか、`needs_approval` コールバックを使って人間による承認を求めます。

カスタム認証情報やベース URL は、作成するクライアントに設定してください。`set_default_openai_client()` は、別個の `AsyncOpenAI` インスタンスを構成しません。コード例では、使用後に `async with AsyncOpenAI() as client` でクライアントを閉じています。

### 名前による回答の取得 {#read-answers-by-name}

Decisions リクエストには、真偽判定、選択、スコアの質問を含めることができます。質問名で各回答を取得し、型固有のフィールドを読み取る前に、その回答の `type` を確認してください。たとえば、以下のチェックでは、真偽判定の回答の確率が少なくとも `0.8` であることを求めています。

```python
from openai import AsyncOpenAI


async def is_support_request(client: AsyncOpenAI, text: str) -> bool:
    decision = await client.decisions.create(
        model="gpt-6-luna",
        input=text,
        questions=[
            {
                "type": "predicate",
                "name": "in_scope",
                "instructions": "Is this a request for help with a software product?",
            }
        ],
    )
    answers = {answer.name: answer for answer in decision.answers}
    answer = answers.get("in_scope")
    if answer is None or answer.type != "predicate":
        return False
    return answer.probability >= 0.8
```

アプリケーションのラベル付きサンプルを使って、しきい値を選択してください。拒否は 1 つの質問に適用されます。同じレスポンス内のほかの質問には、引き続き回答が返される場合があります。このチェックは、拒否または回答がない場合には `False` を返し、API エラーはそのまま伝播させます。

### 連携範囲の定義 {#define-the-integration-boundary}

- **ルーティング**は、最初のエージェントにのみ適用されます。このコード例は、ハンドオフ先のモデルの選択や、再開した実行の再ルーティングは行いません。テキスト専用のコード例は、指定された入力を使用します。サーバーに保持されている履歴を取得したり、添付ファイルを変換したりすることはありません。
- **コンテンツレビュー**では、告知の引数を確認し、公開をシミュレートします。ユーザーの権限は、信頼できるアプリケーションコードで別途適用してください。
- **条件付き承認**では、呼び出し可能な `needs_approval` を使用します。このコールバックが設定されたデコレーター付きの関数ツールで、引数の変換、デフォルト値、またはアプリケーション定義の検証が必要な場合、SDK はコールバックをスキップして手動承認を要求します。明示的な承認後、SDK はコールバックを再評価せずに呼び出しを再開します。呼び出しの前にツール入力ガードレールが再度実行される場合があります。[人間による介入](../human_in_the_loop.md)と[ツールガードレール](../guardrails.md#tool-guardrails)を参照してください。
- Decisions API を直接呼び出した際の **使用量** は、API が返すレスポンスで確認できます。ランナーがその使用量を `RunResult.context_wrapper.usage` や Agents SDK の生成スパンに自動で含めることはありません。