"""Check the SDK-only example. After installing the receipt package, add --installed."""

import argparse
import re
import runpy
from pathlib import Path
from typing import Any

from agents import Agent, RunConfig, Runner
from agents.items import TResponseInputItem
from agents.testing import ScriptedModel, assistant_message
from agents.tracing import set_trace_provider
from agents.tracing.provider import DefaultTraceProvider


def received(agent: Agent[Any]) -> list[str]:
    questions = ["I paid $18.50.", "Can I get a copy of that receipt?"]
    model = ScriptedModel([[assistant_message("Receipt ready.")] for _ in questions])
    settings = RunConfig(model=model)
    history: list[TResponseInputItem] = []
    for question in questions:
        history.append({"role": "user", "content": question})
        result = Runner.run_sync(agent, history, run_config=settings)
        history = result.to_input_list()
    model.assert_complete()
    return [call.system_instructions or "" for call in model.calls]


if __name__ == "__main__":
    set_trace_provider(DefaultTraceProvider())
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--installed", action="store_true", help="Try the guide's three-line Agent")
    docs = Path(__file__).resolve().parents[1]
    if parser.parse_args().installed:
        page = (docs / "plugins/index.md").read_text(encoding="utf-8")
        filename = "receipt_agent.py"
        block = rf'^```python title="{re.escape(filename)}"\n(.*?)^```$'
        (code,) = re.findall(block, page, re.MULTILINE | re.DOTALL)
        namespace: dict[str, Any] = {}
        exec(compile(code, filename, "exec"), namespace)
    else:
        filename = "first.py"
        namespace = runpy.run_path(str(docs / "assets/plugins" / filename))
    checkout: Agent[Any] = namespace["checkout"]
    original = checkout.instructions or ""
    if not isinstance(original, str):
        raise TypeError("Expected the example Agent to use a literal instruction.")
    edited = "\n".join(filter(None, [original, "Put the amount first."]))
    for agent, expected in [
        (checkout, edited),
        (checkout.clone(plugins=[]), original),
    ]:
        actual = received(agent)
        if actual != [expected, expected]:
            raise SystemExit(f"The model received {actual}. Expected {expected!r} both times.")
        case = "installed" if agent is checkout else "removed"
        print(f"{filename}, plugin {case}. The model received {actual!r}.")
