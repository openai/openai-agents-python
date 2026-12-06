"""Public input policy types for the text turns supported by this runtime."""

from collections.abc import Awaitable, Callable
from typing import TypeAlias

InputCheck: TypeAlias = Callable[[str], Awaitable[bool]]
"""Return exactly True to admit a text turn; every other outcome rejects it."""
