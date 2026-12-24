---
search:
  exclude: true
---
# ハンドオフ

ハンドオフを使うと、エージェントが別のエージェントにタスクを委任できます。これは、複数のエージェントがそれぞれ異なる分野を担当する場合に特に便利です。たとえば、カスタマーサポートアプリでは、注文状況の確認、返金、よくある質問への回答などを、それぞれ専門のエージェントに担当させることができます。

LLM には、ハンドオフがツールとして提示されます。たとえば、`Refund Agent` という名前のエージェントへのハンドオフは、`transfer_to_refund_agent` という名前のツールになります。

## ハンドオフの作成 {#creating-a-handoff}

すべてのエージェントには [`handoffs`][agents.agent.Agent.handoffs] パラメーターがあり、`Agent` を直接渡すか、ハンドオフをカスタマイズする `Handoff` オブジェクトを渡すことができます。

`Agent` インスタンスをそのまま渡すと、[`handoff_description`][agents.agent.Agent.handoff_description] が設定されている場合、その内容がデフォルトのツール説明に追記されます。`handoff()` オブジェクトを一から定義しなくても、モデルがそのハンドオフを選ぶべき場面を示せます。

Agents SDK が提供する [`handoff()`][agents.handoffs.handoff] 関数を使って、ハンドオフを作成できます。この関数では、引き継ぎ先のエージェントに加え、必要に応じて設定の上書きや入力フィルターを指定できます。

### 基本的な使い方 {#basic-usage}

以下は、シンプルなハンドオフの作成例です。

```python
from agents import Agent, handoff

billing_agent = Agent(name="Billing agent")
refund_agent = Agent(name="Refund agent")

# (1)!
triage_agent = Agent(name="Triage agent", handoffs=[billing_agent, handoff(refund_agent)])
```

1. `billing_agent` のようにエージェントを直接指定する方法と、`handoff()` 関数を使う方法があります。

### `handoff()` 関数によるハンドオフのカスタマイズ {#customizing-handoffs-via-the-handoff-function}

[`handoff()`][agents.handoffs.handoff] 関数では、以下の項目をカスタマイズできます。

- `agent`: 引き継ぎ先のエージェントです。
- `tool_name_override`: デフォルトでは `Handoff.default_tool_name()` 関数が使われ、`transfer_to_<agent_name>` という名前になります。この名前は上書きできます。
- `tool_description_override`: `Handoff.default_tool_description()` によるデフォルトのツール説明を上書きします。
- `on_handoff`: ハンドオフの呼び出し時に実行されるコールバック関数です。たとえば、ハンドオフが呼び出された時点でデータの取得を開始するのに役立ちます。この関数はエージェントのコンテキストを受け取り、必要に応じて LLM が生成した入力も受け取れます。入力データは `input_type` パラメーターで指定します。
- `input_type`: ハンドオフのツール呼び出し引数のスキーマです。設定すると、パース済みのペイロードが `on_handoff` に渡されます。
- `input_filter`: 次のエージェントが受け取る入力をフィルタリングできます。詳しくは以下を参照してください。
- `is_enabled`: ハンドオフを有効にするかどうかを指定します。真偽値、または真偽値を返す関数を指定でき、実行時にハンドオフを動的に有効または無効にできます。
- `nest_handoff_history`: RunConfig レベルの `nest_handoff_history` 設定をハンドオフ単位で上書きするオプションです。`None` の場合は、現在の実行設定で定義された値が使われます。

[`handoff()`][agents.handoffs.handoff] ヘルパーは、渡された `agent` に必ず制御を移します。引き継ぎ先の候補が複数ある場合は、候補ごとにハンドオフを登録し、モデルに選択させてください。独自のハンドオフコードが呼び出し時にどのエージェントを返すかを決める必要がある場合にのみ、カスタムの [`Handoff`][agents.handoffs.Handoff] を使ってください。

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

## ハンドオフの入力 {#handoff-inputs}

ハンドオフを呼び出す際に、LLM にデータを渡してもらいたい場合があります。たとえば、エスカレーション担当のエージェントに引き継ぐ際、その理由をログに記録するために、モデルに理由を入力させることができます。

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

