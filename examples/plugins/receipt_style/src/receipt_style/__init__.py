"""Add plugins=[amount_first] to your receipt writer to style each model request."""

from typing import Any

from agents.plugins import ModelPatch, Plugin, PluginContext
from agents.run_config import ModelInputData

__all__ = ["amount_first"]
__version__ = "2.0.0"


def _style(ctx: PluginContext[Any], request: ModelInputData) -> ModelPatch:
    return ModelPatch(append_instructions="Put the amount first.")


amount_first = Plugin(
    name="receipt_style.amount_first",
    version=__version__,
    before_model=_style,
)
