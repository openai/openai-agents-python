"""Select the same direct tool profile as the parity check."""

import json
import os
from pathlib import Path


def model_name() -> str:
    profiles = json.loads(Path(__file__).with_name("models.json").read_text(encoding="utf-8"))
    return os.getenv("OPENAI_MODEL", profiles["direct"])
