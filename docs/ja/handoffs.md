---
search:
  exclude: true
---
# ハンドオフ

ハンドオフにより、エージェントはタスクを別のエージェントに委任できます。これは、異なるエージェントがそれぞれ別の領域を専門とするシナリオで特に有用です。たとえば、カスタマーサポートアプリでは、注文状況、返金、よくある質問などのタスクをそれぞれ専門に処理するエージェントを用意できます。

ハンドオフは、LLMにはツールとして表現されます。そのため、`Refund Agent` という名前のエージェントへのハンドオフがある場合、ツール名は `transfer_to_refund_agent` になります。

## ハンドオフの作成 {#creating-a-handoff}

すべてのエージェントには [`handoffs`][agents.agent.Agent.handoffs] パラメーターがあり、`Agent` を直接受け取ることも、ハンドオフをカスタマイズする `Handoff` オブジェクトを受け取ることもできます。

通常の `Agent` インスタンスを渡した場合、その [`handoff_description`][agents.agent.Agent.handoff_description] が設定されていれば、デフォルトのツール説明に追加されます。完全な `handoff()` オブジェクトを作成せずに、モデルがそのハンドオフを選択すべきタイミングを示すために使用できます。

Agents SDKが提供する [`handoff()`][agents.handoffs.handoff] 関数を使用して、ハンドオフを作成できます。この関数では、ハンドオフ先のエージェントに加えて、オプションのオーバーライドと入力フィルターを指定できます。

### 基本的な使用方法 {#basic-usage}

次のように、単純なハンドオフを作成できます。

```python
from agents import Agent, handoff

billing_agent = Agent(name="Billing agent")
refund_agent = Agent(name="Refund agent")

# (1)!
triage_agent = Agent(name="Triage agent", handoffs=[billing_agent, handoff(refund_agent)])
```

1. エージェントを直接使用することも（`billing_agent` のように）、`handoff()` 関数を使用することもできます。

### `handoff()` 関数によるハンドオフのカスタマイズ {#customizing-handoffs-via-the-handoff-function}

[`handoff()`][agents.handoffs.handoff] 関数を使用すると、さまざまな要素をカスタマイズできます。

-   `agent`: ハンドオフ先のエージェントです。
-   `tool_name_override`: デフォルトでは `Handoff.default_tool_name()` 関数が使用され、`transfer_to_<agent_name>` に解決されます。これはオーバーライドできます。
-   `tool_description_override`: `Handoff.default_tool_description()` のデフォルトのツール説明をオーバーライドします。
-   `on_handoff`: ハンドオフが呼び出されたときに実行されるコールバック関数です。ハンドオフが呼び出されることが分かった時点で、データ取得を開始する場合などに役立ちます。この関数はエージェントコンテキストを受け取り、必要に応じて LLMが生成した入力も受け取れます。入力データは `input_type` パラメーターによって制御されます。
-   `input_type`: ハンドオフのツール呼び出し引数のスキーマです。設定すると、解析済みのペイロードが `on_handoff` に渡されます。
-   `input_filter`: 次のエージェントが受け取る入力をフィルタリングできます。詳細については以下を参照してください。
-   `is_enabled`: ハンドオフを有効にするかどうかを指定します。真偽値、または真偽値を返す関数を指定でき、実行時にハンドオフを動的に有効化または無効化できます。
-   `nest_handoff_history`: RunConfig レベルの `nest_handoff_history` 設定に対する、ハンドオフ単位のオプションのオーバーライドです。`None` の場合、アクティブな実行設定で定義された値が代わりに使用されます。

[`handoff()`][agents.handoffs.handoff] ヘルパーは、渡された特定の `agent` に常に制御を移します。候補となる宛先が複数ある場合は、宛先ごとに 1 つのハンドオフを登録し、モデルにその中から選択させます。独自のハンドオフコードが呼び出し時に返すエージェントを決定する必要がある場合にのみ、カスタムの [`Handoff`][agents.handoffs.Handoff] を使用してください。

```python
from agents import Agent, handoff, RunContextWrapper


def on_handoff(ctx: RunContextWrapper[None]):
    print("Handoff called")


agent = Agent(name="My agent")

handoff_obj = handoff(
    agent=agent,
    on_handoff=on_handoff,
    tool_name_override="custom_handoff_tool",
    tool_description_override="Custom description",
)
```

