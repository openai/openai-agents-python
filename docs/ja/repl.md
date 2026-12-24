---
search:
  exclude: true
---
# REPL ユーティリティ

SDK には、ターミナルからエージェントの動作を手軽に対話形式でテストできる `run_demo_loop` が用意されています。


```python
import asyncio
from agents import Agent, run_demo_loop


async def main() -> None:
    agent = Agent(name="Assistant", instructions="You are a helpful assistant.")
    await run_demo_loop(agent)


if __name__ == "__main__":
    asyncio.run(main())
```

`run_demo_loop` は、ターンをまたいで会話履歴を保持しながら、ユーザーに繰り返し入力を求めます。デフォルトでは、モデルの出力を生成されるそばからストリーミングします。上の例を実行すると、run_demo_loop が対話型のチャットセッションを開始します。このセッションでは、繰り返し入力を求め、ターンをまたいで会話履歴全体を保持することで、エージェントがそれまでのやり取りを把握できるようにします。また、エージェントの応答を生成されるそばからリアルタイムで自動的にストリーミングします。

チャットセッションを終了するには、`quit` または `exit` と入力して Enter キーを押すか、キーボードショートカット `Ctrl-D` を使用します。

このデモはモデルのチェックポイントで停止し、実行内容は保存しません。[推論の期限に達した後に再開](running_agents.md#resume-in-another-process)するには、`Runner` を直接使用します。