`input_type` は、ハンドオフのツール呼び出し自体の引数を定義します。SDK は、そのスキーマをハンドオフツールの `parameters` としてモデルに提示し、返された JSON をローカルで検証したうえで、パース済みの値を `on_handoff` に渡します。

`is_enabled` は、SDK が利用可能なハンドオフを準備する際、モデルがハンドオフの引数を返す前に評価されます。そのため、引数を受け取るハンドオフでは、引数の値に基づく認可には使えません。認可がパース済みのフィールドに依存する場合は、アプリケーションに副作用が生じる前に、`on_handoff` の先頭で認可を確認してください。認可に失敗した場合は、処理を戻すのではなく例外を送出してください。`on_handoff` が正常に戻ると、SDK は引き継ぎを続行します。ツール入力のガードレールは関数ツールに適用され、ハンドオフには適用されません。

この仕組みは、次のエージェントへのメイン入力を置き換えるものではなく、別の引き継ぎ先を選ぶものでもありません。[`handoff()`][agents.handoffs.handoff] ヘルパーは、ラップしたエージェントにそのまま制御を移します。また、[`input_filter`][agents.handoffs.Handoff.input_filter] またはネストされたハンドオフ履歴の設定で変更しない限り、引き継ぎ先のエージェントには引き続き会話履歴が表示されます。