## ハンドオフ入力 {#handoff-inputs}

状況によっては、LLMがハンドオフを呼び出す際に、何らかのデータを提供させたい場合があります。たとえば、「エスカレーションエージェント」へのハンドオフを考えてみましょう。ログに記録できるように、モデルに理由を提供させることができます。

```python
from pydantic import BaseModel

from agents import Agent, handoff, RunContextWrapper


class EscalationData(BaseModel):
    reason: str


async def on_handoff(ctx: RunContextWrapper[None], input_data: EscalationData):
    print(f"Escalation agent called with reason: {input_data.reason}")


agent = Agent(name="Escalation agent")

handoff_obj = handoff(
    agent=agent,
    on_handoff=on_handoff,
    input_type=EscalationData,
)
```

`input_type` は、ハンドオフのツール呼び出し自体の引数を記述します。SDK はそのスキーマをハンドオフツールの `parameters` としてモデルに公開し、返された JSON をローカルで検証して、解析済みの値を `on_handoff` に渡します。

`is_enabled` は、モデルがハンドオフ引数を返す前に、SDK が利用可能なハンドオフを準備している間に評価されます。そのため、引数を伴うハンドオフ内の値を認可することはできません。認可が解析済みのフィールドに依存する場合は、アプリケーションに副作用が発生する前に、`on_handoff` の冒頭でチェックを実行してください。認可に失敗した場合は、値を返すのではなく例外を発生させてください。`on_handoff` が正常に返ると、SDK は転送を続行します。ツール入力ガードレールは関数ツールに適用され、ハンドオフには適用されません。

これは、次のエージェントの主要な入力を置き換えるものではなく、別の宛先を選択するものでもありません。[`handoff()`][agents.handoffs.handoff] ヘルパーは、ラップした特定のエージェントに引き続き転送します。また、[`input_filter`][agents.handoffs.Handoff.input_filter] またはネストされたハンドオフ履歴の設定で変更しない限り、受信側のエージェントには引き続き会話履歴が表示されます。

