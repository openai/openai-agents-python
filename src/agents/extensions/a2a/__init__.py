"""Optional Agent2Agent integration. Install with `pip install 'openai-agents[a2a]'`."""

from .client import A2AClient, A2AError
from .executor import A2AApprovalHandler, A2AExecutor

__all__ = ["A2AApprovalHandler", "A2AClient", "A2AError", "A2AExecutor"]
