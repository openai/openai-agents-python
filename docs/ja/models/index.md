---
search:
  exclude: true
---
# モデル

Agents SDK は、すぐに使える OpenAI モデルのサポートを次の 2 つの形式で提供します。

-   **推奨**: 新しい [Responses API](https://platform.openai.com/docs/api-reference/responses) を使用して OpenAI API を呼び出す [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel]。
-   [Chat Completions API](https://platform.openai.com/docs/api-reference/chat) を使用して OpenAI API を呼び出す [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel]。

## Decisions API {#decisions-api}

エージェント実行と並行して分類を行うには、[OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions) を使用します。`AsyncOpenAI.decisions.create()` を直接呼び出し、その回答を既存の Agents SDK ガードレール、承認コールバック、またはモデル選択ステップで使用します。Decisions は Agents SDK の `Model` インターフェースを実装していません。

ネイティブの Decisions クライアントを使用するには、`openai>=3.26.0,<4` をインストールします。Agents SDK の最小依存関係バージョンだけでは、Decisions リソースが利用できることは保証されません。カスタム認証情報やベース URL を含め、ネイティブクライアントを明示的に設定してください。`set_default_openai_client()` などの Agents SDK のデフォルト設定では、別途構築した `AsyncOpenAI` インスタンスは設定されません。

[実行可能な Decisions のコード例](https://github.com/openai/openai-agents-python/tree/main/examples/decisions)では、次の 3 つのワークフローを示しています。

| ワークフロー | 既存の SDK API | アプリケーション側の責任 |
| --- | --- | --- |
| 初期リクエストの確認 | `@input_guardrail(run_in_parallel=False)` | 述語としきい値を選択し、エージェントが開始する前に拒否を処理します。 |
| 関数ツールの内容の確認 | `@tool_input_guardrail` または呼び出し可能な `needs_approval` | コンテンツポリシーを定義し、呼び出しを拒否するか、人間による承認を求めるかを選択します。 |
| 実行前のモデル選択 | `agent.clone(model=...)` | 選択回答を許可されたモデルにマッピングし、拒否時のフォールバックを選択します。 |

### 名前による回答の読み取り {#read-answers-by-name}

Decisions リクエストには、述語、選択、スコアに関する質問を含められます。ネイティブレスポンスには `answers` リストが含まれます。質問名をキーとして回答をインデックス化し、型固有のフィールドを読み取る前に、各回答の `type` を確認します。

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

上記のしきい値は説明用です。アプリケーションのラベル付きコード例を使用してしきい値を選択してください。拒否は 1 つの質問に適用されます。同じレスポンス内の別の質問は、引き続き回答を返すことができます。拒否、回答の欠落、API エラーを各ワークフローでどのように処理するかを個別に決定してください。コード例では、利用できない分類器を肯定的な回答として扱うのではなく、API エラーを伝播させます。

### 統合境界の定義 {#define-the-integration-boundary}

入力ガードレールのコード例では、単一のテキストリクエストを受け入れ、確認が完了するまでエージェントの実行をブロックします。ツールのコード例では、お知らせの引数を評価し、公開はシミュレーションするだけです。その分類器は編集上のレビューポリシーを実装するものであり、ユーザーの認可を判定するものではありません。権限は、信頼できるアプリケーションコードで別途適用してください。

呼び出し可能な `needs_approval` では、引数の検証に変換、デフォルト値、またはアプリケーション定義の検証が必要な場合、デコレーターで定義された関数ツールには手動承認が必要です。その場合、SDK は条件付き承認コールバックを呼び出しません。明示的な承認後、SDK はそのコールバックを再評価せずに呼び出しを再開します。ツール入力ガードレールは独立したチェックであり、呼び出しの直前に再実行できます。[human-in-the-loop](../human_in_the_loop.md) および[ツールのガードレール](../guardrails.md#tool-guardrails)を参照してください。

実行前のルーティングでは、開始エージェントのモデルを選択します。ハンドオフ用のモデルを自動的に選択したり、再開された実行を再ルーティングしたりすることはありません。意図した分類根拠は自身で指定してください。これらのテキスト専用レシピは、サーバーに保持された履歴を取得したり、任意の会話項目や添付ファイルを Decisions の入力に変換したりしません。

Decisions の直接呼び出しは、Runner のモデルアダプターの対象外です。その使用量はネイティブレスポンスで確認できますが、`RunResult.context_wrapper.usage` や Agents SDK の生成スパンには自動的に含まれません。コード例と同様に、`async with AsyncOpenAI() as client` を使用してネイティブクライアントのライフタイムを管理してください。

## モデル設定の選択 {#choosing-a-model-setup}

設定に適合する最も簡単な方法から始めてください。

| 目的 | 推奨方法 | 詳細 |
| --- | --- | --- |
| OpenAI モデルのみを使用する | Responses モデルのパスでデフォルトの OpenAI プロバイダーを使用する | [OpenAI モデル](#openai-models) |
| WebSocket トランスポート経由で OpenAI Responses API を使用する | Responses モデルのパスを維持し、WebSocket トランスポートを有効にする | [Responses WebSocket トランスポート](#responses-websocket-transport) |
| OpenAI がホストするサブエージェントを使用する | 実験的なホスト型マルチエージェントモデルを使用する | [ホスト型マルチエージェント](#hosted-multi-agent-experimental) |
| OpenAI 以外のプロバイダーを 1 つ使用する | 組み込みのプロバイダー統合ポイントから始める | [OpenAI 以外のモデル](#non-openai-models) |
| エージェント間でモデルまたはプロバイダーを組み合わせる | 実行ごと、またはエージェントごとにプロバイダーを選択し、機能の違いを確認する | [1 つのワークフローでのモデルの混在](#mixing-models-in-one-workflow)および[複数プロバイダーにまたがるモデルの混在](#mixing-models-across-providers) |
| OpenAI Responses の高度なリクエスト設定を調整する | OpenAI Responses のパスで `ModelSettings` を使用する | [OpenAI Responses の高度な設定](#advanced-openai-responses-settings) |
| OpenAI 以外のプロバイダーまたは混在プロバイダーのルーティングにサードパーティー製アダプターを使用する | サポート対象のベータ版アダプターを比較し、リリース予定のプロバイダーパスを検証する | [サードパーティー製アダプター](#third-party-adapters) |

## OpenAI モデル {#openai-models}

OpenAI のみを使用するほとんどのアプリでは、デフォルトの OpenAI プロバイダーで文字列のモデル名を使用し、Responses モデルのパスを維持する方法を推奨します。

[`Agent`][agents.agent.Agent] でモデルを指定しない場合、Agents SDK は、コストを重視する大量のエージェントワークフロー向けに、デフォルトで [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) を `reasoning.effort="none"` および `verbosity="low"` とともに使用します。最先端の能力が必要なアプリケーションでは、`model="gpt-6.2-sol"` を明示的に設定し、ワークロードに適した `model_settings` を選択できます。

保存済みの OpenAI プロンプトを使用してモデルを選択したり、その設定を構成したりしていた場合は、`Agent.model` と `Agent.model_settings` を明示的に設定してください。instructions と実行入力はアプリケーションコードで構築します。[保存済みプロンプトからの移行](../agents.md#prompt-templates)を参照してください。

`gpt-6.2-sol` などの別のモデルに切り替える場合、エージェントを設定する方法は 2 つあります。

### デフォルトモデル {#default-model}

まず、カスタムモデルが設定されていないすべてのエージェントで特定のモデルを一貫して使用する場合は、エージェントを実行する前に `OPENAI_DEFAULT_MODEL` 環境変数を設定します。

```bash
export OPENAI_DEFAULT_MODEL=gpt-6.2-sol
python3 my_awesome_agent.py
```

次に、`RunConfig` を使用して、実行のデフォルトモデルを設定できます。エージェントにモデルを設定しなければ、この実行のモデルが使用されます。

```python
from agents import Agent, RunConfig, Runner

agent = Agent(
    name="Assistant",
    instructions="You're a helpful agent.",
)

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model="gpt-6.2-sol"),
)
```

#### GPT-5 モデル {#gpt-5-models}

この方法で `gpt-5.6-sol` などの GPT-5 モデルを使用すると、SDK はデフォルトの `ModelSettings` を適用します。これは、ほとんどのユースケースに最適な値を設定します。デフォルトモデルの推論量を調整するには、独自の `ModelSettings` を渡します。

```python
from openai.types.shared import Reasoning
from agents import Agent, ModelSettings

my_agent = Agent(
    name="My Agent",
    instructions="You're a helpful agent.",
    # If OPENAI_DEFAULT_MODEL=gpt-5.6-sol is set, passing only model_settings works.
    # It's also fine to pass a GPT-5 model name explicitly:
    model="gpt-5.6-sol",
    model_settings=ModelSettings(reasoning=Reasoning(effort="high"), verbosity="low"),
)
```

レイテンシーを低減するには、GPT-5 モデルで `reasoning.effort="none"` を使用することを推奨します。

GPT-5.6 は、既存の `reasoning` 設定を通じて、推論モード、会話ターン間で引き継がれる推論コンテキスト、`"max"` の推論量レベルもサポートします。これらの制御は Responses API のパスで利用できます。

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

`reasoning.mode` と `reasoning.context` は Responses 専用の設定です。Chat Completions では `reasoning.effort` のみを使用し、サポートされる推論量レベルはモデルと API サーフェスによって異なります。GPT-5.6 の `"max"` 推論量には Responses API を使用してください。Chat Completions アダプターは、警告を表示してモードとコンテキストを無視します。その警告をエラーにするには、OpenAI プロバイダーで `strict_feature_validation=True` を設定します。

`context="all_turns"` を使用する場合は、`previous_response_id`、サーバー側の Responses API 会話、または前の推論項目を次のリクエストに含めることで、会話を保持してください。ステートレスな `store=False` 呼び出しでは、レスポンス内の `reasoning.encrypted_content` をリクエストし、それらの推論項目を次のリクエストの入力に含めます。

#### ComputerTool のモデル選択 {#computertool-model-selection}

エージェントに [`ComputerTool`][agents.tool.ComputerTool] が含まれる場合、実際の Responses リクエストで有効なモデルによって、SDK が送信するコンピューターツールのペイロードが決まります。エージェントで `model` を設定しない場合、通常の SDK モデル選択の優先順位が適用されます。現在 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) である SDK 組み込みのデフォルトは、GA 版の組み込み `computer` ツールをサポートします。`OPENAI_DEFAULT_MODEL` または `RunConfig.model` でそのデフォルトを上書きする場合は、コンピュータ操作をサポートするモデルを選択してください。コンピュータ操作のワークロードに対して異なる能力とコスト特性を選択する場合は、エージェントで `model` を設定します。たとえば、`model="gpt-6.2-sol"` は GPT-6.2 Sol を選択します。明示的な `computer-use-preview` リクエストでは、以前の `computer_use_preview` ペイロードが維持されます。

[`ComputerTool`][agents.tool.ComputerTool] が登録されている場合、`tool_choice="computer"`、`"computer_use"`、`"computer_use_preview"` は、有効なリクエストモデルに一致する組み込みセレクターへ正規化されます。`ComputerTool` が登録されていない場合、これらの文字列は通常の関数名と同様に動作し続けます。

コンピューターツールのペイロードとプロバイダーファクトリーの詳細については、[ツール](../tools.md#computertool-and-the-responses-computer-tool)を参照してください。

#### GPT-5 以外のモデル {#non-gpt-5-models}

GPT-6.2 Sol では、SDK はデフォルトでテキストの冗長性を低く設定し、推論量は API に選択させます。推論量を明示的に設定するには、`ModelSettings(reasoning=Reasoning(effort="low"))` を渡します。SDK は、GPT-5 以降の推論モデルファミリーに属さないモデルには、汎用の `ModelSettings` を使用します。

### Responses 専用のツール機能 {#responses-only-tool-features}

次のツール機能は、OpenAI Responses モデルでのみサポートされます。

-   [`ToolSearchTool`][agents.tool.ToolSearchTool]
-   [`tool_namespace()`][agents.tool.tool_namespace]
-   `@function_tool(defer_loading=True)` およびその他の遅延読み込みに対応した Responses ツールサーフェス
-   [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool]、`allowed_callers`、`tool_choice="programmatic_tool_calling"`

これらの機能は、Chat Completions モデルおよび Responses 以外のバックエンドでは拒否されます。遅延読み込みツールを使用する場合は、エージェントに `ToolSearchTool()` を追加し、単独の名前空間名や遅延専用の関数名を強制する代わりに、`auto` または `required` のツール選択を通じてモデルにツールを読み込ませます。設定の詳細と現在の制約については、[ホスト型ツール検索](../tools.md#hosted-tool-search)および[プログラムによるツール呼び出し](../tools.md#programmatic-tool-calling)を参照してください。

### Responses WebSocket トランスポート {#responses-websocket-transport}

デフォルトでは、OpenAI Responses API リクエストは HTTP トランスポートを使用します。OpenAI Responses プロバイダーのパスを使用する場合、WebSocket トランスポートを有効にできます。

#### 基本設定 {#basic-setup}

```python
from agents import set_default_openai_responses_transport

set_default_openai_responses_transport("websocket")
```

これは、デフォルトの OpenAI プロバイダーがモデル名を解決した結果として得られる OpenAI Responses モデルに影響します。これには、`"gpt-6.2-sol"` などの文字列のモデル名も含まれます。

トランスポートの選択は、SDK がモデル名をモデルインスタンスへ解決するときに行われます。具体的な [`Model`][agents.models.interface.Model] オブジェクトを渡す場合、そのトランスポートはすでに確定しています。[`OpenAIResponsesWSModel`][agents.models.openai_responses.OpenAIResponsesWSModel] は WebSocket、[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] は HTTP を使用し、[`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] は Chat Completions のままです。`RunConfig(model_provider=...)` を渡す場合、グローバルなデフォルトではなく、そのプロバイダーがトランスポートの選択を制御します。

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

SDK の OpenAI 統合を経由してルーティングするプロバイダーは、オプションのエージェント登録設定も受け入れます。これは、OpenAI の設定でハーネス ID などのプロバイダー単位の登録メタデータが必要な場合に使用する高度なオプションです。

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

#### `MultiProvider` を使用した高度なルーティング {#advanced-routing-with-multiprovider}

接頭辞に基づくモデルルーティングが必要な場合、たとえば 1 回の実行で `openai/...` と `any-llm/...` のモデル名を混在させる場合は、[`MultiProvider`][agents.MultiProvider] を使用し、そこで `openai_use_responses_websocket=True` を設定します。

`MultiProvider` は、以前からの 2 つのデフォルト動作を維持します。

-   `openai/...` は OpenAI プロバイダーのエイリアスとして扱われるため、`openai/gpt-4.1` はモデル `gpt-4.1` としてルーティングされます。
-   不明な接頭辞は、そのまま渡されるのではなく `UserError` を発生させます。

OpenAI プロバイダーを、名前空間付きのモデル ID を文字どおりに要求する OpenAI 互換エンドポイントへ向ける場合は、パススルー動作を明示的に有効にします。WebSocket を有効にした設定では、`MultiProvider` でも `openai_use_responses_websocket=True` を維持してください。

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
    model="openai/gpt-4.1",
)

result = await Runner.run(
    agent,
    "Hello",
    run_config=RunConfig(model_provider=provider),
)
```

バックエンドが文字列 `openai/...` を文字どおりに要求する場合は、`openai_prefix_mode="model_id"` を使用します。バックエンドが `openrouter/openai/gpt-4.1-mini` など、その他の名前空間付きモデル ID を要求する場合は、`unknown_prefix_mode="model_id"` を使用します。これらのオプションは、WebSocket トランスポート以外の `MultiProvider` でも機能します。このコード例で WebSocket を有効にしているのは、このセクションで説明するトランスポート設定の一部であるためです。同じオプションは [`responses_websocket_session()`][agents.responses_websocket_session] でも利用できます。

`MultiProvider` を経由したルーティングで同じプロバイダー単位の登録メタデータが必要な場合は、`openai_agent_registration=OpenAIAgentRegistrationConfig(...)` を渡すと、基盤となる OpenAI プロバイダーへ転送されます。

カスタムの OpenAI 互換エンドポイントまたはプロキシを使用する場合、WebSocket トランスポートには互換性のある WebSocket `/responses` エンドポイントも必要です。このような設定では、`websocket_base_url` を明示的に設定する必要がある場合があります。

#### 注意事項 {#notes}

-   これは WebSocket トランスポート経由の Responses API であり、[Realtime API](../realtime/guide.md) ではありません。Chat Completions には適用されません。OpenAI 以外のプロバイダーには、そのプロバイダーが Responses WebSocket の `/responses` エンドポイントをサポートする場合にのみ適用されます。
-   環境内でまだ利用できない場合は、`websockets` パッケージをインストールしてください。
-   WebSocket トランスポートを有効にした後、[`Runner.run_streamed()`][agents.run.Runner.run_streamed] を直接使用できます。複数ターンのワークフローで、ターン間およびネストされた Agents-as-tools 呼び出し間で同じ WebSocket 接続を再利用する場合は、[`responses_websocket_session()`][agents.responses_websocket_session] ヘルパーを推奨します。[エージェントの実行](../running_agents.md)ガイドおよび [`examples/basic/stream_ws.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/stream_ws.py) を参照してください。
-   長い推論ターンやレイテンシーが急増するネットワークでは、`responses_websocket_options` を使用して WebSocket のキープアライブ動作をカスタマイズします。遅延した pong フレームを許容するには `ping_timeout` を増やし、ping を有効にしたままハートビートのタイムアウトを無効にするには `ping_timeout=None` を設定します。WebSocket のレイテンシーより信頼性が重要な場合は、HTTP/SSE トランスポートを優先してください。
-   デフォルトでは、SDK は受信メッセージのサイズ制限を無効にします（`max_size=None`）。プロキシの背後で長時間動作するエージェントプロセスや、メモリ制約のあるコンテナでは、メッセージごとのメモリ使用量を制限するために `responses_websocket_options={"max_size": 8 * 1024 * 1024}` を設定してください。
-   [Responses API WebSocket サービス](https://developers.openai.com/api/docs/guides/websocket-mode)は各接続で一度に 1 つのレスポンスを処理し、各接続を 60 分に制限します。この制限に達したら新しい接続を開いてください。並列実行が必要な場合は、複数の接続を使用します。
-   サービスは、接続ローカルのメモリに最新のレスポンスのみを保持します。失敗した `4xx` または `5xx` のターンは、`previous_response_id` が参照するレスポンスをそのメモリから削除します。再接続後も、保存済みのレスポンスが利用可能であれば続行できますが、`store=False` と ZDR フローには永続化されたフォールバックがありません。`previous_response_id=None` を使用して新しいチェーンを開始し、完全な入力コンテキストを送信するか、ローカルで管理するセッション状態からそのコンテキストを再構築してください。

### ホスト型マルチエージェント（実験的） {#hosted-multi-agent-experimental}

OpenAI Responses API のホスト型マルチエージェントベータでは、GPT-5.6 のルートモデルがサーバーでホストされるサブエージェントを作成して調整できます。Agents SDK は通常の `Runner` を引き続き使用できます。ホスト型オーケストレーションはサービス上で行われ、開発者が定義した関数ツールはアプリケーション内で実行されます。

この統合は実験的なものであり、ローカル関数の出力を `response.inject` によってアクティブなホスト型エージェントへ返せるよう、Responses WebSocket トランスポートを使用します。`client.beta.responses.connect` を公開しているバージョン 2.45.0 以降の `openai[realtime]` ビルドが必要です。一般提供までに、インターフェースとベータ項目のスキーマが変更される可能性があります。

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

`OpenAIHostedMultiAgentModel` を構築すると `multi_agent.enabled` が有効になり、`OpenAI-Beta: responses_multi_agent=v1` WebSocket ヘッダーが送信されます。`openai_client` が指定されていない限り、モデルはデフォルトの OpenAI クライアントを使用します。`max_concurrent_subagents` を省略すると、サービスのデフォルトが使用されます。

#### ローカル関数ツール {#local-function-tools}

すべてのホスト型エージェントは、リクエストに設定されたモデルとツールを共有します。どのホスト型エージェントが関数を呼び出すかは、Responses API が決定します。通常の SDK Runner が関数をローカルで実行し、同じ呼び出し ID を持つ `function_call_output` をアクティブな WebSocket レスポンスへ挿入します。これにより、サービスは元のホスト型呼び出し元を再開できます。関数の実行には、Runner の通常のガードレール、フック、失敗時の変換が引き続き適用されます。SDK のツール承認による中断はサポートされていません。`needs_approval` の設定が `False` ではない関数ツールは、リクエストが送信される前に拒否されます。

ツールで呼び出し元を認識したロギングまたは認可が必要な場合は、`get_hosted_agent_metadata()` を使用します。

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

ホスト型エージェントの名前は観測用メタデータであり、ローカルのルーティング機構ではありません。SDK が提供する呼び出し ID を使用して出力をルーティングしてください。副作用のあるツールでは、その呼び出し ID を冪等性キーとして使用し、必要な認可をツール実行前または実行中にアプリケーションコードで適用してください。このモデルでは `needs_approval` を使用しないでください。ツールの引数と出力は Responses API の境界を越えます。

#### 出力とストリーミングの動作 {#output-and-streaming-behavior}

フェーズが `final_answer` で、`/root` に帰属するメッセージのみが通常の最終メッセージになります。実験的アダプターは、サブエージェントのメッセージとホスト型オーケストレーションの記録を高レベルの `RunResult` から除外します。SDK はこれらの記録をローカル関数として実行しません。

raw ストリーミングでは、ホスト型の出力項目や `response.inject.created` の確認応答を含む、ベータ版の Responses イベントが引き続き公開されます。アダプターは、関数呼び出しの準備ができた時点で 1 つのアクティブなプロバイダーレスポンスを SDK から見える論理的なモデルターンに分割し、Runner が出力を生成した後に同じプロバイダーレスポンスを再開します。項目またはツール呼び出しがどのホスト型エージェントに帰属するかを識別するには、raw のホスト型項目または `ToolContext` とともに `get_hosted_agent_metadata()` を使用します。

#### SDK オーケストレーションとの関係 {#relationship-to-sdk-orchestration}

ホスト型マルチエージェントは、SDK のハンドオフおよび Agents-as-tools とは別のものです。

-   ホスト型マルチエージェントは、OpenAI サービス上にサブエージェントを作成します。アプリケーションがそれらのサブエージェントを作成またはスケジュールすることはありません。
-   SDK のハンドオフは、アクティブなローカル SDK の `Agent` を変更します。この実験的モデルを使用する場合、すべてのホスト型エージェントが同じハンドオフツールを受け取り、所有権の競合が発生するため、ハンドオフは拒否されます。
-   Agents-as-tools は引き続き利用できますが、使用するとクライアント側とサーバー側のオーケストレーションがネストされます。追加のレイテンシー、コスト、ツールの公開範囲を慎重に評価してください。

#### 現在の制限 {#current-limitations}

実験的モデルは、`reasoning.summary`、`max_tool_calls`、および呼び出し元が指定する `multi_agent` または `betas` の上書きを拒否します。Responses の `/compact` エンドポイントはベータ版ではサポートされていません。ただし、サービスが各ホスト型エージェントのコンテキストを個別に自動圧縮するため、明示的な `context_management.compact_threshold` は使用できます。

1 つの `OpenAIHostedMultiAgentModel` インスタンスが同時に所有できるアクティブなホスト型レスポンスは、最大 1 つです。ローカル関数の出力を待っている間に実行を放棄する場合は、`await model.close()` を呼び出して WebSocket を解放してください。進行中のホスト型レスポンスを別のプロセスまたはイベントループで復元することは、現在サポートされていません。

基盤となる Responses API ベータ版の動作については、[OpenAI マルチエージェントガイド](https://developers.openai.com/api/docs/guides/tools-multi-agent)を参照してください。非ストリーミングおよびストリーミングでの SDK の使用方法については、[`examples/agent_patterns/hosted_multi_agent_beta.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/hosted_multi_agent_beta.py) を参照してください。

## OpenAI 以外のモデル {#non-openai-models}

OpenAI 以外のプロバイダーが必要な場合は、SDK 組み込みのプロバイダー統合ポイントから始めてください。多くの設定では、サードパーティー製アダプターを追加しなくても十分です。各パターンのコード例は、[examples/model_providers](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)にあります。

### OpenAI 以外のプロバイダーの統合方法 {#ways-to-integrate-non-openai-providers}

| 方法 | 使用する場合 | 適用範囲 |
| --- | --- | --- |
| [`set_default_openai_client`][agents.set_default_openai_client] | 1 つの OpenAI 互換エンドポイントを、ほとんどまたはすべてのエージェントのデフォルトにする場合 | グローバルなデフォルト |
| [`ModelProvider`][agents.models.interface.ModelProvider] | 1 つのカスタムプロバイダーを単一の実行に適用する場合 | 実行単位 |
| [`Agent.model`][agents.agent.Agent.model] | エージェントごとに異なるプロバイダーまたは具体的なモデルオブジェクトが必要な場合 | エージェント単位 |
| サードパーティー製アダプター | 組み込みの方法では提供されないプロバイダー対応範囲またはルーティングをアダプターから利用する必要がある場合 | [サードパーティー製アダプター](#third-party-adapters)を参照 |

次の組み込みの方法で、他の LLM プロバイダーを統合できます。

1. [`set_default_openai_client`][agents.set_default_openai_client] は、`AsyncOpenAI` のインスタンスを LLM クライアントとしてグローバルに使用する場合に便利です。これは、LLM プロバイダーに OpenAI 互換 API エンドポイントがあり、`base_url` と `api_key` を設定できる場合に使用します。設定可能なコード例については、[examples/model_providers/custom_example_global.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_global.py) を参照してください。
2. [`ModelProvider`][agents.models.interface.ModelProvider] は `Runner.run` レベルで設定します。これにより、「この実行内のすべてのエージェントでカスタムモデルプロバイダーを使用する」と指定できます。設定可能なコード例については、[examples/model_providers/custom_example_provider.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_provider.py) を参照してください。
3. [`Agent.model`][agents.agent.Agent.model] では、特定の Agent インスタンスにモデルを指定できます。これにより、エージェントごとに異なるプロバイダーを組み合わせられます。設定可能なコード例については、[examples/model_providers/custom_example_agent.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_agent.py) を参照してください。

`platform.openai.com` の API キーがない場合は、`set_tracing_disabled()` を使用してトレーシングを無効にするか、[別のトレーシングプロセッサー](../tracing.md)を設定することを推奨します。

``` python
from agents import Agent, AsyncOpenAI, OpenAIChatCompletionsModel, set_tracing_disabled

set_tracing_disabled(disabled=True)

client = AsyncOpenAI(api_key="Api_Key", base_url="Base URL of Provider")
model = OpenAIChatCompletionsModel(model="Model_Name", openai_client=client)

agent = Agent(name="Helping Agent", instructions="You are a Helping Agent", model=model)
```

!!! note

    これらのコード例では、多くの LLM プロバイダーがまだ Responses API をサポートしていないため、Chat Completions API／モデルを使用しています。LLM プロバイダーが Responses API をサポートしている場合は、Responses の使用を推奨します。

## 1 つのワークフローでのモデルの混在 {#mixing-models-in-one-workflow}

単一のワークフロー内で、エージェントごとに異なるモデルを使用したい場合があります。たとえば、振り分けには小型で高速なモデルを使用し、複雑なタスクには大型で高性能なモデルを使用できます。[`Agent`][agents.Agent] を設定する際、次のいずれかの方法で特定のモデルを選択できます。

1. モデル名を渡します。
2. 任意のモデル名と、その名前を Model インスタンスにマッピングできる [`ModelProvider`][agents.models.interface.ModelProvider] を渡します。
3. [`Model`][agents.models.interface.Model] の実装を直接指定します。

!!! note

    SDK は [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] と [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] の両方の形式をサポートしていますが、この 2 つの形式でサポートされる機能やツールのセットは異なるため、各ワークフローでは単一のモデル形式を使用することを推奨します。ワークフローで複数のモデル形式を組み合わせる必要がある場合は、使用するすべての機能が両方で利用可能であることを確認してください。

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
        model="gpt-5-nano", openai_client=AsyncOpenAI()
    ),
)

triage_agent = Agent(
    name="Triage agent",
    instructions="Handoff to the appropriate agent based on the language of the request.",
    handoffs=[spanish_agent, english_agent],
    model="gpt-6.2-sol",
)


async def main():
    result = await Runner.run(triage_agent, input="Hola, ¿cómo estás?")
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

1.  OpenAI モデルの名前を直接設定します。
2.  [`Model`][agents.models.interface.Model] の実装を指定します。

エージェントで使用するモデルをさらに設定する場合は、temperature などのオプションのモデル設定パラメーターを提供する [`ModelSettings`][agents.model_settings.ModelSettings] を渡せます。

```python
from agents import Agent, ModelSettings

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model="gpt-4.1",
    model_settings=ModelSettings(temperature=0.1),
)
```

## OpenAI Responses の高度な設定 {#advanced-openai-responses-settings}

OpenAI Responses のパスを使用しており、より細かな制御が必要な場合は、`ModelSettings` から始めてください。

### 一般的な高度な `ModelSettings` オプション {#common-advanced-modelsettings-options}

OpenAI Responses API を使用している場合、いくつかのリクエストフィールドには対応する `ModelSettings` フィールドがすでに存在するため、それらに `extra_args` を使用する必要はありません。

- `parallel_tool_calls`: 同じターン内で複数のツール呼び出しを許可または禁止します。
- `truncation`: コンテキストの上限超過時に失敗する代わりに、Responses API が最も古い会話項目を削除できるよう、`"auto"` を設定します。
- `store`: 生成されたレスポンスを後で取得できるよう、サーバー側に保存するかどうかを制御します。これは、レスポンス ID に依存するフォローアップワークフローや、`store=False` の場合にローカル入力へのフォールバックが必要となるセッション圧縮フローに影響します。
- `context_management`: `compact_threshold` を使用した Responses の圧縮など、サーバー側のコンテキスト処理を設定します。
- `prompt_cache_retention`: 以前のモデルファミリー向けに、たとえば `"24h"` を使用して、保持期間の延長を設定します。
- `prompt_cache_options`: 暗黙的または明示的なプロンプトキャッシュを選択し、GPT-5.6 では `"30m"` のキャッシュ TTL を設定します。
- `response_include`: `web_search_call.action.sources`、`file_search_call.results`、`reasoning.encrypted_content` など、より詳細なレスポンスペイロードをリクエストします。
- `top_logprobs`: 出力テキストの上位トークンの logprobs をリクエストします。SDK は `message.output_text.logprobs` も自動的に追加します。
- `retry`: モデル呼び出しに対して Runner が管理する再試行設定を有効にします。[Runner が管理する再試行](#runner-managed-retries)を参照してください。

```python
from agents import Agent, ModelSettings

research_agent = Agent(
    name="Research agent",
    model="gpt-5.6-sol",
    model_settings=ModelSettings(
        parallel_tool_calls=False,
        truncation="auto",
        store=True,
        context_management=[{"type": "compaction", "compact_threshold": 200000}],
        prompt_cache_options={"mode": "explicit", "ttl": "30m"},
        response_include=["web_search_call.action.sources"],
        top_logprobs=5,
    ),
)
```

明示的なプロンプトキャッシュでは、再利用可能な接頭辞の末尾となるコンテンツ部分にブレークポイントを追加します。同じ `ModelSettings.prompt_cache_options` フィールドが Responses と Chat Completions の両方のリクエストに渡され、Chat Completions コンバーターはテキスト、画像、音声、ファイルの各コンテンツ部分にあるブレークポイントを保持します。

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

以前の保持制御を使用するモデルファミリーでは、引き続き `prompt_cache_retention` を使用できます。直接指定する `ModelSettings` フィールドと、`extra_args` 内の同じキーを併用しないでください。

`store=False` を設定すると、Responses API はそのレスポンスを後でサーバー側から取得できる状態で保持しません。これは、ステートレスまたはゼロデータ保持形式のフローに便利ですが、通常であればレスポンス ID を再利用する機能が、代わりにローカルで管理する状態に依存する必要があることも意味します。たとえば、最後のレスポンスが保存されていなかった場合、[`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] はデフォルトの `"auto"` 圧縮パスを入力ベースの圧縮に切り替えます。[セッションガイド](../sessions/index.md#openai-responses-compaction-sessions)を参照してください。

サーバー側の圧縮は、[`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] とは異なります。`context_management=[{"type": "compaction", "compact_threshold": ...}]` は Responses API リクエストごとに送信され、レンダリングされたコンテキストがしきい値を超えると、API はレスポンスの一部として圧縮項目を返すことができます。`OpenAIResponsesCompactionSession` はターン間で独立した `responses.compact` エンドポイントを呼び出し、ローカルのセッション履歴を書き換えます。

### `extra_args` の受け渡し {#passing-extra_args}

プロバイダー固有のリクエストフィールド、または SDK がまだトップレベルで直接公開していない新しいリクエストフィールドが必要な場合は、`extra_args` を使用します。

OpenAI モデルを使用する場合、`extra_args` で Responses API と Chat Completions API の両方にオプションのパラメーターを渡せます（たとえば、`user` と `service_tier`）。サポート対象モデルで[高速モード](https://developers.openai.com/api/docs/guides/fast-mode)を使用するには `extra_args={"service_tier": "fast"}` を設定します。`"priority"` も同等です。同じリクエストフィールドを直接指定する `ModelSettings` フィールドでも設定しないでください。

```python
from agents import Agent, ModelSettings

english_agent = Agent(
    name="English agent",
    instructions="You only speak English",
    model="gpt-4.1",
    model_settings=ModelSettings(
        temperature=0.1,
        extra_args={"service_tier": "flex", "user": "user_12345"},
    ),
)
```

## モデル呼び出しのタイムアウト {#model-call-timeouts}

モデル呼び出しの各試行に上限を設けるには、[`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] を正の秒数に設定します。タイムアウトはストリーミング呼び出しと非ストリーミング呼び出しの両方に適用され、トランスポートの待機時間を含む試行全体を対象とします。エージェントの実行全体、関数ツールの実行、再試行のバックオフは制限しません。

```python
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(timeout=30.0),
)
```

試行が制限時間を超えると、SDK はその試行をキャンセルし、クリーンアップの完了を待ってから [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError] を発生させます。Runner が管理する再試行が有効な場合、SDK は `context.normalized.is_timeout` を `True` に設定して、タイムアウトの失敗を再試行ポリシーへ渡します。たとえば、`retry_policies.network_error()` はこの分類に一致します。許可された各再試行には、新しい試行単位のタイムアウトが適用されます。SDK は再試行前に、通常の[リプレイ安全性ルール](#safety-boundaries)も引き続き適用します。

## Runner が管理する再試行 {#runner-managed-retries}

再試行は実行時のみの機能であり、明示的に有効にする必要があります。`ModelSettings(retry=...)` を設定し、再試行ポリシーで再試行を選択しない限り、SDK は一般的なモデルリクエストを再試行しません。

Responses の WebSocket トランスポートでは、`retry_policies.provider_suggested()` はレスポンス前の過負荷フレームと、コードのない `server_error` フレームを再試行の提案として認識します。これだけで再試行が有効になるわけではありません。引き続き `ModelRetrySettings` が必要であり、通常のリプレイ安全性チェックも適用されます。レスポンスイベントが 1 つでも到着している場合、SDK はリクエストを再実行しません。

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

| フィールド | 型 | 注意事項 |
| --- | --- | --- |
| `max_retries` | `int | None` | 最初のリクエスト後に許可される再試行回数。 |
| `backoff` | `ModelRetryBackoffSettings | dict | None` | ポリシーが明示的な遅延時間を返さずに再試行する場合の、デフォルトの遅延戦略。`backoff.max_delay` は、この計算されたバックオフ遅延のみを制限します。ポリシーが返す明示的な遅延や retry-after ヒントは制限しません。 |
| `policy` | `RetryPolicy | None` | 再試行するかどうかを決定するコールバック。このフィールドは実行時専用で、シリアライズされません。 |

</div>

再試行ポリシーは、次の情報を持つ [`RetryPolicyContext`][agents.retry.RetryPolicyContext] を受け取ります。

- 試行回数を考慮した判断を行えるようにする `attempt` と `max_retries`。
- ストリーミングと非ストリーミングの動作を分岐できるようにする `stream`。
- raw データを確認するための `error`。
- `status_code`、`retry_after`、`error_code`、`is_network_error`、`is_timeout`、`is_abort` などの `normalized` に関する事実。
- 基盤となるモデルアダプターが再試行の指針を提供できる場合の `provider_advice`。
- ポリシーの実行前に取得される、安定したリプレイ安全性に関する事実としての `response_started`、`replay_safety`、`stateful_request`。`replay_safety` は `"safe"`、`"unsafe"`、`"unknown"` のいずれかです。リクエストで `previous_response_id` または `conversation_id` を使用する場合、`stateful_request` は true です。

ポリシーは、次のいずれかを返せます。

- 単純な再試行の決定には、`True`／`False`。
- 遅延を上書きする場合、診断理由を付加する場合、または限定された範囲の安全でないリプレイを明示的に承認する場合は、[`RetryDecision`][agents.retry.RetryDecision]。

SDK は、`retry_policies` で既製のヘルパーを公開しています。

| ヘルパー | 動作 |
| --- | --- |
| `retry_policies.never()` | 常に再試行しません。 |
| `retry_policies.provider_suggested()` | 利用可能な場合、プロバイダーの再試行に関する助言に従います。 |
| `retry_policies.network_error()` | 一時的なトランスポート障害とタイムアウト障害に一致します。 |
| `retry_policies.http_status([...])` | 選択した HTTP ステータスコードに一致します。 |
| `retry_policies.retry_after()` | retry-after ヒントが利用可能な場合にのみ、その遅延を使用して再試行します。このヘルパーは retry-after の値を明示的なポリシー遅延として扱うため、`backoff.max_delay` では制限されません。 |
| `retry_policies.any(...)` | ネストされたポリシーのいずれかが再試行を選択した場合に再試行します。 |
| `retry_policies.all(...)` | ネストされたすべてのポリシーが再試行を選択した場合にのみ再試行します。 |

ポリシーを組み合わせる場合、`provider_suggested()` は最も安全な最初の構成要素です。プロバイダーが拒否とリプレイ安全性の承認を区別できる場合に、それらを保持するためです。

##### 安全性の境界 {#safety-boundaries}

一部の失敗は再試行されません。

- 中止エラー。
- 出力がすでに開始され、リプレイが安全でなくなるストリーミング実行。
- プロバイダーが独自にリプレイを安全と判断していない限り、Programmatic Tool Calling のリクエストを含む、ローカル側の副作用に対する個別のリプレイ拒否があるリクエスト。

プロバイダーが安全でないと判断した失敗も、デフォルトではブロックされます。ローカル側の副作用に対する個別の拒否がない非ストリーミングリクエストでは、アプリケーションが `RetryDecision(retry=True, approve_unsafe_replay=True)` を返すことで、プロバイダー側のリプレイリスクを受け入れられます。この承認を与える前に、`context.response_started`、`context.replay_safety`、`context.stateful_request` を確認し、プロバイダー側の処理を繰り返しても問題がない場合にのみ承認してください。通常の `RetryDecision(retry=True)` がリプレイ保護を回避することはなく、`approve_unsafe_replay=True` でストリーミングの再試行やローカルの副作用を承認することもできません。

`previous_response_id` または `conversation_id` を使用するステートフルなフォローアップリクエストでは、リプレイの安全性が不明な場合、安全側に倒して失敗します。このようなリクエストでは、`network_error()` や `http_status([500])` など、プロバイダー以外の述語だけでは不十分です。通常は `retry_policies.provider_suggested()` を通じて、プロバイダーによるリプレイ安全性の承認を含めるか、前述のとおり、プロバイダーが安全でないと判断した非ストリーミングの失敗を明示的に承認してください。

##### Runner とエージェントのマージ動作 {#runner-and-agent-merge-behavior}

`retry` は、Runner レベルとエージェントレベルの `ModelSettings` の間でディープマージされます。

- エージェントは `retry.max_retries` だけを上書きし、Runner の `policy` を継承できます。
- エージェントは `retry.backoff` の一部だけを上書きし、Runner の同階層にある他のバックオフフィールドを維持できます。
- `policy` は実行時専用であるため、シリアライズされた `ModelSettings` は `max_retries` と `backoff` を保持しますが、コールバック自体は省略します。

より完全なコード例については、[`examples/basic/retry.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry.py) および[アダプターを利用した再試行のコード例](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry_litellm.py)を参照してください。

## OpenAI 以外のプロバイダーのトラブルシューティング {#troubleshooting-non-openai-providers}

### トレーシングクライアントの 401 エラー {#tracing-client-error-401}

トレーシングに関連するエラーが発生する場合、トレースが OpenAI サーバーへアップロードされるにもかかわらず、OpenAI API キーが設定されていないことが原因です。解決方法は 3 つあります。

1. トレーシングを完全に無効にする: [`set_tracing_disabled(True)`][agents.set_tracing_disabled]。
2. トレーシング用の OpenAI キーを設定する: [`set_tracing_export_api_key(...)`][agents.set_tracing_export_api_key]。この API キーはトレースのアップロードにのみ使用され、[platform.openai.com](https://platform.openai.com/) で発行されたものである必要があります。
3. OpenAI 以外のトレースプロセッサーを使用する。[トレーシングのドキュメント](../tracing.md#custom-tracing-processors)を参照してください。

### Responses API のサポート {#responses-api-support}

SDK はデフォルトで Responses API を使用しますが、他の多くの LLM プロバイダーはまだこれをサポートしていません。その結果、404 などの問題が発生する場合があります。解決方法は 2 つあります。

1. [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api] を呼び出します。これは、環境変数を介して `OPENAI_API_KEY` と `OPENAI_BASE_URL` を設定している場合に機能します。
2. [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] を使用します。[こちら](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)にコード例があります。

### Chat Completions の互換性オプション {#chat-completions-compatibility-options}

Chat Completions の実行を開始する際は、`conversation_id` と `previous_response_id` を省略し、`auto_previous_response_id=False` を維持してください。そうしないと、Runner が対応する呼び出しなしでツールの実行結果を送信する可能性があります。再開時には、これらのデフォルトにより `RunState` に保存された設定は変更されません。

[実行間で履歴を維持する](../running_agents.md#choose-a-memory-strategy)には、セッションを使用するか、次のユーザーメッセージとともに `result.to_input_list()` を渡します。`call_model_input_filter` 内のデータを秘匿化する場合は、Runner が以前の項目を含めるたびにそれらを確認してください。

OpenAI Chat Completions アダプターは、明示的な会話 ID、レスポンス ID、または以前の `prompt` 設定を無視する場合に警告します。また、テキストを持たないツールの実行結果を置き換える場合にも警告します。このような場合にエラーを発生させるには、`strict_feature_validation=True` を設定します。`auto_previous_response_id=True` だけを指定した場合、新規実行には検証対象のレスポンス ID がありません。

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

[`MultiProvider`][agents.MultiProvider] を使用する場合は、代わりに `openai_strict_feature_validation=True` を渡します。

OpenAI Chat Completions API は音声出力を返せますが、[`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] は現在、音声出力を Agents SDK の実行項目に変換しません。非ストリーミングメッセージまたはストリーミングの差分に音声出力が含まれる場合、アダプターは不完全または空の実行結果を返す代わりに `AgentsException("Audio is not currently supported")` を発生させます。SDK が管理する音声ワークフローには、[Realtime エージェント](../realtime/guide.md)または[音声エージェント](../voice/quickstart.md)を使用してください。

ストリーミングまたは非ストリーミングの Chat Completions レスポンスが、アシスタントのテキスト、ツール呼び出し、拒否を生成する前に `finish_reason="length"` で終了した場合、アダプターは [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError] を発生させます。SDK は、この空の実行結果をコンテンツポリシーによる拒否ではなく、トークンまたは推論予算の枯渇として扱うため、モデル拒否ハンドラーは実行されません。

一部のプロバイダーは、テキスト、拒否、ツール呼び出しを含まない `finish_reason="content_filter:<reason>"` を返します。これらのレスポンスを拒否として認識するには、`OpenAIChatCompletionsModel` で `recognize_extended_content_filter=True` を設定します。これは、メッセージが欠落した単独の `content_filter` も処理し、バッファリングされたストリームを含むストリーミングにも適用されます。デフォルトでは、アダプターは空のメッセージまたは空のストリームを伴う単独の `content_filter` に対してのみ、拒否を合成します。

SDK が関数呼び出しを送出する前に完全な引数がそろうまで待機するには、`buffer_streamed_tool_calls=True` を設定します。その場合、SDK は Chat Completions のストリームが終了した時点で呼び出しを送出します。

```python
from agents import OpenAIProvider

provider = OpenAIProvider(
    use_responses=False,
    buffer_streamed_tool_calls=True,
)
```

[`MultiProvider`][agents.MultiProvider] では、`openai_buffer_streamed_tool_calls=True` を使用します。

SDK は各ツール呼び出しの `index` を使用して、引数の断片を正しい呼び出しに対応付けます。プロバイダーがインデックスを省略すると、SDK が異なる呼び出しの引数を結合する可能性があります。バッファリングを有効にすると、代わりにレスポンスを拒否できます。プロバイダーがストリーミングを使用せずに完全な呼び出しを返す場合は、同じモデルで `await Runner.run(agent, prompt)` を使用してください。

### 後続ターンで欠落するツールの実行結果 {#missing-tool-results-on-later-turns}

Chat Completions リクエストで保存済みのツールの実行結果が省略される場合は、`await session.get_items()` を使用して `function_call` 項目の `call_id` 値を比較してください。複数のターンにまたがる異なる呼び出しで同じ ID が共有されると、Runner は以前の実行結果を省略し、最新の呼び出しを誤ったユーザーメッセージの配下で送信する可能性があります。

プロバイダーまたはゲートウェイは、会話内の新しい呼び出しごとに一意の ID を割り当て、同じ呼び出しをリプレイする場合は元の ID を維持する必要があります。プロバイダーまたはゲートウェイを更新しても、既存のセッション履歴は変更されません。

### structured outputs のサポート {#structured-outputs-support}

一部のモデルプロバイダーは、[structured outputs](https://platform.openai.com/docs/guides/structured-outputs)をサポートしていません。その場合、次のようなエラーが発生することがあります。

```

BadRequestError: Error code: 400 - {'error': {'message': "'response_format.type' : value is not one of the allowed values ['text','json_object']", 'type': 'invalid_request_error'}}

```

これは一部のモデルプロバイダーの制約です。JSON 出力はサポートしていても、出力に使用する `json_schema` を指定できません。この問題の修正に取り組んでいますが、JSON スキーマ出力をサポートするプロバイダーを使用することを推奨します。そうでなければ、不正な形式の JSON によってアプリが頻繁に動作しなくなる可能性があります。

## 複数プロバイダーにまたがるモデルの混在 {#mixing-models-across-providers}

モデルプロバイダー間の機能差を把握しておく必要があります。そうしないと、エラーが発生する可能性があります。たとえば、OpenAI は structured outputs、マルチモーダル入力、ホスト型のファイル検索と Web 検索をサポートしていますが、他の多くのプロバイダーはこれらの機能をサポートしていません。次の制限に注意してください。

-   理解できないプロバイダーに、サポートされていない `tools` を送信しないでください
-   テキスト専用モデルを呼び出す前に、マルチモーダル入力を除外してください
-   structured JSON 出力をサポートしないプロバイダーは、無効な JSON を生成する場合があることに注意してください。

## サードパーティー製アダプター {#third-party-adapters}

SDK 組み込みのプロバイダー統合ポイントでは不十分な場合にのみ、サードパーティー製アダプターを使用してください。この SDK で OpenAI モデルのみを使用する場合は、Any-LLM や LiteLLM ではなく、組み込みの [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] のパスを優先してください。サードパーティー製アダプターは、OpenAI モデルと OpenAI 以外のプロバイダーを組み合わせる必要がある場合や、アダプターのみが提供するプロバイダー対応範囲またはルーティングが必要な場合に使用します。アダプターは SDK と上流のモデルプロバイダーの間に互換性レイヤーを追加するため、機能のサポートとリクエストのセマンティクスはプロバイダーによって異なる可能性があります。SDK には現在、ベストエフォートのベータ版アダプター統合として Any-LLM と LiteLLM が含まれています。

### Any-LLM {#any-llm}

Any-LLM のサポートは、Any-LLM が管理するプロバイダー対応範囲またはルーティングが必要な場合に向けて、ベストエフォートのベータ版として提供されます。

上流のプロバイダーパスに応じて、Any-LLM は Responses API、Chat Completions 互換 API、またはプロバイダー固有の互換性レイヤーを使用する場合があります。

Any-LLM が必要な場合は、`openai-agents[any-llm]` をインストールし、[`examples/model_providers/any_llm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_auto.py) または [`examples/model_providers/any_llm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_provider.py) から始めてください。[`MultiProvider`][agents.MultiProvider] で `any-llm/...` のモデル名を使用するか、`AnyLLMModel` を直接インスタンス化するか、実行スコープで `AnyLLMProvider` を使用できます。モデルサーフェスを明示的に固定する必要がある場合は、`AnyLLMModel` の構築時に `api="responses"` または `api="chat_completions"` を渡します。

Any-LLM の Chat Completions パスでは、[`ModelSettings.extra_body`][agents.model_settings.ModelSettings.extra_body] はネストされた `extra_body` 引数のままです。Agents SDK はそのマッピングを Any-LLM のトップレベルの呼び出し引数へマージしないため、プロバイダー固有のリクエスト本文フィールドは `extra_body` マッピング内に保持してください。

Any-LLM は引き続きサードパーティー製アダプターレイヤーであるため、プロバイダーの依存関係や機能の不足は SDK ではなく、Any-LLM の上流で定義されます。上流プロバイダーが使用量メトリクスを返す場合、それらは自動的に伝播されます。ただし、ストリーミングの Chat Completions バックエンドでは、使用量チャンクを送出する前に `ModelSettings(include_usage=True)` が必要な場合があります。structured outputs、ツール呼び出し、使用量レポート、Responses 固有の動作に依存する場合は、デプロイ予定の具体的なプロバイダーバックエンドを検証してください。

### LiteLLM {#litellm}

LiteLLM のサポートは、LiteLLM 固有のプロバイダー対応範囲またはルーティングが必要な場合に向けて、ベストエフォートのベータ版として提供されます。

LiteLLM が必要な場合は、`openai-agents[litellm]` をインストールし、[`examples/model_providers/litellm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_auto.py) または [`examples/model_providers/litellm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_provider.py) から始めてください。`litellm/...` のモデル名を使用するか、[`LitellmModel`][agents.extensions.models.litellm_model.LitellmModel] を直接インスタンス化できます。

LiteLLM アダプター経由でアクセスする一部のプロバイダーは、デフォルトでは SDK の使用量メトリクスを設定しません。使用量レポートが必要な場合は `ModelSettings(include_usage=True)` を渡し、structured outputs、ツール呼び出し、使用量レポート、アダプター固有のルーティング動作に依存する場合は、デプロイ予定の具体的なプロバイダーバックエンドを検証してください。

LiteLLM がレスポンスオブジェクトに対する Pydantic シリアライザーの警告を出力する場合は、LiteLLM アダプターをインポートする前に、SDK の互換性パッチを有効にできます。

```bash
export OPENAI_AGENTS_ENABLE_LITELLM_SERIALIZER_PATCH=true
```

このパッチはデフォルトでは無効で、`1` または `true` の値に対してのみ有効になります。プライベートな LiteLLM ロギングヘルパーをラップすることで、LiteLLM のレスポンスシリアライズに関する特定の種類の警告を抑制します。そのため、一般的なシリアライズ設定ではなく、対象を限定した回避策として扱ってください。プライベートな LiteLLM API に依存するため、LiteLLM をアップグレードする際は再度検証し、上流で警告が発生しなくなったら環境変数を削除してください。