`input_type` は [`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context] とも別のものです。`input_type` は、ローカルにすでに存在するアプリケーションの状態や依存関係ではなく、ハンドオフ時にモデルが決定するメタデータに使用してください。

### `input_type` の使用場面 {#when-to-use-input_type}

ハンドオフで、`reason`、`language`、`priority`、`summary` など、モデルが生成する少量のメタデータが必要な場合は、`input_type` を使用します。たとえば、トリアージエージェントは `{ "reason": "duplicate_charge", "priority": "high" }` を付けて返金エージェントにハンドオフでき、返金エージェントが引き継ぐ前に `on_handoff` でそのメタデータをログに記録したり永続化したりできます。

目的が異なる場合は、別の仕組みを選択してください。

-   既存のアプリケーションの状態と依存関係は、[`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context] に格納します。[コンテキストガイド](context.md)を参照してください。
-   受信側のエージェントに表示される履歴を変更する場合は、[`input_filter`][agents.handoffs.Handoff.input_filter]、[`RunConfig.nest_handoff_history`][agents.run.RunConfig.nest_handoff_history]、または [`RunConfig.handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper] を使用します。
-   候補となる専門エージェントが複数ある場合は、宛先ごとに 1 つのハンドオフを登録します。`input_type` は選択されたハンドオフにメタデータを追加できますが、宛先間の振り分けは行いません。
-   会話を転送せずに、ネストされた専門エージェントへ構造化入力を渡す場合は、[`Agent.as_tool(parameters=...)`][agents.agent.Agent.as_tool] の使用を推奨します。[ツール](tools.md#structured-input-for-tool-agents)を参照してください。

## 入力フィルター {#input-filters}

ハンドオフが発生すると、新しいエージェントが会話を引き継ぎ、それまでの会話履歴全体を参照できるようになります。これを変更する場合は、[`input_filter`][agents.handoffs.Handoff.input_filter] を設定できます。入力フィルターは、[`HandoffInputData`][agents.handoffs.HandoffInputData] を介して既存の入力を受け取り、新しい `HandoffInputData` を返す必要がある関数です。

[`HandoffInputData`][agents.handoffs.HandoffInputData] には、以下が含まれます。

-   `input_history`: `Runner.run(...)` が開始される前の入力履歴です。
-   `pre_handoff_items`: ハンドオフが呼び出されたエージェントターンより前に生成された項目です。
-   `new_items`: ハンドオフ呼び出しとハンドオフ出力項目を含む、現在のターン中に生成された項目です。
-   `input_items`: `new_items` の代わりに次のエージェントへ転送するオプションの項目です。これにより、ストリーミングとセッション履歴のために `new_items` をそのまま維持しながら、モデル入力をフィルタリングできます。
-   `run_context`: ハンドオフが呼び出された時点でアクティブだった [`RunContextWrapper`][agents.run_context.RunContextWrapper] です。

ネストされたハンドオフ履歴は、オプトイン方式のベータ機能として利用できます。安定化を進めている間は、デフォルトで無効になっています。[`RunConfig.nest_handoff_history`][agents.run.RunConfig.nest_handoff_history] を有効にすると、Runner は要約可能な履歴を順序付けられた assistant の要約セグメントに圧縮する一方、情報を失わないメッセージ項目は元の位置に保持します。生成された各要約セグメントでは `<CONVERSATION HISTORY>` ラッパーが使用され、後続のハンドオフでは、順序付けられたトランスクリプトを再構築する前に、以前に生成されたセグメントがフラット化されます。セッション、`RunState`、`RunResult.to_input_list()` は、この SDK のデフォルト履歴に移されたメッセージの各出現箇所を正確に追跡し、同じ出現箇所が二重に追加されないようにします。一方、内容が同じでも別個のメッセージは保持されます。[`RunConfig.handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper] を介して独自のマッピング関数を指定すると、組み込みのセグメント化を使用せず、次のエージェントへの入力項目の正確なリストを返すことができます。このオプトインは、ハンドオフの `input_filter` とアクティブな実行の `RunConfig.handoff_input_filter` のどちらも設定されていない場合にのみ適用されます。そのため、ペイロードをすでにカスタマイズしている既存のコード（このリポジトリのコード例を含む）は、変更なしで現在の動作を維持します。[`handoff(...)`][agents.handoffs.handoff] に `nest_handoff_history=True` または `False` を渡して [`Handoff.nest_handoff_history`][agents.handoffs.Handoff.nest_handoff_history] を設定すると、単一のハンドオフについてネスト動作をオーバーライドできます。生成される要約セグメントのラッパーテキストのみを変更する場合は、エージェントを実行する前に [`set_conversation_history_wrappers`][agents.handoffs.set_conversation_history_wrappers] を呼び出します。後続の実行前にデフォルトのラッパーへ戻す必要がある場合は、[`reset_conversation_history_wrappers`][agents.handoffs.reset_conversation_history_wrappers] を呼び出します。

ネストされたハンドオフ履歴はトランスクリプトの表現方法を変更しますが、機密データを編集して取り除くものではありません。対応する構造化されたツール項目が個別に転送されなくなった場合でも、ツール呼び出しの引数とツール出力が、生成された assistant の要約に残ることがあります。転送された履歴の受信者として、受信側のエージェントとそのモデルプロバイダーを扱ってください。

クライアント管理の履歴では、明示的な [`input_filter`][agents.handoffs.Handoff.input_filter] または [`RunConfig.handoff_input_filter`][agents.run.RunConfig.handoff_input_filter] を使用して、受信側のエージェントが参照できるコンテンツを選択または編集してください。カスタムフィルターでも `nest_handoff_history` を呼び出す場合は、その呼び出しの前に `input_history`、`pre_handoff_items`、`new_items` をサニタイズしてください。このヘルパーはこれら 3 つのフィールドからネストされた履歴を構築し、既存の `input_items` オーバーライドを無視します。そのため、`input_items` のみをフィルタリングしても、除外したツールコンテンツが生成された要約に残る可能性があります。

