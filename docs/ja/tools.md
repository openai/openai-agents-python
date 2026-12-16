---
search:
  exclude: true
---
# ツール

ツールを使うと、エージェントはデータの取得、コードの実行、外部 API の呼び出し、さらにはコンピュータ操作などを実行できます。SDK は 5 つのカテゴリーをサポートしています。

-   OpenAI がホストするツール: OpenAI のサーバー上でモデル向けに実行されます。
-   ローカル／ランタイム実行ツール: `ComputerTool` と `ApplyPatchTool` は常にお使いの環境で実行され、`ShellTool` はローカルまたはホストされたコンテナで実行できます。
-   `FunctionTool` インスタンス: 任意の Python 関数をツールとしてラップします。
-   Agents as tools: 完全なハンドオフを行わずに、エージェントを呼び出し可能なツールとして公開します。
-   実験的機能: Codex ツール: ツール呼び出しからワークスペーススコープの Codex タスクを実行します。

## ツールタイプの選択 {#choosing-a-tool-type}

このページをカタログとして使用し、制御対象のランタイムに対応するセクションへ移動してください。

| 目的 | 参照先 |
| --- | --- |
| OpenAI が管理するツール（Web 検索、ファイル検索、Code Interpreter、ホストされた MCP、画像生成）を使用する | [ホストされたツール](#hosted-tools) |
| ツール検索を使用して、大規模なツール群の読み込みをランタイムまで遅延させる | [ホストされたツール検索](#hosted-tool-search) |
| 生成された JavaScript から複数のツール呼び出しを調整する | [プログラムによるツール呼び出し](#programmatic-tool-calling) |
| 独自のプロセスまたは環境でツールを実行する | [ローカルランタイムツール](#local-runtime-tools) |
| Python 関数をツールとしてラップする | [関数ツール](#function-tools) |
| ハンドオフを行わずに、あるエージェントから別のエージェントを呼び出せるようにする | [Agents as tools](#agents-as-tools) |
| エージェントからワークスペーススコープの Codex タスクを実行する | [実験的機能: Codex ツール](#experimental-codex-tool) |

## ホストされたツール {#hosted-tools}

OpenAI は、[`OpenAIResponsesModel`][agents.models.openai_responses.OpenAIResponsesModel] を使用する場合に、いくつかの組み込みツールを提供しています。

-   [`WebSearchTool`][agents.tool.WebSearchTool] を使用すると、エージェントは Web を検索できます。
-   [`FileSearchTool`][agents.tool.FileSearchTool] を使用すると、OpenAI ベクトルストアから情報を取得できます。
-   [`CodeInterpreterTool`][agents.tool.CodeInterpreterTool] を使用すると、LLM はサンドボックス環境でコードを実行できます。
-   [`HostedMCPTool`][agents.tool.HostedMCPTool] は、リモート MCP サーバーのツールをモデルに公開します。
-   [`ImageGenerationTool`][agents.tool.ImageGenerationTool] は、プロンプトから画像を生成します。
-   [`ToolSearchTool`][agents.tool.ToolSearchTool] を使用すると、モデルは遅延されたツール、名前空間、またはホストされた MCP サーバーを必要に応じて読み込めます。
-   [`ProgrammaticToolCallingTool`][agents.tool.ProgrammaticToolCallingTool] を使用すると、モデルは生成された JavaScript から対象ツールを調整できます。

ホストされた検索の高度なオプション:

-   `FileSearchTool` は、`vector_store_ids` および `max_num_results` に加えて、`filters`、`ranking_options`、`include_search_results` をサポートします。`max_num_results` には 1 から 50 までの整数を設定します。`None` または 0 を指定すると、プロバイダーのデフォルト値が使用されます。
-   `WebSearchTool` は、`filters`、`user_location`、`search_context_size`、`external_web_access`、`search_content_types`、`image_settings` をサポートします。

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

Web 検索で画像を返す場合は、`search_content_types` に `"image"` を含めます。また、モデルが裏付けとなるテキスト結果を必要とする場合は、`"text"` も含めます。`image_settings.max_results` では正の数の画像結果を要求し、`image_settings.caption` では、利用可能な場合に短い説明を要求します。`"image"` が存在する場合、SDK は `web_search_call.results` を自動的に要求します。これらの raw 結果は、アシスタントメッセージとは別に、[`RunResult.raw_responses`](results.md#raw-responses) 内の `web_search_call` 項目に保存され、`image_url`、`source_website_url`、`thumbnail_url`、`caption` を含む場合があります。OpenAI の[画像検索結果ガイド](https://developers.openai.com/api/docs/guides/tools-web-search#image-search-results)を参照してください。

### ホストされたツール検索 {#hosted-tool-search}

ツール検索を使用すると、OpenAI Responses モデルは大規模なツール群の読み込みをランタイムまで遅延できるため、モデルは現在のターンに必要なサブセットのみを読み込みます。多数の関数ツール、名前空間グループ、またはホストされた MCP サーバーがあり、すべてのツールを事前に公開せずにツールスキーマのトークン数を削減したい場合に便利です。

エージェントの構築時点で候補ツールが判明している場合は、ホストされたツール検索から始めてください。アプリケーションが読み込む対象を動的に決定する必要がある場合、Responses API はクライアント実行型のツール検索もサポートしますが、標準の `Runner` ではそのモードは自動実行されません。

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

留意事項:

-   ホストされたツール検索は、OpenAI Responses モデルでのみ利用できます。
-   エージェントに遅延読み込み対象を設定する場合は、`ToolSearchTool()` を 1 つだけ追加してください。
-   検索可能な対象には、`@function_tool(defer_loading=True)`、`tool_namespace(name=..., description=..., tools=[...])`、`HostedMCPTool(tool_config={..., "defer_loading": True})` が含まれます。
-   遅延読み込みする関数ツールは、`ToolSearchTool()` と組み合わせる必要があります。名前空間のみの構成では、モデルが必要に応じて適切なグループを読み込めるように、`ToolSearchTool()` も使用できます。
-   `tool_namespace()` は、`FunctionTool` インスタンスを共通の名前空間名と説明の下にグループ化します。これは通常、`crm`、`billing`、`shipping` など、関連するツールが多数ある場合に最適です。
-   OpenAI の公式ベストプラクティスは、[可能な限り名前空間を使用する](https://developers.openai.com/api/docs/guides/tools-tool-search#use-namespaces-where-possible)ことです。
-   可能な場合は、個別に遅延された多数の関数よりも、名前空間またはホストされた MCP サーバーを優先してください。通常、モデルにとってより優れた高レベルの検索対象となり、トークンもより節約できます。
-   名前空間には、即時利用可能なツールと遅延ツールを混在させられます。`defer_loading=True` がないツールはすぐに呼び出せますが、同じ名前空間内の遅延ツールはツール検索を通じて読み込まれます。
-   目安として、各名前空間は比較的小さく保ち、できれば関数を 10 個未満にしてください。
-   名前付きの `tool_choice` では、単独の名前空間名や遅延専用ツールを対象にできません。`auto`、`required`、または実際に呼び出し可能なトップレベルのツール名を使用してください。
-   `ToolSearchTool(execution="client")` は、Responses を手動でオーケストレーションするためのものです。モデルがクライアント実行型の `tool_search_call` を出力した場合、標準の `Runner` は代わりに実行せず、例外を発生させます。
-   ツール検索のアクティビティは、専用の項目タイプとイベントタイプを使用して、[`RunResult.new_items`](results.md#new-items) および [`RunItemStreamEvent`](streaming.md#run-item-event-names) に表示されます。
-   名前空間による読み込みとトップレベルの遅延ツールの両方を扱う、実行可能な完全なコード例については、`examples/tools/tool_search.py` を参照してください。
-   公式プラットフォームガイド: [ツール検索](https://developers.openai.com/api/docs/guides/tools-tool-search)。

### プログラムによるツール呼び出し {#programmatic-tool-calling}

プログラムによるツール呼び出しを使用すると、対応する OpenAI Responses モデルが JavaScript を生成し、対象ツールを呼び出して出力を結合し、1 つの結果をモデルに返せます。ツール呼び出しのたびにモデルとのラウンドトリップを行うことなく、ループ、分岐、並列呼び出し、または中間計算を活用できる、範囲の限定されたワークフローに便利です。

生成されたプログラムは、新しいホスト型 V8 環境で実行されます。Node.js API、ファイルシステムやネットワークへのアクセス、永続プロセスは利用できません。プログラムが操作できるのは、明示的に許可したツールのみです。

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

留意事項:

-   プログラムによるツール呼び出しは、対応する OpenAI Responses モデルでのみ利用できます。`ProgrammaticToolCallingTool()` と `tool_choice="programmatic_tool_calling"` は、Chat Completions モデルおよび Responses 以外のバックエンドでは拒否されます。
-   エージェントに追加できる `ProgrammaticToolCallingTool()` は最大 1 つです。また、エージェントは、プログラムから呼び出し可能なツールを少なくとも 1 つ、または名前空間、遅延関数、遅延されたホスト型 MCP サーバーに基づく `ToolSearchTool()` を公開する必要があります。検索可能な対象を持たない単独の `ToolSearchTool()` は拒否されます。
-   `allowed_callers` は、ツールを呼び出す方法を制御します。省略した場合は、モデルからの直接呼び出しのみが許可されます。プログラムのみからアクセスする場合は `["programmatic"]`、両方を許可する場合は `["direct", "programmatic"]` を使用します。
-   オプトインできる SDK ツールタイプは、`FunctionTool`、`CustomTool`、`ShellTool`、`ApplyPatchTool`、`HostedMCPTool`、`CodeInterpreterTool` です。関数、カスタム、シェル、apply-patch ツールでは、`allowed_callers` が直接公開されます。ホストされた MCP と Code Interpreter では、`tool_config` 内に `allowed_callers` を設定します。
-   `@function_tool(allowed_callers=[...])` では、Pydantic モデル、TypedDict、dataclass などの構造化された戻り値アノテーションは、自動的に厳密なオブジェクト出力スキーマになります。戻り値はプログラムに返される前に、そのスキーマに対して検証されます。関数に使用可能なアノテーションがない場合は `output_type=...` を使用し、厳密なオブジェクトスキーマがすでにある場合は、より低レベルのエスケープハッチである `output_json_schema={...}` を使用します。`output_type` と `output_json_schema` は同時に指定できません。`str`、`Any`、`None` の戻り値アノテーションは、出力スキーマを作成しません。スキーマに基づくプログラム所有の呼び出しでは、自由形式のテキストが出力スキーマを満たさないため、デフォルトの失敗フォーマッターは無効になります。そのため、スキーマに準拠した JSON を返すカスタム `failure_error_function` を指定しない限り、ハンドラーの例外は伝播します。
-   プログラム所有の SDK ツールでも、通常の Runner ライフサイクルが使用されます。ツール入出力のガードレール、フック、タイムアウト、同時実行数制限、承認、セッション、`RunState` の一時停止／再開動作は引き続き適用され、SDK は各子呼び出しと呼び出し元プログラムとの関係を保持します。
-   `ProgrammaticToolCallingTool()` が存在する場合、プログラムの実行前であっても、モデルリクエストの再試行にはより厳格なリプレイ安全性の境界が適用されます。SDK は、これらのリクエストについて、プロバイダー管理の再試行と WebSocket のイベント前再試行を無効にします。Runner の再試行ポリシーは、プロバイダーの指示によってリプレイが安全であると明示された場合にのみ再試行します。`retry_policies.network_error()` だけでは、この境界を上書きできません。
-   承認が重要なツールや影響の大きいツールは、通常、直接呼び出しのままにしておく方が適しています。これにより、大規模なプログラムの一部になる前に、各アクションを人が確認できます。プログラム所有の呼び出しが承認待ちで一時停止した場合は、`RunState` を通じて中断を解決し、通常どおり元の実行を再開します。
-   プログラムによるツール呼び出しは、[ホストされたツール検索](#hosted-tool-search)と組み合わせられます。生成されたプログラムから呼び出す前に、モデルが遅延ツールを読み込む必要があります。
-   `program` 項目と、その通常のプログラム所有の子ツール呼び出しは、[`ToolCallItem`][agents.items.ToolCallItem] エントリとして表示されます。対応する `program_output` は、[`ToolCallOutputItem`][agents.items.ToolCallOutputItem] として表示されます。ホストされた MCP の承認リクエストとツールカタログでは、代わりに専用の MCP 項目とストリームイベントが使用されます。確認方法の詳細については、[実行結果](results.md#new-items)と[ストリーミング](streaming.md#run-item-event-names)を参照してください。
-   並行インベントリ計画の実行可能な完全なコード例については、`examples/tools/programmatic_tool_calling.py` を参照してください。
-   公式プラットフォームガイド: [プログラムによるツール呼び出し](https://developers.openai.com/api/docs/guides/tools-programmatic-tool-calling)。

### ホストされたコンテナシェルとスキル {#hosted-container-shell-skills}

`ShellTool` は、OpenAI がホストするコンテナでの実行もサポートします。ローカルランタイムではなく、管理されたコンテナ内でモデルにシェルコマンドを実行させる場合は、このモードを使用します。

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

留意事項:

-   ホストされたシェルは、Responses API のシェルツールを通じて利用できます。
-   `container_auto` はリクエスト用のコンテナをプロビジョニングし、`container_reference` は既存のコンテナを再利用します。
-   `container_auto` には、`file_ids` と `memory_limit` も含められます。
-   `environment.skills` は、スキル参照とインラインのスキルバンドルを受け付けます。
-   ホストされた環境では、`ShellTool` に `executor`、`needs_approval`、`on_approval` を設定しないでください。
-   `network_policy` は、`disabled` モードと `allowlist` モードをサポートします。
-   許可リストモードでは、`network_policy.domain_secrets` によって、ドメインスコープのシークレットを名前で注入できます。
-   完全なコード例については、`examples/tools/container_shell_skill_reference.py` と `examples/tools/container_shell_inline_skill.py` を参照してください。
-   OpenAI プラットフォームガイド: [シェル](https://platform.openai.com/docs/guides/tools-shell)と[スキル](https://platform.openai.com/docs/guides/tools-skills)。

## ローカルランタイムツール {#local-runtime-tools}

ローカルランタイムツールは、モデルレスポンス自体の外部で実行されます。いつ呼び出すかはモデルが引き続き決定しますが、実際の処理はアプリケーションまたは設定済みの実行環境が行います。

`ComputerTool` と `ApplyPatchTool` には、常にお客様が提供するローカル実装が必要です。`ShellTool` は両方のモードにまたがります。管理された実行を行う場合は前述のホストされたコンテナ構成を使用し、独自のプロセスでコマンドを実行する場合は、以下のローカルランタイム構成を使用します。

ローカルランタイムツールでは、実装を提供する必要があります。

-   [`ComputerTool`][agents.tool.ComputerTool]: GUI／ブラウザーの自動化を有効にするには、[`Computer`][agents.computer.Computer] または [`AsyncComputer`][agents.computer.AsyncComputer] インターフェースを実装します。
-   [`ShellTool`][agents.tool.ShellTool]: ローカル実行とホストされたコンテナ実行の両方に対応する最新のシェルツールです。
-   [`LocalShellTool`][agents.tool.LocalShellTool]: 従来のローカルシェル統合です。
-   [`ApplyPatchTool`][agents.tool.ApplyPatchTool]: 差分をローカルに適用するには、[`ApplyPatchEditor`][agents.editor.ApplyPatchEditor] を実装します。利用可能な場合は、エディター操作とそれを包含するツール呼び出しを関連付けるために、`ApplyPatchOperation.call_id` を使用します。
-   ローカルシェルのスキルは、`ShellTool(environment={"type": "local", "skills": [...]})` で利用できます。

シェルアクションのタイムアウトでは、有限のタイムアウトとして正の整数のミリ秒値を使用します。0 は実行プログラムの実装間で移植可能な意味を持たないため、SDK はローカルの `ShellTool` 実行プログラムを呼び出す前に、`0` と `None` の両方を明示的なタイムアウトなしとして扱います。それ以外の値は、実行プログラムを呼び出す前に拒否されます。これはタイムアウトフィールドに固有の動作です。`max_output_length=0` は、キャプチャされた出力を空にするためのサポート対象リクエストのままです。

### ローカルシェルとファイル編集の承認 {#approval-for-local-shell-and-file-edits}

ローカルの `ShellTool` と `ApplyPatchTool` のデフォルトは、`needs_approval=False` です。この設定では、SDK は承認を要求せずに実行プログラムまたはエディターを呼び出せます。コマンドの実行場所やファイルの変更先は実装によって決まり、実装側で意図したリソース権限と分離を強制する必要があります。SDK の承認機能がサンドボックスを提供するわけではありません。

レビューが必要なコマンドまたはファイル編集では、ツールに `needs_approval=True` を設定するか、承認が必要な呼び出しに対して `True` を返す呼び出し可能なポリシーを指定します。`on_approval` コールバックがない場合、実行プログラムまたはエディターを呼び出す前に実行が一時停止し、`result.interruptions` に保留中のリクエストが返されます。`RunState` を通じてそれらのリクエストを承認または拒否し、[Human-in-the-loop ガイド](human_in_the_loop.md)の説明に従って実行を再開します。

アプリケーションコードで直ちに判断するには、`needs_approval` と `on_approval` の両方を設定します。SDK が `on_approval` を呼び出すのは、その呼び出しに承認が必要で、既存の承認判断がない場合のみです。コールバックを設定するだけでは、承認は有効になりません。CLI プロンプトについては `examples/tools/shell.py`、手動の中断処理については `examples/tools/shell_human_in_the_loop.py` を参照してください。一方、`examples/tools/apply_patch.py` のコード例では、ファイルを変更する前にエディター内で確認を求めます。

ローカルの `ShellTool` と `ApplyPatchTool` に対する永続的な判断は、同じタイプおよび名前を持つ別のエージェントのツールへのハンドオフ後、または同じ `RunContextWrapper` を再利用する別の実行にも引き継げます。実行プログラムまたはエディターの権限が異なる場合は呼び出しごとの判断を使用し、異なる実行権限で新しい実行を開始する場合は新しいラッパーを使用します。呼び出しごとの判断や再開時のコンテキスト上書きで保存済みの承認が消去されない理由など、詳細については[承認スコープに関する警告](human_in_the_loop.md#how-the-approval-flow-works)を参照してください。

たとえば、サンドボックスポリシーを強制する実行プログラムを通じて、アプリケーションが自動実行を意図的に許可する場合は、`needs_approval=False` を維持してください。ホストされたシェル環境は、SDK のローカル `needs_approval` または `on_approval` 設定をサポートしていません。

### ComputerTool と Responses のコンピュータツール {#computertool-and-the-responses-computer-tool}

`ComputerTool` は引き続きローカルハーネスです。お客様が [`Computer`][agents.computer.Computer] または [`AsyncComputer`][agents.computer.AsyncComputer] の実装を提供すると、SDK はそのハーネスを OpenAI Responses API のコンピュータインターフェースにマッピングします。

[`Agent`][agents.agent.Agent] に `model` が設定されていない場合は、通常の SDK モデル選択の優先順位が適用されます。現在、組み込みの SDK デフォルトである [`gpt-5.6-luna`](https://developers.openai.com/api/docs/models/gpt-5.6-luna) はコンピュータ操作をサポートしています。`OPENAI_DEFAULT_MODEL` または `RunConfig.model` によってそのデフォルトを上書きする場合は、コンピュータ操作をサポートするモデルを選択してください。コンピュータ操作ワークロードに対して異なる機能とコストの構成を選択する場合は、エージェントに `model` を設定します。以下のコード例では [`gpt-6.2-sol`](https://developers.openai.com/api/docs/models/gpt-6.2-sol) を使用していますが、代わりに [GPT-5.6 Terra](https://developers.openai.com/api/docs/models/gpt-5.6-terra) や [GPT-5.6 Luna](https://developers.openai.com/api/docs/models/gpt-5.6-luna) など、コンピュータ操作をサポートする別のモデルも選択できます。

`gpt-6.2-sol` など、GA の組み込みコンピュータツールをサポートするモデルへの明示的なリクエストでは、SDK は `{"type": "computer"}` ペイロードを送信します。以前の `computer-use-preview` モデルへのリクエストでは、SDK は引き続きプレビューペイロード `{"type": "computer_use_preview", "environment": ..., "display_width": ..., "display_height": ...}` を送信します。これは、プラットフォームの [`computer-use-preview` からの移行](https://developers.openai.com/api/docs/guides/tools-computer-use-integration#migration-from-computer-use-preview)を反映しています。

-   モデル: `computer-use-preview` -> `gpt-6.2-sol`
-   ツールセレクター: `computer_use_preview` -> `computer`
-   コンピュータ呼び出しの形式: `computer_call` ごとに 1 つの `action` -> `computer_call` 上でバッチ化された `actions[]`
-   切り詰め: プレビューパスでは `ModelSettings(truncation="auto")` が必須 -> GA パスでは不要

SDK は、Responses リクエスト上のモデルを使用して、コンピュータツールのペイロードを選択します。

[`ComputerTool`][agents.tool.ComputerTool] が存在する場合、`tool_choice="computer"`、`"computer_use"`、`"computer_use_preview"` はすべて受け付けられ、有効なリクエストモデルに一致する組み込みセレクターへ正規化されます。`ComputerTool` がない場合、これらの文字列は引き続き通常の関数名として動作します。

`ComputerTool` が [`ComputerProvider`][agents.tool.ComputerProvider] ファクトリーに基づく場合、この違いが重要になります。GA の `computer` ペイロードでは、シリアライズ時に `environment` や寸法が不要なため、ファクトリーが `Computer` または `AsyncComputer` インスタンスを生成する前にシリアライズできます。プレビュー互換のシリアライズでは、SDK が `environment`、`display_width`、`display_height` を送信できるように、解決済みの `Computer` または `AsyncComputer` インスタンスが引き続き必要です。

ランタイムでは、どちらのパスも同じローカルハーネスを使用します。プレビューのレスポンスでは、単一の `action` を持つ `computer_call` 項目が出力されます。GA のレスポンスでは、バッチ化された `actions[]` が出力される場合があり、SDK は `computer_call_output` スクリーンショット項目を生成する前に、それらを順番に実行します。Playwright ベースの実行可能なハーネスについては、`examples/tools/computer_use.py` を参照してください。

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

#### 保留中のコンピュータ安全性チェック {#pending-computer-safety-checks}

Responses API は、アプリケーションが確認すべき懸念事項を示すために、`computer_call` に `pending_safety_checks` を含める場合があります。各チェックには `id` があり、任意で `code` フィールドと `message` フィールドが含まれます。これらは懸念事項の種類と詳細を示します。これらのチェックは API から提供され、Agents SDK はコールバックに渡します。`pending_safety_checks` と `acknowledged_safety_checks` については [Responses API リファレンス](https://developers.openai.com/api/reference/resources/responses/methods/create)を、アプリケーションレベルの注意事項については[コンピュータ操作の安全性ガイダンス](https://developers.openai.com/api/docs/guides/tools-computer-use#run-safely)を参照してください。

フラグが付いたコンピュータ呼び出しを続行するかどうかを判断するには、[`ComputerTool.on_safety_check`][agents.tool.ComputerTool.on_safety_check] を設定します。SDK は、呼び出しに保留中のチェックが含まれる場合にのみ、呼び出しのアクションを実行する前にこのコールバックを呼び出します。

コールバックは、一度に 1 つの [`ComputerToolSafetyCheckData`][agents.tool.ComputerToolSafetyCheckData] を受け取ります。そのチェックを確認済みとするには、`True` を返します。呼び出しのアクションまたはスクリーンショットが実行される前に [`UserError`][agents.exceptions.UserError] を発生させるには、`False` を返します。コールバックが設定されている場合、SDK は報告されたすべてのチェックが確認済みであることを要求します。コールバックは同期または非同期にできます。

`on_safety_check` を省略した場合、SDK は実行を続行し、チェックは未確認のままにします。SDK が自動的に人へ確認を求めることはありません。フラグが付いた呼び出しのレビューをアプリケーションで必要とする場合は、コールバックを明示的に設定してください。たとえば、次の保守的なポリシーでは、フラグが付いたすべての呼び出しを拒否します。

```python
from agents import AsyncComputer, Computer, ComputerTool
from agents.tool import ComputerToolSafetyCheckData


def reject_flagged_call(data: ComputerToolSafetyCheckData) -> bool:
    return False


def computer_tool_with_safety_checks(computer: Computer | AsyncComputer) -> ComputerTool:
    return ComputerTool(computer=computer, on_safety_check=reject_flagged_call)
```

レビュー済みの呼び出しを許可するには、`reject_flagged_call` を、`data.safety_check` と提案された `data.tool_call` をアプリケーションのレビュー担当者に提示し、判断を待って、その判断を返すコールバックに置き換えます。不明なチェックコードも、レビューが必要なものとして扱ってください。

保留中のチェックがないコンピュータ呼び出しでは、このコールバックは呼び出されません。すべてのコンピュータアクションに適用する必要があるポリシーは、コンピュータハーネス内で強制してください。人の判断を収集するには、コールバック側でそのやり取りを手配して判断を返す必要があります。SDK が `RunResult.interruptions` を設定したり、[Human-in-the-loop](human_in_the_loop.md) で説明されている一時停止／再開フローを使用したりすることはありません。

## 関数ツール {#function-tools}

任意の Python 関数をツールとして使用できます。Agents SDK がツールを自動的に設定します。

-   ツール名には Python 関数の名前が使用されます（または名前を指定できます）
-   ツールの説明は関数の docstring から取得されます（または説明を指定できます）
-   関数入力のスキーマは、関数の引数から自動的に作成されます
-   無効化されていない限り、各入力の説明は関数の docstring から取得されます

`@tool` で作成されたツールでは、読み取り専用の `__wrapped__` 属性を通じて元の Python 呼び出し可能オブジェクトが公開されます。これは確認やテストに便利ですが、直接呼び出すと、スキーマ検証、コンテキスト注入、ガードレール、タイムアウト、失敗処理、トレーシングなど、ツールランタイムのパイプラインがバイパスされます。手動で構築した `FunctionTool` インスタンスでは、`__wrapped__` は公開されません。

関数シグネチャの抽出には Python の `inspect` モジュールを使用し、docstring の解析には [`griffe`](https://mkdocstrings.github.io/griffe/)、スキーマの作成には `pydantic` を使用します。

OpenAI Responses モデルを使用している場合、`@function_tool(defer_loading=True)` は `ToolSearchTool()` によって読み込まれるまで関数ツールを非表示にします。また、[`tool_namespace()`][agents.tool.tool_namespace] を使用して、関連する関数ツールをグループ化できます。完全な設定と制約については、[ホストされたツール検索](#hosted-tool-search)を参照してください。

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

1.  関数の引数には任意の Python 型を使用でき、関数は同期または非同期にできます。
2.  docstring が存在する場合は、説明と引数の説明を取得するために使用されます。
3.  関数は、実行コンテキストを最初の引数として任意で受け取れます。また、ツール名、説明、使用する docstring スタイルなどの上書きも設定できます。
4.  デコレーターを適用した関数をツールのリストに渡せます。

??? note "出力を表示するには展開してください"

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

### 非同期関数ツールへのデコレーター適用 {#decorating-an-async-function-tool}

モデルがツールの実行結果として `<coroutine object ...>` のようなテキストを受け取る場合は、デコレーターを確認してください。`functools.wraps` は、SDK が入力スキーマに使用するシグネチャを保持します。通常の同期ラッパーがコルーチンを返した場合、SDK はそれを await しません。ツール本体が実行されないまま、モデルがコルーチンの文字列表現を受け取る可能性があります。

`@tool`（または `@function_tool`）を最も外側に維持してください。`async def` を使用してラッパーを定義し、ツール関数を await します。このデコレーターは、呼び出し元が空白ではない都市名を指定したことを確認します。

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

`city="Tokyo"` の場合、モデルは `sunny in Tokyo` を受け取ります。ラッパーがトランザクションを開く場合は、ツールの実行中にトランザクションが開いたままになるように、トランザクション内で関数を await してください。

非同期ラッパーはイベントループ上で実行されます。ワーカースレッドで安全に実行できる場合は、`asyncio.to_thread` を使用して、ブロッキング処理をイベントループの外へ移動してください。

### 関数ツールからの画像またはファイルの返却 {#returning-images-or-files-from-function-tools}

テキスト出力を返すだけでなく、関数ツールの出力として 1 つ以上の画像またはファイルを返せます。そのためには、次のいずれかを返します。

-   画像: [`ToolOutputImage`][agents.tool.ToolOutputImage]（または TypedDict 版の [`ToolOutputImageDict`][agents.tool.ToolOutputImageDict]）
-   ファイル: [`ToolOutputFileContent`][agents.tool.ToolOutputFileContent]（または TypedDict 版の [`ToolOutputFileContentDict`][agents.tool.ToolOutputFileContentDict]）
-   テキスト: 文字列、文字列化可能なオブジェクト、または [`ToolOutputText`][agents.tool.ToolOutputText]（または TypedDict 版の [`ToolOutputTextDict`][agents.tool.ToolOutputTextDict]）

### カスタム関数ツール {#custom-function-tools}

Python 関数をツールとして使用したくない場合もあります。必要に応じて、[`FunctionTool`][agents.tool.FunctionTool] を直接作成できます。次の項目を指定する必要があります。

-   `name`
-   `description`
-   引数の JSON スキーマである `params_json_schema`
-   [`ToolContext`][agents.tool_context.ToolContext] と JSON 文字列形式の引数を受け取り、ツール出力（たとえば、テキスト、構造化されたツール出力オブジェクト、出力のリスト）を返す非同期関数である `on_invoke_tool`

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

前述のとおり、関数シグネチャを自動的に解析してツールのスキーマを抽出し、docstring を解析してツールと個々の引数の説明を抽出します。これに関する留意事項は次のとおりです。

1. シグネチャの解析は `inspect` モジュールを通じて行われます。型アノテーションを使用して引数の型を把握し、スキーマ全体を表す Pydantic モデルを動的に構築します。Python の基本型、Pydantic モデル、TypedDict など、ほとんどの型をサポートします。
2. docstring の解析には `griffe` を使用します。サポートされる docstring 形式は、`google`、`sphinx`、`numpy` です。docstring 形式の自動検出を試みますが、これはベストエフォートであり、`function_tool` の呼び出し時に明示的に設定することもできます。`use_docstring_info` を `False` に設定して、docstring の解析を無効にすることもできます。Google スタイルの docstring では、パーサーは要約テキストの直後に空行を挟まず配置された `Args:`、`Arguments:`、`Params:`、`Parameters:` セクションも受け付けます。

スキーマ抽出のコードは、[`agents.function_schema`][] にあります。

### Pydantic Field による引数の制約と説明 {#constraining-and-describing-arguments-with-pydantic-field}

Pydantic の [`Field`](https://docs.pydantic.dev/latest/concepts/fields/) を使用して、ツール引数に制約（数値の最小値／最大値、文字列の長さやパターンなど）と説明を追加できます。Pydantic と同様に、デフォルト値ベース（`arg: int = Field(..., ge=1)`）と `Annotated`（`arg: Annotated[int, Field(..., ge=1)]`）の両方の形式がサポートされます。生成される JSON スキーマと検証には、これらの制約が含まれます。

可変長パラメーターの場合、アノテーションは収集される個々の値を記述します。そのため、SDK は `*args` または `**kwargs` を通じて指定された各値に `Annotated[..., Field(...)]` の制約を適用します。一方、省略された可変長パラメーターは、有効な空のコレクションのままです。

SDK は、可変長パラメーター（`*args` または `**kwargs`）のアノテーション内にある `Field(description=...)` を無視します。収集されるパラメーターを説明するには、関数の docstring 内のパラメーター項目、または `Annotated` 内の文字列（たとえば `*scores: Annotated[int, "Exam scores", Field(ge=0, le=100)]`）を使用します。docstring の解析が有効で、両方の情報源に説明がある場合は、docstring の説明が優先されます。

`**kwargs` では、`@tool(strict_mode=False)` を使用し、パラメーター名と同じ名前のネストされたオブジェクト内にキーワード値を指定します。たとえば、`**scores: int` を持つツールは `{"scores": {"exam": 90}}` を受け取ります。

スカラーの位置引数には、`*args: T` のアノテーションを付けます。各位置引数自体が同種のタプルである場合は、`*args: tuple[T, ...]` を使用します。1 つの固定タプル形状では可変長の位置引数列を記述できないため、SDK は `*args: tuple[int, str]` のような固定長タプルのアノテーションを拒否します。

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

`@function_tool(timeout=...)` を使用して、非同期関数ツールに呼び出しごとのタイムアウトを設定できます。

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

タイムアウトに達した場合のデフォルト動作は `timeout_behavior="error_as_result"` であり、モデルから確認できるタイムアウトメッセージ（たとえば `Tool 'slow_lookup' timed out after 2 seconds.`）を送信します。

タイムアウト処理は次のように制御できます。

-   `timeout_behavior="error_as_result"`（デフォルト）: モデルが復旧できるように、タイムアウトメッセージをモデルへ返します。
-   `timeout_behavior="raise_exception"`: [`ToolTimeoutError`][agents.exceptions.ToolTimeoutError] を発生させ、実行を失敗させます。
-   `timeout_error_function=...`: `error_as_result` を使用する場合のタイムアウトメッセージをカスタマイズします。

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

    タイムアウト設定は、非同期の `@function_tool` ハンドラーでのみサポートされます。

### 関数ツールでのエラー処理 {#handling-errors-in-function-tools}

`@function_tool` を通じて関数ツールを作成する場合、`failure_error_function` を渡せます。これは、ツール呼び出しがクラッシュした場合に、LLM へエラーレスポンスを提供する関数です。

-   デフォルトでは（何も渡さない場合）、エラーが発生したことを LLM に伝える `default_tool_error_function` が実行されます。
-   独自のエラー関数を渡した場合は、それが代わりに実行され、レスポンスが LLM に送信されます。
-   `None` を明示的に渡した場合、ツール呼び出しのエラーは再度発生し、呼び出し元で処理できます。たとえば、モデルが無効な JSON を生成した場合は `ModelBehaviorError`、コードがクラッシュした場合は `UserError` などになる可能性があります。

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

## Agents as tools {#agents-as-tools}

一部のワークフローでは、制御をハンドオフする代わりに、中央のエージェントが専門エージェントのネットワークをオーケストレーションすることがあります。これは、エージェントをツールとしてモデル化することで実現できます。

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

### ツールエージェントのカスタマイズ {#customizing-tool-agents}

`agent.as_tool` は、エージェントをツールへ変換するための便利なメソッドです。`max_turns`、`run_config`、`hooks`、`previous_response_id`、`conversation_id`、`session`、`needs_approval` など、一般的なランタイムオプションをサポートします。また、`parameters`、`input_builder`、`include_input_schema` を使用した構造化入力もサポートします。

状態オプションは、ツール呼び出しによって開始されるネストされたエージェント実行を設定します。親実行の会話状態は自動的には継承されません。クライアント管理の履歴を親実行とネストされた実行の間で共有するには、両方に同じ `session` を明示的に渡します。`Runner.run` と同様に、ネストされた実行には 1 つの状態戦略を選択してください。クライアント管理の `session`、または `previous_response_id` か `conversation_id` を通じたサーバー管理の継続のいずれかです。

```python
from agents.decorators import tool


@tool
async def run_my_agent() -> str:
    """A tool that runs the agent with custom configs"""

    agent = Agent(name="My agent", instructions="...")

    result = await Runner.run(agent, input="...", max_turns=5, run_config=...)

    return str(result.final_output)
```

### ツールエージェントの構造化入力 {#structured-input-for-tool-agents}

デフォルトでは、`Agent.as_tool()` は 1 つの文字列フィールド `input`（`{"input": "..."}`）を持つオブジェクトを想定しますが、`parameters`（Pydantic モデル型または dataclass 型）を渡すことで、構造化スキーマを公開できます。

追加オプション:

- `include_input_schema=True` は、生成されるネスト入力に完全な JSON Schema を含めます。
- `input_builder=...` を使用すると、構造化されたツール引数をネストされたエージェント入力に変換する方法を完全にカスタマイズできます。
- `RunContextWrapper.tool_input` には、ネストされた実行コンテキスト内で解析された構造化ペイロードが含まれます。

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

実行可能な完全なコード例については、`examples/agent_patterns/agents_as_tools_structured.py` を参照してください。

### ツールエージェントの承認ゲート {#approval-gates-for-tool-agents}

`Agent.as_tool(..., needs_approval=...)` は、`function_tool` と同じ承認フローを使用します。承認が必要な場合、実行は一時停止し、保留中の項目が `result.interruptions` に表示されます。その後、`result.to_state()` を使用し、`state.approve(...)` または `state.reject(...)` を呼び出した後に再開します。完全な一時停止／再開パターンについては、[Human-in-the-loop ガイド](human_in_the_loop.md)を参照してください。

### カスタム出力の抽出 {#custom-output-extraction}

特定のケースでは、中央のエージェントへ返す前に、ツールエージェントの出力を変更することがあります。次のような場合に便利です。

-   サブエージェントのチャット履歴から、特定の情報（JSON ペイロードなど）を抽出する。
-   エージェントの最終回答を変換または再フォーマットする（Markdown をプレーンテキストまたは CSV に変換するなど）。
-   出力を検証するか、エージェントのレスポンスが欠落している場合や不正な形式の場合にフォールバック値を提供する。

これは、`as_tool` メソッドに `custom_output_extractor` 引数を指定することで実現できます。

```python
async def extract_json_payload(run_result: RunResult) -> str:
    # Scan the agent’s outputs in reverse order until we find a JSON-like message from a tool call.
    for item in reversed(run_result.new_items):
        if isinstance(item, ToolCallOutputItem) and item.output.strip().startswith("{"):
            return item.output.strip()
    # Fallback to an empty JSON object if nothing was found
    return "{}"


json_tool = data_agent.as_tool(
    tool_name="get_data_json",
    tool_description="Run the data agent and return only its JSON payload",
    custom_output_extractor=extract_json_payload,
)
```

カスタム抽出処理内では、ネストされた [`RunResult`][agents.result.RunResult] から [`agent_tool_invocation`][agents.result.RunResultBase.agent_tool_invocation] も公開されます。これは、ネストされた実行結果を後処理する際に、外側のツール名、呼び出し ID、または raw 引数が必要な場合に便利です。[実行結果ガイド](results.md#agent-as-tool-metadata)を参照してください。

### ネストされたエージェント実行のストリーミング {#streaming-nested-agent-runs}

ネストされたエージェントが出力するストリーミングイベントを受信しつつ、ストリームの完了後に最終出力を返すには、`as_tool` に `on_stream` コールバックを渡します。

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

想定される動作:

- イベントタイプは `StreamEvent["type"]` と同様で、`raw_response_event`、`run_item_stream_event`、`agent_updated_stream_event` です。
- `on_stream` を指定すると、ネストされたエージェントが自動的にストリーミングモードで実行され、最終出力を返す前にストリームが最後まで消費されます。
- ハンドラーは同期または非同期にでき、各イベントは到着順に配信されます。
- ツールがモデルのツール呼び出しを通じて呼び出された場合は、`tool_call` が存在します。直接呼び出した場合は、`None` のままになることがあります。
- 実行可能な完全なサンプルについては、`examples/agent_patterns/agents_as_tools_streaming.py` を参照してください。

### 条件付きのツール有効化 {#conditional-tool-enabling}

`is_enabled` パラメーターを使用して、ランタイムにエージェントツールを条件付きで有効または無効にできます。これにより、コンテキスト、ユーザー設定、またはランタイム条件に基づいて、LLM が利用できるツールを動的に絞り込めます。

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

`is_enabled` パラメーターは、次を受け付けます。

-   **ブール値** : `True`（常に有効）または `False`（常に無効）
-   **呼び出し可能な関数** : `(context, agent)` を受け取り、ブール値を返す関数
-   **非同期関数** : 複雑な条件ロジックに使用する非同期関数

無効化されたツールはランタイムに LLM から完全に隠されるため、次の用途に便利です。

-   リクエストスコープの機能表示
-   環境固有のツール可用性（開発環境と本番環境）
-   異なるツール構成の A/B テスト
-   ランタイム状態に基づく動的なツール絞り込み

ローカルで設定された関数ツールについては、Runner は呼び出し前に `is_enabled` も再評価します。ただし、`is_enabled` は表示とディスパッチを制御するものであり、ツール引数やアクセス対象のリソースに依存する認可の代わりにはなりません。これらのチェックはツール実装内で強制するか、必要に応じて[ツール入力ガードレール](guardrails.md#tool-guardrails)と[承認](human_in_the_loop.md)を使用してください。MCP サーバーは、保護対象の操作を自身で認可する必要があります。

関数ツール、MCP ツール、ハンドオフに 1 つのアプリケーションポリシーを適用するパターンについては、[コンテキスト管理](context.md#use-local-context-for-capability-visibility)を参照してください。

## 実験的機能: Codex ツール {#experimental-codex-tool}

`codex_tool` は Codex CLI をラップし、エージェントがツール呼び出し中にワークスペーススコープのタスク（シェル、ファイル編集、MCP ツール）を実行できるようにします。このインターフェースは実験的機能であり、変更される可能性があります。

メインエージェントが現在の実行を離れることなく、範囲の限定されたワークスペースタスクを Codex に委任する場合に使用します。デフォルトのツール名は `codex` です。カスタム名を設定する場合は、`codex` であるか、`codex_` で始まる必要があります。エージェントに複数の Codex ツールを含める場合、それぞれに一意の名前を使用する必要があります。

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

-   実行対象: `sandbox_mode` と `working_directory` は、Codex が操作できる場所を定義します。これらを組み合わせて使用し、作業ディレクトリが Git リポジトリ内にない場合は `skip_git_repo_check=True` を設定します。
-   スレッドのデフォルト: `default_thread_options=ThreadOptions(...)` は、モデル、推論の強度、承認ポリシー、追加ディレクトリ、ネットワークアクセス、Web 検索モードを設定します。従来の `web_search_enabled` よりも `web_search_mode` を使用してください。
-   ターンのデフォルト: `default_turn_options=TurnOptions(...)` は、`idle_timeout_seconds` や任意のキャンセル用 `signal` など、ターンごとの動作を設定します。
-   ツール I/O: ツール呼び出しには、`{ "type": "text", "text": ... }` または `{ "type": "local_image", "path": ... }` を持つ `inputs` 項目を少なくとも 1 つ含める必要があります。`output_schema` を使用すると、構造化された Codex レスポンスを必須にできます。

スレッドの再利用と永続化は、別々の制御項目です。

-   `persist_session=True` は、同じツールインスタンスへの繰り返しの呼び出しで、1 つの Codex スレッドを再利用します。
-   `use_run_context_thread_id=True` は、同じ可変コンテキストオブジェクトを共有する複数の実行間で、実行コンテキスト内のスレッド ID を保存して再利用します。
-   スレッド ID の優先順位は、呼び出しごとの `thread_id`、実行コンテキストのスレッド ID（有効な場合）、設定済みの `thread_id` オプションの順です。
-   実行コンテキストのデフォルトキーは、`name="codex"` では `codex_thread_id`、`name="codex_<suffix>"` では `codex_thread_id_<suffix>` です。上書きするには `run_context_thread_id_key` を使用します。

ランタイム設定:

-   認証: `CODEX_API_KEY`（推奨）または `OPENAI_API_KEY` を設定するか、`codex_options={"api_key": "..."}` を渡します。
-   ランタイム: `codex_options.base_url` は CLI のベース URL を上書きします。
-   バイナリ解決: CLI のパスを固定するには、`codex_options.codex_path_override`（または `CODEX_PATH`）を設定します。それ以外の場合、SDK は `PATH` から `codex` を解決し、その後、同梱のベンダーバイナリへフォールバックします。
-   環境: `codex_options.env` はサブプロセス環境を完全に制御します。これが指定されている場合、サブプロセスは `os.environ` を継承しません。
-   ストリーム制限: `codex_options.codex_subprocess_stream_limit_bytes`（または `OPENAI_AGENTS_CODEX_SUBPROCESS_STREAM_LIMIT_BYTES`）は、stdout／stderr リーダーの制限を制御します。有効範囲は `65536` から `67108864` で、デフォルトは `8388608` です。
-   ストリーミング: `on_stream` は、スレッド／ターンのライフサイクルイベントと項目イベント（`reasoning`、`command_execution`、`mcp_tool_call`、`file_change`、`web_search`、`todo_list`、`error` の項目更新）を受け取ります。
-   出力: 実行結果には `response`、`usage`、`thread_id` が含まれ、使用量は `RunContextWrapper.usage` に追加されます。

リファレンス:

-   [Codex ツール API リファレンス](ref/extensions/experimental/codex/codex_tool.md)
-   [ThreadOptions リファレンス](ref/extensions/experimental/codex/thread_options.md)
-   [TurnOptions リファレンス](ref/extensions/experimental/codex/turn_options.md)
-   実行可能な完全なサンプルについては、`examples/tools/codex.py` と `examples/tools/codex_same_thread.py` を参照してください。