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


class HistoryAnswer(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    year: int


tutor = Agent(
    model=os.environ["OPENAI_MODEL"],
    instructions='Return only JSON with one integer field, "year".',
)
question = "When did the Western Roman Empire fall?"
result = asyncio.run(tutor.run(question))
if result.output_text is None:
    sys.exit("No answer returned.")

try:
    answer = HistoryAnswer.model_validate_json(result.output_text)
except ValidationError:
    sys.exit("Invalid answer format.")

print(answer.year)
```

Run `python tutor_year.py`. This makes a billable model request. If the model returns `{"year": 476}`, the script prints `476`.

## What the check covers

In alpha.3, `instructions` extends the model's default Codex prompt. Here the prompt asks for JSON. After the turn, Pydantic checks the answer against `HistoryAnswer`.

- `strict=True` rejects a string such as `"476"` in place of an integer.
- `extra="forbid"` rejects fields other than `year`.
- Missing text or failed validation stops the script without printing the response or retrying.

The check can't tell whether the year is correct or undo a tool call. If you [stream an answer](streaming.md#use-the-completed-result), wait for the final result and validate it before displaying it.
