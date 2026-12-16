---
search:
  exclude: true
---
# モデル

Agents SDK は、OpenAI モデルを使用するための 2 種類のモデル実装を標準でサポートしています。

- **推奨**: [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] は、新しい [Responses API](https://platform.openai.com/docs/api-reference/responses) を使用して OpenAI API を呼び出します。
- [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] は、[Chat Completions API](https://platform.openai.com/docs/api-reference/chat) を使用して OpenAI API を呼び出します。

## Decisions API {#decisions-api}

エージェントの実行に分類処理を組み込むには、[OpenAI Decisions API](https://developers.openai.com/api/docs/guides/decisions) を使用します。`AsyncOpenAI.decisions.create()` を直接呼び出し、その回答を既存の Agents SDK のガードレール、承認コールバック、またはモデル選択ステップで使用します。Decisions は Agents SDK の `Model` インターフェースを実装していません。

ネイティブの Decisions クライアントを使用するには、`openai>=3.26.0,<4` をインストールします。Agents SDK が要求する依存関係の最小バージョンを満たしているだけでは、Decisions リソースを使用できるとは限りません。カスタムの認証情報やベース URL も含め、ネイティブクライアントは明示的に構成してください。`set_default_openai_client()` などの Agents SDK のデフォルト設定は、別途作成した `AsyncOpenAI` インスタンスには適用されません。

[実行可能な Decisions のコード例](https://github.com/openai/openai-agents-python/tree/main/examples/decisions) では、次の 3 つのワークフローを紹介しています。

| ワークフロー | 既存の SDK API | アプリケーションの責務 |
| --- | --- | --- |
| 最初のリクエストを確認 | `@input_guardrail(run_in_parallel=False)` | 判定条件としきい値を選び、エージェントの開始前に拒否を処理します。 |
| 関数ツールの内容をレビュー | `@tool_input_guardrail` または呼び出し可能な `needs_approval` | コンテンツポリシーを定義し、呼び出しを拒否するか、人による承認を求めるかを決めます。 |
| 実行前にモデルを選択 | `agent.clone(model=...)` | 選択式の回答を許可されたモデルに対応付け、拒否時のフォールバックを決めます。 |

### 質問名による回答の取得 {#read-answers-by-name}

Decisions のリクエストには、真偽判定、選択式、スコア式の質問を含めることができます。ネイティブレスポンスには `answers` リストが含まれます。質問名をキーとして各回答を取得し、各回答の `type` を確認してから、型に固有のフィールドを読み取ります。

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

上のしきい値は例です。アプリケーションのラベル付きデータを使ってしきい値を選んでください。拒否は質問単位で適用されるため、同じレスポンス内の別の質問には回答が返ることがあります。拒否、回答の欠落、API エラーをどう扱うかは、ワークフローごとに決めてください。コード例では、分類器を利用できない場合に肯定とみなすのではなく、API エラーを伝播させます。

### 統合の範囲 {#define-the-integration-boundary}

入力ガードレールのコード例は、単一のテキストリクエストを受け取り、チェックが完了するまでエージェントを実行しません。ツールのコード例は、告知内容を引数から評価し、公開はシミュレートするだけです。この分類器は編集レビューのポリシーを適用するもので、ユーザーに権限があるかどうかは判定しません。権限は、信頼できるアプリケーションコードで別途チェックしてください。

呼び出し可能な `needs_approval` を使用する場合、デコレーターで定義した関数ツールでは、引数の検証に型変換、デフォルト値の適用、またはアプリケーション独自の検証が必要なときに、手動承認が必要です。その場合、SDK は条件付き承認コールバックを呼び出しません。明示的に承認された後、SDK はそのコールバックを再評価せずに呼び出しを再開します。ツール入力ガードレールは別のチェックであり、ツールの呼び出し直前に再度実行されることがあります。[Human-in-the-loop](../human_in_the_loop.md) と [ツールガードレール](../guardrails.md#tool-guardrails) を参照してください。

実行前のルーティングで選択されるのは、最初に実行されるエージェントのモデルです。ハンドオフ先のモデルが自動的に選択されたり、再開した実行が再ルーティングされたりすることはありません。分類の判断材料はアプリケーションから渡してください。これらのテキスト専用の実装例は、サーバーに保持された履歴を取得したり、任意の会話アイテムや添付ファイルを Decisions の入力に変換したりしません。

Decisions の直接呼び出しは、Runner のモデルアダプターを経由しません。使用量はネイティブレスポンスで確認できますが、`RunResult.context_wrapper.usage` や Agents SDK の生成スパンには自動で含まれません。コード例と同様に、`async with AsyncOpenAI() as client` でネイティブクライアントのライフサイクルを管理してください。

## モデル構成の選択 {#choosing-a-model-setup}

まずは、利用環境に合った最もシンプルな方法を選んでください。

| 目的 | 推奨される方法 | 詳細 |
| --- | --- | --- |
| OpenAI モデルのみを使用する | デフォルトの OpenAI プロバイダーで Responses モデルを使用します | [OpenAI モデル](#openai-models) |
| OpenAI Responses API を WebSocket トランスポートで使用する | Responses モデルを引き続き使用し、WebSocket トランスポートを有効にします | [Responses WebSocket トランスポート](#responses-websocket-transport) |
| OpenAI がホストするサブエージェントを使用する | 実験的なホスト型マルチエージェントモデルを使用します | [ホスト型マルチエージェント](#hosted-multi-agent-experimental) |
| OpenAI 以外のプロバイダーを 1 つ使用する | まずは SDK 組み込みのプロバイダー統合機能を使用します | [OpenAI 以外のモデル](#non-openai-models) |
| エージェントごとに異なるモデルやプロバイダーを使用する | 実行単位またはエージェント単位でプロバイダーを選び、機能の違いを確認します | [1 つのワークフローでの複数モデルの併用](#mixing-models-in-one-workflow) と [異なるプロバイダーのモデルの併用](#mixing-models-across-providers) |
| OpenAI Responses の高度なリクエスト設定を調整する | OpenAI Responses モデルで `ModelSettings` を使用します | [OpenAI Responses の高度な設定](#advanced-openai-responses-settings) |
| OpenAI 以外のプロバイダーへのルーティングや、複数プロバイダーへのルーティングにサードパーティー製アダプターを使用する | サポートされているベータ版アダプターを比較し、本番で使用するプロバイダーとの組み合わせを検証します | [サードパーティー製アダプター](#third-party-adapters) |

## OpenAI モデル {#openai-models}

OpenAI のみを使用するほとんどのアプリでは、デフォルトの OpenAI プロバイダーにモデル名を文字列で指定し、Responses モデルを使用する方法を推奨します。

[`Agent`][agents.agent.Agent] にモデルを指定しない場合、Agents SDK は、コストを抑えながら大量の処理を行うエージェントワークフロー向けに、デフォルトで [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) を `reasoning.effort="none"` および `verbosity="low"` とともに使用します。最先端の性能が必要なアプリケーションでは、`model="gpt-6.2-sol"` を明示的に設定し、ワークロードに適した `model_settings` を選択できます。

保存済みの OpenAI プロンプトでモデルを選択したり、モデル設定を構成したりしていた場合は、`Agent.model` と `Agent.model_settings` を明示的に設定してください。エージェントへの指示と実行時の入力は、アプリケーションコードで組み立てます。[保存済みプロンプトからの移行](../agents.md#prompt-templates) を参照してください。

`gpt-6.2-sol` などの別のモデルに切り替える場合、エージェントの構成方法は 2 つあります。

### デフォルトモデル {#default-model}

まず、カスタムモデルを指定していないすべてのエージェントで特定のモデルを一貫して使用するには、エージェントを実行する前に環境変数 `OPENAI_DEFAULT_MODEL` を設定します。

```bash
export OPENAI_DEFAULT_MODEL=gpt-6.2-sol
python3 my_awesome_agent.py
```

もう 1 つの方法は、`RunConfig` で実行単位のデフォルトモデルを設定することです。エージェントにモデルを指定しなければ、その実行のモデルが使われます。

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

`gpt-5.6-sol` など、GPT-5 モデルをこの方法で使用すると、SDK はデフォルトの `ModelSettings` を適用します。ほとんどのユースケースに適した設定が選ばれます。デフォルトモデルの推論の労力を調整するには、独自の `ModelSettings` を渡します。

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

GPT-5.6 では、既存の `reasoning` 設定を通じて、推論モード、会話のターンをまたいだ推論コンテキストの引き継ぎ、および `"max"` の労力レベルも使用できます。これらの制御は Responses API を使用する場合に利用できます。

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

`reasoning.mode` と `reasoning.context` は Responses 専用の設定です。Chat Completions では `reasoning.effort` のみを使用し、サポートされる労力レベルはモデルと API によって異なります。GPT-5.6 で `"max"` の労力レベルを使うには、Responses API を使用してください。Chat Completions アダプターはモードとコンテキストを無視し、警告を出します。この警告をエラーにするには、OpenAI プロバイダーで `strict_feature_validation=True` を設定してください。

`context="all_turns"` を使用する場合は、`previous_response_id` やサーバー側の Responses API の会話を使用するか、次のリクエストに過去の推論アイテムを含めて、会話を維持してください。ステートレスな `store=False` 呼び出しでは、レスポンスに `reasoning.encrypted_content` を含めるようリクエストし、返された推論アイテムを次のリクエストの入力に含めます。

#### ComputerTool のモデル選択 {#computertool-model-selection}

エージェントに [`ComputerTool`][agents.tool.ComputerTool] が含まれている場合、実際の Responses リクエストで使用されるモデルに応じて、SDK が送信するコンピュータ操作ツールのペイロードが決まります。エージェントで `model` を設定していない場合は、SDK の通常のモデル選択の優先順位が適用されます。現在 SDK に組み込まれているデフォルトモデル [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) は、一般提供（GA）されている組み込みの `computer` ツールをサポートします。`OPENAI_DEFAULT_MODEL` または `RunConfig.model` でデフォルトを上書きする場合は、コンピュータ操作をサポートするモデルを選択してください。コンピュータ操作のワークロードに合わせて性能やコスト特性の異なるモデルを選ぶには、エージェントで `model` を設定します。たとえば、`model="gpt-6.2-sol"` は GPT-6.2 Sol を選択します。`computer-use-preview` を明示的に指定したリクエストでは、従来の `computer_use_preview` ペイロードが引き続き使われます。

[`ComputerTool`][agents.tool.ComputerTool] が登録されている場合、`tool_choice="computer"`、`"computer_use"`、`"computer_use_preview"` は、リクエストで実際に使用されるモデルに対応する組み込みセレクターに正規化されます。`ComputerTool` が登録されていなければ、それらの文字列は引き続き通常の関数名として扱われます。

コンピュータ操作ツールのペイロードとプロバイダーファクトリーの詳細は、[ツール](../tools.md#computertool-and-the-responses-computer-tool) を参照してください。

#### GPT-5 以外のモデル {#non-gpt-5-models}

GPT-6.2 Sol では、SDK はデフォルトで出力テキストの詳細度を低く設定し、推論の労力は API の選択に任せます。労力を明示的に設定するには、`ModelSettings(reasoning=Reasoning(effort="low"))` を渡します。GPT-5 以降の推論モデルファミリーに属さないモデルには、SDK は汎用の `ModelSettings` を使用します。

### Responses 専用のツール機能 {#responses-only-tool-features}

次のツール機能は、OpenAI Responses モデルでのみサポートされます。

- [`ToolSearchTool`][agents.tool.ToolSearchTool]
- [`tool_namespace()`][agents.tool.tool_namespace]
- `@function_tool(defer_loading=True)` と、遅延ロードに対応するその他の Responses ツール機能
- [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool]、`allowed_callers`、`tool_choice="programmatic_tool_calling"`

これらの機能は、Chat Completions モデルや Responses 以外のバックエンドでは使用できません。遅延ロード対応のツールを使用する場合は、エージェントに `ToolSearchTool()` を追加してください。名前空間名だけを指定したり、遅延ロード専用の関数名を強制指定したりする代わりに、モデルがツール選択の `auto` または `required` を使ってツールをロードできるようにします。設定方法と現在の制約については、[ホスト型ツール検索](../tools.md#hosted-tool-search) と [プログラムによるツール呼び出し](../tools.md#programmatic-tool-calling) を参照してください。

### Responses WebSocket トランスポート {#responses-websocket-transport}

OpenAI Responses API のリクエストは、デフォルトで HTTP トランスポートを使用します。OpenAI Responses を使うプロバイダー構成では、WebSocket トランスポートを有効にできます。

#### 基本設定 {#basic-setup}

```python
from agents import set_default_openai_responses_transport

set_default_openai_responses_transport("websocket")
```

この設定は、デフォルトの OpenAI プロバイダーがモデル名を解決して作成する OpenAI Responses モデルに適用されます。`"gpt-6.2-sol"` などの文字列によるモデル名の指定も対象です。

トランスポートは、SDK がモデル名をモデルインスタンスに解決するときに選択されます。具体的な [`Model`][agents.models.interface.Model] オブジェクトを渡した場合、そのトランスポートはすでに決まっています。[`OpenAIResponsesWSModel`][agents.models.openai_responses.OpenAIResponsesWSModel] は WebSocket、[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] は HTTP を使用し、[`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] は引き続き Chat Completions を使用します。`RunConfig(model_provider=...)` を渡した場合は、グローバルなデフォルトではなく、そのプロバイダーがトランスポートを選択します。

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

SDK の OpenAI 統合を経由してルーティングするプロバイダーでは、オプションでエージェント登録情報も設定できます。これは、ハーネス ID など、プロバイダー単位の登録メタデータを OpenAI の利用環境で必要とする場合の高度なオプションです。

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

モデル名のプレフィックスに基づくルーティングが必要な場合（たとえば、1 回の実行で `openai/...` と `any-llm/...` のモデル名を併用する場合）は、[`MultiProvider`][agents.MultiProvider] を使用し、そちらで `openai_use_responses_websocket=True` を設定します。

`MultiProvider` は、従来の 2 つのデフォルト動作を維持します。

- `openai/...` は OpenAI プロバイダーのエイリアスとして扱われるため、`openai/gpt-6.2-sol` はモデル `gpt-6.2-sol` としてルーティングされます。
- 不明なプレフィックスはそのまま渡されず、`UserError` が発生します。

名前空間付きのモデル ID をそのまま受け取る OpenAI 互換エンドポイントに OpenAI プロバイダーを接続する場合は、パススルーを明示的に有効にしてください。WebSocket を有効にした構成では、`MultiProvider` 側でも `openai_use_responses_websocket=True` を引き続き設定してください。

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

バックエンドが文字列 `openai/...` をそのまま要求する場合は、`openai_prefix_mode="model_id"` を使用します。`openrouter/openai/gpt-6.2-sol` など、ほかの名前空間付きモデル ID を要求する場合は、`unknown_prefix_mode="model_id"` を使用します。これらのオプションは、WebSocket トランスポートを使用しない場合も `MultiProvider` で機能します。この例では、本節で説明しているトランスポート構成に合わせて、WebSocket を有効にしたままにしています。同じオプションは [`responses_websocket_session()`][agents.responses_websocket_session] でも使用できます。

`MultiProvider` 経由のルーティングでも同じプロバイダー単位の登録メタデータが必要な場合は、`openai_agent_registration=OpenAIAgentRegistrationConfig(...)` を渡してください。基盤となる OpenAI プロバイダーに転送されます。

カスタムの OpenAI 互換エンドポイントやプロキシを使用する場合、WebSocket トランスポートには互換性のある WebSocket の `/responses` エンドポイントも必要です。そのような構成では、`websocket_base_url` を明示的に設定する必要がある場合があります。

#### 注意事項 {#notes}

- これは WebSocket トランスポートを使った Responses API であり、[Realtime API](../realtime/guide.md) ではありません。Chat Completions には適用されません。OpenAI 以外のプロバイダーで使用できるのは、Responses の WebSocket 用 `/responses` エンドポイントをサポートしている場合のみです。
- 利用環境に `websockets` パッケージがない場合は、インストールしてください。
- WebSocket トランスポートを有効にすると、[`Runner.run_streamed()`][agents.run.Runner.run_streamed] をそのまま使用できます。複数ターンにわたるワークフローで、ターン間やネストされたエージェントのツール呼び出しで同じ WebSocket 接続を再利用するには、ヘルパー [`responses_websocket_session()`][agents.responses_websocket_session] を推奨します。[エージェントの実行](../running_agents.md) ガイドと [`examples/basic/stream_ws.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/stream_ws.py) を参照してください。
- 推論に時間がかかるターンやレイテンシーが急増するネットワークでは、`responses_websocket_options` で WebSocket のキープアライブ動作を調整できます。pong フレームの遅延を許容するには `ping_timeout` を増やします。ping を有効にしたままハートビートのタイムアウトを無効にするには、`ping_timeout=None` を設定します。WebSocket による低レイテンシーよりも信頼性を優先する場合は、HTTP/SSE トランスポートを使用してください。
- SDK はデフォルトで受信メッセージのサイズ制限を無効にします（`max_size=None`）。プロキシの背後で長時間稼働するエージェントプロセスや、メモリに制約のあるコンテナでは、`responses_websocket_options={"max_size": 8 * 1024 * 1024}` を設定してメッセージごとのメモリ使用量に上限を設けてください。
- [Responses API の WebSocket サービス](https://developers.openai.com/api/docs/guides/websocket-mode) は、接続ごとに一度に 1 つのレスポンスを処理し、各接続を 60 分に制限します。制限に達したら新しい接続を開いてください。実行を並列化する必要がある場合は、複数の接続を使用します。
- サービスは、接続ローカルのメモリに最新のレスポンスだけを保持します。`4xx` または `5xx` のターンが失敗すると、`previous_response_id` が参照するレスポンスはそのメモリから削除されます。再接続後、保存済みのレスポンスが利用可能であれば、そこから続行できます。ただし、`store=False` や ZDR のフローには、永続化されたフォールバックがありません。`previous_response_id=None` で新しいチェーンを開始して入力コンテキスト全体を送信するか、ローカルで管理しているセッション状態からコンテキストを再構築してください。

### ホスト型マルチエージェント（実験的機能） {#hosted-multi-agent-experimental}

OpenAI Responses API のホスト型マルチエージェントのベータ版では、GPT-5.6 のルートモデルがサーバーでホストされるサブエージェントを作成し、連携させることができます。Agents SDK では通常の `Runner` を引き続き使用できます。ホスト型のオーケストレーションはサービス側で行われ、開発者が定義した関数ツールはアプリケーション側で実行されます。

この統合は実験的な機能です。ローカル関数の出力を、アクティブなホスト型エージェントに `response.inject` で返せるように、Responses WebSocket トランスポートを使用します。`client.beta.responses.connect` を公開している、バージョン 2.45.0 以降の `openai[realtime]` ビルドが必要です。インターフェースとベータ版のアイテムスキーマは、一般提供までに変更される可能性があります。

#### モデルの設定 {#configure-the-model}

実験的機能のモジュールからモデルをインポートし、SDK の `Agent` に設定します。

```python
from agents import Agent
from agents.extensions.experimental.hosted_multi_agent import OpenAIHostedMultiAgentModel

agent = Agent(
    name="Research coordinator",
    instructions="Delegate independent research tasks, then synthesize the findings.",
    model=OpenAIHostedMultiAgentModel(model="gpt-6.2-sol", config={"max_concurrent_subagents": 3}),
)
```

`OpenAIHostedMultiAgentModel` を作成すると、`multi_agent.enabled` が有効になり、WebSocket ヘッダー `OpenAI-Beta: responses_multi_agent=v1` が送信されます。`openai_client` を渡さない限り、モデルはデフォルトの OpenAI クライアントを使用します。`max_concurrent_subagents` を省略した場合は、サービスのデフォルトが使用されます。

#### ローカルの関数ツール {#local-function-tools}

すべてのホスト型エージェントが、リクエストに設定されたモデルとツールを共有します。どのホスト型エージェントが関数を呼び出すかは、Responses API が決定します。SDK の通常の Runner が関数をローカルで実行し、同じ呼び出し ID の `function_call_output` をアクティブな WebSocket レスポンスに挿入します。これにより、サービスは呼び出し元のホスト型エージェントの処理を再開できます。関数の実行には、引き続き Runner の通常のガードレール、フック、失敗時の変換処理が適用されます。SDK のツール承認による中断はサポートされません。`needs_approval` の設定が `False` ではない関数ツールは、リクエストの送信前に拒否されます。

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

ホスト型エージェントの名前は観測用のメタデータであり、ローカルでのルーティングには使用しません。出力のルーティングには、SDK が提供する呼び出し ID を使用してください。副作用のあるツールでは、その呼び出し ID を冪等性キーとして使用し、必要な認可はツールの実行前または実行中にアプリケーションコードで適用してください。このモデルで `needs_approval` を使用しないでください。ツールの引数と出力は、Responses API の境界を越えてやりとりされます。

#### 出力とストリーミングの動作 {#output-and-streaming-behavior}

`/root` に帰属し、フェーズが `final_answer` であるメッセージだけが、通常の最終メッセージになります。実験的なアダプターは、サブエージェントのメッセージとホスト型オーケストレーションの記録を高レベルの `RunResult` から除外します。SDK がそれらの記録をローカル関数として実行することはありません。

raw ストリーミングでは、ホスト型の出力アイテムや `response.inject.created` の確認応答を含む、ベータ版の Responses イベントが引き続き公開されます。アダプターは、関数呼び出しの準備ができると、プロバイダーの 1 つのアクティブなレスポンスを SDK から見える論理的なモデルターンに区切り、Runner が出力を生成した後で、同じプロバイダーレスポンスを再開します。アイテムやツール呼び出しがどのホスト型エージェントに帰属するかを確認するには、raw のホスト型アイテムまたは `ToolContext` に対して `get_hosted_agent_metadata()` を使用します。

#### SDK のオーケストレーションとの関係 {#relationship-to-sdk-orchestration}

ホスト型マルチエージェントは、SDK のハンドオフや Agents-as-tools とは別の仕組みです。

- ホスト型マルチエージェントは、OpenAI のサービス上にサブエージェントを作成します。アプリケーションがサブエージェントの作成やスケジューリングを行うことはありません。
- SDK のハンドオフは、ローカルの SDK でアクティブな `Agent` を切り替えます。この実験的なモデルでは、すべてのホスト型エージェントに同じハンドオフツールが渡されて処理の担当が競合するため、ハンドオフは拒否されます。
- Agents-as-tools は引き続き使用できますが、使用するとクライアント側とサーバー側のオーケストレーションが入れ子になります。追加のレイテンシーやコスト、公開されるツールの範囲を慎重に評価してください。

#### 現在の制限事項 {#current-limitations}

実験的なモデルでは、`reasoning.summary`、`max_tool_calls`、および呼び出し元が指定した `multi_agent` または `betas` による上書きは受け付けません。Responses の `/compact` エンドポイントはベータ版ではサポートされません。ただし、サービスが各ホスト型エージェントのコンテキストを個別に自動圧縮するため、`context_management.compact_threshold` は明示的に使用できます。

1 つの `OpenAIHostedMultiAgentModel` インスタンスが保持できるアクティブなホスト型レスポンスは、一度に 1 つまでです。ローカル関数の出力を待っている間に実行を中止した場合は、`await model.close()` を呼び出して WebSocket を解放してください。進行中のホスト型レスポンスを別のプロセスやイベントループで復元することは、現在サポートされていません。

基盤となる Responses API のベータ版の動作については、[OpenAI マルチエージェントガイド](https://developers.openai.com/api/docs/guides/tools-multi-agent) を参照してください。非ストリーミングとストリーミングでの SDK の使用方法については、[`examples/agent_patterns/hosted_multi_agent_beta.py`](https://github.com/openai/openai-agents-python/tree/main/examples/agent_patterns/hosted_multi_agent_beta.py) を参照してください。

## OpenAI 以外のモデル {#non-openai-models}

OpenAI 以外のプロバイダーを使用する場合は、まず SDK 組み込みのプロバイダー統合機能を使用してください。多くの構成では、サードパーティー製アダプターを追加しなくても十分です。各パターンのコード例は、[examples/model_providers](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/) にあります。

### OpenAI 以外のプロバイダーの統合方法 {#ways-to-integrate-non-openai-providers}

| 方法 | 適したケース | 適用範囲 |
| --- | --- | --- |
| [`set_default_openai_client`][agents.set_default_openai_client] | ほとんど、またはすべてのエージェントで、1 つの OpenAI 互換エンドポイントをデフォルトとして使用する場合 | グローバルなデフォルト |
| [`ModelProvider`][agents.models.interface.ModelProvider] | 1 回の実行に 1 つのカスタムプロバイダーを適用する場合 | 実行単位 |
| [`Agent.model`][agents.agent.Agent.model] | エージェントごとに異なるプロバイダーや具体的なモデルオブジェクトが必要な場合 | エージェント単位 |
| サードパーティー製アダプター | 組み込みの方法では対応できないプロバイダーのサポートやルーティングが必要な場合 | [サードパーティー製アダプター](#third-party-adapters) を参照 |

ほかの LLM プロバイダーとの統合には、次の組み込みの方法を使用できます。

1. [`set_default_openai_client`][agents.set_default_openai_client] は、`AsyncOpenAI` のインスタンスをグローバルな LLM クライアントとして使用する場合に便利です。LLM プロバイダーに OpenAI 互換の API エンドポイントがあり、`base_url` と `api_key` を設定できる場合に使用します。構成可能なコード例は [examples/model_providers/custom_example_global.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_global.py) を参照してください。
2. [`ModelProvider`][agents.models.interface.ModelProvider] は `Runner.run` レベルの設定です。「この実行のすべてのエージェントにカスタムモデルプロバイダーを使用する」と指定できます。構成可能なコード例は [examples/model_providers/custom_example_provider.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_provider.py) を参照してください。
3. [`Agent.model`][agents.agent.Agent.model] では、特定の Agent インスタンスにモデルを指定できます。これにより、エージェントごとに異なるプロバイダーを組み合わせて使用できます。構成可能なコード例は [examples/model_providers/custom_example_agent.py](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/custom_example_agent.py) を参照してください。

`platform.openai.com` の API キーがない場合は、`set_tracing_disabled()` でトレーシングを無効にするか、[別のトレーシングプロセッサー](../tracing.md) を設定することを推奨します。

``` python
from agents import Agent, AsyncOpenAI, OpenAIChatCompletionsModel, set_tracing_disabled

set_tracing_disabled(disabled=True)

client = AsyncOpenAI(api_key="Api_Key", base_url="Base URL of Provider")
model = OpenAIChatCompletionsModel(model="Model_Name", openai_client=client)

agent = Agent(name="Helping Agent", instructions="You are a Helping Agent", model=model)
```

!!! note

    多くの LLM プロバイダーはまだ Responses API をサポートしていないため、これらのコード例では Chat Completions API とそのモデルを使用しています。使用する LLM プロバイダーが Responses API をサポートしている場合は、Responses の使用を推奨します。

## 1 つのワークフローでの複数モデルの併用 {#mixing-models-in-one-workflow}

1 つのワークフロー内で、エージェントごとに異なるモデルを使用することがあります。たとえば、初期振り分けには小規模で高速なモデルを使い、複雑なタスクには大規模で高性能なモデルを使うことができます。[`Agent`][agents.Agent] を構成する際は、次のいずれかの方法で特定のモデルを選択できます。

1. モデル名を渡します。
2. 任意のモデル名と、その名前を Model インスタンスに対応付けられる [`ModelProvider`][agents.models.interface.ModelProvider] を渡します。
3. [`Model`][agents.models.interface.Model] の実装を直接渡します。

!!! note

    SDK は [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] と [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] の両方のモデル形式をサポートしますが、対応する機能やツールが異なるため、1 つのワークフローではモデル形式を統一することを推奨します。異なるモデル形式を併用する必要がある場合は、使用するすべての機能が両方で利用できることを確認してください。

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

1. OpenAI のモデル名を直接指定します。
2. [`Model`][agents.models.interface.Model] の実装を渡します。

エージェントで使用するモデルをさらに調整するには、temperature などのオプションのモデル設定パラメーターを指定できる [`ModelSettings`][agents.model_settings.ModelSettings] を渡します。

`gpt-6-luna` で temperature をカスタマイズするには、推論の労力を `"none"` に設定します。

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

OpenAI Responses モデルでより細かな制御が必要な場合は、まず `ModelSettings` を使用してください。

### よく使う高度な `ModelSettings` オプション {#common-advanced-modelsettings-options}

Responses API を使用する場合、一部のリクエストフィールドには対応するフィールドが `ModelSettings` に用意されているため、`extra_args` を使用する必要はありません。

- `parallel_tool_calls`: 同じターンで複数のツールを呼び出すことを許可または禁止します。
- `truncation`: `"auto"` を設定すると、コンテキストが上限を超える場合に、Responses API はエラーを返す代わりに古い会話アイテムから削除します。
- `store`: 生成されたレスポンスを後で取得できるようサーバー側に保存するかどうかを制御します。レスポンス ID に依存する後続のワークフローや、`store=False` のときにローカルの入力へのフォールバックが必要になるセッション圧縮フローに関係します。
- `context_management`: `compact_threshold` を使用した Responses の圧縮など、サーバー側でのコンテキスト処理を設定します。
- `prompt_cache_retention`: 以前のモデルファミリーで保持期間の延長を設定します。設定例は `"24h"` です。
- `prompt_cache_options`: 暗黙的または明示的なプロンプトキャッシュを選択します。明示的なキャッシュをサポートする GPT-5.6 以降のモデルでは、キャッシュの TTL を `"30m"` に設定できます。
- `response_include`: `web_search_call.action.sources`、`file_search_call.results`、`reasoning.encrypted_content` など、より詳細なレスポンスペイロードをリクエストします。
- `top_logprobs`: 上位トークンの対数確率を取得するには、推論の無効化をサポートするモデルを選択し、`reasoning={"effort": "none"}` を設定します。SDK は `message.output_text.logprobs` も自動的に追加します。
- `retry`: モデル呼び出しに Runner 管理のリトライ設定を適用します。[Runner 管理のリトライ](#runner-managed-retries) を参照してください。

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

明示的なプロンプトキャッシュを使用する場合は、再利用可能なプレフィックスの末尾にあるコンテンツパートにブレークポイントを追加してください。同じ `ModelSettings.prompt_cache_options` フィールドが Responses と Chat Completions の両方のリクエストにそのまま渡され、Chat Completions のコンバーターはテキスト、画像、音声、ファイルの各コンテンツパートのブレークポイントを保持します。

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
`ModelSettings` フィールドを直接指定する場合、`extra_args` 内に同じキーを指定しないでください。

`store=False` を設定すると、Responses API はそのレスポンスをサーバー側に保存しないため、後で取得できません。これはステートレスなフローやゼロデータ保持を前提とするフローに便利ですが、通常ならレスポンス ID を再利用する機能が、ローカルで管理する状態に依存することにもなります。たとえば、[`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] は、最後のレスポンスが保存されていない場合、デフォルトの `"auto"` による圧縮を入力ベースの圧縮に切り替えます。[セッションガイド](../sessions/index.md#openai-responses-compaction-sessions) を参照してください。

サーバー側の圧縮は、[`OpenAIResponsesCompactionSession`][agents.memory.openai_responses_compaction_session.OpenAIResponsesCompactionSession] とは異なります。`context_management=[{"type": "compaction", "compact_threshold": ...}]` は Responses API の各リクエストとともに送信され、組み立てられたコンテキストがしきい値を超えると、API はレスポンスの一部として圧縮アイテムを返すことができます。`OpenAIResponsesCompactionSession` はターン間で独立した `responses.compact` エンドポイントを呼び出し、ローカルのセッション履歴を書き換えます。

### `extra_args` の渡し方 {#passing-extra_args}

プロバイダー固有のリクエストフィールドや、SDK にトップレベルのフィールドとしてまだ用意されていない新しいリクエストフィールドが必要な場合は、`extra_args` を使用します。

OpenAI モデルを使用する場合、`extra_args` を使って Responses API と Chat Completions API の両方にオプションのパラメーターを渡すことができます。たとえば、`user` や `service_tier` を渡せます。対応モデルで [Fast モード](https://developers.openai.com/api/docs/guides/fast-mode) を使用するには `extra_args={"service_tier": "fast"}` を設定してください。`"priority"` も引き続き同じように機能します。同じリクエストフィールドを `ModelSettings` の直接対応するフィールドから重複して設定しないでください。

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

[バックグラウンドモード](https://developers.openai.com/api/docs/guides/background) では、Responses API を直接使用してください。`OpenAIResponsesModel` は `extra_args={"background": True}` を転送しますが、`Runner.run()` は完了を確認するためのポーリングを行いません。API が `queued` または `in_progress` を返した場合、リクエストがまだ処理中でも、実行が空の `final_output` を返すことがあります。

すでにバックグラウンドのレスポンス処理を開始していて、実行から [`result.last_response_id`][agents.result.RunResultBase.last_response_id] が返った場合は、別のリクエストを送る前にレスポンスのステータスを確認してください。同じ `AsyncOpenAI` クライアントで `await client.responses.retrieve(result.last_response_id)` を呼び出します。レスポンスを取得しても、エージェントの実行は再開されません。

## モデル呼び出しのタイムアウト {#model-call-timeouts}

各モデル呼び出しの試行に時間制限を設けるには、[`ModelSettings.timeout`][agents.model_settings.ModelSettings.timeout] に正の秒数を設定します。タイムアウトはストリーミングと非ストリーミングの両方の呼び出しに適用され、トランスポートでの待機も含め、1 回の試行全体が対象です。エージェントの実行全体、関数ツールの実行、リトライのバックオフには適用されません。

```python
from agents import Agent, ModelSettings

agent = Agent(
    name="Assistant",
    model_settings=ModelSettings(timeout=30.0),
)
```

試行時間が制限を超えると、SDK はその試行をキャンセルし、クリーンアップの完了を待ってから [`ModelTimeoutError`][agents.exceptions.ModelTimeoutError] を送出します。Runner 管理のリトライが有効な場合、SDK は `context.normalized.is_timeout` を `True` に設定して、タイムアウトによる失敗をリトライポリシーに渡します。たとえば、`retry_policies.network_error()` はその分類に一致します。許可されたリトライごとに、試行単位のタイムアウトが改めて適用されます。SDK は引き続き、リトライ前に通常の [再実行の安全性ルール](#safety-boundaries) を適用します。

## Runner 管理のリトライ {#runner-managed-retries}

失敗したモデル呼び出しを Runner がリトライできるようにするには、`ModelSettings(retry=...)` にポリシーを設定します。このポリシーは実行時にのみ適用されます。[安全にリトライできる](#safety-boundaries) 場合に、Runner は過去のターンのツールを再実行することなく、その呼び出しをやり直せます。

[OpenAI Python クライアント](https://github.com/openai/openai-python#retries) も、レート制限エラー（429）など、一部の HTTP リクエストをデフォルトでリトライします。ステートレスなモデル呼び出しの初回試行では、Runner がエラーを受け取る前にクライアントがリトライすることがあります。これらのリクエストは `ModelRetrySettings.max_retries` にはカウントされません。

これらのエラーのリトライを Runner だけで制御するには、モデルに渡す `AsyncOpenAI` または `AsyncAzureOpenAI` クライアントで `max_retries=0` を設定します。以下のコード例では、`retry_policies.retry_after()` を使用して、サーバーが指定した待機時間に従い、待機時間の指定がないレスポンスにはバックオフを適用します。

Responses WebSocket トランスポートでは、`retry_policies.provider_suggested()` はレスポンス開始前の過負荷フレームと、コードのない `server_error` フレームをリトライ推奨のシグナルとして認識します。これだけではリトライは有効になりません。引き続き `ModelRetrySettings` が必要で、通常の再実行の安全性チェックも適用されます。レスポンスイベントを 1 つでも受信済みの場合、SDK はリクエストを再実行しません。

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

| フィールド | 型 | 説明 |
| --- | --- | --- |
| `max_retries` | `int | None` | 初回リクエストの後に許可されるリトライの回数です。 |
| `backoff` | `ModelRetryBackoffSettings | dict | None` | ポリシーが明示的な待機時間を返さずにリトライする場合の、デフォルトの待機時間の決定方法です。`backoff.max_delay` は、計算されたバックオフの待機時間にのみ上限を適用します。ポリシーが明示的に返す待機時間や retry-after のヒントには上限を適用しません。 |
| `policy` | `RetryPolicy | None` | リトライするかどうかを決めるコールバックです。このフィールドは実行時専用であり、シリアライズされません。 |

</div>

リトライポリシーは、次の情報を持つ [`RetryPolicyContext`][agents.retry.RetryPolicyContext] を受け取ります。

- 試行に応じた判断に使える `attempt` と `max_retries`。
- ストリーミング時と非ストリーミング時で動作を分けるための `stream`。
- 加工前の情報を調べるための `error`。
- `status_code`、`retry_after`、`error_code`、`is_network_error`、`is_timeout`、`is_abort` などの `normalized` の情報。
- 基盤となるモデルアダプターがリトライに関する情報を提供できる場合の `provider_advice`。
- ポリシーの実行前に確定した再実行の安全性に関する情報である `response_started`、`replay_safety`、`stateful_request`。`replay_safety` は `"safe"`、`"unsafe"`、`"unknown"` のいずれかです。リクエストが `previous_response_id` または `conversation_id` を使用する場合、`stateful_request` は true になります。

ポリシーは、次のいずれかを返せます。

- リトライするかどうかだけを示す `True` / `False`。
- 待機時間を上書きしたり、診断用の理由を付けたり、安全でない再実行を限定的に明示承認したりするための [`RetryDecision`][agents.retry.RetryDecision]。

SDK は、すぐに使えるヘルパーを `retry_policies` で公開しています。

| ヘルパー | 動作 |
| --- | --- |
| `retry_policies.never()` | 常にリトライを行いません。 |
| `retry_policies.provider_suggested()` | プロバイダーからリトライに関する情報が得られる場合は、それに従います。 |
| `retry_policies.network_error()` | 一時的なトランスポート障害とタイムアウトに一致します。 |
| `retry_policies.http_status([...])` | 指定された HTTP ステータスコードに一致します。 |
| `retry_policies.retry_after()` | retry-after のヒントがある場合に限り、その待機時間を使ってリトライします。このヘルパーは retry-after の値をポリシーが明示した待機時間として扱うため、`backoff.max_delay` は上限を適用しません。 |
| `retry_policies.any(...)` | 内部のポリシーのいずれかがリトライを選択した場合にリトライします。 |
| `retry_policies.all(...)` | 内部のすべてのポリシーがリトライを選択した場合にのみリトライします。 |

ポリシーを組み合わせる場合は、最初の構成要素として `provider_suggested()` を使うのが最も安全です。プロバイダーが再実行を拒否すべきケースと安全に許可できるケースを判別できるときに、それぞれの判断が維持されるためです。

##### 安全性の境界 {#safety-boundaries}

次の場合はリトライしません。

- 中断エラー。
- 出力がすでに始まっており、再実行が安全ではないストリーミング実行。
- プログラムによるツール呼び出しのリクエストなど、ローカルの副作用を理由として別途再実行が禁止されているリクエスト。ただし、プロバイダーが独立に再実行を安全と判断した場合を除きます。

プロバイダーが安全ではないと判断した失敗も、デフォルトではリトライが禁止されます。別途ローカルの副作用による再実行の禁止がない非ストリーミングリクエストでは、アプリケーションが `RetryDecision(retry=True, approve_unsafe_replay=True)` を返すことで、プロバイダー側の再実行リスクを受け入れられます。承認する前に `context.response_started`、`context.replay_safety`、`context.stateful_request` を確認し、プロバイダー側の処理が繰り返されても問題ない場合にのみ承認してください。通常の `RetryDecision(retry=True)` で再実行保護を回避することはできません。また、`approve_unsafe_replay=True` でストリーミングのリトライやローカルの副作用を伴う再実行を承認することはできません。

`previous_response_id` または `conversation_id` を使うステートフルな後続リクエストでは、再実行の安全性が不明な場合、安全側に倒してリトライしません。このようなリクエストでは、`network_error()` や `http_status([500])` など、プロバイダーの判断に基づかない判定条件だけでは不十分です。通常は `retry_policies.provider_suggested()` を介して、再実行が安全だというプロバイダーの承認を含めてください。または、上記のように、プロバイダーが安全ではないと判断した非ストリーミングの失敗に対して、リトライを明示的に承認してください。

##### Runner とエージェントの設定のマージ動作 {#runner-and-agent-merge-behavior}

`retry` は、Runner レベルとエージェントレベルの `ModelSettings` の間でディープマージされます。

- エージェントは `retry.max_retries` のみを上書きし、Runner の `policy` を引き継ぐことができます。
- エージェントは `retry.backoff` の一部だけを上書きし、同じ階層にある他のバックオフフィールドを Runner から引き継ぐことができます。
- `policy` は実行時専用です。このため、シリアライズされた `ModelSettings` には `max_retries` と `backoff` が残りますが、コールバック自体は含まれません。

より詳しいコード例は、[`examples/basic/retry.py`](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry.py) と [アダプターを使ったリトライのコード例](https://github.com/openai/openai-agents-python/tree/main/examples/basic/retry_litellm.py) を参照してください。

## OpenAI 以外のプロバイダーのトラブルシューティング {#troubleshooting-non-openai-providers}

### トレーシングクライアントの 401 エラー {#tracing-client-error-401}

トレーシングに関連するエラーが発生する場合、トレースのアップロード先が OpenAI のサーバーであるにもかかわらず、OpenAI API キーがないことが原因です。解決方法は 3 つあります。

1. トレーシングを完全に無効にします: [`set_tracing_disabled(True)`][agents.set_tracing_disabled]。
2. トレーシング用の OpenAI API キーを設定します: [`set_tracing_export_api_key(...)`][agents.set_tracing_export_api_key]。この API キーはトレースのアップロードにのみ使用されます。[platform.openai.com](https://platform.openai.com/) で発行したキーが必要です。
3. OpenAI 以外のトレースプロセッサーを使用します。[トレーシングのドキュメント](../tracing.md#custom-tracing-processors) を参照してください。

### Responses API のサポート {#responses-api-support}

SDK はデフォルトで Responses API を使用しますが、これをまだサポートしていない LLM プロバイダーも多くあります。その結果、404 などのエラーが発生する場合があります。解決方法は 2 つあります。

1. [`set_default_openai_api("chat_completions")`][agents.set_default_openai_api] を呼び出します。これは、`OPENAI_API_KEY` と `OPENAI_BASE_URL` を環境変数で設定している場合に有効です。
2. [`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] を使用します。[こちら](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/) にコード例があります。

### Chat Completions の互換性オプション {#chat-completions-compatibility-options}

Chat Completions の実行を開始する際は、`conversation_id` と `previous_response_id` を省略し、`auto_previous_response_id=False` はそのままにしてください。そうしないと、Runner が対応する呼び出しのないツール結果を送信することがあります。再開時にこれらのデフォルトを使用すると、`RunState` に保存された設定は変更されません。

[実行間で履歴を保持する](../running_agents.md#choose-a-memory-strategy) には、セッションを使用するか、次のユーザーメッセージとともに `result.to_input_list()` を渡します。`call_model_input_filter` でデータを伏せる場合は、Runner が過去のアイテムを含めるたびに、その内容を確認してください。

OpenAI Chat Completions アダプターは、明示的に指定された会話 ID、レスポンス ID、または従来の `prompt` 設定を無視する場合に警告を出します。テキストがないツール結果を置き換える場合も、警告を出します。これらの場合にエラーを送出するには、`strict_feature_validation=True` を設定してください。`auto_previous_response_id=True` のみを指定した新規実行には、検証対象のレスポンス ID がありません。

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

OpenAI Chat Completions API は音声を出力できますが、[`OpenAIChatCompletionsModel`][agents.models.openai_chatcompletions.OpenAIChatCompletionsModel] は現在、音声出力を Agents SDK の実行アイテムに変換しません。非ストリーミングのメッセージやストリーミングの差分に音声出力が含まれる場合、アダプターは部分的な結果や空の結果を返す代わりに `AgentsException("Audio is not currently supported")` を送出します。SDK で管理する音声ワークフローには、[Realtime エージェント](../realtime/guide.md) または [音声エージェント](../voice/quickstart.md) を使用してください。

ストリーミングまたは非ストリーミングの Chat Completions レスポンスが、アシスタントのテキスト、ツール呼び出し、拒否のいずれも生成せずに `finish_reason="length"` で終了した場合、アダプターは [`ModelBehaviorError`][agents.exceptions.ModelBehaviorError] を送出します。SDK はこの空の結果を、コンテンツポリシーによる拒否ではなく、トークンまたは推論の予算を使い切ったものとして扱うため、モデルの拒否ハンドラーは実行されません。

一部のプロバイダーは、テキスト、拒否、ツール呼び出しを含まない `finish_reason="content_filter:<reason>"` を返します。これらのレスポンスを拒否として認識するには、`OpenAIChatCompletionsModel` で `recognize_extended_content_filter=True` を設定します。これは、メッセージが欠落した単独の `content_filter` も処理し、バッファリングされたストリームを含むストリーミングにも適用されます。デフォルトでは、アダプターは空のメッセージまたは空のストリームを伴う単独の `content_filter` に対してのみ、拒否を合成します。

SDK が関数呼び出しを出力する前に引数がすべて揃うまで待つには、`buffer_streamed_tool_calls=True` を設定します。この場合、SDK は Chat Completions のストリームが終了したときに呼び出しを出力します。

```python
from agents import OpenAIProvider

provider = OpenAIProvider(
    use_responses=False,
    buffer_streamed_tool_calls=True,
)
```

[`MultiProvider`][agents.MultiProvider] の場合は、`openai_buffer_streamed_tool_calls=True` を使用します。

SDK は、各ツール呼び出しの `index` を使って、引数の断片を正しい呼び出しに対応付けます。プロバイダーがインデックスを省略すると、SDK が異なる呼び出しの引数を結合してしまうことがあります。バッファリングを有効にすると、代わりにレスポンスを拒否できる場合があります。使用するプロバイダーがストリーミングなしで完全な呼び出しを返す場合は、同じモデルで `await Runner.run(agent, prompt)` を使用してください。

### 後続ターンでのツール結果の欠落 {#missing-tool-results-on-later-turns}

Chat Completions のリクエストで保存済みのツール結果が省かれる場合は、`await session.get_items()` を使用して、`function_call` アイテムの `call_id` の値を比較してください。異なるターンの別々の呼び出しで ID が重複していると、Runner が以前の結果を省略し、最新の呼び出しを誤ったユーザーメッセージに紐付けて送信することがあります。

プロバイダーまたはゲートウェイは、会話内の新しい呼び出しごとに一意の ID を割り当て、同じ呼び出しを再送するときには元の ID を維持する必要があります。プロバイダーやゲートウェイを更新しても、既存のセッション履歴は変更されません。

### structured outputs のサポート {#structured-outputs-support}

一部のモデルプロバイダーは [structured outputs](https://platform.openai.com/docs/guides/structured-outputs) をサポートしていません。その場合、次のようなエラーが発生することがあります。

```

BadRequestError: Error code: 400 - {'error': {'message': "'response_format.type' : value is not one of the allowed values ['text','json_object']", 'type': 'invalid_request_error'}}

```

これは一部のモデルプロバイダーの制約です。JSON 出力はサポートしていても、出力に使用する `json_schema` を指定できません。この問題への対応を進めていますが、不正な形式の JSON によってアプリが頻繁に動作しなくなるおそれがあるため、JSON スキーマによる出力をサポートするプロバイダーの使用を推奨します。

## 異なるプロバイダーのモデルの併用 {#mixing-models-across-providers}

モデルプロバイダー間の機能の違いを把握していないと、エラーが発生することがあります。たとえば、OpenAI は structured outputs、マルチモーダル入力、ホスト型のファイル検索や Web 検索をサポートしていますが、ほかの多くのプロバイダーはこれらの機能をサポートしていません。次の制限に注意してください。

- `tools` をサポートしないプロバイダーには送信しないでください。
- テキスト専用のモデルを呼び出す前に、マルチモーダル入力を除外してください。
- 構造化された JSON 出力をサポートしていないプロバイダーは、不正な JSON を生成することがあります。

## サードパーティー製アダプター {#third-party-adapters}

サードパーティー製アダプターは、SDK 組み込みのプロバイダー統合機能だけでは足りない場合に使用してください。この SDK で OpenAI モデルのみを使用する場合は、Any-LLM や LiteLLM ではなく、組み込みの [`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] を推奨します。サードパーティー製アダプターは、OpenAI モデルと OpenAI 以外のプロバイダーを組み合わせる必要がある場合や、アダプターでしか利用できないプロバイダーのサポートやルーティングが必要な場合に適しています。アダプターは SDK と上流のモデルプロバイダーとの間に互換レイヤーを追加するため、対応する機能やリクエストの動作はプロバイダーによって異なることがあります。SDK には現在、Any-LLM と LiteLLM がベストエフォートでサポートされるベータ版のアダプター統合として含まれます。

### Any-LLM {#any-llm}

Any-LLM によるプロバイダーのサポートやルーティングが必要な場合に備え、Any-LLM との統合はベストエフォートでサポートされるベータ版として含まれています。

上流のプロバイダーへの接続方法に応じて、Any-LLM は Responses API、Chat Completions 互換 API、またはプロバイダー固有の互換レイヤーを使用します。

Any-LLM が必要な場合は、`openai-agents[any-llm]` をインストールし、[`examples/model_providers/any_llm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_auto.py) または [`examples/model_providers/any_llm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/any_llm_provider.py) を参考にしてください。[`MultiProvider`][agents.MultiProvider] で `any-llm/...` 形式のモデル名を使用するか、`AnyLLMModel` を直接インスタンス化するか、実行単位で `AnyLLMProvider` を使用できます。使用するモデル API を明示的に固定するには、`AnyLLMModel` の作成時に `api="responses"` または `api="chat_completions"` を渡します。

Any-LLM で Chat Completions を使用する場合、[`ModelSettings.extra_body`][agents.model_settings.ModelSettings.extra_body] は入れ子になった `extra_body` 引数のままです。Agents SDK はそのマッピングを Any-LLM のトップレベルの呼び出し引数にマージしないため、プロバイダー固有のリクエストボディのフィールドは `extra_body` マッピングの中に指定してください。

Any-LLM はサードパーティーのアダプターレイヤーであり、プロバイダーの依存関係や機能の違いは SDK ではなく上流側で決まります。上流のプロバイダーが使用量メトリクスを返す場合は自動的に伝播されますが、ストリーミングを使用する Chat Completions バックエンドでは、使用量チャンクを出力するために `ModelSettings(include_usage=True)` が必要な場合があります。structured outputs、ツール呼び出し、使用量レポート、または Responses 固有の動作に依存する場合は、デプロイ予定のプロバイダーのバックエンドで検証してください。

### LiteLLM {#litellm}

LiteLLM に固有のプロバイダーサポートやルーティングが必要な場合に備え、LiteLLM との統合はベストエフォートでサポートされるベータ版として含まれています。

LiteLLM が必要な場合は、`openai-agents[litellm]` をインストールし、[`examples/model_providers/litellm_auto.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_auto.py) または [`examples/model_providers/litellm_provider.py`](https://github.com/openai/openai-agents-python/tree/main/examples/model_providers/litellm_provider.py) を参考にしてください。`litellm/...` 形式のモデル名を使用するか、[`LitellmModel`][agents.extensions.models.litellm_model.LitellmModel] を直接インスタンス化できます。

LiteLLM アダプター経由でアクセスする一部のプロバイダーは、デフォルトでは SDK の使用量メトリクスに値を設定しません。使用量レポートが必要な場合は、`ModelSettings(include_usage=True)` を渡してください。structured outputs、ツール呼び出し、使用量レポート、またはアダプター固有のルーティング動作に依存する場合は、デプロイ予定のプロバイダーのバックエンドで検証してください。

LiteLLM がレスポンスオブジェクトに関する Pydantic のシリアライザー警告を出す場合は、LiteLLM アダプターをインポートする前に、SDK の互換性パッチを有効にできます。

```bash
export OPENAI_AGENTS_ENABLE_LITELLM_SERIALIZER_PATCH=true
```

このパッチはデフォルトでは無効で、値が `1` または `true` の場合にのみ有効になります。LiteLLM の非公開ログヘルパーをラップすることで、LiteLLM のレスポンスのシリアライズに関する特定の警告を抑制します。一般的なシリアライズ設定ではなく、対象を絞った回避策として使用してください。このパッチは LiteLLM の非公開 API に依存するため、LiteLLM をアップグレードするときは再度検証し、上流側で警告が発生しなくなったら環境変数を削除してください。