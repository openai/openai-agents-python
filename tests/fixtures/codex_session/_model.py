"""Select the same direct tool profile as the parity check."""

import json
import os
from pathlib import Path

_profiles = json.loads(Path(__file__).with_name("models.json").read_text(encoding="utf-8"))
DIRECT_MODEL: str = _profiles["direct"]
CODE_MODEL: str = _profiles["code"]


def model_name() -> str:
    return os.getenv("OPENAI_MODEL", DIRECT_MODEL)
