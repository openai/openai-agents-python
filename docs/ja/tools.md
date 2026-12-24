---
search:
  exclude: true
---
# ツール

ツールを使うと、エージェントはデータの取得、コードの実行、外部 API の呼び出し、さらにはコンピュータの操作といったアクションを実行できます。SDK は 5 つのカテゴリーをサポートしています。

-   OpenAI がホストするツール: OpenAI のサーバー上で、モデルに代わって実行されます。
-   ローカル／ランタイム実行ツール: `ComputerTool` と `ApplyPatchTool` は常にお使いの環境で実行されます。`ShellTool` はローカルでもホスト型コンテナでも実行できます。
-   `FunctionTool` インスタンス: 任意の Python 関数をツールとしてラップします。
-   Agents as tools: 完全なハンドオフを行わずに、エージェントを呼び出し可能なツールとして公開します。
-   実験的機能: Codex ツール: ツール呼び出しから、ワークスペース内に限定された Codex タスクを実行します。

## ツールタイプの選び方 {#choosing-a-tool-type}

このページをカタログとして使い、管理する実行環境に合ったセクションに進んでください。

| 目的 | 参照先 |
| --- | --- |
| OpenAI が管理するツール（Web 検索、ファイル検索、Code Interpreter、ホスト型 MCP、画像生成）を使う | [ホスト型ツール](#hosted-tools) |
| ツール検索を使って、多数のツールの読み込みを実行時まで遅らせる | [ホスト型ツール検索](#hosted-tool-search) |
| 生成された JavaScript から複数のツール呼び出しを調整する | [プログラムによるツール呼び出し](#programmatic-tool-calling) |
| 自分のプロセスや環境でツールを実行する | [ローカルランタイムツール](#local-runtime-tools) |
| Python 関数をツールとしてラップする | [関数ツール](#function-tools) |
| ハンドオフせずに、あるエージェントから別のエージェントを呼び出す | [Agents as tools](#agents-as-tools) |
| エージェントから、ワークスペース内に限定された Codex タスクを実行する | [実験的機能: Codex ツール](#experimental-codex-tool) |

## ホスト型ツール {#hosted-tools}

[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] を使用する場合、OpenAI が提供する以下の組み込みツールを利用できます。

-   [`WebSearchTool`][agents.tool.WebSearchTool] を使うと、エージェントが Web 検索を行えます。
-   [`FileSearchTool`][agents.tool.FileSearchTool] を使うと、OpenAI のベクトルストアから情報を取得できます。
-   [`CodeInterpreterTool`][agents.tool.CodeInterpreterTool] を使うと、LLM がサンドボックス環境でコードを実行できます。
-   [`HostedMCPTool`][agents.tool.HostedMCPTool] は、リモート MCP サーバーのツールをモデルに公開します。
-   [`ImageGenerationTool`][agents.tool.ImageGenerationTool] は、プロンプトから画像を生成します。
-   [`ToolSearchTool`][agents.tool.ToolSearchTool] を使うと、モデルが遅延読み込みの対象となっているツール、名前空間、ホスト型 MCP サーバーを必要に応じて読み込めます。
-   [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool] を使うと、モデルが生成した JavaScript から対応するツールの呼び出しを調整できます。

ホスト型検索の詳細オプション:

-   `FileSearchTool` は、`vector_store_ids` と `max_num_results` に加えて、`filters`、`ranking_options`、`include_search_results` をサポートしています。`max_num_results` には 1 から 50 までの整数を指定します。`None` または 0 を指定すると、プロバイダーのデフォルト値が使用されます。
-   `WebSearchTool` は、`filters`、`user_location`、`search_context_size`、`external_web_access`、`search_content_types`、`image_settings` をサポートしています。

```python
from agents import Agent, FileSearchTool, Runner, WebSearchTool

agent = Agent(
    name="Assistant",
    tools=[
        WebSearchTool(
            search_content_types=["image", "text"],
            image_settings={"max_results": 3, "caption": True},
        ),
        FileSearchTool(
            max_num_results=3,
            vector_store_ids=["VECTOR_STORE_ID"],
        ),
    ],
)


async def main():
    result = await Runner.run(
        agent, "Find recent images and supporting text about the Golden Gate Bridge at sunset."
    )
    print(result.final_output)
```

Web 検索で画像を返すには、`search_content_types` に `"image"` を含めます。モデルが補足のテキスト検索結果も必要とする場合は、`"text"` も含めます。`image_settings.max_results` は正の件数の画像検索結果を要求し、`image_settings.caption` は、利用可能な場合に短い説明を要求します。`"image"` が指定されている場合、SDK は自動的に `web_search_call.results` を要求します。これらの未加工の検索結果は、アシスタントメッセージとは別に、[`RunResult.raw_responses`](results.md#raw-responses) 内の `web_search_call` アイテムに保存されます。検索結果には `image_url`、`source_website_url`、`thumbnail_url`、`caption` が含まれる場合があります。OpenAI の[画像検索結果ガイド](https://developers.openai.com/api/docs/guides/tools-web-search#image-search-results)を参照してください。

### ホスト型ツール検索 {#hosted-tool-search}

ツール検索を使うと、OpenAI Responses モデルは、多数のツールを実行時まで読み込まず、そのターンに必要なものだけを読み込めます。多数の関数ツール、名前空間グループ、ホスト型 MCP サーバーがあり、すべてのツールを最初から公開せずに、ツールスキーマに使うトークンを削減したい場合に便利です。

エージェントを構築する時点で候補のツールが決まっている場合は、まずホスト型ツール検索を使ってください。読み込むツールをアプリケーションが動的に決める必要がある場合、Responses API はクライアント実行型のツール検索もサポートしています。ただし、標準の `Runner` はそのモードを自動実行しません。

```python
from typing import Annotated

from agents import Agent, Runner, ToolSearchTool, tool_namespace
from agents.decorators import tool


@tool(defer_loading=True)
def get_customer_profile(
    customer_id: Annotated[str, "The customer ID to look up."],
) -> str:
    """Fetch a CRM customer profile."""
    return f"profile for {customer_id}"


@tool(defer_loading=True)
def list_open_orders(
    customer_id: Annotated[str, "The customer ID to look up."],
) -> str:
    """List open orders for a customer."""
    return f"open orders for {customer_id}"


crm_tools = tool_namespace(
    name="crm",
    description="CRM tools for customer lookups.",
    tools=[get_customer_profile, list_open_orders],
)


agent = Agent(
    name="Operations assistant",
    model="gpt-6.2-sol",
    instructions="Load the crm namespace before using CRM tools.",
    tools=[*crm_tools, ToolSearchTool()],
)

result = await Runner.run(agent, "Look up customer_42 and list their open orders.")
print(result.final_output)
```

注意点:

-   ホスト型ツール検索は、OpenAI Responses モデルでのみ利用できます。
-   エージェントに遅延読み込みの対象を設定する場合は、`ToolSearchTool()` を 1 つだけ追加してください。
-   検索対象には `@function_tool(defer_loading=True)`、`tool_namespace(name=..., description=..., tools=[...])`、`HostedMCPTool(tool_config={..., "defer_loading": True})` が含まれます。
-   遅延読み込みの対象となる関数ツールは、`ToolSearchTool()` と組み合わせる必要があります。名前空間のみを使う構成では、モデルが必要に応じて適切なグループを読み込めるように、`ToolSearchTool()` を使用することもできます。
-   `tool_namespace()` は、`FunctionTool` インスタンスを共通の名前空間名と説明のもとにまとめます。`crm`、`billing`、`shipping` など、関連するツールが多数ある場合は、通常、この方法が最適です。
-   OpenAI の公式ベストプラクティスは、[可能な限り名前空間を使用する](https://developers.openai.com/api/docs/guides/tools-tool-search#use-namespaces-where-possible)ことです。
-   可能であれば、多数の関数を個別に遅延読み込みの対象とするよりも、名前空間やホスト型 MCP サーバーを使ってください。通常、モデルがツールを大まかな分類から探しやすくなり、トークンもより節約できます。
-   同じ名前空間に、すぐに呼び出せるツールと遅延読み込みの対象となるツールを混在させることができます。`defer_loading=True` のないツールは引き続きすぐに呼び出せますが、同じ名前空間内の遅延読み込み対象ツールはツール検索を通じて読み込まれます。
-   目安として、各名前空間は小さく保ち、関数の数は 10 個未満にするのが理想的です。
-   名前を指定する `tool_choice` では、名前空間名だけを指定したり、遅延読み込みでしか使えないツールを指定したりすることはできません。`auto`、`required`、または実際に呼び出せるトップレベルのツール名を使用してください。
-   `ToolSearchTool(execution="client")` は Responses のオーケストレーションを手動で行うためのものです。モデルがクライアント実行型の `tool_search_call` を出力すると、標準の `Runner` はそれを実行せずに例外を送出します。
-   ツール検索のアクティビティは、[`RunResult.new_items`](results.md#new-items) と [`RunItemStreamEvent`](streaming.md#run-item-event-names) に専用のアイテム型とイベント型で表示されます。
-   名前空間単位の読み込みとトップレベルのツールの遅延読み込みの両方について、実行可能な完全なコード例は `examples/tools/tool_search.py` を参照してください。
-   公式プラットフォームガイド: [ツール検索](https://developers.openai.com/api/docs/guides/tools-tool-search)。

### プログラムによるツール呼び出し {#programmatic-tool-calling}

プログラムによるツール呼び出しを使うと、対応する OpenAI Responses モデルは、対象のツールを呼び出して出力をまとめ、1 つの結果をモデルに返す JavaScript を生成できます。ツールを呼び出すたびにモデルとのやり取りを挟まずに、ループ、分岐、並列呼び出し、中間計算を行うと効率が上がる、範囲の明確なワークフローに適しています。

生成されたプログラムは、毎回新しいホスト型 V8 環境で実行されます。Node.js の API、ファイルシステム、ネットワークにはアクセスできず、プロセスも永続化されません。プログラムは、明示的に許可したツールとのみやり取りできます。

```python
from pydantic import BaseModel

from agents import (
    Agent,
    ModelSettings,
    ProgrammaticToolCallingTool,
    Runner,
)
from agents.decorators import tool


class InventoryOutput(BaseModel):
    sku: str
    available_units: int


@tool(allowed_callers=["programmatic"])
def get_inventory(sku: str) -> InventoryOutput:
    return InventoryOutput(sku=sku, available_units=42)


agent = Agent(
    name="Inventory planner",
    model="gpt-6.2-sol",
    model_settings=ModelSettings(tool_choice="programmatic_tool_calling"),
    tools=[get_inventory, ProgrammaticToolCallingTool()],
)

result = Runner.run_sync(agent, "Check inventory for desk-lamp and summarize it.")
print(result.final_output)
```

注意点:

-   プログラムによるツール呼び出しは、対応する OpenAI Responses モデルでのみ利用できます。`ProgrammaticToolCallingTool()` と `tool_choice="programmatic_tool_calling"` は、Chat Completions モデルや Responses 以外のバックエンドでは拒否されます。
-   エージェントに追加できる `ProgrammaticToolCallingTool()` は最大 1 つです。また、エージェントは、プログラムから呼び出し可能なツールを 1 つ以上公開するか、名前空間、遅延読み込みの対象となる関数、または遅延読み込みの対象となるホスト型 MCP サーバーを検索対象とする `ToolSearchTool()` を公開する必要があります。検索対象のない `ToolSearchTool()` 単体の構成は拒否されます。
-   `allowed_callers` は、ツールをどのように呼び出せるかを制御します。省略すると、モデルからの直接呼び出しのみが許可されます。プログラムからの呼び出しのみに制限するには `["programmatic"]` を、両方を許可するには `["direct", "programmatic"]` を使用します。
-   プログラムからの呼び出しを許可できる SDK のツールタイプは、`FunctionTool`、`CustomTool`、`ShellTool`、`ApplyPatchTool`、`HostedMCPTool`、`CodeInterpreterTool` です。関数ツール、カスタムツール、シェルツール、パッチ適用ツールでは、`allowed_callers` を直接指定できます。ホスト型 MCP と Code Interpreter では、`allowed_callers` を `tool_config` 内で設定します。
-   `@function_tool(allowed_callers=[...])` では、Pydantic モデル、TypedDict、データクラスなどの構造化された戻り値の型アノテーションから、厳密なオブジェクト出力スキーマが自動的に生成されます。戻り値は、プログラムに返される前に、そのスキーマに照らして検証されます。関数に使用可能な型アノテーションがない場合は `output_type=...` を使用します。すでに厳密なオブジェクトスキーマがある場合は、より低レベルで直接指定できる `output_json_schema={...}` を使用します。`output_type` と `output_json_schema` は併用できません。戻り値の型アノテーションが `str`、`Any`、`None` のいずれかの場合、出力スキーマは生成されません。プログラムからの呼び出しにスキーマが適用される場合、デフォルトのエラーフォーマッターは無効になります。これは、フォーマッターが返す自由形式のテキストが出力スキーマに適合しないためです。そのため、スキーマに準拠した JSON を返すカスタムの `failure_error_function` を指定しない限り、ハンドラーの例外はそのまま伝播します。
-   プログラムから呼び出される SDK ツールにも、通常の Runner ライフサイクルが適用されます。ツールの入出力ガードレール、フック、タイムアウト、同時実行数の上限、承認、セッション、`RunState` の一時停止と再開は引き続き機能します。また、SDK は各子呼び出しと、その呼び出し元プログラムとの関係を保持します。
-   `ProgrammaticToolCallingTool()` が指定されている場合、プログラムがまだ実行されていなくても、モデルへのリクエストの再試行には、より厳格な安全基準が適用されます。SDK は、これらのリクエストについて、プロバイダー側の再試行と、WebSocket で最初のイベントを受信する前の再試行を無効にします。Runner の再試行ポリシーは、リクエストの再送が安全だとプロバイダーからの通知に明記されている場合にのみ再試行します。`retry_policies.network_error()` だけでは、この制約を上書きできません。
-   承認が重要なツールや影響の大きいツールは、通常、直接呼び出しのままにしておく方が適しています。そうすれば、各アクションがより大きなプログラムの一部になる前に、人が確認できます。プログラムからの呼び出しが承認待ちで一時停止した場合は、`RunState` を通じて中断を解消し、通常どおり元の実行を再開してください。
-   プログラムによるツール呼び出しは、[ホスト型ツール検索](#hosted-tool-search)と組み合わせることができます。生成されたプログラムが遅延読み込みの対象となるツールを呼び出すには、モデルが先にそのツールを読み込む必要があります。
-   `program` アイテムと、プログラムから行われる通常の子ツール呼び出しは、[`ToolCallItem`][agents.items.ToolCallItem] エントリーとして表示されます。対応する `program_output` は、[`ToolCallOutputItem`][agents.items.ToolCallOutputItem] として表示されます。ホスト型 MCP の承認リクエストとツールカタログには、代わりに専用の MCP アイテムとストリームイベントが使われます。確認方法の詳細については、[実行結果](results.md#new-items)と[ストリーミング](streaming.md#run-item-event-names)を参照してください。
-   並行処理を使った在庫計画の完全なコード例は、`examples/tools/programmatic_tool_calling.py` を参照してください。
-   公式プラットフォームガイド: [プログラムによるツール呼び出し](https://developers.openai.com/api/docs/guides/tools-programmatic-tool-calling)。

### ホスト型コンテナでのシェルとスキル {#hosted-container-shell-skills}

`ShellTool` は、OpenAI がホストするコンテナでの実行もサポートしています。モデルに、ローカルランタイムではなく管理されたコンテナでシェルコマンドを実行させたい場合は、このモードを使用します。

```python
from agents import Agent, Runner, ShellTool, ShellToolSkillReference

csv_skill: ShellToolSkillReference = {
    "type": "skill_reference",
    "skill_id": "skill_698bbe879adc81918725cbc69dcae7960bc5613dadaed377",
    "version": "1",
}

agent = Agent(
    name="Container shell agent",
    model="gpt-6.2-sol",
    instructions="Use the mounted skill when helpful.",
    tools=[
        ShellTool(
            environment={
                "type": "container_auto",
                "network_policy": {"type": "disabled"},
                "skills": [csv_skill],
            }
        )
    ],
)

result = await Runner.run(
    agent,
    "Use the configured skill to analyze CSV files in /mnt/data and summarize totals by region.",
)
print(result.final_output)
```

既存のコンテナを以降の実行で再利用するには、`environment={"type": "container_reference", "container_id": "cntr_..."}` を設定します。

注意点:

-   ホスト型シェルは、Responses API のシェルツールを通じて利用できます。
-   `container_auto` はリクエスト用にコンテナをプロビジョニングし、`container_reference` は既存のコンテナを再利用します。
-   `container_auto` には、`file_ids` と `memory_limit` を含めることもできます。
-   `environment.skills` は、スキルへの参照とインラインのスキルバンドルを受け付けます。
-   ホスト型環境では、`ShellTool` に `executor`、`needs_approval`、`on_approval` を設定しないでください。
-   `network_policy` は、`disabled` モードと `allowlist` モードをサポートしています。
-   許可リストモードでは、`network_policy.domain_secrets` を使って、特定のドメインに限定されたシークレットを名前で指定して注入できます。
-   完全なコード例は、`examples/tools/container_shell_skill_reference.py` と `examples/tools/container_shell_inline_skill.py` を参照してください。
-   OpenAI のプラットフォームガイド: [シェル](https://platform.openai.com/docs/guides/tools-shell)と[スキル](https://platform.openai.com/docs/guides/tools-skills)。

## ローカルランタイムツール {#local-runtime-tools}

ローカルランタイムツールは、モデルによるレスポンス生成の外部で実行されます。いつ呼び出すかはモデルが判断しますが、実際の処理はアプリケーションまたは設定済みの実行環境が行います。

`ComputerTool` と `ApplyPatchTool` には、常にユーザー自身が用意するローカル実装が必要です。`ShellTool` は両方の実行モードに対応しています。管理された環境で実行する場合は上記のホスト型コンテナの設定を、コマンドを自分のプロセス内で実行する場合は以下のローカルランタイムの設定を使用してください。

ローカルランタイムツールを使うには、以下の実装を用意する必要があります。

-   [`ComputerTool`][agents.tool.ComputerTool]: GUI やブラウザーの操作を自動化するには、[`Computer`][agents.computer.Computer] または [`AsyncComputer`][agents.computer.AsyncComputer] インターフェースを実装します。
-   [`ShellTool`][agents.tool.ShellTool]: ローカル実行とホスト型コンテナでの実行の両方に対応する最新のシェルツールです。
-   [`LocalShellTool`][agents.tool.LocalShellTool]: 従来のローカルシェル連携です。
-   [`ApplyPatchTool`][agents.tool.ApplyPatchTool]: 差分をローカルで適用するには、[`ApplyPatchEditor`][agents.editor.ApplyPatchEditor] を実装します。`ApplyPatchOperation.call_id` が利用できる場合は、それを使用して、エディターの操作を、その操作を含むツール呼び出しに関連付けます。
-   ローカルシェルのスキルは `ShellTool(environment={"type": "local", "skills": [...]})` で利用できます。

シェルアクションに有限のタイムアウトを設定するには、ミリ秒単位の正の整数を指定します。0 の意味は実行処理の実装によって異なるため、SDK はローカルの `ShellTool` 実行処理を呼び出す前に、`0` と `None` のどちらも「明示的なタイムアウト指定なし」として扱います。これらのいずれにも該当しない値は、実行処理が呼び出される前に拒否されます。この取り扱いはタイムアウトフィールドに限られます。`max_output_length=0` は、キャプチャされた出力を空にする指定として引き続きサポートされます。

### ローカルシェルとファイル編集の承認 {#approval-for-local-shell-and-file-edits}

ローカルの `ShellTool` と `ApplyPatchTool` のデフォルトは `needs_approval=False` です。この設定では、SDK は承認を求めずにアプリケーションのエグゼキューターやエディターを呼び出せます。コマンドの実行場所やファイルの変更先はアプリケーションの実装で決まります。必要なリソースへのアクセス権限や分離は、その実装で強制してください。SDK の承認機能はサンドボックスを提供しません。

レビューが必要なコマンドやファイル編集については、ツールに `needs_approval=True` を設定するか、承認が必要な呼び出しに対して `True` を返す呼び出し可能なポリシーを指定します。`on_approval` コールバックがない場合、実行はエグゼキューターやエディターを呼び出す前に一時停止し、保留中のリクエストが `result.interruptions` に返されます。`RunState` を通じて各リクエストを承認または拒否し、[人による確認のガイド](human_in_the_loop.md)の手順に沿って実行を再開してください。

アプリケーションコードでその場で判断するには、`needs_approval` と `on_approval` の両方を設定します。SDK が `on_approval` を呼び出すのは、呼び出しに承認が必要で、まだ承認可否が決まっていない場合に限られます。コールバックを設定するだけでは、承認は有効になりません。CLI での確認プロンプトについては `examples/tools/shell.py` を、手動での中断処理については `examples/tools/shell_human_in_the_loop.py` を参照してください。一方、`examples/tools/apply_patch.py` の例では、ファイルを変更する前にエディター内で確認を求めます。

ローカルの `ShellTool` と `ApplyPatchTool` に対する永続的な判断は、同じ種類と名前のツールを持つ別のエージェントへのハンドオフや、同じ `RunContextWrapper` を再利用する別の実行にも引き継がれることがあります。エグゼキューターやエディターの権限が異なる場合は呼び出しごとに判断し、異なる実行権限で新しい実行を開始する場合は新しいラッパーを使用してください。呼び出しごとの判断や再開時のコンテキストの上書きで保存済みの承認が消去されない理由など、詳細は[承認の適用範囲に関する注意事項](human_in_the_loop.md#how-the-approval-flow-works)を参照してください。

サンドボックスポリシーを強制するエグゼキューターを使う場合など、アプリケーションで意図的に自動実行を許可する場合は、`needs_approval=False` を維持してください。ホスト型のシェル環境では、SDK のローカル用設定 `needs_approval` と `on_approval` はサポートされません。

### `apply_diff` によるファイル編集のプレビュー {#preview-file-edits-with-apply_diff}

`ApplyPatchEditor` で [`apply_diff`][agents.apply_diff.apply_diff] を使用する場合は、変更を保存する前に、返されたテキストを元のファイルと比較してください。`apply_diff` は `@@` ヘッダーを使ってテキストを検索します。同じヘッダーがファイル内の複数の行に一致する場合、パッチの適用に成功しても、意図しない関数が変更されることがあります。

パッチの 1 つのハンクには、元のファイル内で 1 か所だけに一致するよう、十分な数の連続した行を含めてください。たとえば、複数の関数に `return 5` が含まれている場合は、対象の関数の宣言とそこから変更箇所までの行を、`@@` の下に変更されないテキストとして含めます。変更されない各行の先頭には半角スペースを 1 つ付け、インデントも含めて元のテキストをそのままコピーしてください。

```diff
@@
 def read_timeout():
-    return 5
+    return 10
```

### ComputerTool と Responses のコンピュータツール {#computertool-and-the-responses-computer-tool}

`ComputerTool` は引き続きローカルのハーネスです。アプリケーション側で [`Computer`][agents.computer.Computer] または [`AsyncComputer`][agents.computer.AsyncComputer] の実装を用意し、SDK がそのハーネスをOpenAI Responses API のコンピュータツール用インターフェースに対応付けます。

以下の例では、[`gpt-6.1-terra`](https://developers.openai.com/api/docs/models/gpt-6.1-terra) を使ってスクリーンショットを解釈し、ブラウザーで実行する操作を選びます。`model` を省略すると、[設定済みまたは組み込みのデフォルト](models/index.md#computertool-model-selection)を使用できます。選択したモデルがコンピュータ操作に対応していることを確認してください。

一般提供 (GA) のコンピュータツールに対応するモデルに対しては、SDK は `{"type": "computer"}` を送信します。旧モデルの `computer-use-preview` へのリクエストでは、引き続きプレビュー版のペイロード `{"type": "computer_use_preview", "environment": ..., "display_width": ..., "display_height": ...}` を送信します。これは、プラットフォームの [`computer-use-preview` からの移行](https://developers.openai.com/api/docs/guides/tools-computer-use-integration#migration-from-computer-use-preview)に対応しています。

- モデル: `computer-use-preview` -> `gpt-6.1-terra`
- ツールセレクター: `computer_use_preview` -> `computer`
- コンピュータ呼び出しの形式: `computer_call` ごとに 1 つの `action` -> `computer_call` 上にまとめられた `actions[]`
- 切り詰め: プレビュー経路では `ModelSettings(truncation="auto")` が必須 -> GA 経路では不要

SDK は Responses リクエストで指定されたモデルに基づいて、コンピュータツールのペイロードを選択します。

[`ComputerTool`][agents.tool.ComputerTool] がある場合、`tool_choice="computer"`、`"computer_use"`、`"computer_use_preview"` はすべて受け付けられ、リクエストで実際に使用されるモデルに対応する組み込みセレクターに正規化されます。`ComputerTool` がない場合、これらの文字列は通常の関数名として扱われます。

この違いは、`ComputerTool` が [`ComputerProvider`][agents.tool.ComputerProvider] ファクトリーを利用する場合に重要です。GA 版の `computer` ペイロードはシリアライズ時に `environment` や画面サイズを必要としないため、ファクトリーが `Computer` または `AsyncComputer` のインスタンスを生成する前にシリアライズできます。一方、プレビュー互換のシリアライズでは、SDK が `environment`、`display_width`、`display_height` を送信できるよう、`Computer` または `AsyncComputer` のインスタンスをあらかじめ取得しておく必要があります。

実行時には、どちらの経路でも同じローカルハーネスを使用します。プレビュー版のレスポンスは、単一の `action` を含む `computer_call` アイテムを返します。GA 版のレスポンスは、複数の `actions[]` をまとめて返すことができ、SDK はそれらを順に実行してから、スクリーンショットの `computer_call_output` アイテムを生成します。Playwright ベースの実行可能なハーネスについては、`examples/tools/computer_use.py` を参照してください。

```python
from agents import Agent, ApplyPatchTool, ComputerTool, ShellTool
from agents.computer import AsyncComputer
from agents.editor import ApplyPatchResult, ApplyPatchOperation, ApplyPatchEditor


class NoopComputer(AsyncComputer):
    environment = "browser"
    dimensions = (1024, 768)

    async def screenshot(self):
        return ""

    async def click(self, x, y, button): ...
    async def double_click(self, x, y): ...
    async def scroll(self, x, y, scroll_x, scroll_y): ...
    async def type(self, text): ...
    async def wait(self): ...
    async def move(self, x, y): ...
    async def keypress(self, keys): ...
    async def drag(self, path): ...


class NoopEditor(ApplyPatchEditor):
    async def create_file(self, op: ApplyPatchOperation):
        return ApplyPatchResult(status="completed")

    async def update_file(self, op: ApplyPatchOperation):
        return ApplyPatchResult(status="completed")

    async def delete_file(self, op: ApplyPatchOperation):
        return ApplyPatchResult(status="completed")


async def run_shell(request):
    return "shell output"


agent = Agent(
    name="Local tools agent",
    tools=[
        ShellTool(executor=run_shell),
        ApplyPatchTool(editor=NoopEditor()),
        ComputerTool(computer=NoopComputer()),
    ],
    # Optional: omit this argument to use the configured or built-in default model.
    model="gpt-6.1-terra",
)
```

#### 保留中のコンピュータ安全性チェック {#pending-computer-safety-checks}

Responses API は、アプリケーションによる確認が必要な懸念事項を示すため、`computer_call` に `pending_safety_checks` を含めることがあります。各チェックには `id` があり、懸念の種類や詳細を示すオプションのフィールド `code` と `message` が含まれることもあります。これらのチェックは API から返され、Agents SDK がコールバックに渡します。`pending_safety_checks` と `acknowledged_safety_checks` については [Responses API リファレンス](https://developers.openai.com/api/reference/resources/responses/methods/create)を、アプリケーション側で講じるべき対策については[コンピュータ操作の安全性ガイダンス](https://developers.openai.com/api/docs/guides/tools-computer-use#run-safely)を参照してください。

フラグが付いたコンピュータ呼び出しの続行可否を判断するには、[`ComputerTool.on_safety_check`][agents.tool.ComputerTool.on_safety_check] を設定してください。SDK は、呼び出しに保留中のチェックが含まれる場合に限り、その呼び出しの操作を実行する前にこのコールバックを呼び出します。

コールバックは [`ComputerToolSafetyCheckData`][agents.tool.ComputerToolSafetyCheckData] を 1 件ずつ受け取ります。そのチェックを承認するには `True` を返します。`False` を返すと、呼び出しの操作やスクリーンショットの取得が実行される前に [`UserError`][agents.exceptions.UserError] が発生します。コールバックが設定されている場合、SDK は報告されたすべてのチェックの承認を求めます。コールバックは同期関数でも非同期関数でも構いません。

`on_safety_check` を省略すると、SDK はチェックを未承認のまま実行を続けます。SDK が自動で人に確認を求めることはありません。フラグが付いた呼び出しのレビューがアプリケーションで必要な場合は、コールバックを明示的に設定してください。たとえば、次の保守的なポリシーでは、フラグが付いた呼び出しをすべて拒否します。

```python
from agents import AsyncComputer, Computer, ComputerTool
from agents.tool import ComputerToolSafetyCheckData


def reject_flagged_call(data: ComputerToolSafetyCheckData) -> bool:
    return False


def computer_tool_with_safety_checks(computer: Computer | AsyncComputer) -> ComputerTool:
    return ComputerTool(computer=computer, on_safety_check=reject_flagged_call)
```

レビューを経た呼び出しを許可するには、`reject_flagged_call` を、`data.safety_check` と提案された `data.tool_call` をアプリケーションのレビュー担当者に提示し、判断を待ってその結果を返すコールバックに置き換えてください。不明なチェックコードもレビューの対象にしてください。

保留中のチェックがないコンピュータ呼び出しでは、このコールバックは呼び出されません。すべてのコンピュータ操作に適用すべきポリシーは、コンピュータハーネスで強制してください。人の判断を求める場合は、コールバックがそのやり取りを行い、判断結果を返す必要があります。SDK は `RunResult.interruptions` に値を設定せず、[人による確認](human_in_the_loop.md)で説明している一時停止と再開のフローも使用しません。

## 関数ツール {#function-tools}

任意の Python 関数をツールとして使用できます。Agents SDK がツールを自動的に設定します。

- ツール名には Python 関数の名前が使われます (別の名前を指定することもできます)。
- ツールの説明は関数の docstring から取得されます (別の説明を指定することもできます)。
- ツールの入力スキーマは関数の引数から自動生成されます。
- 無効にしていない限り、各入力の説明は docstring から取得されます。

`@tool` で作成したツールでは、読み取り専用の `__wrapped__` 属性を介して元の Python の呼び出し可能オブジェクトにアクセスできます。これは調査やテストに役立ちますが、直接呼び出すと、スキーマ検証、コンテキストの注入、ガードレール、タイムアウト、失敗時の処理、トレーシングなど、ツールの実行時処理がすべてスキップされます。手動で作成した `FunctionTool` インスタンスでは、`__wrapped__` は公開されません。

関数シグネチャの抽出には Python の `inspect` モジュール、docstring の解析には [`griffe`](https://mkdocstrings.github.io/griffe/)、スキーマの作成には `pydantic` を使用します。

OpenAI Responses モデルを使用する場合、`@function_tool(defer_loading=True)` は `ToolSearchTool()` によって読み込まれるまで関数ツールを非表示にします。[`tool_namespace()`][agents.tool.tool_namespace] を使って、関連する関数ツールをまとめることもできます。設定手順の全体と制約については、[ホスト型ツール検索](#hosted-tool-search)を参照してください。

```python
import json

from typing_extensions import TypedDict, Any

from agents import Agent, FunctionTool, RunContextWrapper
from agents.decorators import tool


class Location(TypedDict):
    lat: float
    long: float


@tool  # (1)!
async def fetch_weather(location: Location) -> str:
    # (2)!
    """Fetch the weather for a given location.

    Args:
        location: The location to fetch the weather for.
    """
    # In real life, we'd fetch the weather from a weather API
    return "sunny"


@tool(name_override="fetch_data")  # (3)!
def read_file(ctx: RunContextWrapper[Any], path: str, directory: str | None = None) -> str:
    """Read the contents of a file.

    Args:
        path: The path to the file to read.
        directory: The directory to read the file from.
    """
    # In real life, we'd read the file from the file system
    return "<file contents>"


agent = Agent(
    name="Assistant",
    tools=[fetch_weather, read_file],  # (4)!
)

for tool in agent.tools:
    if isinstance(tool, FunctionTool):
        print(tool.name)
        print(tool.description)
        print(json.dumps(tool.params_json_schema, indent=2))
        print()
```

1. 関数の引数には任意の Python の型を使用でき、関数は同期でも非同期でも構いません。
2. docstring がある場合は、関数と引数の説明の取得に使用されます。
3. 関数はオプションで、実行コンテキストを最初の引数として受け取れます。ツール名や説明、docstring のスタイルなどを上書きすることもできます。
4. デコレートした関数をツールのリストに渡せます。

??? note "展開して出力を表示"

    ```
    fetch_weather
    Fetch the weather for a given location.
    {
    "$defs": {
      "Location": {
        "properties": {
          "lat": {
            "title": "Lat",
            "type": "number"
          },
          "long": {
            "title": "Long",
            "type": "number"
          }
        },
        "required": [
          "lat",
          "long"
        ],
        "title": "Location",
        "type": "object"
      }
    },
    "properties": {
      "location": {
        "$ref": "#/$defs/Location",
        "description": "The location to fetch the weather for."
      }
    },
    "required": [
      "location"
    ],
    "title": "fetch_weather_args",
    "type": "object"
    }

    fetch_data
    Read the contents of a file.
    {
    "properties": {
      "path": {
        "description": "The path to the file to read.",
        "title": "Path",
        "type": "string"
      },
      "directory": {
        "anyOf": [
          {
            "type": "string"
          },
          {
            "type": "null"
          }
        ],
        "default": null,
        "description": "The directory to read the file from.",
        "title": "Directory"
      }
    },
    "required": [
      "path"
    ],
    "title": "fetch_data_args",
    "type": "object"
    }
    ```

### 非同期関数ツールのデコレーション {#decorating-an-async-function-tool}

ツールの結果として `<coroutine object ...>` のようなテキストがモデルに渡る場合は、デコレーターを確認してください。`functools.wraps` は、SDK が入力スキーマに使用するシグネチャを保持します。通常の同期ラッパーがコルーチンを返す場合、SDK はそれを await しません。そのため、ツール本体が実行されず、コルーチンの文字列表現がモデルに渡ることがあります。

`@tool` (または `@function_tool`) は最も外側に置いてください。ラッパーは `async def` で定義し、ツール関数を await します。このデコレーターは、呼び出し元が空白だけではない都市名を指定したことを確認します。

```python
import functools

from agents.decorators import tool


def require_city(func):
    @functools.wraps(func)
    async def wrapper(city: str):
        if not city.strip():
            raise ValueError("A city is required.")
        return await func(city)

    return wrapper


@tool
@require_city
async def weather_for_city(city: str) -> str:
    return f"sunny in {city}"
```

`city="Tokyo"` の場合、モデルには `sunny in Tokyo` が渡ります。ラッパーがトランザクションを開始する場合は、そのトランザクションの中で関数を await し、ツールの実行中はトランザクションが開いたままになるようにしてください。

非同期ラッパーはイベントループ上で実行されます。ブロッキング処理をワーカースレッドで安全に実行できる場合は、`asyncio.to_thread` を使ってイベントループの外に移してください。

### バックグラウンドでの予約保存 {#save-a-booking-in-the-background}

[エージェントループ](running_agents.md#the-agent-loop)は、非同期関数ツールの処理が終わるまで待機します。データベースへの書き込みが完了する前に会議の予約確定を伝えるには、書き込み処理をワーカーに移します。ツールはカレンダー側で予約が確定するのを待ってから、永続性のあるキューに保存ジョブを送信します。

[バックグラウンド予約の例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/background_booking.py)では、キューはジョブを受け付けますが、ツールは応答を待っている間にタイムアウトします。それでも、ツールは予約が確定したことを報告します。アプリケーションは元のイベントを保留状態のまま保持し、保存ジョブだけを再試行します。ワーカーはカレンダー ID とイベント ID の組み合わせをデータベースの一意キーとして使用します。最初の配信でも再配信でも、同じ行が更新されます。

データベースの一意キーでは、カレンダーに同じイベントが重複して作成されることを防げません。カレンダーを呼び出す前に、リクエスト ID を 1 つ発行し、承認済みの予約内容とともに保存してください。同じ予約を再試行する場合は、その ID を再利用します。カレンダー側でリクエスト ID ごとにイベントが最大 1 件しか作成されないことを保証できない場合は、[再試行前に処理結果を照合](human_in_the_loop.md#recovering-after-a-crash)してください。

### 関数ツールからの画像やファイルの返却 {#returning-images-or-files-from-function-tools}

関数ツールの出力として、テキストに加え、画像やファイルを 1 つ以上返すことができます。次のいずれかを返してください。

- 画像: [`ToolOutputImage`][agents.tool.ToolOutputImage] (または TypedDict 版の [`ToolOutputImageDict`][agents.tool.ToolOutputImageDict])
- ファイル: [`ToolOutputFileContent`][agents.tool.ToolOutputFileContent] (または TypedDict 版の [`ToolOutputFileContentDict`][agents.tool.ToolOutputFileContentDict])
- テキスト: 文字列、文字列に変換できるオブジェクト、または [`ToolOutputText`][agents.tool.ToolOutputText] (もしくは TypedDict 版の [`ToolOutputTextDict`][agents.tool.ToolOutputTextDict])

### カスタム関数ツール {#custom-function-tools}

Python 関数をツールとして使わず、[`FunctionTool`][agents.tool.FunctionTool] を直接作成することもできます。その場合は、以下を指定する必要があります。

- `name`
- `description`
- `params_json_schema`: 引数の JSON スキーマです。
- `on_invoke_tool`: [`ToolContext`][agents.tool_context.ToolContext] と JSON 文字列形式の引数を受け取り、ツールの出力 (テキスト、構造化されたツール出力オブジェクト、出力のリストなど) を返す非同期関数です。

```python
from typing import Any

from pydantic import BaseModel

from agents import RunContextWrapper, FunctionTool


def do_some_work(data: str) -> str:
    return "done"


class FunctionArgs(BaseModel):
    username: str
    age: int


async def run_function(ctx: RunContextWrapper[Any], args: str) -> str:
    parsed = FunctionArgs.model_validate_json(args)
    return do_some_work(data=f"{parsed.username} is {parsed.age} years old")


tool = FunctionTool(
    name="process_user",
    description="Processes extracted user data",
    params_json_schema=FunctionArgs.model_json_schema(),
    on_invoke_tool=run_function,
)
```

### 引数と docstring の自動解析 {#automatic-argument-and-docstring-parsing}

前述のとおり、関数のシグネチャを自動解析してツールのスキーマを抽出し、docstring を解析してツールと個々の引数の説明を抽出します。以下の点に注意してください。

1. シグネチャの解析には `inspect` モジュールを使用します。型アノテーションから引数の型を取得し、スキーマ全体を表す Pydantic モデルを動的に構築します。Python のプリミティブ型、Pydantic モデル、TypedDict など、ほとんどの型に対応しています。
2. docstring の解析には `griffe` を使用します。対応する docstring 形式は `google`、`sphinx`、`numpy` です。docstring の形式は可能な限り自動検出しますが、`function_tool` の呼び出し時に明示的に指定することもできます。また、`use_docstring_info` を `False` に設定すると、docstring の解析を無効にできます。Google スタイルの docstring では、概要文の直後に空行を挟まずに `Args:`、`Arguments:`、`Params:`、`Parameters:` のいずれかのセクションを置くこともできます。

スキーマ抽出のコードは [`agents.function_schema`][] にあります。

### Pydantic の Field による引数の制約と説明 {#constraining-and-describing-arguments-with-pydantic-field}

Pydantic の [`Field`](https://docs.pydantic.dev/latest/concepts/fields/) を使うと、ツールの引数に制約 (数値の最小値・最大値、文字列の長さやパターンなど) と説明を追加できます。Pydantic と同様、デフォルト値を使う形式 (`arg: int = Field(..., ge=1)`) と `Annotated` 形式 (`arg: Annotated[int, Field(..., ge=1)]`) の両方に対応しています。これらの制約は、生成される JSON スキーマとバリデーションに反映されます。

可変長パラメーターでは、アノテーションは受け取る値の一つひとつを記述します。そのため SDK は、`*args` または `**kwargs` を通じて渡された各値に `Annotated[..., Field(...)]` の制約を適用します。一方、可変長パラメーターを省略した場合は、空のコレクションとして有効です。

SDK は、可変長パラメーター (`*args` または `**kwargs`) のアノテーションに含まれる `Field(description=...)` を無視します。値をまとめて受け取るパラメーター自体を説明するには、関数の docstring にそのパラメーターの項目を記述するか、`Annotated` に文字列を指定します。後者の例は `*scores: Annotated[int, "Exam scores", Field(ge=0, le=100)]` です。docstring の解析が有効で、両方に説明がある場合は、docstring の説明が優先されます。

`**kwargs` の場合は `@tool(strict_mode=False)` を使い、キーワード引数の値を、そのパラメーター名を持つネストされたオブジェクトに指定します。たとえば、`**scores: int` を持つツールは `{"scores": {"exam": 90}}` を受け取ります。

スカラーの位置引数には `*args: T` とアノテーションを付けます。各位置引数の値自体が同じ型の要素からなるタプルである場合は、`*args: tuple[T, ...]` を使います。`*args: tuple[int, str]` のような固定長タプルのアノテーションは、1 つの固定されたタプルの形状では可変長の位置引数列を表現できないため、SDK によって拒否されます。

```python
from typing import Annotated
from pydantic import Field
from agents.decorators import tool


# Default-based form
@tool
def score_a(score: int = Field(..., ge=0, le=100, description="Score from 0 to 100")) -> str:
    return f"Score recorded: {score}"


# Annotated form
@tool
def score_b(
    score: Annotated[int, Field(..., ge=0, le=100, description="Score from 0 to 100")],
) -> str:
    return f"Score recorded: {score}"
```

### 関数ツールのタイムアウト {#function-tool-timeouts}

非同期の関数ツールでは、`@function_tool(timeout=...)` を使って呼び出しごとのタイムアウトを設定できます。

```python
import asyncio
from agents import Agent
from agents.decorators import tool


@tool(timeout=2.0)
async def slow_lookup(query: str) -> str:
    await asyncio.sleep(10)
    return f"Result for {query}"


agent = Agent(
    name="Timeout demo",
    instructions="Use tools when helpful.",
    tools=[slow_lookup],
)
```

タイムアウトに達したときのデフォルトの動作は `timeout_behavior="error_as_result"` で、モデルにタイムアウトメッセージ (`Tool 'slow_lookup' timed out after 2 seconds.` など) を送ります。

タイムアウト時の動作は、次のように設定できます。

-   `timeout_behavior="error_as_result"` (デフォルト): モデルが処理を続けられるように、タイムアウトメッセージを返します。
-   `timeout_behavior="raise_exception"`: [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError] を送出し、実行を失敗させます。
-   `timeout_error_function=...`: `error_as_result` を使う場合のタイムアウトメッセージをカスタマイズします。

```python
import asyncio
from agents import Agent, Runner, ToolTimeoutError
from agents.decorators import tool


@tool(timeout=1.5, timeout_behavior="raise_exception")
async def slow_tool() -> str:
    await asyncio.sleep(5)
    return "done"


agent = Agent(name="Timeout hard-fail", tools=[slow_tool])

try:
    await Runner.run(agent, "Run the tool")
except ToolTimeoutError as e:
    print(f"{e.tool_name} timed out in {e.timeout_seconds} seconds")
```

!!! note

    タイムアウトを設定できるのは、非同期の `@function_tool` ハンドラーのみです。

### 関数ツールのエラー処理 {#handling-errors-in-function-tools}

`@function_tool` で関数ツールを作成するときに、`failure_error_function` を渡すことができます。これは、ツール呼び出しが異常終了した場合に LLM へのエラーレスポンスを生成する関数です。

-   デフォルト (何も渡さない場合) では、`default_tool_error_function` が実行され、エラーが発生したことを LLM に伝えます。
-   独自のエラー処理関数を渡すと、代わりにその関数が実行され、そのレスポンスが LLM に送られます。
-   `None` を明示的に渡すと、ツール呼び出し時のエラーはすべて再送出され、呼び出し元で処理できます。たとえば、モデルが無効な JSON を生成した場合は `ModelBehaviorError`、コードが異常終了した場合は `UserError` などが送出されます。

```python
from agents import RunContextWrapper
from agents.decorators import tool
from typing import Any


def my_custom_error_function(context: RunContextWrapper[Any], error: Exception) -> str:
    """A custom function to provide a user-friendly error message."""
    print(f"A tool call failed with the following error: {error}")
    return "An internal server error occurred. Please try again later."


@tool(failure_error_function=my_custom_error_function)
def get_user_profile(user_id: str) -> str:
    """Fetches a user profile from a mock API.
    This function demonstrates a 'flaky' or failing API call.
    """
    if user_id == "user_123":
        return "User profile for user_123 successfully retrieved."
    else:
        raise ValueError(
            f"Could not retrieve profile for user_id: {user_id}. API returned an error."
        )
```

`FunctionTool` オブジェクトを手動で作成する場合は、`on_invoke_tool` 関数内でエラーを処理する必要があります。

### LangChain の Runnable が返す引用の保持 {#preserve-citations-from-a-langchain-runnable}

回答と引用を生成する LangChain の Runnable を、1 つの関数ツールでラップします。[LangChain の引用のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/langchain_citations.py) では、元の質問を[ローカルコンテキスト](context.md#local-context) を通じて渡します。エージェントは検索ツールの使用を必須とします。[`tool_use_behavior="stop_on_first_tool"`](agents.md#tool-use-behavior) は、モデルを再度呼び出すことなく結果を返します。

チェーンを使うには、`await ask(Search(question, rag_chain.astream, on_text), model)` を呼び出します。ツールは、[`astream`](https://reference.langchain.com/python/langchain-core/runnables/base/Runnable/astream) から新しい回答テキストの断片を受け取るたびに、`on_text` プレビューコールバックへ転送します。Runnable が結果全体を一度に返す場合、コールバックは回答全体を一度に受け取ります。[`Runner.run_streamed()`](streaming.md#choose-what-to-show-users) は、関数ツール内部のテキストをストリーミングしません。

ツールでは `failure_error_function=None` を設定しているため、アプリケーションが結果を解析する前に、検索エラーがアプリケーションに伝わります。実行が成功し、レスポンスが引用のスキーマに適合したことを確認してから、最終回答を表示してください。どちらか一方でも失敗した場合は、プレビューを破棄してください。スキーマの検証では、引用先のページが回答の根拠になっているかどうかは判断できません。

Runnable に会話履歴が必要な場合は、その履歴を Runnable の入力として渡してください。SDK の[セッション](sessions/index.md) は、エージェントの履歴を管理します。このコード例では、現在の質問だけを Runnable に送ります。

## Agents as tools {#agents-as-tools}

ワークフローによっては、制御を別のエージェントに引き渡すのではなく、中央のエージェントが複数の専門エージェントを統括する方が適しています。これは、エージェントをツールとして扱うことで実現できます。

```python
import asyncio

from agents import Agent, Runner

spanish_agent = Agent(
    name="Spanish agent",
    instructions="You translate the user's message to Spanish",
)

french_agent = Agent(
    name="French agent",
    instructions="You translate the user's message to French",
)

orchestrator_agent = Agent(
    name="orchestrator_agent",
    instructions=(
        "You are a translation agent. You use the tools given to you to translate. "
        "If asked for multiple translations, you call the relevant tools."
    ),
    tools=[
        spanish_agent.as_tool(
            tool_name="translate_to_spanish",
            tool_description="Translate the user's message to Spanish",
        ),
        french_agent.as_tool(
            tool_name="translate_to_french",
            tool_description="Translate the user's message to French",
        ),
    ],
)


async def main():
    result = await Runner.run(orchestrator_agent, input="Say 'Hello, how are you?' in Spanish.")
    print(result.final_output)


if __name__ == "__main__":
    asyncio.run(main())
```

### ツールとして使うエージェントのカスタマイズ {#customizing-tool-agents}

`agent.as_tool` は、エージェントをツールに変換するための便利なメソッドです。`max_turns`、`run_config`、`hooks`、`previous_response_id`、`conversation_id`、`session`、`needs_approval` など、一般的な実行時オプションに対応しています。また、`parameters`、`input_builder`、`include_input_schema` を使った構造化入力にも対応しています。

状態に関するオプションは、ツール呼び出しによって開始されるネストされたエージェントの実行に適用されます。親の実行の会話状態が自動で継承されることはありません。クライアント側で管理する履歴を親とネストされた実行の間で共有するには、両方に同じ `session` を明示的に渡します。`Runner.run` と同様に、ネストされた実行の状態管理には、クライアント側で管理する `session` か、`previous_response_id` または `conversation_id` によるサーバー側で管理する継続処理のいずれかを選択します。

```python
from agents.decorators import tool


@tool
async def run_my_agent() -> str:
    """A tool that runs the agent with custom configs"""

    agent = Agent(name="My agent", instructions="...")

    result = await Runner.run(agent, input="...", max_turns=5, run_config=...)

    return str(result.final_output)
```

### ツールとして使うエージェントの構造化入力 {#structured-input-for-tool-agents}

デフォルトでは、`Agent.as_tool()` は文字列フィールド `input` (`{"input": "..."}`) を 1 つ持つオブジェクトを受け取りますが、`parameters` (Pydantic モデル型またはデータクラス型) を渡すことで、構造化スキーマを公開できます。

その他のオプション:

- `include_input_schema=True` は、生成されるネストされた実行の入力に完全な JSON スキーマを含めます。
- `input_builder=...` を使うと、構造化されたツール引数をネストされたエージェントの入力に変換する方法を自由にカスタマイズできます。
- `RunContextWrapper.tool_input` には、解析済みの構造化ペイロードがネストされた実行のコンテキスト内に格納されます。

```python
from pydantic import BaseModel, Field


class TranslationInput(BaseModel):
    text: str = Field(description="Text to translate.")
    source: str = Field(description="Source language.")
    target: str = Field(description="Target language.")


translator_tool = translator_agent.as_tool(
    tool_name="translate_text",
    tool_description="Translate text between languages.",
    parameters=TranslationInput,
    include_input_schema=True,
)
```

そのまま実行できる完全なコード例は、`examples/agent_patterns/agents_as_tools_structured.py` を参照してください。

### ツールとして使うエージェントの承認 {#approval-gates-for-tool-agents}

`Agent.as_tool(..., needs_approval=...)` は `function_tool` と同じ承認フローを使います。承認が必要な場合は実行が一時停止し、保留中の項目が `result.interruptions` に表示されます。その後、`result.to_state()` を使用し、`state.approve(...)` または `state.reject(...)` を呼び出してから実行を再開します。一時停止から再開までの手順については、[Human-in-the-loop ガイド](human_in_the_loop.md) を参照してください。

### 出力抽出のカスタマイズ {#custom-output-extraction}

`Agent.as_tool()` に `custom_output_extractor` を渡して、管理エージェントが受け取る内容を指定します。この非同期関数は、ネストされた実行結果を受け取り、ツールの出力として文字列を返します。

以下の天気エージェントは、辞書を返すツールを呼び出します。[`ToolCallOutputItem.output`][agents.items.ToolCallOutputItem] には、ツールが返した元の値が格納されます。

抽出関数は、ツールの結果を新しいものから順に確認します。ツールが辞書を返したか JSON テキストを返したかにかかわらず、最初に見つかった JSON オブジェクトを返します。形式が不正なテキスト、リスト、JSON にエンコードできない値はスキップします。該当するオブジェクトが見つからなければ、`"{}"` を返します。

```python
import json

from agents import Agent, RunResult, RunResultStreaming, ToolCallOutputItem
from agents.decorators import tool


@tool
def get_forecast(city: str) -> dict[str, str]:
    """Return a sample forecast for a city."""
    return {"city": city, "forecast": "sunny"}


async def extract_json_payload(run_result: RunResult | RunResultStreaming) -> str:
    for item in reversed(run_result.new_items):
        if not isinstance(item, ToolCallOutputItem):
            continue
        value = item.output
        try:
            if isinstance(value, str):
                value = json.loads(value)
            if isinstance(value, dict):
                return json.dumps(value, allow_nan=False)
        except (TypeError, ValueError):
            continue
    return "{}"


data_agent = Agent(
    name="Weather agent",
    instructions="Call get_forecast for the requested city.",
    tools=[get_forecast],
)
json_tool = data_agent.as_tool(
    tool_name="get_forecast_json",
    tool_description="Return the forecast for a city as a JSON object.",
    custom_output_extractor=extract_json_payload,
)
```

`json_tool` を管理エージェントの `tools` リストに追加します。ここでは、ネストされた実行で使われるツールは `get_forecast` のみです。複数のツールがオブジェクトを返す場合は、`call_id` を使って各結果を対応する [`ToolCallItem`][agents.items.ToolCallItem] と紐付けます。データを共有する前に、`tool_name` を確認し、アプリケーションに必要なフィールドを検証してください。

外側のツールの名前、呼び出し ID、または未加工の引数を取得するには、ネストされた実行結果の [`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation] を参照します。詳しくは、[実行結果ガイド](results.md#agent-as-tool-metadata) を参照してください。

### ネストされたエージェント実行のストリーミング {#streaming-nested-agent-runs}

`as_tool` に `on_stream` コールバックを渡すと、ネストされたエージェントが発行するストリーミングイベントを受け取り、ストリームの完了後に最終出力を返すことができます。

```python
from agents import AgentToolStreamEvent


async def handle_stream(event: AgentToolStreamEvent) -> None:
    # Inspect the underlying StreamEvent along with agent metadata.
    print(f"[stream] {event['agent'].name} :: {event['event'].type}")


billing_agent_tool = billing_agent.as_tool(
    tool_name="billing_helper",
    tool_description="Answer billing questions.",
    on_stream=handle_stream,  # Can be sync or async.
)
```

動作の詳細:

- イベントの種類は `StreamEvent["type"]` と同じで、`raw_response_event`、`run_item_stream_event`、`agent_updated_stream_event` です。
- `on_stream` を指定すると、ネストされたエージェントが自動的にストリーミングモードで実行され、ストリームを最後まで処理してから最終出力が返されます。
- ハンドラーは同期でも非同期でもかまいません。各イベントは到着順にその都度配信されます。
- モデルによるツール呼び出しでツールが実行された場合は `tool_call` が設定されます。直接呼び出した場合は `None` のままになることがあります。
- そのまま実行できる完全なサンプルコードは、`examples/agent_patterns/agents_as_tools_streaming.py` を参照してください。

### ツールの条件付き有効化 {#conditional-tool-enabling}

`is_enabled` パラメーターを使用すると、実行時にエージェントのツールを条件に応じて有効または無効にできます。これにより、コンテキスト、ユーザー設定、実行時の条件に基づいて、LLMが利用できるツールを動的に絞り込めます。

```python
import asyncio
from agents import Agent, AgentBase, Runner, RunContextWrapper
from pydantic import BaseModel


class LanguageContext(BaseModel):
    language_preference: str = "french_spanish"


def french_enabled(ctx: RunContextWrapper[LanguageContext], agent: AgentBase) -> bool:
    """Enable French for French+Spanish preference."""
    return ctx.context.language_preference == "french_spanish"


# Create specialized agents
spanish_agent = Agent(
    name="spanish_agent",
    instructions="You respond in Spanish. Always reply to the user's question in Spanish.",
)

french_agent = Agent(
    name="french_agent",
    instructions="You respond in French. Always reply to the user's question in French.",
)

# Create orchestrator with conditional tools
orchestrator = Agent(
    name="orchestrator",
    instructions=(
        "You are a multilingual assistant. You use the tools given to you to respond to users. "
        "You must call ALL available tools to provide responses in different languages. "
        "You never respond in languages yourself, you always use the provided tools."
    ),
    tools=[
        spanish_agent.as_tool(
            tool_name="respond_spanish",
            tool_description="Respond to the user's question in Spanish",
            is_enabled=True,  # Always enabled
        ),
        french_agent.as_tool(
            tool_name="respond_french",
            tool_description="Respond to the user's question in French",
            is_enabled=french_enabled,
        ),
    ],
)


async def main():
    context = LanguageContext(language_preference="french_spanish")
    result = await Runner.run(orchestrator, "How are you?", context=context)
    print(result.final_output)


asyncio.run(main())
```

`is_enabled` パラメーターには、以下を指定できます。

- **ブール値**: `True` (常に有効) または `False` (常に無効)
- **呼び出し可能な関数**: `(context, agent)` を受け取り、ブール値を返す関数
- **非同期関数**: 複雑な条件判定を行うための非同期関数

無効なツールは実行時にLLMから完全に隠されます。このため、次のような用途に役立ちます。

- リクエストごとにエージェントに提示する機能の制御
- 環境 (開発環境と本番環境) ごとのツールの利用可否の切り替え
- 異なるツール構成の A/B テスト
- 実行時の状態に応じたツールの動的な絞り込み

ローカルで設定された関数ツールについては、ランナーが呼び出しの直前にも `is_enabled` を再評価します。ただし、`is_enabled` が制御するのはツールの表示と呼び出しであり、ツールの引数やアクセス先のリソースに基づく認可の代わりにはなりません。これらの認可チェックはツールの実装内で行うか、必要に応じて[ツール入力のガードレール](guardrails.md#tool-guardrails)や[承認](human_in_the_loop.md)を使用してください。MCPサーバーは、保護された操作の認可を自ら行う必要があります。

関数ツール、MCPツール、ハンドオフに共通のアプリケーションポリシーを適用するパターンについては、[コンテキスト管理](context.md#use-local-context-for-capability-visibility)を参照してください。

## 実験的機能: Codex ツール {#experimental-codex-tool}

`codex_tool` は Codex CLI をラップし、エージェントがツール呼び出し中に、ワークスペース内に限定したタスク (シェルの実行、ファイルの編集、MCPツールの使用) を実行できるようにします。このインターフェースは実験的なもので、変更される可能性があります。

メインエージェントから、現在の実行を継続したまま、範囲を限定したワークスペース内のタスクを Codex に委任する場合に使用します。デフォルトのツール名は `codex` です。カスタム名を指定する場合は、`codex` とするか、`codex_` で始める必要があります。エージェントに複数の Codex ツールを含める場合は、それぞれに一意の名前を指定してください。

```python
from agents import Agent
from agents.extensions.experimental.codex import ThreadOptions, TurnOptions, codex_tool

agent = Agent(
    name="Codex Agent",
    instructions="Use the codex tool to inspect the workspace and answer the question.",
    tools=[
        codex_tool(
            sandbox_mode="workspace-write",
            working_directory="/path/to/repo",
            default_thread_options=ThreadOptions(
                model="gpt-6.2-sol",
                model_reasoning_effort="low",
                network_access_enabled=True,
                web_search_mode="disabled",
                approval_policy="never",
            ),
            default_turn_options=TurnOptions(
                idle_timeout_seconds=60,
            ),
            persist_session=True,
        )
    ],
)
```

まず、以下のオプショングループから設定します。

- 実行範囲: `sandbox_mode` と `working_directory` は、Codex が操作できる範囲を定義します。両方を組み合わせて使用し、作業ディレクトリが Git リポジトリ内にない場合は `skip_git_repo_check=True` を設定します。
- スレッドのデフォルト設定: `default_thread_options=ThreadOptions(...)` では、モデル、推論の労力、承認ポリシー、追加ディレクトリ、ネットワークアクセス、Web 検索モードを設定します。旧来の `web_search_enabled` よりも `web_search_mode` を優先してください。
- ターンのデフォルト設定: `default_turn_options=TurnOptions(...)` では、`idle_timeout_seconds` やオプションのキャンセル用 `signal` など、ターンごとの動作を設定します。
- ツールの入出力: ツール呼び出しには、`{ "type": "text", "text": ... }` または `{ "type": "local_image", "path": ... }` を含む `inputs` 項目が少なくとも 1 つ必要です。`output_schema` を使用すると、Codex に構造化された応答を必須にできます。

スレッドの再利用と永続化は、それぞれ別の設定です。

- `persist_session=True` は、同じツールインスタンスを繰り返し呼び出す際に、同じ Codex スレッドを再利用します。
- `use_run_context_thread_id=True` は、実行コンテキストにスレッド ID を保存し、同じ可変コンテキストオブジェクトを共有する複数の実行間で再利用します。
- スレッド ID は、呼び出しごとの `thread_id`、実行コンテキストに保存されたスレッド ID (有効な場合)、設定済みの `thread_id` オプションの順に優先されます。
- デフォルトの実行コンテキストキーは、`name="codex"` では `codex_thread_id`、`name="codex_<suffix>"` では `codex_thread_id_<suffix>` です。`run_context_thread_id_key` で上書きできます。

実行時の設定:

- 認証: `CODEX_API_KEY` (推奨) または `OPENAI_API_KEY` を設定するか、`codex_options={"api_key": "..."}` を渡します。
- ランタイム: `codex_options.base_url` は CLI のベース URL を上書きします。
- バイナリの解決: CLI のパスを固定するには、`codex_options.codex_path_override` (または `CODEX_PATH`) を設定します。設定しない場合、SDK は `PATH` から `codex` を解決し、見つからなければ同梱のベンダーバイナリにフォールバックします。
- 環境: `codex_options.env` は、サブプロセスの環境を完全に制御します。これを指定すると、サブプロセスは `os.environ` を継承しません。
- ストリームの上限: `codex_options.codex_subprocess_stream_limit_bytes` (または `OPENAI_AGENTS_CODEX_SUBPROCESS_STREAM_LIMIT_BYTES`) は、標準出力および標準エラー出力の読み取り上限を制御します。有効範囲は `65536` から `67108864` までで、デフォルトは `8388608` です。
- ストリーミング: `on_stream` は、スレッドとターンのライフサイクルイベント、および項目イベント (項目の更新: `reasoning`、`command_execution`、`mcp_tool_call`、`file_change`、`web_search`、`todo_list`、`error`) を受け取ります。
- 出力: 結果には `response`、`usage`、`thread_id` が含まれます。使用量は `RunContextWrapper.usage` に加算されます。

リファレンス:

- [Codex ツールの API リファレンス](ref/extensions/experimental/codex/codex_tool.md)
- [ThreadOptions リファレンス](ref/extensions/experimental/codex/thread_options.md)
- [TurnOptions リファレンス](ref/extensions/experimental/codex/turn_options.md)
- そのまま実行できる完全なサンプルコードについては、`examples/tools/codex.py` と `examples/tools/codex_same_thread.py` を参照してください。