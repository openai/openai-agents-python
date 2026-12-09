from collections.abc import Callable
from functools import partial
from typing import Any


def get_callable_name(func: Callable[..., Any]) -> str:
    """Use callable metadata, a partial's function, or the callable's class name."""
    try:
        return func.__name__
    except AttributeError:
        if not callable(func):
            raise
        if isinstance(func, partial):
            return get_callable_name(func.func)
        return type(func).__name__