セッション履歴のために元の `new_items` を保持する必要がある場合、フィルターでは代わりに `nest_handoff_history` を呼び出し、ネストされた実行結果を返す前に、返された `input_history` をサニタイズできます。ネスト後に `input_items` のみをクリアまたは置換しても、すでに `input_history` に含まれているコンテンツは削除されません。

サーバー管理の会話（`conversation_id`、`previous_response_id`、`auto_previous_response_id`）は、ハンドオフ入力フィルターをサポートしていません。受信側のエージェントにそのサーバー管理の履歴を継承させてはならない場合は、入力を明示的に選択した別の実行を使用してください。その別の実行では、元の `conversation_id` または `previous_response_id` を再利用しないでください。

ハンドオフとアクティブな [`RunConfig.handoff_input_filter`][agents.run.RunConfig.handoff_input_filter] の両方でフィルターが定義されている場合、その特定のハンドオフでは、ハンドオフ単位の [`input_filter`][agents.handoffs.Handoff.input_filter] が優先されます。

!!! note

    ハンドオフは単一の実行内にとどまります。デフォルトでは、入力ガードレールは最初のエージェントにのみ適用されます。最初のモデル呼び出しの前に[各宛先エージェントの入力をチェック](guardrails.md#input-guardrails-after-a-handoff)するには、`RunConfig(run_handoff_input_guardrails=True)` を設定します。出力ガードレールは、最終出力を生成するエージェントにのみ適用されます。ワークフロー内の各カスタム関数ツール呼び出しの前後でチェックが必要な場合は、ツールガードレールを使用してください。

履歴からすべてのツール呼び出しを削除するなど、いくつかの一般的なパターンは [`agents.extensions.handoff_filters`][] に実装されています。

```python
from agents import Agent, handoff
from agents.extensions import handoff_filters

agent = Agent(name="FAQ agent")

handoff_obj = handoff(
    agent=agent,
    input_filter=handoff_filters.remove_all_tools,  # (1)!
)
```

1. `FAQ agent` が呼び出されると、履歴からツール関連の項目がすべて自動的に削除されます。

`remove_all_tools` は構造化されたツール項目を削除します。通常のメッセージまたはネストされた履歴の要約にすでにコピーされたツール引数や実行結果は編集されません。必要に応じて、カスタム入力フィルターを使用して、それらのメッセージ内容を削除または編集してください。

モデルが同じレスポンス内で関数を呼び出してハンドオフした場合、`remove_all_tools` は完了した呼び出しとその実行結果を削除できます。その後、実行が承認待ちで一時停止すると、`RunState.from_json()` はそれらを復元できないことがあります。

アプリが履歴を管理し、両方の項目を保存できる場合は、ハンドオフをフィルタリングせず、ネストされた履歴を無効にしておきます。後続の実行を含め、受信側のエージェントへのすべてのリクエストで [`call_model_input_filter`](running_agents.md#call-model-input-filter) を使用してください。一致する `call_id` を持つ呼び出しと実行結果、およびその呼び出しに関連付けられた reasoning 項目を除外します。保存済みの実行、セッション履歴、ストリームイベントには、これらの項目が引き続き含まれる場合があります。

`Runner.run_streamed` を使用している場合、Runner は `remove_all_tools` が実行される前に `tool_called` と `handoff_requested` を発行できます。フィルターは `new_items` から出力項目を削除するため、対応する `tool_output` および `handoff_occured` イベントがなくても、それらの呼び出しを確認できます。アクティブなエージェントを追跡するには、`agent_updated_stream_event` の `new_agent` を読み取ります。

## 推奨プロンプト {#recommended-prompts}

LLMがハンドオフを正しく理解できるように、エージェントにハンドオフに関する情報を含めることを推奨します。[`agents.extensions.handoff_prompt.RECOMMENDED_PROMPT_PREFIX`][] に推奨プレフィックスが用意されています。または、[`agents.extensions.handoff_prompt.prompt_with_handoff_instructions`][] を呼び出して、推奨データをプロンプトに自動的に追加できます。

```python
from agents import Agent
from agents.extensions.handoff_prompt import RECOMMENDED_PROMPT_PREFIX

billing_agent = Agent(
    name="Billing agent",
    instructions=f"""{RECOMMENDED_PROMPT_PREFIX}
    <Fill in the rest of your prompt here>.""",
)
```