---
search:
  exclude: true
---
# モデル

Agents SDK は、標準で 2 種類のOpenAIモデルをサポートしています。

- **推奨**: [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] は、新しい [Responses API](https://platform.openai.com/docs/api-reference/responses) を使ってOpenAI API を呼び出します。
- [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] は、[Chat Completions API](https://platform.openai.com/docs/api-reference/chat) を使ってOpenAI API を呼び出します。

## Decisions API {#decisions-api}

エージェントの実行と併せて分類を行うには、[OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions) を使用します。`AsyncOpenAI.decisions.create()` を直接呼び出し、その回答を既存のAgents SDKのガードレール、承認コールバック、またはモデル選択のステップで使用します。Decisions はAgents SDKの `Model` インターフェースを実装していません。

ネイティブの Decisions クライアントを使用するには、`openai>=3.26.0,<4` をインストールします。Agents SDKの依存関係の最小バージョンを満たすだけでは、Decisions リソースを利用できるとは限りません。カスタムの認証情報やベース URL を含め、ネイティブクライアントは明示的に設定してください。`set_default_openai_client()` などのAgents SDKのデフォルト設定は、別途作成した `AsyncOpenAI` インスタンスには適用されません。

[実行可能な Decisions のコード例](https://github.com/openai/openai-agents-python/tree/main/examples/decisions)では、3 つのワークフローを紹介しています。

| ワークフロー | 既存の SDK API | アプリケーション側の責務 |
| --- | --- | --- |
| 最初のリクエストをチェックする | `@input_guardrail(run_in_parallel=False)` | 述語としきい値を選び、エージェントの起動前に回答拒否を処理します。 |
| 関数ツールの内容を審査する | `@tool_input_guardrail` または呼び出し可能な `needs_approval` | コンテンツポリシーを定め、呼び出しを拒否するか、人による承認を求めるかを決めます。 |
| 実行前にモデルを選択する | `agent.clone(model=...)` | 選択式の回答を許可済みのモデルに対応付け、回答拒否時のフォールバックを決めます。 |

### 名前による回答の取得 {#read-answers-by-name}

Decisions リクエストには、述語、選択式、スコアの質問を含めることができます。ネイティブレスポンスには `answers` のリストが含まれます。質問名をキーにして回答を参照できるようにし、各回答の型固有のフィールドを読み取る前に、その回答の `type` を確認します。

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

上記のしきい値は例示用です。アプリケーションのラベル付きサンプルを使ってしきい値を選んでください。回答拒否は質問ごとに適用されます。同じレスポンス内の別の質問には、回答が返ることがあります。回答拒否、回答の欠落、API エラーをどう扱うかは、ワークフローごとに決めてください。コード例では、分類器が利用できない場合に肯定の回答として扱うのではなく、API エラーを上位に伝播させます。

### インテグレーションの境界 {#define-the-integration-boundary}

入力ガードレールのコード例は、テキストリクエストを 1 件受け取り、チェックが完了するまでエージェントの実行をブロックします。ツールのコード例は、告知の引数を評価し、公開はシミュレーションするだけです。この分類器は編集上の審査ポリシーを実装するもので、ユーザーに権限があるかどうかは判定しません。権限は、信頼できるアプリケーションコードで別途強制してください。

呼び出し可能な `needs_approval` を使用する場合、デコレーターで定義された関数ツールでは、引数の検証に型変換、デフォルト値の適用、またはアプリケーション独自の検証が必要なら、手動承認が必要です。この場合、SDK は条件付き承認コールバックを呼び出しません。明示的な承認後、SDK はそのコールバックを再評価せずに呼び出しを再開します。ツール入力ガードレールは別個のチェックであり、呼び出しの直前に再実行されることがあります。[ヒューマンインザループ](../human_in_the_loop.md)と[ツールガードレール](../guardrails.md#tool-guardrails)を参照してください。

実行前のルーティングでは、開始エージェントのモデルを選択します。ハンドオフ先のモデルを自動的に選択したり、再開した実行を再ルーティングしたりすることはありません。分類に使う情報は、アプリケーションから明示的に渡してください。これらのテキスト専用のコード例は、サーバーに保持された履歴を取得したり、任意の会話アイテムや添付ファイルを Decisions の入力に変換したりしません。

Decisions の直接呼び出しは Runner のモデルアダプターを経由しません。その使用量はネイティブレスポンスで確認でき、`RunResult.context_wrapper.usage` やAgents SDKの生成スパンには自動的に含まれません。コード例と同様に、`async with AsyncOpenAI() as client` でネイティブクライアントのライフサイクルを管理してください。

## モデル構成の選び方 {#choosing-a-model-setup}

用途に合った最もシンプルな方法から始めてください。

| 目的 | 推奨される方法 | 詳細 |
| --- | --- | --- |
| OpenAIモデルのみを使用する | デフォルトのOpenAIプロバイダーで Responses モデルを使用する | [OpenAIモデル](#openai-models) |
| OpenAI Responses API を WebSocket トランスポートで使用する | Responses モデルを引き続き使用し、WebSocket トランスポートを有効にする | [Responses WebSocket トランスポート](#responses-websocket-transport) |
| OpenAIがホストするサブエージェントを使用する | 実験的なホスト型マルチエージェントモデルを使用する | [ホスト型マルチエージェント](#hosted-multi-agent-experimental) |
| OpenAI以外のプロバイダーを 1 つ使用する | 組み込みのプロバイダー連携機能から始める | [OpenAI以外のモデル](#non-openai-models) |
| エージェントごとに異なるモデルやプロバイダーを使用する | 実行単位またはエージェント単位でプロバイダーを選択し、機能の違いを確認する | [1 つのワークフローでのモデルの併用](#mixing-models-in-one-workflow)と[複数プロバイダーのモデルの併用](#mixing-models-across-providers) |
| OpenAI Responses の高度なリクエスト設定を調整する | OpenAI Responses モデルで `ModelSettings` を使用する | [OpenAI Responses の高度な設定](#advanced-openai-responses-settings) |
| OpenAI以外へのルーティングや複数プロバイダーへのルーティングにサードパーティーアダプターを使用する | サポートされているベータ版アダプターを比較し、本番で使用するプロバイダー経由の動作を検証する | [サードパーティーアダプター](#third-party-adapters) |

## OpenAIモデル {#openai-models}

OpenAIのみを使用するほとんどのアプリでは、デフォルトのOpenAIプロバイダーにモデル名を文字列で指定し、Responses モデルを使用することを推奨します。

[`Agent`][agents.agent.Agent] にモデルを指定しない場合、Agents SDKはコストを抑えたい大規模なエージェントワークフロー向けに、デフォルトで [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) を `reasoning.effort="none"` と `verbosity="low"` で使用します。最先端の性能が必要なアプリケーションでは、`model="gpt-6.2-sol"` を明示的に設定し、ワークロードに適した `model_settings` を選択できます。

保存済みのOpenAIプロンプトでモデルを選択したり、モデル設定を指定したりしていた場合は、`Agent.model` と `Agent.model_settings` を明示的に設定してください。instructions と実行時の入力はアプリケーションコードで組み立てます。[保存済みプロンプトからの移行](../agents.md#prompt-templates)を参照してください。

`gpt-6.2-sol` などの別のモデルに切り替える場合、エージェントの設定方法は 2 つあります。

### デフォルトモデル {#default-model}

まず、モデルを個別に指定していないすべてのエージェントで特定のモデルを使用するには、エージェントの実行前に環境変数 `OPENAI_DEFAULT_MODEL` を設定します。

```bash
export OPENAI_DEFAULT_MODEL=gpt-6.2-sol
python3 my_awesome_agent.py
```

もう 1 つの方法として、`RunConfig` で実行単位のデフォルトモデルを設定できます。エージェントにモデルを指定していない場合は、その実行のモデルが使用されます。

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

`gpt-5.6-sol` などの GPT-5 モデルをこの方法で使用すると、SDK はデフォルトの `ModelSettings` を適用します。ほとんどのユースケースに適した設定が選ばれます。デフォルトモデルの推論強度を調整するには、独自の `ModelSettings` を渡します。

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

GPT-5 モデルでレイテンシーを抑えるには、`reasoning.effort="none"` の使用を推奨します。

GPT-5.6 では、既存の `reasoning` 設定を通じて、推論モード、会話のターン間で引き継がれる推論コンテキスト、および `"max"` の推論強度もサポートしています。これらは Responses API で利用できます。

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

`reasoning.mode` と `reasoning.context` は Responses 専用の設定です。Chat Completions は `reasoning.effort` のみを使用し、サポートされる推論強度はモデルと API によって異なります。GPT-5.6 で推論強度 `"max"` を使用するには、Responses API を使用してください。Chat Completions アダプターはモードとコンテキストを無視し、警告を出します。この警告をエラーにするには、OpenAIプロバイダーに `strict_feature_validation=True` を設定します。

`context="all_turns"` を使用する場合は、`previous_response_id` またはサーバー側の Responses API 会話で会話を維持するか、前の推論アイテムを次のリクエストに含めます。ステートレスな `store=False` 呼び出しでは、レスポンスに `reasoning.encrypted_content` を含めるよう指定し、返された推論アイテムを次のリクエストの入力に含めます。

#### ComputerTool のモデル選択 {#computertool-model-selection}

エージェントに [`ComputerTool`][agents.tool.ComputerTool] が含まれている場合、SDK が送信するコンピュータツールのペイロードは、実際の Responses リクエストで使用されるモデルによって決まります。エージェントに `model` を設定していない場合は、SDK の通常のモデル選択の優先順位が適用されます。SDK の組み込みデフォルトモデルは現在 [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) で、一般提供されている組み込みの `computer` ツールをサポートしています。`OPENAI_DEFAULT_MODEL` または `RunConfig.model` でそのデフォルトを上書きする場合は、コンピュータ操作に対応したモデルを選んでください。コンピュータ操作のワークロードに合わせて性能とコストのバランスを変えるには、エージェントに `model` を設定します。たとえば、`model="gpt-6.2-sol"` は GPT-6.2 Sol を選択します。`computer-use-preview` を明示的に指定したリクエストでは、従来の `computer_use_preview` ペイロードが引き続き使われます。

[`ComputerTool`][agents.tool.ComputerTool] を登録している場合、`tool_choice="computer"`、`"computer_use"`、`"computer_use_preview"` は、実際のリクエストで使用されるモデルに対応する組み込みセレクターに正規化されます。`ComputerTool` を登録していない場合、これらの文字列は従来どおり通常の関数名として扱われます。

コンピュータツールのペイロードとプロバイダーファクトリーの詳細は、[ツール](../tools.md#computertool-and-the-responses-computer-tool)を参照してください。

#### GPT-5 以外のモデル {#non-gpt-5-models}

GPT-6.2 Sol では、SDK はデフォルトでテキストの詳細度を低く設定し、推論強度の選択を API に委ねます。推論強度を明示的に設定するには、`ModelSettings(reasoning=Reasoning(effort="low"))` を渡します。GPT-5 以降の推論モデルファミリーに属さないモデルには、SDK は汎用の `ModelSettings` を使用します。

### Responses 専用のツール機能 {#responses-only-tool-features}

以下のツール機能は、OpenAI Responses モデルでのみサポートされています。

- [`ToolSearchTool`][agents.tool.ToolSearchTool]
- [`tool_namespace()`][agents.tool.tool_namespace]
- `@function_tool(defer_loading=True)` およびその他の遅延読み込みに対応する Responses のツール機能
- [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool]、`allowed_callers`、`tool_choice="programmatic_tool_calling"`

Chat Completions モデルや Responses 以外のバックエンドでは、これらの機能を使用できません。遅延読み込みツールを使用する場合は、エージェントに `ToolSearchTool()` を追加します。名前空間名だけを指定したり、遅延読み込み専用の関数名を強制したりせず、ツール選択に `auto` または `required` を指定し、モデルにツールを読み込ませます。設定の詳細と現在の制約については、[ホスト型ツール検索](../tools.md#hosted-tool-search)と[プログラムによるツール呼び出し](../tools.md#programmatic-tool-calling)を参照してください。

### Responses WebSocket トランスポート {#responses-websocket-transport}

デフォルトでは、OpenAI Responses API のリクエストに HTTP トランスポートを使用します。OpenAI Responses を利用するプロバイダー構成では、WebSocket トランスポートを有効にできます。

#### 基本設定 {#basic-setup}

```python
from agents import set_default_openai_responses_transport

set_default_openai_responses_transport("websocket")
```

この設定は、デフォルトのOpenAIプロバイダーがモデル名を解決して生成するOpenAI Responses モデルに適用されます。`"gpt-6.2-sol"` のように文字列で指定したモデル名も対象です。

トランスポートは、SDK がモデル名をモデルインスタンスに解決する際に選択されます。具体的な [`Model`][agents.models.interface.Model] オブジェクトを渡す場合、トランスポートはすでに決まっています。[`OpenAIResponsesWSModel`][agents.models.openai_responses.OpenAIResponsesWSModel] は WebSocket、[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] は HTTP を使用し、[`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] は引き続きChat Completionsを使用します。`RunConfig(model_provider=...)` を渡す場合は、グローバルのデフォルトではなく、そのプロバイダーがトランスポートを選択します。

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

SDK のOpenAI連携を経由してルーティングするプロバイダーでは、オプションでエージェント登録設定も指定できます。これは、OpenAIの構成でハーネス ID などのプロバイダーレベルの登録メタデータが必要な場合に使う高度なオプションです。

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

プレフィックスに基づくモデルルーティングが必要な場合 (たとえば、1 回の実行で `openai/...` と `any-llm/...` のモデル名を併用する場合) は、[`MultiProvider`][agents.MultiProvider] を使用し、そちらで `openai_use_responses_websocket=True` を設定します。

`MultiProvider` では、従来の 2 つのデフォルト動作が維持されています。

- `openai/...` はOpenAIプロバイダーのエイリアスとして扱われるため、`openai/gpt-6.2-sol` はモデル `gpt-6.2-sol` としてルーティングされます。
- 不明なプレフィックスはそのまま渡されず、`UserError` が発生します。

OpenAIプロバイダーの接続先が、名前空間付きモデル ID をそのまま受け取るOpenAI互換エンドポイントである場合は、パススルーを明示的に有効にしてください。WebSocket を有効にした構成では、`MultiProvider` の `openai_use_responses_websocket=True` も設定したままにします。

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

バックエンドが文字列 `openai/...` をそのまま受け取る場合は、`openai_prefix_mode="model_id"` を使用します。`openrouter/openai/gpt-6.2-sol` など、ほかの名前空間付きモデル ID を受け取る場合は、`unknown_prefix_mode="model_id"` を使用します。これらのオプションは、WebSocket トランスポートを使わない場合も `MultiProvider` で機能します。このコード例では、このセクションで説明しているトランスポート構成に合わせて、WebSocket を有効にしたままにしています。同じオプションは [`responses_websocket_session()`][agents.responses_websocket_session] でも利用できます。

`MultiProvider` を経由してルーティングする場合も同じプロバイダーレベルの登録メタデータが必要なら、`openai_agent_registration=OpenAIAgentRegistrationConfig(...)` を渡してください。基盤となるOpenAIプロバイダーに転送されます。

カスタムのOpenAI互換エンドポイントやプロキシを使用する場合、WebSocket トランスポートには、互換性のある WebSocket の `/responses` エンドポイントも必要です。そのような構成では、`websocket_base_url` を明示的に設定する必要がある場合があります。

#### 注意事項 {#notes}

- これは WebSocket トランスポートを使用する Responses API であり、[Realtime API](../realtime/guide.md) ではありません。Chat Completionsには適用されません。OpenAI以外のプロバイダーでは、Responses の WebSocket `/responses` エンドポイントに対応している場合にのみ利用できます。
- 環境に `websockets` パッケージがない場合は、インストールしてください。
- WebSocket トランスポートを有効にしたら、[`Runner.run_streamed()`][agents.run.Runner.run_streamed] を直接使用できます。ターン間やネストされた Agents-as-tools の呼び出しで同じ WebSocket 接続を再利用したい複数ターンのワークフローでは、ヘルパー [`responses_websocket_session()`][agents.responses_websocket_session] を推奨します。[エージェントの実行](../running_agents.md)ガイドと [`examples/basic/stream_ws.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/stream_ws.py) を参照してください。
- 推論に時間がかかるターンや、レイテンシーが急増するネットワークでは、`responses_websocket_options` で WebSocket のキープアライブ動作を調整します。pong フレームの遅延を許容するには `ping_timeout` を増やします。ping を有効にしたままハートビートのタイムアウトを無効にするには、`ping_timeout=None` を設定します。WebSocket の低レイテンシーよりも信頼性を重視する場合は、HTTP/SSE トランスポートを推奨します。
- デフォルトでは、SDK は受信メッセージのサイズ制限を無効にしています (`max_size=None`)。プロキシの背後やメモリに制約のあるコンテナーでエージェントプロセスを長時間実行する場合は、`responses_websocket_options={"max_size": 8 * 1024 * 1024}` を設定して、メッセージあたりのメモリ使用量に上限を設けてください。
- [Responses API の WebSocket サービス](https://developers.openai.com/api/docs/guides/websocket-mode)は、接続ごとに一度に 1 件のレスポンスを処理し、各接続を 60 分に制限します。この上限に達したら、新しい接続を開いてください。実行を並行させる場合は、複数の接続を使用します。
- サービスは、接続ローカルのメモリに最新のレスポンスだけを保持します。`4xx` または `5xx` のターンが失敗すると、`previous_response_id` が参照するレスポンスはそのメモリから削除されます。再接続後も、保存済みのレスポンスがあれば続行できますが、`store=False` や ZDR のフローには永続化されたフォールバックがありません。`previous_response_id=None` で新しいチェーンを開始し、入力コンテキスト全体を送信するか、ローカルで管理しているセッション状態からコンテキストを再構築します。

### ホスト型マルチエージェント (実験的) {#hosted-multi-agent-experimental}

OpenAI Responses API のホスト型マルチエージェント機能 (ベータ版) では、GPT-5.6 のルートモデルがサーバー上でホストされるサブエージェントを作成し、連携させることができます。Agents SDKは通常の `Runner` を引き続き使用できます。ホスト型のオーケストレーションはサービス側で行われ、開発者が定義した関数ツールはアプリケーション内で実行されます。

この連携機能は実験的なもので、Responses WebSocket トランスポートを使用します。これにより、ローカルの関数出力を `response.inject` で稼働中のホスト型エージェントに返すことができます。`client.beta.responses.connect` を公開している、バージョン 2.45.0 以降の `openai[realtime]` のビルドが必要です。インターフェースとベータ版のアイテムスキーマは、一般提供までに変更される可能性があります。

#### モデルの設定 {#configure-the-model}

実験的機能のモジュールからモデルをインポートし、SDK の `Agent` に割り当てます。

```python
from agents import Agent
from agents.extensions.experimental.hosted_multi_agent import OpenAIHostedMultiAgentModel

agent = Agent(
    name="Research coordinator",
    instructions="Delegate independent research tasks, then synthesize the findings.",
    model=OpenAIHostedMultiAgentModel(model="gpt-6.2-sol", config={"max_concurrent_subagents": 3}),
)
```

`OpenAIHostedMultiAgentModel` を作成すると、`multi_agent.enabled` が有効になり、WebSocket ヘッダー `OpenAI-Beta: responses_multi_agent=v1` が送信されます。`openai_client` を指定しない場合、モデルはデフォルトのOpenAIクライアントを使用します。`max_concurrent_subagents` を省略した場合は、サービスのデフォルトが使用されます。

#### ローカルの関数ツール {#local-function-tools}

すべてのホスト型エージェントは、リクエストに設定されたモデルとツールを共有します。どのホスト型エージェントが関数を呼び出すかは Responses API が決定します。SDK の通常の Runner が関数をローカルで実行し、同じ呼び出し ID を持つ `function_call_output` を進行中の WebSocket レスポンスに挿入します。これにより、サービスは元の呼び出し元であるホスト型エージェントの処理を再開できます。関数の実行には、引き続き Runner の通常のガードレール、フック、失敗時の変換処理が適用されます。SDK のツール承認による中断はサポートされていません。`needs_approval` が `False` ではない関数ツールは、リクエストの送信前に拒否されます。

ツールで呼び出し元に応じたログ記録や認可が必要な場合は、`get_hosted_agent_metadata()` を使用します。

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

ホスト型エージェントの名前は観測用のメタデータであり、ローカルのルーティングには使用しません。出力のルーティングには SDK が提供する呼び出し ID を使用してください。副作用のあるツールでは、その呼び出し ID を冪等性キーとして使用し、必要な認可をツール実行前または実行中にアプリケーションコードで強制してください。このモデルでは `needs_approval` を使用しないでください。ツールの引数と出力は Responses API の境界を越えて送受信されます。

#### 出力とストリーミングの動作 {#output-and-streaming-behavior}

`/root` に帰属し、フェーズが `final_answer` のメッセージだけが通常の最終メッセージになります。実験的なアダプターは、上位レベルの `RunResult` からサブエージェントのメッセージとホスト型オーケストレーションの記録を除外します。SDK がこれらの記録をローカル関数として実行することはありません。

raw ストリーミングでは、ホスト型の出力アイテムや `response.inject.created` の確認応答など、ベータ版の Responses イベントが引き続き公開されます。関数呼び出しの準備が整うと、アダプターは進行中の 1 件のプロバイダーレスポンスを SDK から見える論理的なモデルターンに分割します。Runner が出力を生成すると、同じプロバイダーレスポンスを再開します。raw のホスト型アイテムや `ToolContext` に対して `get_hosted_agent_metadata()` を使用すると、そのアイテムやツール呼び出しがどのホスト型エージェントに帰属するかを確認できます。

#### SDK のオーケストレーションとの関係 {#relationship-to-sdk-orchestration}

ホスト型マルチエージェントは、SDK のハンドオフや Agents-as-tools とは別の機能です。

- ホスト型マルチエージェントは、OpenAIのサービス上でサブエージェントを作成します。アプリケーションがこれらのサブエージェントを作成したり、実行をスケジュールしたりすることはありません。
- SDK のハンドオフは、アクティブなローカル SDK の `Agent` を切り替えます。この実験的なモデルでは、すべてのホスト型エージェントに同じハンドオフツールが渡され、制御の主体が競合するため、ハンドオフは拒否されます。
- Agents-as-tools は引き続き利用できますが、使用するとクライアント側とサーバー側のオーケストレーションが入れ子になります。レイテンシーやコストの増加、ツールが公開される範囲を十分に検討してください。

#### 現在の制限事項 {#current-limitations}

この実験的なモデルは、`reasoning.summary`、`max_tool_calls`、および呼び出し元が指定する `multi_agent` または `betas` の上書きを受け付けません。ベータ版は Responses の `/compact` エンドポイントをサポートしていません。ただし、サービスがホスト型エージェントごとにコンテキストを個別に自動圧縮するため、`context_management.compact_threshold` は明示的に指定できます。

1 つの `OpenAIHostedMultiAgentModel` インスタンスが同時に保持できる進行中のホスト型レスポンスは、多くても 1 件です。ローカル関数の出力を待っている間に実行を中止した場合は、`await model.close()` を呼び出して WebSocket を解放してください。処理中のホスト型レスポンスを別のプロセスやイベントループで復元することは、現在サポートされていません。

Responses API のベータ版の動作については、[OpenAIのマルチエージェントガイド](https://developers.openai.com/api/docs/guides/tools-multi-agent)を参照してください。SDK での非ストリーミングとストリーミングの使用方法については、[`examples/agent_patterns/hosted_multi_agent_beta.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/hosted_multi_agent_beta.py) を参照してください。

## OpenAI以外のモデル {#non-openai-models}

OpenAI以外のプロバイダーが必要な場合は、SDK に組み込まれているプロバイダー連携機能から始めてください。多くの構成では、サードパーティーアダプターを追加せずに対応できます。各パターンのコード例は [examples/model_providers](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/) にあります。

### OpenAI以外のプロバイダーとの連携方法 {#ways-to-integrate-non-openai-providers}

| 方法 | 適した用途 | 適用範囲 |
| --- | --- | --- |
| [`set_default_openai_client`][agents.set_default_openai_client] | 1 つのOpenAI互換エンドポイントを、ほとんどのエージェントまたはすべてのエージェントのデフォルトにする場合 | グローバルのデフォルト |
| [`ModelProvider`][agents.models.interface.ModelProvider] | 1 つのカスタムプロバイダーを 1 回の実行に適用する場合 | 実行単位 |
| [`Agent.model`][agents.agent.Agent.model] | エージェントごとに異なるプロバイダーや具体的なモデルオブジェクトが必要な場合 | エージェント単位 |
| サードパーティーアダプター | 組み込みの方法では対応していないプロバイダーやルーティングが必要な場合 | [サードパーティーアダプター](#third-party-adapters)を参照 |

組み込み機能を使用して、ほかのLLMプロバイダーと連携するには、以下の方法があります。

1. [`set_default_openai_client`][agents.set_default_openai_client] は、`AsyncOpenAI` のインスタンスをLLMクライアントとしてグローバルに使用する場合に便利です。LLMプロバイダーがOpenAI互換の API エンドポイントを提供している場合に使用でき、`base_url` と `api_key` を設定できます。設定を変更できるコード例は、[examples/model_providers/custom_example_global.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_global.py) を参照してください。
2. [`ModelProvider`][agents.models.interface.ModelProvider] は `Runner.run` レベルで設定します。これにより、その実行に含まれるすべてのエージェントでカスタムモデルプロバイダーを使用できます。設定を変更できるコード例は、[examples/model_providers/custom_example_provider.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_provider.py) を参照してください。
3. [`Agent.model`][agents.agent.Agent.model] を使用すると、特定のエージェントインスタンスにモデルを指定できます。これにより、エージェントごとに異なるプロバイダーを組み合わせられます。設定を変更できるコード例は、[examples/model_providers/custom_example_agent.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_agent.py) を参照してください。

`platform.openai.com` の API キーを持っていない場合は、`set_tracing_disabled()` でトレーシングを無効にするか、[別のトレーシングプロセッサー](../tracing.md)を設定することを推奨します。

``` python
from agents import Agent, AsyncOpenAI, OpenAIChatCompletionsModel, set_tracing_disabled

set_tracing_disabled(disabled=True)

client = AsyncOpenAI(api_key="Api_Key", base_url="Base URL of Provider")
model = OpenAIChatCompletionsModel(model="Model_Name", openai_client=client)

agent = Agent(name="Helping Agent", instructions="You are a Helping Agent", model=model)
```

!!! note

    多くのLLMプロバイダーはまだ Responses API をサポートしていないため、これらのコード例ではChat Completionsの API またはモデルを使用しています。利用するLLMプロバイダーが Responses API をサポートしている場合は、Responses の使用を推奨します。

## 1 つのワークフローでのモデルの併用 {#mixing-models-in-one-workflow}

1 つのワークフロー内で、エージェントごとに異なるモデルを使いたい場合があります。たとえば、一次振り分けには小規模で高速なモデルを、複雑なタスクにはより高性能な大規模モデルを使用できます。[`Agent`][agents.Agent] を設定するときは、次のいずれかの方法でモデルを選択できます。

1. モデル名を渡します。
2. 任意のモデル名と、その名前を Model インスタンスに対応付けられる [`ModelProvider`][agents.models.interface.ModelProvider] を渡します。
3. [`Model`][agents.models.interface.Model] の実装を直接渡します。

!!! note

    SDK は [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] と [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] の両方のモデル形式をサポートしますが、利用できる機能やツールが異なるため、ワークフローごとに 1 つのモデル形式を使用することを推奨します。ワークフローで異なるモデル形式を併用する必要がある場合は、使用するすべての機能が両方で利用可能であることを確認してください。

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

1. OpenAIモデルの名前を直接設定します。
2. [`Model`][agents.models.interface.Model] の実装を渡します。

エージェントが使用するモデルをさらに細かく設定するには、temperature などのオプションのモデル設定パラメーターを指定できる [`ModelSettings`][agents.model_settings.ModelSettings] を渡します。

`gpt-6-luna` で独自の temperature を使用するには、推論強度を `"none"` に設定します。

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

## OpenAI Responses の高度な設定 {#advanced-openai-responses-settings}

OpenAI Responses を使用していて、さらに細かく制御する必要がある場合は、`ModelSettings` から始めてください。

### よく使われる高度な `ModelSettings` オプション {#common-advanced-modelsettings-options}

OpenAI Responses API を使用する場合、いくつかのリクエストフィールドには対応する `ModelSettings` のフィールドがすでにあるため、それらに `extra_args` を使用する必要はありません。

- `parallel_tool_calls`: 同じターンで複数のツール呼び出しを許可するかどうかを設定します。
- `truncation`: `"auto"` を設定すると、コンテキストが上限を超える場合に、Responses API はエラーにする代わりに最も古い会話アイテムから削除します。
- `store`: 生成されたレスポンスを後で取得できるようにサーバー側に保存するかどうかを制御します。レスポンス ID に依存する後続のワークフローや、`store=False` のときにローカル入力へのフォールバックが必要になることがあるセッション圧縮フローで重要です。
- `context_management`: `compact_threshold` による Responses の圧縮など、サーバー側でのコンテキスト処理を設定します。
- `prompt_cache_retention`: 以前のモデルファミリーで保持期間を延長します。たとえば、`"24h"` を使用できます。
- `prompt_cache_options`: 暗黙的または明示的なプロンプトキャッシュを選択します。GPT-5.6 以降で明示的なキャッシュに対応しているモデルでは、キャッシュの TTL を `"30m"` に設定できます。
- `response_include`: `web_search_call.action.sources`、`file_search_call.results`、`reasoning.encrypted_content` など、より詳細なレスポンスペイロードをリクエストします。
- `top_logprobs`: 確率上位のトークンの対数確率をリクエストするには、推論の無効化をサポートするモデルを選び、`reasoning={"effort": "none"}` を設定します。SDK は `message.output_text.logprobs` も自動的に追加します。
- `retry`: モデル呼び出しに対して Runner が管理するリトライを有効にします。[Runner が管理するリトライ](#runner-managed-retries)を参照してください。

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

明示的なプロンプトキャッシュを使用する場合は、再利用可能なプレフィックスの末尾にあたるコンテンツパートにブレークポイントを追加します。同じ `ModelSettings.prompt_cache_options` フィールドが Responses とChat Completionsの両方のリクエストにそのまま渡されます。Chat Completionsのコンバーターは、テキスト、画像、音声、ファイルのコンテンツパートに設定されたブレークポイントを保持します。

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

`prompt_cache_retention` は、従来の保持期間の制御を使用する以前のモデルファミリーで引き続き利用できます。
`ModelSettings` を直接設定する場合は、`extra_args` に同じキーを設定しないでください。

`store=False` を設定すると、Responses API は後でサーバー側から取得できる形でレスポンスを保持しません。これはステートレスなフローやゼロデータ保持型のフローで役立ちますが、通常はレスポンス ID を再利用する機能も、代わりにローカルで管理される状態に依存する必要があります。たとえば、[`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] は、最後のレスポンスが保存されていない場合、デフォルトの `"auto"` の圧縮方式から、入力に基づく圧縮へ切り替えます。[セッションガイド](../sessions/index.md#openai-responses-compaction-sessions)を参照してください。

サーバー側の圧縮は [`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] とは異なります。`context_management=[{"type": "compaction", "compact_threshold": ...}]` は Responses API のリクエストごとに送信され、リクエスト用に構成されたコンテキストがしきい値を超えると、API はレスポンスの一部として圧縮アイテムを返すことがあります。`OpenAIResponsesCompactionSession` はターンの間に独立した `responses.compact` エンドポイントを呼び出し、ローカルのセッション履歴を書き換えます。

### `extra_args` の指定 {#passing-extra_args}

プロバイダー固有のリクエストフィールドや、SDK がまだトップレベルで直接公開していない新しいリクエストフィールドを使用する場合は、`extra_args` を使用します。

OpenAIモデルを使用する場合、`extra_args` で Responses API とChat Completions API の両方にオプションのパラメーター (`user` や `service_tier` など) を渡せます。対応モデルで[高速モード](https://developers.openai.com/api/docs/guides/fast-mode)を使用するには、`extra_args={"service_tier": "fast"}` を設定します。`"priority"` も引き続き同じように機能します。`ModelSettings` の直接対応するフィールドで、同じリクエストフィールドを重複して設定しないでください。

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

[バックグラウンドモード](https://developers.openai.com/api/docs/guides/background)では、Responses API を直接使用してください。`OpenAIResponsesModel` は `extra_args={"background": True}` を転送しますが、`Runner.run()` は完了するまでポーリングしません。API が `queued` または `in_progress` を返した場合、リクエストの処理中に、実行が空の `final_output` を返すことがあります。

バックグラウンドレスポンスの処理をすでに開始しており、実行結果に [`result.last_response_id`][agents.result.RunResultBase.last_response_id] が含まれている場合は、別のリクエストを送信する前にレスポンスのステータスを確認してください。同じ `AsyncOpenAI` クライアントで `await client.responses.retrieve(result.last_response_id)` を呼び出します。レスポンスを取得しても、エージェントの実行は再開されません。

## モデル呼び出しのタイムアウト {#model-call-timeouts}

[`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] に正の秒数を設定すると、モデル呼び出しの各試行に時間制限を設けられます。タイムアウトはストリーミングと非ストリーミングの両方の呼び出しに適用され、トランスポートでの待機時間を含む試行全体を対象とします。エージェントの実行全体、関数ツールの実行、リトライのバックオフには適用されません。

```python
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(timeout=30.0),
)
```

試行が制限時間を超えると、SDK は試行をキャンセルし、クリーンアップの完了を待ってから [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError] を送出します。Runner が管理するリトライが有効な場合、SDK は `context.normalized.is_timeout` を `True` に設定してタイムアウトの失敗をリトライポリシーに渡します。たとえば、`retry_policies.network_error()` はこの分類に一致します。許可されたリトライには、試行ごとのタイムアウトが新たに適用されます。SDK はリトライ前に、通常の[再実行の安全性に関するルール](#safety-boundaries)も適用します。

## Runner が管理するリトライ {#runner-managed-retries}

失敗したモデル呼び出しを Runner にリトライさせるには、`ModelSettings(retry=...)` にポリシーを設定します。このポリシーは実行時にのみ適用されます。[安全にリトライできる](#safety-boundaries)場合、Runner はそれ以前のターンのツールを再実行せずに、そのモデル呼び出しだけを繰り返すことができます。

[OpenAI Python クライアント](https://github.com/openai/openai-python#retries)も、レート制限エラー (429) など、一部の HTTP リクエストをデフォルトでリトライします。ステートレスなモデル呼び出しの初回試行では、Runner がエラーを受け取る前にクライアントがリトライすることがあります。これらのリクエストは `ModelRetrySettings.max_retries` にカウントされません。

これらのエラーのリトライを Runner だけで制御するには、モデルに渡す `AsyncOpenAI` または `AsyncAzureOpenAI` クライアントに `max_retries=0` を設定します。以下のコード例では、`retry_policies.retry_after()` でサーバーが指定する待機時間に従い、待機時間の指定がないレスポンスにはバックオフを使用します。

Responses の WebSocket トランスポートでは、`retry_policies.provider_suggested()` が、レスポンス開始前の過負荷フレームとコードがない `server_error` フレームを、リトライを推奨するシグナルとして認識します。これだけでリトライが有効になるわけではありません。引き続き `ModelRetrySettings` が必要であり、通常の再実行の安全性チェックも適用されます。レスポンスイベントを 1 件でも受信済みの場合、SDK はリクエストを再実行しません。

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
| `max_retries` | `int | None` | 最初のリクエストの後に許可するリトライの回数です。 |
| `backoff` | `ModelRetryBackoffSettings | dict | None` | ポリシーが明示的な待機時間を返さずにリトライする場合のデフォルトの待機方法です。`backoff.max_delay` は計算されたバックオフの待機時間にのみ上限を設けます。ポリシーが返す明示的な待機時間や Retry-After のヒントには適用されません。 |
| `policy` | `RetryPolicy | None` | リトライするかどうかを決定するコールバックです。このフィールドは実行時専用で、シリアライズされません。 |

</div>

リトライポリシーは、次の情報を含む [`RetryPolicyContext`][agents.retry.RetryPolicyContext] を受け取ります。

- `attempt` と `max_retries`。試行回数を考慮して判断できます。
- `stream`。ストリーミングと非ストリーミングで処理を分岐できます。
- `error`。未加工の情報を調べるために使用します。
- `status_code`、`retry_after`、`error_code`、`is_network_error`、`is_timeout`、`is_abort` などの `normalized` の情報。
- `provider_advice`。基盤となるモデルアダプターがリトライの指針を提供できる場合に含まれます。
- `response_started`、`replay_safety`、`stateful_request`。ポリシーの実行前に確定した、再実行の安全性に関する情報です。`replay_safety` は `"safe"`、`"unsafe"`、`"unknown"` のいずれかです。`stateful_request` は、リクエストが `previous_response_id` または `conversation_id` を使用する場合に真になります。

ポリシーは次のいずれかを返すことができます。

- `True` / `False`。リトライするかどうかだけを指定します。
- [`RetryDecision`][agents.retry.RetryDecision]。待機時間を上書きしたり、診断用の理由を付けたり、安全でない再実行を範囲を限定して明示的に承認したりする場合に使用します。

SDK は `retry_policies` にすぐに使えるヘルパーをエクスポートしています。

| ヘルパー | 動作 |
| --- | --- |
| `retry_policies.never()` | 常にリトライしません。 |
| `retry_policies.provider_suggested()` | プロバイダーからリトライの指針が提供されている場合は、それに従います。 |
| `retry_policies.network_error()` | 一時的なトランスポート障害とタイムアウトに一致します。 |
| `retry_policies.http_status([...])` | 指定された HTTP ステータスコードに一致します。 |
| `retry_policies.retry_after()` | Retry-After のヒントがある場合にのみ、指定された時間だけ待ってからリトライします。このヘルパーは Retry-After の値をポリシーによる明示的な待機時間として扱うため、`backoff.max_delay` による上限は適用されません。 |
| `retry_policies.any(...)` | 内包するポリシーのいずれかがリトライを認めた場合にリトライします。 |
| `retry_policies.all(...)` | 内包するすべてのポリシーがリトライを認めた場合にのみリトライします。 |

ポリシーを組み合わせる場合は、`provider_suggested()` を出発点にするのが最も安全です。再実行の可否をプロバイダーが判別できる場合は、プロバイダーによる拒否と、安全な再実行の承認が維持されるためです。

##### 安全性の境界 {#safety-boundaries}

次の失敗はリトライされません。

- 中断エラー。
- 出力がすでに始まっており、再実行が安全でなくなったストリーミング実行。
- プログラムによるツール呼び出しのリクエストなど、ローカルの副作用を理由に再実行を拒否する独立した判定があるリクエスト。ただし、プロバイダーが別途、再実行は安全だと判定している場合を除きます。

プロバイダーが再実行は安全でないと判定した失敗も、デフォルトではリトライがブロックされます。ローカルの副作用を理由とする独立した拒否判定がない非ストリーミングリクエストの場合、アプリケーションは `RetryDecision(retry=True, approve_unsafe_replay=True)` を返すことで、プロバイダー側の再実行のリスクを受け入れることができます。この承認を行う前に `context.response_started`、`context.replay_safety`、`context.stateful_request` を確認し、プロバイダー側の処理を繰り返しても問題がない場合にのみ承認してください。通常の `RetryDecision(retry=True)` で再実行の保護を回避することはできません。また、`approve_unsafe_replay=True` ではストリーミングのリトライやローカルの副作用を伴う再実行を承認できません。

`previous_response_id` または `conversation_id` を使用するステートフルな後続リクエストは、再実行の安全性が不明な場合、リトライしません。こうしたリクエストでは、`network_error()` や `http_status([500])` のような、プロバイダーの判定に基づかない条件だけでは不十分です。通常は `retry_policies.provider_suggested()` を使用して、再実行が安全であるというプロバイダーの承認をポリシーに組み込んでください。または、上記のとおり、プロバイダーが安全でないと判定した非ストリーミングの失敗を明示的に承認してください。

##### Runner とエージェントの設定のマージ動作 {#runner-and-agent-merge-behavior}

`retry` と `retry.backoff` はフィールド単位でマージされます。`RunConfig.model_settings` で `None` ではない値が設定された各フィールドは、`Agent.model_settings` の同じフィールドよりも優先されます。実行レベルの対応するフィールドが未設定の場合、エージェント側のフィールドが引き続き有効です。

- エージェントごとのリトライ上限を維持しつつリトライポリシーを共有するには、`RunConfig.model_settings.retry` で `policy` を設定し、その `max_retries` は未設定のままにします。各エージェントには `max_retries` を設定します。
- 実行レベルで `max_retries=0` を明示的に設定すると、エージェントに正のリトライ上限が設定されていても、Runner が管理するリトライは無効になります。
- エージェントが `backoff.initial_delay=0` を設定し、`RunConfig` が `backoff.max_delay=0.2` のみを設定している場合、マージ後のバックオフでは両方の値が使用されます。
- `policy` は実行時専用です。そのため、シリアライズされた `ModelSettings` には `max_retries` と `backoff` は残りますが、コールバック自体は含まれません。

より詳しいコード例は、[`examples/basic/retry.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry.py) と[アダプターを使用したリトライのコード例](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry_litellm.py)を参照してください。

## OpenAI以外のプロバイダーのトラブルシューティング {#troubleshooting-non-openai-providers}

### トレーシングクライアントの 401 エラー {#tracing-client-error-401}

トレーシング関連のエラーが発生する場合は、トレースのアップロード先がOpenAIのサーバーであり、OpenAI API キーがないことが原因です。解決方法は 3 つあります。

1. [`set_tracing_disabled(True)`][agents.set_tracing_disabled] でトレーシングを完全に無効にします。
2. [`set_tracing_export_api_key(...)`][agents.set_tracing_export_api_key] でトレーシング用のOpenAIキーを設定します。この API キーはトレースのアップロードのみに使用され、[platform.openai.com](https://platform.openai.com/) から取得したものである必要があります。
3. OpenAI以外のトレースプロセッサーを使用します。[トレーシングのドキュメント](../tracing.md#custom-tracing-processors)を参照してください。

### Responses API のサポート {#responses-api-support}

SDK はデフォルトで Responses API を使用しますが、ほかの多くのLLMプロバイダーはまだこれをサポートしていません。そのため、404 などのエラーが発生することがあります。解決方法は 2 つあります。

1. [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api] を呼び出します。`OPENAI_API_KEY` と `OPENAI_BASE_URL` を環境変数で設定している場合に有効です。
2. [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] を使用します。[こちら](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/)にコード例があります。

### Chat Completionsの互換性オプション {#chat-completions-compatibility-options}

Chat Completionsで実行を開始する場合は、`conversation_id` と `previous_response_id` を省略し、`auto_previous_response_id=False` のままにします。そうしないと、Runner が対応する呼び出しなしにツールの実行結果を送信することがあります。実行を再開する場合、これらのデフォルトを使用すると、`RunState` に保存された設定は変更されません。

[実行間で履歴を保持する](../running_agents.md#choose-a-memory-strategy)には、セッションを使用するか、`result.to_input_list()` を次のユーザーメッセージとともに渡します。`call_model_input_filter` のデータをマスキングする場合は、Runner が過去のアイテムを含めるたびに、それらを確認してください。

OpenAI Chat Completionsアダプターは、明示的に指定された会話 ID、レスポンス ID、または従来の `prompt` 設定を無視した場合に警告を出します。また、テキストを含まないツールの実行結果を置き換えた場合も警告を出します。このような場合にエラーを送出するには、`strict_feature_validation=True` を設定します。`auto_previous_response_id=True` だけを設定した場合、新規の実行には検証対象のレスポンス ID がありません。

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

OpenAI Chat Completions API は音声を出力できますが、[`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] は現在、音声出力をAgents SDKの実行アイテムに変換しません。非ストリーミングのメッセージまたはストリーミングの差分に音声出力が含まれている場合、アダプターは部分的な実行結果や空の実行結果を返す代わりに、`AgentsException("Audio is not currently supported")` を送出します。SDK で管理する音声ワークフローには、[Realtime エージェント](../realtime/guide.md)または[音声エージェント](../voice/quickstart.md)を使用してください。

ストリーミングまたは非ストリーミングのChat Completionsレスポンスが、アシスタントのテキスト、ツール呼び出し、回答拒否のいずれも生成しないまま `finish_reason="length"` で終了すると、アダプターは [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError] を送出します。SDK はこの空の実行結果を、コンテンツポリシーによる回答拒否ではなく、トークンまたは推論の予算を使い切ったものとして扱います。そのため、モデルの回答拒否ハンドラーは実行されません。

一部のプロバイダーは、テキスト、回答拒否、ツール呼び出しを含まない `finish_reason="content_filter:<reason>"` を返します。これらのレスポンスを回答拒否として認識するには、`OpenAIChatCompletionsModel` に `recognize_extended_content_filter=True` を設定します。この設定は、メッセージを伴わない `content_filter` にも対応し、バッファリングされたストリームを含むストリーミングにも適用されます。デフォルトでは、アダプターは、空のメッセージまたは空のストリームを伴う `content_filter` が単独で返された場合にのみ、回答拒否を生成します。

SDK が関数呼び出しを出力する前にすべての引数がそろうまで待機させるには、`buffer_streamed_tool_calls=True` を設定します。SDK は、Chat Completionsのストリームが終了した時点で関数呼び出しを出力します。

```python
from agents import OpenAIProvider

provider = OpenAIProvider(
    use_responses=False,
    buffer_streamed_tool_calls=True,
)
```

[`MultiProvider`][agents.MultiProvider] の場合は、`openai_buffer_streamed_tool_calls=True` を使用します。

SDK は、各ツール呼び出しの `index` を使って、引数の断片を対応する呼び出しに結び付けます。プロバイダーがインデックスを省略すると、SDK が異なる呼び出しの引数を結合してしまうことがあります。バッファリングが有効な場合は、代わりにレスポンスを拒否することがあります。プロバイダーがストリーミングを使わずに完全な呼び出しを返す場合は、同じモデルで `await Runner.run(agent, prompt)` を使用してください。

### 後続ターンでのツール実行結果の欠落 {#missing-tool-results-on-later-turns}

Chat Completionsのリクエストに保存済みのツール実行結果が含まれていない場合は、`await session.get_items()` を使用して、`function_call` アイテムの `call_id` の値を比較します。異なるターンの別々の呼び出しが同じ ID を共有している場合、Runner が以前の実行結果を省略し、最新の呼び出しを誤ったユーザーメッセージに関連付けて送信することがあります。

プロバイダーまたはゲートウェイは、会話内の新しい呼び出しごとに一意の ID を割り当て、同じ呼び出しを再実行する際は元の ID を維持する必要があります。プロバイダーやゲートウェイを更新しても、既存のセッション履歴は変わりません。

### structured outputsのサポート {#structured-outputs-support}

一部のモデルプロバイダーは、[structured outputs](https://platform.openai.com/docs/guides/structured-outputs)をサポートしていません。そのため、次のようなエラーが発生することがあります。

```

BadRequestError: Error code: 400 - {'error': {'message': "'response_format.type' : value is not one of the allowed values ['text','json_object']", 'type': 'invalid_request_error'}}

```

これは一部のモデルプロバイダーの制約です。それらのプロバイダーは JSON 出力をサポートしていますが、出力に使用する `json_schema` を指定できません。この問題への対応を進めていますが、不正な形式の JSON によってアプリが頻繁に動作しなくなる可能性があるため、JSON Schema に基づく出力をサポートするプロバイダーの利用を推奨します。

## 複数プロバイダーのモデルの併用 {#mixing-models-across-providers}

エラーを避けるため、モデルプロバイダー間の機能の違いを把握してください。たとえば、OpenAIは structured outputs、マルチモーダル入力、ホスト型のファイル検索や Web 検索をサポートしていますが、ほかの多くのプロバイダーはこれらの機能をサポートしていません。次の制約に注意してください。

- `tools` をサポートしていないプロバイダーには送信しないでください。
- テキスト専用のモデルを呼び出す前に、マルチモーダル入力を除外してください。
- 構造化 JSON 出力をサポートしていないプロバイダーは、不正な JSON を返すことがあります。

## サードパーティーアダプター {#third-party-adapters}

サードパーティーアダプターは、SDK に組み込まれているプロバイダー連携機能では要件を満たせない場合にのみ使用してください。この SDK でOpenAIモデルのみを使用する場合は、Any-LLM や LiteLLM ではなく、組み込みの [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] の使用を推奨します。サードパーティーアダプターは、OpenAIモデルとそれ以外のモデルを組み合わせる場合や、アダプターでのみ利用できるプロバイダーやルーティングが必要な場合のためのものです。アダプターは SDK と上流のモデルプロバイダーの間に互換レイヤーを追加するため、機能のサポート状況やリクエストの扱いはプロバイダーによって異なります。現在、SDK には Any-LLM と LiteLLM がベストエフォートのベータ版アダプターとして含まれています。

### Any-LLM {#any-llm}

Any-LLM のサポートは、Any-LLM が管理するプロバイダー連携やルーティングが必要な場合に向けて、ベストエフォートのベータ版として提供されています。

上流のプロバイダーへの接続方法によっては、Any-LLM が Responses API、Chat Completions互換 API、またはプロバイダー固有の互換レイヤーを使用する場合があります。

Any-LLM アダプターには Python 3.11 以降が必要です。Python 3.10 では、pip はベース SDK をインストールしますが、`any-llm` extra の依存関係はインストールしません。

Any-LLM が必要な場合は `openai-agents[any-llm]` をインストールし、[`examples/model_providers/any_llm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_auto.py) または [`examples/model_providers/any_llm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_provider.py) を参照してください。`any-llm/...` のモデル名を [`MultiProvider`][agents.MultiProvider] とともに使用する、`AnyLLMModel` を直接インスタンス化する、または実行単位で `AnyLLMProvider` を使用することができます。使用するモデル API を明示的に固定する必要がある場合は、`AnyLLMModel` の作成時に `api="responses"` または `api="chat_completions"` を渡してください。

Any-LLM でChat Completionsを使用する場合、[`ModelSettings.extra_body`][agents.model_settings.ModelSettings.extra_body] はネストされた `extra_body` 引数のまま渡されます。Agents SDKはそのマッピングを Any-LLM の呼び出しのトップレベル引数にマージしないため、プロバイダー固有のリクエスト本文のフィールドは `extra_body` マッピング内に残してください。

Any-LLM はサードパーティーのアダプターレイヤーであるため、プロバイダーごとの依存関係や機能上の制約は、SDK ではなく上流の Any-LLM によって決まります。使用量メトリクスは上流のプロバイダーが返せば自動的に伝播されますが、Chat Completionsのストリーミングバックエンドでは、使用量を含むチャンクを出力するために `ModelSettings(include_usage=True)` が必要な場合があります。structured outputs、ツール呼び出し、使用量レポート、Responses 固有の動作に依存する場合は、実際にデプロイするプロバイダーのバックエンドで動作を検証してください。

### LiteLLM {#litellm}

LiteLLM のサポートは、LiteLLM 固有のプロバイダー連携やルーティングが必要な場合に向けて、ベストエフォートのベータ版として提供されています。

LiteLLM が必要な場合は `openai-agents[litellm]` をインストールし、[`examples/model_providers/litellm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_auto.py) または [`examples/model_providers/litellm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_provider.py) を参照してください。`litellm/...` のモデル名を使用するか、[`LitellmModel`][agents.extensions.models.litellm_model.LitellmModel] を直接インスタンス化できます。

LiteLLM アダプター経由でアクセスする一部のプロバイダーでは、デフォルトで SDK の使用量メトリクスに値が入りません。使用量レポートが必要な場合は、`ModelSettings(include_usage=True)` を渡してください。structured outputs、ツール呼び出し、アダプター固有のルーティング動作に依存する場合は、実際にデプロイするプロバイダーのバックエンドで動作を検証してください。

LiteLLM がレスポンスオブジェクトに対して Pydantic のシリアライザー警告を出す場合は、LiteLLM アダプターをインポートする前に、SDK の互換性パッチを明示的に有効にできます。

```bash
export OPENAI_AGENTS_ENABLE_LITELLM_SERIALIZER_PATCH=true
```

このパッチはデフォルトで無効で、値が `1` または `true` の場合にのみ有効になります。LiteLLM の非公開のログヘルパーをラップして、レスポンスのシリアライズに関する特定の警告を抑制します。汎用のシリアライズ設定ではなく、特定の問題に対する回避策として扱ってください。LiteLLM の非公開 API に依存しているため、LiteLLM をアップグレードした際は改めて動作を検証し、上流で警告が発生しなくなったら環境変数を削除してください。