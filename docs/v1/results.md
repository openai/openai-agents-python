# Validate structured output

In alpha.3, a Codex agent returns text or `None` in `result.output_text`. To get a typed value, ask for JSON and check the answer in Python. If you need to keep using `output_type`, [stay on Classic](migration.md#keep-an-existing-workflow-on-classic).

## Read a year from JSON

Complete the [Quickstart](quickstart.md), then save this as `tutor_year.py`. You already have Pydantic as an SDK dependency.

```python
import asyncio
import os
import sys

from pydantic import BaseModel, ConfigDict, ValidationError

from openai_agents import Agent
from openai_agents.codex import MessageItem


class HistoryAnswer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    year: int


tutor = Agent(
    model=os.environ["OPENAI_MODEL"],
    instructions='Return only JSON with one integer field, "year".',
)
question = "When did the Western Roman Empire fall?"
result = asyncio.run(tutor.run(question))

last = None
for item in reversed(result.items):
    if isinstance(item, MessageItem) and item.role == "assistant":
        last = item
        break

if last is None or result.output_text is None:
    sys.exit("No answer returned.")
if last.phase == "commentary":
    sys.exit("The turn ended with commentary.")

try:
    answer = HistoryAnswer.model_validate_json(last.text)
except ValidationError:
    sys.exit("Invalid answer format.")

print(answer.year)
```

Run `python tutor_year.py`. This makes a billable model request. If the model returns `{"year": 476}`, the script prints `476`.

## What the check covers

In alpha.3, `instructions` extends the model's default Codex prompt. Here the prompt asks for JSON.

The script checks the last assistant message. If its `phase` is `"commentary"`, the script stops. Some providers omit the phase. The script accepts unlabeled text for validation. If you require an explicit final answer, accept only `phase == "final_answer"`.

Pydantic checks the text against `HistoryAnswer`.

- `strict=True` rejects a string such as `"476"` in place of an integer.
- `extra="forbid"` rejects fields other than `year`.

On failure, the script exits without printing the rejected text or retrying. The check can't tell whether the year is correct or undo a tool call. For [streaming](streaming.md#use-the-completed-result), check the completed result before displaying any text.
