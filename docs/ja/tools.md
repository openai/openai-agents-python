---
search:
  exclude: true
---
# ツール

ツールを使うと、エージェントはデータの取得、コードの実行、外部 API の呼び出し、コンピュータ操作などを行えます。SDK は次の 5 つのカテゴリーをサポートしています。

-   OpenAI がホストするツール: モデルに代わって OpenAI のサーバー上で実行されます。
-   ローカル／ランタイム実行ツール: `ComputerTool` と `ApplyPatchTool` は常にアプリケーション側の環境で実行されます。`ShellTool` はローカルでもホスト型コンテナでも実行できます。
-   `FunctionTool` インスタンス: 任意の Python 関数をツールとしてラップします。
-   Agents as tools: 完全なハンドオフを行わずに、エージェントを呼び出し可能なツールとして公開します。
-   試験的機能: Codex ツール: ツール呼び出しから、ワークスペースに範囲を限定した Codex タスクを実行します。

## ツールの種類の選択 {#choosing-a-tool-type}

このページを一覧として使い、管理するランタイムに合ったセクションを参照してください。

| 目的 | 参照先 |
| --- | --- |
| OpenAI が管理するツール（Web 検索、ファイル検索、Code Interpreter、ホスト型 MCP、画像生成）を使う | [ホスト型ツール](#hosted-tools) |
| ツールの公開範囲が広い場合に、ツール検索で実行時まで読み込みを遅らせる | [ホスト型ツール検索](#hosted-tool-search) |
| 生成された JavaScript で複数のツール呼び出しをまとめて処理する | [プログラムによるツール呼び出し](#programmatic-tool-calling) |
| 自分のプロセスや環境でツールを実行する | [ローカルランタイムツール](#local-runtime-tools) |
| Python 関数をツールとしてラップする | [関数ツール](#function-tools) |
| ハンドオフを行わずに、あるエージェントから別のエージェントを呼び出す | [Agents as tools](#agents-as-tools) |
| エージェントから、ワークスペースに範囲を限定した Codex タスクを実行する | [試験的機能: Codex ツール](#experimental-codex-tool) |

## ホスト型ツール {#hosted-tools}

[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] を使用する場合、OpenAI の組み込みツールを利用できます。

-   [`WebSearchTool`][agents.tool.WebSearchTool] を使うと、エージェントが Web 検索を行えます。
-   [`FileSearchTool`][agents.tool.FileSearchTool] を使うと、OpenAI のベクトルストアから情報を取得できます。
-   [`CodeInterpreterTool`][agents.tool.CodeInterpreterTool] を使うと、LLM がサンドボックス環境でコードを実行できます。
-   [`HostedMCPTool`][agents.tool.HostedMCPTool] は、リモート MCP サーバーのツールをモデルに公開します。
-   [`ImageGenerationTool`][agents.tool.ImageGenerationTool] は、プロンプトから画像を生成します。
-   [`ToolSearchTool`][agents.tool.ToolSearchTool] を使うと、モデルは遅延読み込み対象のツール、名前空間、ホスト型 MCP サーバーを必要に応じて読み込めます。
-   [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool] を使うと、モデルは生成した JavaScript から対応ツールをまとめて呼び出せます。

ホスト型検索の詳細オプション:

-   `FileSearchTool` は、`vector_store_ids` と `max_num_results` に加えて、`filters`、`ranking_options`、`include_search_results` をサポートしています。`max_num_results` には 1 から 50 までの整数を指定します。`None` またはゼロを指定すると、プロバイダーのデフォルト値が使われます。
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

Web 検索で画像を返すには、`search_content_types` に `"image"` を含めます。モデルが補足のテキスト検索結果も必要とする場合は、`"text"` も含めます。`image_settings.max_results` では正の件数の画像検索結果をリクエストし、`image_settings.caption` では、利用可能な場合に短い説明をリクエストします。`"image"` がある場合、SDK は自動的に `web_search_call.results` をリクエストします。それらの未加工の結果は、アシスタントメッセージとは別に、[`RunResult.raw_responses`](results.md#raw-responses) 内の `web_search_call` 項目に保存されます。結果には `image_url`、`source_website_url`、`thumbnail_url`、`caption` が含まれる場合があります。OpenAI の[画像検索結果ガイド](https://developers.openai.com/api/docs/guides/tools-web-search#image-search-results)を参照してください。

### ホスト型ツール検索 {#hosted-tool-search}

ツール検索を使うと、OpenAI Responses モデルは多数のツールを実行時まで読み込まず、現在のターンに必要なものだけを読み込めます。多数の関数ツール、名前空間グループ、ホスト型 MCP サーバーがあり、それらを最初からすべて公開せずにツールスキーマのトークン数を減らしたい場合に便利です。

エージェントの構築時に候補ツールが決まっている場合は、まずホスト型ツール検索を利用してください。アプリケーションで読み込む対象を動的に決める必要がある場合、Responses API はクライアント実行型のツール検索もサポートしています。ただし、標準の `Runner` はこのモードを自動実行しません。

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

主な注意点:

-   ホスト型ツール検索は、OpenAI Responses モデルでのみ利用できます。
-   エージェントに遅延読み込み対象を設定する場合は、`ToolSearchTool()` を 1 つだけ追加します。
-   検索対象には `@function_tool(defer_loading=True)`、`tool_namespace(name=..., description=..., tools=[...])`、`HostedMCPTool(tool_config={..., "defer_loading": True})` が含まれます。
-   遅延読み込みの関数ツールは、`ToolSearchTool()` と組み合わせる必要があります。名前空間のみを使う構成では、`ToolSearchTool()` を使用して、モデルが必要なグループをオンデマンドで読み込めるようにすることもできます。
-   `tool_namespace()` は、`FunctionTool` インスタンスを共通の名前空間名と説明の下にまとめます。`crm`、`billing`、`shipping` など、関連するツールが多い場合は、通常この方法が最適です。
-   OpenAI の公式ベストプラクティスでは、[可能な限り名前空間を使う](https://developers.openai.com/api/docs/guides/tools-tool-search#use-namespaces-where-possible)ことを推奨しています。
-   可能な限り、関数を個別に遅延読み込みするよりも、名前空間やホスト型 MCP サーバーを使用してください。通常、この方が検索時にツールのまとまりを把握しやすく、トークンも節約できます。
-   1 つの名前空間に、即時利用できるツールと遅延読み込みのツールを混在させることができます。`defer_loading=True` がないツールはすぐに呼び出せますが、同じ名前空間内の遅延読み込みツールはツール検索で読み込まれます。
-   目安として、各名前空間は小さく保ち、関数を 10 個未満にすることを推奨します。
-   名前を指定する `tool_choice` では、名前空間そのものや遅延読み込み専用のツールを指定できません。代わりに `auto`、`required`、または実際に呼び出せるトップレベルのツール名を指定してください。
-   `ToolSearchTool(execution="client")` は、Responses API を手動でオーケストレーションするためのものです。モデルがクライアント実行型の `tool_search_call` を出力すると、標準の `Runner` は実行せずに例外を送出します。
-   ツール検索の動作は、[`RunResult.new_items`](results.md#new-items) と [`RunItemStreamEvent`](streaming.md#run-item-event-names) に、専用の項目型やイベント型として現れます。
-   名前空間単位の読み込みとトップレベルの遅延読み込みツールの両方を扱う、実行可能なコード例一式については、`examples/tools/tool_search.py` を参照してください。
-   公式プラットフォームガイド: [ツール検索](https://developers.openai.com/api/docs/guides/tools-tool-search)。

### プログラムによるツール呼び出し {#programmatic-tool-calling}

プログラムによるツール呼び出しでは、対応する OpenAI Responses モデルが JavaScript を生成します。そのコードは対応ツールを呼び出し、出力をまとめて 1 つの結果をモデルに返します。ループ、分岐、並列呼び出し、中間計算などが必要な、範囲の限られたワークフローで便利です。ツールを呼び出すたびにモデルとやり取りする必要がありません。

生成されたプログラムは、新しいホスト型 V8 環境で実行されます。Node.js の API、ファイルシステムやネットワークへのアクセス、永続プロセスは利用できません。プログラムが操作できるのは、明示的に許可したツールだけです。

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

主な注意点:

-   プログラムによるツール呼び出しは、対応する OpenAI Responses モデルでのみ利用できます。`ProgrammaticToolCallingTool()` と `tool_choice="programmatic_tool_calling"` は、Chat Completions モデルや Responses 以外のバックエンドでは拒否されます。
-   エージェントに追加できる `ProgrammaticToolCallingTool()` は最大 1 つです。また、エージェントには、プログラムから呼び出せるツールを少なくとも 1 つ、または名前空間、遅延読み込みの関数、遅延読み込みのホスト型 MCP サーバーのいずれかを検索対象とする `ToolSearchTool()` を公開する必要があります。検索対象を持たない `ToolSearchTool()` 単体の構成は拒否されます。
-   `allowed_callers` は、ツールの呼び出し方法を制御します。省略すると、モデルから直接呼び出すことだけが許可されます。プログラムからのみ呼び出すには `["programmatic"]`、両方を許可するには `["direct", "programmatic"]` を使用します。
-   この機能を有効にできる SDK のツール型は、`FunctionTool`、`CustomTool`、`ShellTool`、`ApplyPatchTool`、`HostedMCPTool`、`CodeInterpreterTool` です。関数ツール、カスタムツール、シェルツール、パッチ適用ツールでは `allowed_callers` を直接指定できます。ホスト型 MCP と Code Interpreter では、`tool_config` 内で `allowed_callers` を設定します。
-   `@function_tool(allowed_callers=[...])` では、Pydantic モデル、TypedDict、データクラスなどの構造化された戻り値の型注釈が、自動的に厳密なオブジェクト出力スキーマになります。戻り値は、プログラムに返される前にそのスキーマで検証されます。関数に利用できる型注釈がない場合は `output_type=...` を使用します。厳密なオブジェクトスキーマがすでにある場合は、より低レベルの代替手段である `output_json_schema={...}` を使用します。`output_type` と `output_json_schema` は同時に使用できません。戻り値の型注釈が `str`、`Any`、`None` の場合、出力スキーマは作成されません。出力スキーマを持つプログラム経由の呼び出しでは、デフォルトのエラーフォーマッターが返す自由形式のテキストはスキーマに適合しないため、そのフォーマッターは無効になります。そのため、スキーマに適合する JSON を返すカスタムの `failure_error_function` を指定しない限り、ハンドラーの例外はそのまま伝播します。
-   プログラム経由で呼び出される SDK ツールにも、通常の Runner ライフサイクルが適用されます。ツールの入出力ガードレール、フック、タイムアウト、同時実行数の上限、承認、セッション、`RunState` による一時停止と再開は引き続き機能します。SDK は、各子呼び出しと呼び出し元プログラムの関係も保持します。
-   `ProgrammaticToolCallingTool()` がある場合、プログラムがまだ実行されていなくても、モデルリクエストの再試行には、再送の安全性に関するより厳格な制約が適用されます。SDK は、このようなリクエストについて、プロバイダーが管理する再試行と WebSocket のイベント受信前の再試行を無効にします。Runner の再試行ポリシーは、再送が安全であることをプロバイダーが明示した場合に限って再試行します。`retry_policies.network_error()` だけでは、この制約を上書きできません。
-   承認が重要なツールや影響の大きいツールは、通常、直接呼び出す方が適切です。より大きなプログラムの一部になる前に、人が個々の操作を確認できるためです。プログラム経由の呼び出しが承認待ちで一時停止した場合は、`RunState` で中断に対処し、通常どおり元の実行を再開します。
-   プログラムによるツール呼び出しは、[ホスト型ツール検索](#hosted-tool-search)と組み合わせられます。生成されたプログラムが遅延読み込みのツールを呼び出すには、モデルが事前にそのツールを読み込んでおく必要があります。
-   `program` 項目と、それに属する通常のプログラム経由の子ツール呼び出しは、[`ToolCallItem`][agents.items.ToolCallItem] エントリーとして現れます。対応する `program_output` は、[`ToolCallOutputItem`][agents.items.ToolCallOutputItem] として現れます。ホスト型 MCP の承認リクエストとツールカタログには、専用の MCP 項目とストリームイベントが使われます。確認方法の詳細については、[実行結果](results.md#new-items)と[ストリーミング](streaming.md#run-item-event-names)を参照してください。
-   在庫計画を並行処理する実行可能なコード例一式については、`examples/tools/programmatic_tool_calling.py` を参照してください。
-   公式プラットフォームガイド: [プログラムによるツール呼び出し](https://developers.openai.com/api/docs/guides/tools-programmatic-tool-calling)。

### ホスト型コンテナでのシェルとスキル {#hosted-container-shell-skills}

`ShellTool` は、OpenAI がホストするコンテナでの実行にも対応しています。ローカルランタイムではなく、管理されたコンテナでモデルにシェルコマンドを実行させたい場合は、このモードを使用します。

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

後続の実行で既存のコンテナを再利用するには、`environment={"type": "container_reference", "container_id": "cntr_..."}` を設定します。

主な注意点:

-   ホスト型シェルは、Responses API のシェルツールを通じて利用できます。
-   `container_auto` は、リクエスト用のコンテナをプロビジョニングします。`container_reference` は、既存のコンテナを再利用します。
-   `container_auto` には、`file_ids` と `memory_limit` も含められます。
-   `environment.skills` には、スキルへの参照とインラインのスキルバンドルを指定できます。
-   ホスト型環境では、`ShellTool` に `executor`、`needs_approval`、`on_approval` を設定しないでください。
-   `network_policy` は、`disabled` モードと `allowlist` モードをサポートしています。
-   許可リストモードでは、`network_policy.domain_secrets` を使って、指定したドメインに限定されたシークレットを名前で注入できます。
-   完全なコード例については、`examples/tools/container_shell_skill_reference.py` と `examples/tools/container_shell_inline_skill.py` を参照してください。
-   OpenAI プラットフォームガイド: [シェル](https://platform.openai.com/docs/guides/tools-shell)と[スキル](https://platform.openai.com/docs/guides/tools-skills)。

## ローカルランタイムツール {#local-runtime-tools}

ローカルランタイムツールは、モデルの応答そのものとは別の環境で実行されます。呼び出すタイミングはモデルが決めますが、実際の処理を行うのは、アプリケーションまたは設定済みの実行環境です。

`ComputerTool` と `ApplyPatchTool` には、常に独自のローカル実装が必要です。`ShellTool` は両方のモードに対応しています。管理された環境で実行するには上記のホスト型コンテナの設定を、自分のプロセスでコマンドを実行するには以下のローカルランタイムの設定を使用してください。

ローカルランタイムツールでは、次のように実装を用意します。

-   [`ComputerTool`][agents.tool.ComputerTool]: GUI やブラウザーの操作を自動化するには、[`Computer`][agents.computer.Computer] または [`AsyncComputer`][agents.computer.AsyncComputer] インターフェースを実装します。
-   [`ShellTool`][agents.tool.ShellTool]: ローカル実行とホスト型コンテナ実行の両方に対応する、最新のシェルツールです。
-   [`LocalShellTool`][agents.tool.LocalShellTool]: 従来のローカルシェル連携です。
-   [`ApplyPatchTool`][agents.tool.ApplyPatchTool]: ローカルで差分を適用するには、[`ApplyPatchEditor`][agents.editor.ApplyPatchEditor] を実装します。利用できる場合は、`ApplyPatchOperation.call_id` を使用して、エディターの操作を、その操作を行うツール呼び出しと関連付けます。
-   ローカルシェルのスキルは、`ShellTool(environment={"type": "local", "skills": [...]})` で利用できます。

シェルアクションに有限のタイムアウトを設定するには、ミリ秒単位の正の整数を指定します。ゼロの意味は実行処理の実装によって異なるため、SDK はローカルの `ShellTool` 実行処理を呼び出す前に、`0` と `None` の両方を、明示的なタイムアウトがないものとして扱います。それ以外の無効な値は、実行処理の呼び出し前に拒否されます。これはタイムアウトフィールドに固有の扱いです。`max_output_length=0` は、取得する出力を空にする指定として引き続きサポートされます。

### ローカルシェルとファイル編集の承認 {#approval-for-local-shell-and-file-edits}

ローカルの `ShellTool` と `ApplyPatchTool` のデフォルト値は `needs_approval=False` です。この設定では、SDK は承認を求めずに、アプリケーション側の実行処理やエディターを呼び出せます。コマンドの実行場所やファイルの変更場所はアプリケーション側の実装で決まるため、リソースへのアクセス権限と隔離は、その実装で適切に強制する必要があります。SDK の承認機能はサンドボックスを提供しません。

コマンドやファイル編集にレビューが必要な場合は、ツールに `needs_approval=True` を設定するか、承認が必要な呼び出しに対して `True` を返す呼び出し可能なポリシーを指定します。`on_approval` コールバックがない場合、実行処理やエディターの呼び出し前に実行が一時停止し、保留中のリクエストが `result.interruptions` に返されます。[人による承認ガイド](human_in_the_loop.md)の説明に従って、`RunState` でそれらのリクエストを承認または拒否し、実行を再開してください。

アプリケーションコード内で即座に判断するには、`needs_approval` と `on_approval` の両方を設定します。SDK は、呼び出しに承認が必要で、かつ承認判断がまだない場合にのみ `on_approval` を呼び出します。コールバックを設定するだけでは、承認は有効になりません。CLI プロンプトのコード例は `examples/tools/shell.py` を、中断を手動で処理するコード例は `examples/tools/shell_human_in_the_loop.py` を参照してください。一方、`examples/tools/apply_patch.py` のコード例では、エディター内でファイルを変更する前に確認を求めます。

ローカルの `ShellTool` と `ApplyPatchTool` に対する永続的な承認判断は、ハンドオフ先の別のエージェントにある同じ種類・名前のツールや、同じ `RunContextWrapper` を再利用する別の実行にも引き継がれる場合があります。実行処理やエディターの権限が異なる場合は呼び出しごとに判断し、異なる実行権限で新たに実行する場合は新しいラッパーを使用してください。[承認の適用範囲に関する注意事項](human_in_the_loop.md#how-the-approval-flow-works)には、呼び出しごとの判断や再開時のコンテキストの上書きで、保存済みの承認が消去されない理由などが説明されています。

サンドボックスポリシーを適用する実行処理を使うなど、アプリケーションが意図的に自動実行を許可する場合は、`needs_approval=False` を維持してください。ホスト型シェル環境では、SDK のローカル設定である `needs_approval` や `on_approval` はサポートされません。

### `apply_diff` によるファイル編集のプレビュー {#preview-file-edits-with-apply_diff}

`ApplyPatchEditor` で [`apply_diff`][agents.apply_diff.apply_diff] を使用している場合は、変更を保存する前に、返されたテキストを元のファイルと比較してください。`apply_diff` は、`@@` ヘッダーを使ってテキストを検索します。同じヘッダーがファイル内の複数の行に一致すると、パッチの適用が成功しても、意図しない関数が変更される場合があります。

1 つのパッチハンクに、元のファイル内で一意に一致するだけの連続した行を含めてください。たとえば、複数の関数に `return 5` が含まれる場合は、対象の関数の宣言と、そこから変更箇所までの行を、`@@` の下に変更しない行として含めます。変更しない行の先頭にはスペースを 1 つ付け、インデントも含めて元のテキストを正確にコピーしてください。

```diff
@@
 def read_timeout():
-    return 5
+    return 10
```

### ComputerTool と Responses API のコンピュータツール {#computertool-and-the-responses-computer-tool}

`ComputerTool` は引き続きローカルハーネスです。アプリケーション側で [`Computer`][agents.computer.Computer] または [`AsyncComputer`][agents.computer.AsyncComputer] を実装すると、SDK がそのハーネスを OpenAI Responses API のコンピュータ操作インターフェースに対応付けます。

[`Agent`][agents.agent.Agent] で `model` を設定しない場合は、SDK の通常のモデル選択の優先順位が適用されます。現在 SDK に組み込まれているデフォルトのモデル [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) は、コンピュータ操作をサポートしています。`OPENAI_DEFAULT_MODEL` または `RunConfig.model` でそのデフォルトを上書きする場合は、コンピュータ操作に対応するモデルを選択してください。コンピュータ操作のワークロードに合わせて、機能やコスト特性の異なるモデルを選びたい場合は、エージェントに `model` を設定します。以下のコード例では [`gpt-6.2-sol`](https://developers.openai.com/api/docs/models/gpt-6.2-sol) を使用していますが、[GPT-5.6 Terra](https://developers.openai.com/api/docs/models/gpt-5.6-terra) や [GPT-5.6 Luna](https://developers.openai.com/api/docs/models/gpt-5.6-luna) など、コンピュータ操作に対応する別のモデルも選択できます。

`gpt-6.2-sol` など、一般提供（GA）の組み込みコンピュータツールに対応するモデルをリクエストで明示的に指定すると、SDK は `{"type": "computer"}` ペイロードを送信します。従来の `computer-use-preview` モデルへのリクエストでは、SDK は引き続きプレビュー版の `{"type": "computer_use_preview", "environment": ..., "display_width": ..., "display_height": ...}` ペイロードを送信します。これは、プラットフォームでの [`computer-use-preview` からの移行](https://developers.openai.com/api/docs/guides/tools-computer-use-integration#migration-from-computer-use-preview)に対応しています。

-   モデル: `computer-use-preview` → `gpt-6.2-sol`
-   ツールセレクター: `computer_use_preview` → `computer`
-   コンピュータ呼び出しの形式: `computer_call` ごとに単一の `action` → `computer_call` にまとめられた `actions[]`
-   切り詰め: プレビュー経路では `ModelSettings(truncation="auto")` が必須 → GA 経路では不要

SDK は、Responses API リクエストで指定されたモデルに応じて、コンピュータツールのペイロードを選択します。

[`ComputerTool`][agents.tool.ComputerTool] がある場合、`tool_choice="computer"`、`"computer_use"`、`"computer_use_preview"` はいずれも受け付けられ、実際にリクエストで使用されるモデルに適合する組み込みセレクターへ正規化されます。`ComputerTool` がない場合、これらの文字列は引き続き通常の関数名として扱われます。

この違いは、`ComputerTool` の実体を [`ComputerProvider`][agents.tool.ComputerProvider] ファクトリーが生成する場合に重要です。GA の `computer` ペイロードでは、シリアル化時に `environment` や画面サイズは不要です。そのため、ファクトリーが `Computer` または `AsyncComputer` のインスタンスを生成する前でもシリアル化できます。プレビュー互換のシリアル化では、SDK が `environment`、`display_width`、`display_height` を送信できるように、引き続き実体を取得済みの `Computer` または `AsyncComputer` インスタンスが必要です。

実行時には、どちらの経路も同じローカルハーネスを使用します。プレビューの応答では、単一の `action` を含む `computer_call` 項目が出力されます。GA の応答では、複数の `actions[]` がまとめて出力される場合があり、SDK はそれらを順番に実行してから、スクリーンショットを含む `computer_call_output` 項目を生成します。Playwright ベースの実行可能なハーネスについては、`examples/tools/computer_use.py` を参照してください。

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
    model="gpt-6.2-sol",
)
```

#### 保留中のコンピュータ操作の安全性チェック {#pending-computer-safety-checks}

Responses API は、アプリケーションで確認すべき懸念事項を示すために、`computer_call` に `pending_safety_checks` を含める場合があります。各チェックには、懸念事項の種類と詳細を示す `id` と、オプションの `code` および `message` フィールドがあります。これらのチェックは API から提供され、Agents SDK がコールバックに渡します。`pending_safety_checks` と `acknowledged_safety_checks` については [Responses API リファレンス](https://developers.openai.com/api/reference/resources/responses/methods/create)を、アプリケーション側の安全対策については[コンピュータ操作の安全ガイド](https://developers.openai.com/api/docs/guides/tools-computer-use#run-safely)を参照してください。

フラグが付いたコンピュータ呼び出しを続行するかどうかを判断するには、[`ComputerTool.on_safety_check`][agents.tool.ComputerTool.on_safety_check] を設定します。SDK がこのコールバックを呼び出すのは、呼び出しに保留中のチェックが含まれている場合のみで、呼び出しのアクションを実行する前に行われます。

コールバックは、`ComputerToolSafetyCheckData` を 1 件ずつ受け取ります。チェックを確認済みとして扱うには `True` を返します。`False` を返すと、呼び出しのアクションやスクリーンショットの取得が行われる前に、[`UserError`][agents.exceptions.UserError] が送出されます。コールバックを設定した場合、SDK は報告されたすべてのチェックが確認済みであることを要求します。コールバックは同期関数でも非同期関数でも構いません。

`on_safety_check` を省略すると、SDK はチェックを未確認のまま実行を続けます。SDK が自動的に人に確認を求めることはありません。フラグが付いた呼び出しにレビューが必要な場合は、コールバックを明示的に設定してください。たとえば、次の保守的なポリシーでは、フラグが付いた呼び出しをすべて拒否します。

```python
from agents import AsyncComputer, Computer, ComputerTool
from agents.tool import ComputerToolSafetyCheckData


def reject_flagged_call(data: ComputerToolSafetyCheckData) -> bool:
    return False


def computer_tool_with_safety_checks(computer: Computer | AsyncComputer) -> ComputerTool:
    return ComputerTool(computer=computer, on_safety_check=reject_flagged_call)
```

レビュー済みの呼び出しを許可するには、`reject_flagged_call` を、`data.safety_check` と提案された `data.tool_call` をアプリケーションのレビュー担当者に提示し、判断を待ってその結果を返すコールバックに置き換えます。不明なチェックコードについても、レビューが必要なものとして扱ってください。

保留中のチェックがないコンピュータ呼び出しでは、このコールバックは呼び出されません。すべてのコンピュータ操作に適用する必要があるポリシーは、コンピュータハーネスで強制してください。人の判断を求めるには、コールバックでそのやり取りを手配し、判断結果を返す必要があります。SDK は `RunResult.interruptions` に値を設定せず、[人による承認](human_in_the_loop.md)で説明されている一時停止と再開のフローも使用しません。

## 関数ツール {#function-tools}

任意の Python 関数をツールとして使えます。Agents SDK は次のようにツールを自動設定します。

-   ツール名には Python 関数の名前が使われます（別の名前も指定できます）。
-   ツールの説明には docstring が使われます（別の説明も指定できます）。
-   ツール入力のスキーマは、関数の引数から自動生成されます。
-   各入力の説明には、この機能を無効にしていない限り、docstring の記述が使われます。

`@tool` で作成したツールでは、読み取り専用の `__wrapped__` 属性を通じて元の Python 呼び出し可能オブジェクトにアクセスできます。これは調査やテストに役立ちますが、直接呼び出すと、スキーマ検証、コンテキストの注入、ガードレール、タイムアウト、エラー処理、トレーシングなど、ツール実行時の処理を経由しません。手動で作成した `FunctionTool` インスタンスでは、`__wrapped__` は公開されません。

関数のシグネチャの抽出には Python の `inspect` モジュール、docstring の解析には [`griffe`](https://mkdocstrings.github.io/griffe/)、スキーマの生成には `pydantic` を使用します。

OpenAI Responses モデルを使う場合、`@function_tool(defer_loading=True)` により、`ToolSearchTool()` が読み込むまで関数ツールを非表示にできます。関連する関数ツールを [`tool_namespace()`][agents.tool.tool_namespace] でまとめることもできます。設定方法と制約の詳細については、[ホスト型ツール検索](#hosted-tool-search)を参照してください。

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

1.  関数の引数には任意の Python 型を使用できます。関数は同期でも非同期でも構いません。
2.  docstring がある場合は、ツールと各引数の説明の取得に使われます。
3.  関数は、任意で実行コンテキストを第 1 引数に取れます。名前、説明、使用する docstring の形式などを上書きすることもできます。
4.  デコレーターを適用した関数は、ツールのリストに渡せます。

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

### 非同期関数ツールのデコレーター {#decorating-an-async-function-tool}

モデルがツール結果として `<coroutine object ...>` のようなテキストを受け取る場合は、デコレーターを確認してください。`functools.wraps` は、SDK が入力スキーマに使用するシグネチャを保持します。通常の同期ラッパーがコルーチンを返すと、SDK はそれを await しません。そのため、ツールの本体が実行されず、モデルにコルーチンの文字列表現が渡される場合があります。

`@tool`（または `@function_tool`）は一番外側に置いてください。ラッパーは `async def` で定義し、ツール関数を await します。次のデコレーターは、呼び出し元から空白だけではない都市名が渡されたことを確認します。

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

`city="Tokyo"` の場合、モデルは `sunny in Tokyo` を受け取ります。ラッパーでトランザクションを開始する場合は、トランザクション内で関数を await して、ツールの実行中にトランザクションが開いたままになるようにしてください。

非同期ラッパーはイベントループ上で動作します。ブロッキング処理をワーカースレッドで安全に実行できる場合は、`asyncio.to_thread` を使ってイベントループの外で実行してください。

### バックグラウンドでの予約の保存 {#save-a-booking-in-the-background}

[エージェントループ](running_agents.md#the-agent-loop)は、非同期関数ツールの完了を待ちます。データベースへの書き込みが完了する前に会議の予約を確定するには、書き込みをワーカーに移します。ツールはカレンダーで予約が確定するのを待ってから、永続キューに保存ジョブを送信します。

[バックグラウンドで予約を保存するコード例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/background_booking.py)では、キューはジョブを受け付けますが、ツールは応答を待っている間にタイムアウトします。それでもツールは予約が確定したことを報告します。アプリケーションは元のイベントを保留状態にしたまま、保存ジョブだけを再試行します。ワーカーはカレンダー ID とイベント ID の組み合わせをデータベースの一意キーに使います。ジョブが 2 回配信されても、どちらも同じ行を更新します。

データベースの一意キーでは、カレンダーに同じ予定が二重に作成されることは防げません。カレンダーを呼び出す前に、リクエスト ID を 1 つ発行し、承認済みの予約内容とともに保存してください。同じ予約を再試行する際は、その ID を再利用します。カレンダーがリクエスト ID ごとにイベントを最大 1 件に抑えることを保証できない場合は、[再試行する前に処理結果を照合してください](human_in_the_loop.md#recovering-after-a-crash)。

### 関数ツールからの画像やファイルの返却 {#returning-images-or-files-from-function-tools}

関数ツールは、テキストだけでなく、1 つ以上の画像やファイルを出力として返すことができます。これには、次のいずれかを返します。

-   画像: [`ToolOutputImage`][agents.tool.ToolOutputImage]（または TypedDict 版の [`ToolOutputImageDict`][agents.tool.ToolOutputImageDict]）
-   ファイル: [`ToolOutputFileContent`][agents.tool.ToolOutputFileContent]（または TypedDict 版の [`ToolOutputFileContentDict`][agents.tool.ToolOutputFileContentDict]）
-   テキスト: 文字列か文字列に変換可能なオブジェクト、または [`ToolOutputText`][agents.tool.ToolOutputText]（もしくは TypedDict 版の [`ToolOutputTextDict`][agents.tool.ToolOutputTextDict]）

### カスタム関数ツール {#custom-function-tools}

Python 関数をツールとして使いたくない場合は、[`FunctionTool`][agents.tool.FunctionTool] を直接作成できます。その場合は、次の項目を指定する必要があります。

-   `name`
-   `description`
-   `params_json_schema`。引数の JSON Schema です。
-   `on_invoke_tool`。[`ToolContext`][agents.tool_context.ToolContext] と JSON 文字列形式の引数を受け取り、ツール出力（テキスト、構造化されたツール出力オブジェクト、出力のリストなど）を返す非同期関数です。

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

前述のとおり、関数のシグネチャを自動解析してツールのスキーマを抽出し、docstring を解析してツールと各引数の説明を抽出します。詳細は次のとおりです。

1. シグネチャの解析には `inspect` モジュールを使用します。型注釈から引数の型を取得し、スキーマ全体を表す Pydantic モデルを動的に構築します。Python のプリミティブ型、Pydantic モデル、TypedDict など、ほとんどの型をサポートしています。
2. docstring の解析には `griffe` を使用します。対応する docstring 形式は、`google`、`sphinx`、`numpy` です。形式の自動検出を試みますが、常に正しく検出できるとは限らないため、`function_tool` の呼び出し時に明示的に指定することもできます。`use_docstring_info` を `False` に設定すると、docstring の解析を無効にできます。Google スタイルの docstring では、概要の直後に空行を挟まずに `Args:`、`Arguments:`、`Params:`、`Parameters:` のセクションが続く形式も解析できます。

スキーマ抽出のコードは、[`agents.function_schema`][] にあります。

### Pydantic Field による引数の制約と説明 {#constraining-and-describing-arguments-with-pydantic-field}

Pydantic の [`Field`](https://docs.pydantic.dev/latest/concepts/fields/) を使うと、ツールの引数に制約（数値の最小値や最大値、文字列の長さやパターンなど）と説明を追加できます。Pydantic と同様に、デフォルト値を使う形式（`arg: int = Field(..., ge=1)`）と、`Annotated` を使う形式（`arg: Annotated[int, Field(..., ge=1)]`）の両方をサポートしています。これらの制約は、生成される JSON Schema と検証に反映されます。

可変長パラメーターでは、型注釈は受け取る値の一つひとつを記述します。そのため、SDK は `Annotated[..., Field(...)]` の制約を、`*args` または `**kwargs` を通じて渡された各値に適用します。一方、省略された可変長パラメーターは、有効な空のコレクションとして扱われます。

SDK は、可変長パラメーター（`*args` または `**kwargs`）の型注釈にある `Field(description=...)` を無視します。値をまとめて受け取るパラメーターを説明するには、関数の docstring にパラメーターの項目を追加するか、`Annotated` に `*scores: Annotated[int, "Exam scores", Field(ge=0, le=100)]` のような文字列を指定します。docstring の解析が有効で、両方に説明がある場合は、docstring の説明が優先されます。

`**kwargs` では、`@tool(strict_mode=False)` を使用し、そのパラメーター名を持つネストされたオブジェクト内にキーワード引数の値を指定します。たとえば、`**scores: int` を持つツールは `{"scores": {"exam": 90}}` を受け取ります。

スカラーの位置引数には、`*args: T` と型注釈を付けます。各位置引数自体が同じ型の要素からなるタプルであれば、`*args: tuple[T, ...]` を使用します。`*args: tuple[int, str]` のような固定長タプルの型注釈は SDK によって拒否されます。1 つの固定されたタプルの形状では、長さが可変の位置引数の列を表せないためです。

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

`@function_tool(timeout=...)` を使って、非同期関数ツールの呼び出しごとにタイムアウトを設定できます。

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

タイムアウトに達したときのデフォルトの動作は `timeout_behavior="error_as_result"` です。この動作では、モデルが処理を立て直せるよう、タイムアウトを知らせるメッセージ（`Tool 'slow_lookup' timed out after 2 seconds.` など）をモデルに送ります。

タイムアウト時の処理は次のように制御できます。

-   `timeout_behavior="error_as_result"`（デフォルト）: モデルが処理を立て直せるよう、タイムアウトを知らせるメッセージを返します。
-   `timeout_behavior="raise_exception"`: [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError] を送出し、実行を失敗として終了します。
-   `timeout_error_function=...`: `error_as_result` を使用する場合に、タイムアウトメッセージをカスタマイズします。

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

`@function_tool` で関数ツールを作成するときに、`failure_error_function` を渡せます。これは、ツール呼び出しが異常終了した場合に、LLM にエラー応答を返す関数です。

-   デフォルトでは（つまり、何も指定しない場合は）、`default_tool_error_function` を実行して、エラーが発生したことを LLM に通知します。
-   独自のエラー処理関数を指定した場合は、代わりにその関数を実行し、その応答を LLM に送信します。
-   `None` を明示的に渡すと、ツール呼び出しのエラーは再送出され、アプリケーション側で処理できます。たとえば、モデルが無効な JSON を生成した場合の `ModelBehaviorError` や、コードが異常終了した場合の `UserError` などがあります。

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

### LangChain の Runnable から取得した引用情報の保持 {#preserve-citations-from-a-langchain-runnable}

回答と引用情報を生成する LangChain の Runnable を、1 つの関数ツールでラップします。[LangChain の引用情報のコード例](https://github.com/openai/openai-agents-python/blob/main/examples/agent_patterns/langchain_citations.py)では、[ローカルコンテキスト](context.md#local-context)を通じて元の質問を渡します。エージェントには検索ツールの使用が必須です。[`tool_use_behavior="stop_on_first_tool"`](agents.md#tool-use-behavior) は、モデルを再度呼び出さずに結果を返します。

チェーンを使用するには、`await ask(Search(question, rag_chain.astream, on_text), model)` を呼び出します。ツールは、[`astream`](https://reference.langchain.com/python/langchain-core/runnables/base/Runnable/astream) から回答テキストの断片を受け取るたびに、`on_text` プレビューコールバックに渡します。Runnable が完成した結果を 1 件だけ返す場合は、コールバックも回答全体を一度に受け取ります。[`Runner.run_streamed()`](streaming.md#choose-what-to-show-users) は、関数ツール内部からテキストをストリーミングしません。

このツールでは `failure_error_function=None` を設定しているため、検索エラーは結果の解析前にアプリケーションに伝わります。実行が成功し、応答が引用情報のスキーマに適合したことを確認してから、最終回答を表示してください。いずれかが失敗した場合は、プレビューを破棄します。引用先のページが回答を裏付けているかどうかまでは、スキーマ検証では判断できません。

Runnable が会話履歴を必要とする場合は、その入力に履歴を含めてください。SDK の[セッション](sessions/index.md)は、エージェントの履歴を管理します。このコード例では、現在の質問だけを Runnable に渡しています。

## Agents as tools {#agents-as-tools}

ワークフローによっては、制御をハンドオフする代わりに、中央のエージェントに複数の専門エージェントを統括させたい場合があります。各エージェントをツールとして扱うことで、この構成を実現できます。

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

`agent.as_tool` は、エージェントをツールに変換するための便利なメソッドです。`max_turns`、`run_config`、`hooks`、`previous_response_id`、`conversation_id`、`session`、`needs_approval` など、一般的なランタイムオプションをサポートしています。また、`parameters`、`input_builder`、`include_input_schema` による構造化入力にも対応しています。

状態に関するオプションは、ツール呼び出しで開始されるネストされたエージェントの実行を設定します。親の実行の会話状態は自動では継承されません。親とネストされた実行の間でクライアント管理の履歴を共有するには、同じ `session` を両方に明示的に渡します。`Runner.run` と同様に、ネストされた実行の状態管理方法は 1 つだけ選びます。クライアント管理の `session`、または `previous_response_id` か `conversation_id` によるサーバー管理の継続処理です。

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

デフォルトでは、`Agent.as_tool()` は、文字列フィールド `input`（`{"input": "..."}`）を 1 つ持つオブジェクトを受け取ります。`parameters`（Pydantic モデル型またはデータクラス型）を渡すことで、構造化スキーマを公開できます。

追加オプション:

- `include_input_schema=True` は、生成されるネストされた実行の入力に、完全な JSON Schema を含めます。
- `input_builder=...` を使うと、構造化されたツール引数をネストされたエージェントの入力に変換する方法を、全面的にカスタマイズできます。
- `RunContextWrapper.tool_input` には、解析済みの構造化ペイロードが、ネストされた実行のコンテキスト内に格納されます。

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

実行可能なコード例一式については、`examples/agent_patterns/agents_as_tools_structured.py` を参照してください。

### ツールとして使うエージェントの承認ゲート {#approval-gates-for-tool-agents}

`Agent.as_tool(..., needs_approval=...)` は、`function_tool` と同じ承認フローを使います。承認が必要な場合は実行が一時停止し、保留中の項目が `result.interruptions` に表示されます。その後、`result.to_state()` を使用し、`state.approve(...)` または `state.reject(...)` を呼び出してから実行を再開します。一時停止と再開の手順全体については、[人による承認ガイド](human_in_the_loop.md)を参照してください。

### カスタム出力抽出 {#custom-output-extraction}

マネージャーが受け取る内容を選ぶには、`Agent.as_tool()` に `custom_output_extractor` を渡します。この非同期関数は、ネストされた実行の結果を受け取り、ツール出力として文字列を返します。

以下の天気エージェントは、辞書を返すツールを呼び出します。[`ToolCallOutputItem.output`][agents.items.ToolCallOutputItem] は、ツールが返した元の値を保持します。

抽出関数は、ツールの結果を新しい順に確認します。ツールから辞書として渡されたか JSON テキストとして渡されたかにかかわらず、最初に見つかった JSON オブジェクトを返します。形式が正しくないテキスト、リスト、JSON にエンコードできない値はスキップします。該当するオブジェクトが見つからなければ、`"{}"` を返します。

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

`json_tool` をマネージャーの `tools` リストに追加します。ここでは、`get_forecast` がネストされた実行で使われる唯一のツールです。複数のツールがオブジェクトを返す場合は、`call_id` を使って、各結果を対応する [`ToolCallItem`][agents.items.ToolCallItem] に関連付けます。データを共有する前に、`tool_name` を確認し、アプリケーションに必要なフィールドを検証してください。

外側のツールの名前、呼び出し ID、未加工の引数を確認するには、ネストされた実行の結果から [`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation] を読み取ります。[実行結果ガイド](results.md#agent-as-tool-metadata)を参照してください。

### ネストされたエージェント実行のストリーミング {#streaming-nested-agent-runs}

`as_tool` に `on_stream` コールバックを渡すと、ネストされたエージェントが出力するストリーミングイベントを受け取りつつ、ストリームの完了後に最終出力を返せます。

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

主な動作:

- イベントの種類は `StreamEvent["type"]` と同じで、`raw_response_event`、`run_item_stream_event`、`agent_updated_stream_event` です。
- `on_stream` を指定すると、ネストされたエージェントが自動的にストリーミングモードで動作し、ストリーム内のイベントをすべて処理してから最終出力を返します。
- ハンドラーは同期関数でも非同期関数でも構いません。イベントは到着順に渡されます。
- `tool_call` は、モデルによるツール呼び出しを通じてツールが実行された場合に存在します。直接呼び出した場合は `None` のままになることがあります。
- 実行可能なサンプル一式については、`examples/agent_patterns/agents_as_tools_streaming.py` を参照してください。

### 条件に応じたツールの有効化 {#conditional-tool-enabling}

`is_enabled` パラメーターを使うと、実行時にエージェントツールを条件に応じて有効または無効にできます。これにより、コンテキスト、ユーザーの設定、実行時の条件に基づいて、LLM が利用できるツールを動的に絞り込めます。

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

`is_enabled` パラメーターには、次の値を指定できます。

-   **ブール値**: `True`（常に有効）または `False`（常に無効）
-   **呼び出し可能な関数**: `(context, agent)` を受け取り、ブール値を返す関数
-   **非同期関数**: 複雑な条件分岐を処理する非同期関数

無効なツールは実行時に LLM から完全に非表示になるため、次のような用途に役立ちます。

-   リクエストごとに公開する機能の制御
-   環境ごとのツールの利用可否の切り替え（開発環境と本番環境など）
-   異なるツール構成の A/B テスト
-   実行時の状態に応じたツールの動的な絞り込み

ローカルで設定した関数ツールについては、Runner が呼び出し前に `is_enabled` を再評価します。ただし、`is_enabled` が制御するのは、ツールを公開するかどうかと、呼び出しを実行に回すかどうかです。ツールの引数やアクセス対象のリソースに応じた認可に取って代わるものではありません。これらのチェックはツールの実装内で行うか、必要に応じて[ツール入力ガードレール](guardrails.md#tool-guardrails)や[承認](human_in_the_loop.md)を使用してください。MCP サーバーは、保護された操作を自ら認可する必要があります。

関数ツール、MCP ツール、ハンドオフに共通のアプリケーションポリシーを適用するパターンについては、[コンテキスト管理](context.md#use-local-context-for-capability-visibility)を参照してください。

## 試験的機能: Codex ツール {#experimental-codex-tool}

`codex_tool` は Codex CLI をラップして、ツール呼び出し中にエージェントがワークスペースに範囲を限定したタスク（シェル、ファイル編集、MCP ツール）を実行できるようにします。この機能は試験的なものであり、変更される可能性があります。

メインエージェントから、現在の実行を離れずに、作業範囲を限定したワークスペース内のタスクを Codex に委任したい場合に使用してください。デフォルトのツール名は `codex` です。カスタム名を設定する場合、その名前は `codex` と一致するか、`codex_` で始まる必要があります。エージェントに複数の Codex ツールを含める場合は、それぞれに一意の名前を付ける必要があります。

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

まず、次のオプショングループを確認してください。

-   実行範囲: `sandbox_mode` と `working_directory` は、Codex が操作できる範囲を定義します。2 つを組み合わせて使い、作業ディレクトリが Git リポジトリ内にない場合は、`skip_git_repo_check=True` を設定します。
-   スレッドのデフォルト設定: `default_thread_options=ThreadOptions(...)` は、モデル、推論の労力、承認ポリシー、追加のディレクトリ、ネットワークアクセス、Web 検索モードを設定します。従来の `web_search_enabled` よりも、`web_search_mode` を優先してください。
-   ターンのデフォルト設定: `default_turn_options=TurnOptions(...)` は、`idle_timeout_seconds` やオプションのキャンセル用 `signal` など、ターンごとの動作を設定します。
-   ツールの入出力: ツール呼び出しには、`{ "type": "text", "text": ... }` または `{ "type": "local_image", "path": ... }` を持つ `inputs` 項目を少なくとも 1 つ含める必要があります。`output_schema` を使用すると、Codex に構造化された応答を必須にできます。

スレッドの再利用と永続化は、個別に制御します。

-   `persist_session=True` は、同じツールインスタンスへの複数回の呼び出しで、1 つの Codex スレッドを再利用します。
-   `use_run_context_thread_id=True` は、実行コンテキストにスレッド ID を保存し、同じミュータブルなコンテキストオブジェクトを共有する複数の実行間で再利用します。
-   スレッド ID の優先順位は、呼び出しごとの `thread_id`、実行コンテキストのスレッド ID（有効な場合）、設定済みの `thread_id` オプションの順です。
-   実行コンテキストのデフォルトキーは、`name="codex"` の場合は `codex_thread_id`、`name="codex_<suffix>"` の場合は `codex_thread_id_<suffix>` です。`run_context_thread_id_key` で上書きできます。

ランタイム設定:

-   認証: `CODEX_API_KEY`（推奨）または `OPENAI_API_KEY` を設定するか、`codex_options={"api_key": "..."}` を渡します。
-   ランタイム: `codex_options.base_url` は、CLI のベース URL を上書きします。
-   バイナリの解決: CLI のパスを固定するには、`codex_options.codex_path_override`（または `CODEX_PATH`）を設定します。設定しない場合、SDK は `PATH` から `codex` を解決し、見つからなければ同梱のベンダーバイナリを使用します。
-   環境: `codex_options.env` は、サブプロセスの環境を完全に制御します。指定した場合、サブプロセスは `os.environ` を継承しません。
-   ストリームの上限: `codex_options.codex_subprocess_stream_limit_bytes`（または `OPENAI_AGENTS_CODEX_SUBPROCESS_STREAM_LIMIT_BYTES`）は、標準出力と標準エラー出力を読み取るリーダーの上限を制御します。有効範囲は `65536` から `67108864` で、デフォルトは `8388608` です。
-   ストリーミング: `on_stream` は、スレッドやターンのライフサイクルイベントと項目イベント（`reasoning`、`command_execution`、`mcp_tool_call`、`file_change`、`web_search`、`todo_list`、`error` の項目更新）を受け取ります。
-   出力: 実行結果には `response`、`usage`、`thread_id` が含まれます。使用量は `RunContextWrapper.usage` に加算されます。

リファレンス:

-   [Codex ツール API リファレンス](ref/extensions/experimental/codex/codex_tool.md)
-   [ThreadOptions リファレンス](ref/extensions/experimental/codex/thread_options.md)
-   [TurnOptions リファレンス](ref/extensions/experimental/codex/turn_options.md)
-   実行可能なサンプル一式については、`examples/tools/codex.py` と `examples/tools/codex_same_thread.py` を参照してください。