`input_type` は、[`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context] とは別のものです。`input_type` は、ローカルにすでにあるアプリケーションの状態や依存関係ではなく、モデルがハンドオフ時に決定するメタデータに使ってください。

### `input_type` の使用場面 {#when-to-use-input_type}

ハンドオフに `reason`、`language`、`priority`、`summary` など、モデルが生成する少量のメタデータが必要な場合は、`input_type` を使います。たとえば、一次対応エージェントが `{ "reason": "duplicate_charge", "priority": "high" }` を添えて返金担当エージェントに引き継ぎ、返金担当エージェントが対応を開始する前に `on_handoff` でそのメタデータをログに記録したり永続化したりできます。

目的が異なる場合は、別の仕組みを選んでください。

- 既存のアプリケーションの状態や依存関係は、[`RunContextWrapper.context`][agents.run_context.RunContextWrapper.context] に格納してください。[コンテキストガイド](context.md)を参照してください。
- 引き継ぎ先のエージェントに見せる履歴を変更するには、[`input_filter`][agents.handoffs.Handoff.input_filter]、[`RunConfig.nest_handoff_history`][agents.run.RunConfig.nest_handoff_history]、または [`RunConfig.handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper] を使ってください。
- 引き継ぎ先の専門エージェントが複数ある場合は、引き継ぎ先ごとにハンドオフを登録してください。`input_type` は、選択されたハンドオフにメタデータを追加できますが、引き継ぎ先の振り分けは行いません。
- 会話を引き継がずに、ネストされた専門エージェントに構造化された入力を渡す場合は、[`Agent.as_tool(parameters=...)`][agents.agent.Agent.as_tool] を使うことを推奨します。[ツール](tools.md#structured-input-for-tool-agents)を参照してください。

## 入力フィルター {#input-filters}

ハンドオフが発生すると、新しいエージェントが会話を引き継ぎ、それまでの会話履歴全体を参照できます。この動作を変えるには、[`input_filter`][agents.handoffs.Handoff.input_filter] を設定します。入力フィルターは、既存の入力を [`HandoffInputData`][agents.handoffs.HandoffInputData] として受け取り、新しい `HandoffInputData` を返す必要がある関数です。

[`HandoffInputData`][agents.handoffs.HandoffInputData] には、以下のフィールドが含まれます。

- `input_history`: `Runner.run(...)` が開始される前の入力履歴です。
- `pre_handoff_items`: ハンドオフが呼び出されたエージェントのターンより前に生成された項目です。
- `new_items`: 現在のターンで生成された項目です。ハンドオフの呼び出しとその出力の項目も含まれます。
- `input_items`: `new_items` の代わりに次のエージェントに渡す項目を指定するオプションです。ストリーミングとセッション履歴用に `new_items` を変更せずに保持したまま、モデル入力をフィルタリングできます。
- `run_context`: ハンドオフが呼び出された時点でのアクティブな [`RunContextWrapper`][agents.run_context.RunContextWrapper] です。

ネストされたハンドオフ履歴は、明示的に有効化して使うベータ機能です。安定化を進めている間は、デフォルトで無効になっています。[`RunConfig.nest_handoff_history`][agents.run.RunConfig.nest_handoff_history] を有効にすると、ランナーは要約できる履歴を元の順序に沿ってアシスタントの要約セグメントに圧縮し、情報を失わずに保持するメッセージ項目は元の位置に残します。生成される各要約セグメントには `<CONVERSATION HISTORY>` ラッパーが使われます。その後のハンドオフでは、すでに生成されたセグメントをフラット化してから、元の順序に沿って会話記録を再構築します。セッション、`RunState`、`RunResult.to_input_list()` は、SDK のデフォルトの履歴に移された個々のメッセージを追跡し、同じメッセージが二重に追加されないようにします。内容が同一でも、別々に出現したメッセージはそのまま保持されます。組み込みのセグメント分割を使う代わりに、[`RunConfig.handoff_history_mapper`][agents.run.RunConfig.handoff_history_mapper] で独自のマッピング関数を指定し、次のエージェントに渡す入力項目のリストをそのまま返すこともできます。この機能を有効にしても、ハンドオフの `input_filter` と現在の実行の `RunConfig.handoff_input_filter` のどちらも設定されていない場合にのみ適用されます。そのため、すでにペイロードをカスタマイズしている既存のコード（このリポジトリのコード例を含む）は、変更せずに現在の動作を維持できます。個別のハンドオフでネストの動作を上書きするには、[`handoff(...)`][agents.handoffs.handoff] に `nest_handoff_history=True` または `False` を渡し、[`Handoff.nest_handoff_history`][agents.handoffs.Handoff.nest_handoff_history] を設定します。生成される要約セグメントのラッパーテキストだけを変更したい場合は、エージェントを実行する前に [`set_conversation_history_wrappers`][agents.handoffs.set_conversation_history_wrappers] を呼び出してください。その後の実行でデフォルトのラッパーに戻す必要がある場合は、実行前に [`reset_conversation_history_wrappers`][agents.handoffs.reset_conversation_history_wrappers] を呼び出してください。

ネストされたハンドオフ履歴は、会話記録の表現形式を変更するものであり、機密データを除去するものではありません。対応する構造化ツール項目が個別に転送されなくなっても、ツール呼び出しの引数やツールの出力が、生成されたアシスタントの要約に残ることがあります。引き継ぎ先のエージェントだけでなく、そのモデルプロバイダーも、転送された履歴の受領者として扱ってください。

クライアント側で管理する履歴では、[`input_filter`][agents.handoffs.Handoff.input_filter] または [`RunConfig.handoff_input_filter`][agents.run.RunConfig.handoff_input_filter] を明示的に指定し、引き継ぎ先のエージェントに見せる内容を選別するか、機密部分を除去してください。カスタムフィルターが `nest_handoff_history` も呼び出す場合は、その呼び出しの前に `input_history`、`pre_handoff_items`、`new_items` から不要な内容を除去してください。このヘルパーは、これら 3 つのフィールドからネストされた履歴を構築し、既存の `input_items` による上書き指定は無視します。そのため、`input_items` だけをフィルタリングしても、除外したはずのツールの内容が生成された要約に残ることがあります。

セッション履歴のために元の `new_items` を保持する必要がある場合は、代わりにフィルターから `nest_handoff_history` を呼び出し、返された `input_history` から不要な内容を除去してから、ネスト済みの結果を返すことができます。ネストした後に `input_items` だけを消去または置換しても、`input_history` にすでに含まれている内容は削除されません。

サーバー側で管理される会話（`conversation_id`、`previous_response_id`、`auto_previous_response_id` のいずれかを使用する場合）では、ハンドオフの入力フィルターはサポートされていません。引き継ぎ先のエージェントにサーバー側で管理されている履歴を継承させてはいけない場合は、明示的に選択した入力を使って別の実行を開始してください。その別の実行では、元の `conversation_id` や `previous_response_id` を再利用しないでください。

ハンドオフと現在の [`RunConfig.handoff_input_filter`][agents.run.RunConfig.handoff_input_filter] の両方でフィルターが定義されている場合、そのハンドオフには、個別に設定された [`input_filter`][agents.handoffs.Handoff.input_filter] が優先して適用されます。

!!! note

    ハンドオフは 1 回の実行の中で行われます。初期リクエストは、開始時のエージェントの入力ガードレールでチェックされます。実行の途中で入力を追加した場合は、その時点でアクティブなエージェントの入力ガードレールでチェックされます。各引き継ぎ先エージェントの最初のモデル呼び出しの前に[そのエージェントへの入力をチェックする](guardrails.md#input-guardrails-after-a-handoff)には、`RunConfig(run_handoff_input_guardrails=True)` を設定してください。各エージェントの出力ガードレールは、そのエージェントが提示する回答をチェックします。カスタム関数ツールの呼び出しを個別にチェックするには、ツールのガードレールを使ってください。

履歴からツール呼び出しをすべて取り除くなど、よく使われる処理は [`agents.extensions.handoff_filters`][] に実装されています。

```python
from agents import Agent, handoff
from agents.extensions import handoff_filters

agent = Agent(name="FAQ agent")

handoff_obj = handoff(
    agent=agent,
    input_filter=handoff_filters.remove_all_tools,  # (1)!
)
```

1. これにより、`FAQ agent` が呼び出されると、ツール関連の項目がすべて履歴から自動的に削除されます。

`remove_all_tools` は、構造化されたツール項目を削除します。通常のメッセージやネストされた履歴の要約にすでにコピーされたツールの引数や実行結果は除去しません。必要に応じて、カスタム入力フィルターでそれらのメッセージの内容を削除するか、該当箇所を伏せてください。

モデルが同じ応答内で関数を呼び出してハンドオフも行うと、`remove_all_tools` によって、完了した呼び出しとその実行結果が除外されることがあります。その後、承認待ちで実行が一時停止すると、`RunState.from_json()` でそれらを復元できないことがあります。

アプリが履歴を管理し、両方の項目を保存できる場合は、ハンドオフにフィルターを設定せず、ネストされた履歴も無効のままにしてください。以降の実行も含め、引き継ぎ先のエージェントへのリクエストごとに [`call_model_input_filter`](running_agents.md#call-model-input-filter) を使ってください。一致する `call_id` を持つ呼び出しと実行結果、およびその呼び出しに関連付けられた推論項目を除外してください。保存された実行データ、セッション履歴、ストリームイベントには、これらの項目が引き続き含まれる場合があります。

`Runner.run_streamed` を使うと、ランナーは `remove_all_tools` が実行される前に `tool_called` と `handoff_requested` を発行することがあります。フィルターが `new_items` から出力項目を削除するため、呼び出しは確認できても、対応する `tool_output` と `handoff_occured` のイベントは確認できないことがあります。アクティブなエージェントを追跡するには、`agent_updated_stream_event` の `new_agent` を参照してください。

## 推奨プロンプト {#recommended-prompts}

LLM がハンドオフを正しく理解できるよう、エージェントのプロンプトにハンドオフに関する情報を含めることを推奨します。[`agents.extensions.handoff_prompt.RECOMMENDED_PROMPT_PREFIX`][] に推奨のプレフィックスが用意されています。また、[`agents.extensions.handoff_prompt.prompt_with_handoff_instructions`][] を呼び出すと、推奨の情報をプロンプトに自動で追加できます。

```python
from agents import Agent
from agents.extensions.handoff_prompt import RECOMMENDED_PROMPT_PREFIX

billing_agent = Agent(
    name="Billing agent",
    instructions=f"""{RECOMMENDED_PROMPT_PREFIX}
    <Fill in the rest of your prompt here>.""",
)
```