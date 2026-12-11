"""Share a time budget across provider calls in the chat tool loop."""
from contextlib import contextmanager
from contextvars import ContextVar
from time import monotonic

from fastapi import HTTPException

provider_deadline = ContextVar("chat_provider_deadline", default=None)


@contextmanager
def provider_budget(seconds=10):
    token = provider_deadline.set(monotonic() + seconds)
    try:
        yield
    finally:
        provider_deadline.reset(token)


def provider_timeout(default):
    deadline = provider_deadline.get()
    if deadline is None:
        return default
    remaining = deadline - monotonic()
    if remaining <= 0:
        raise HTTPException(504, "This question took too long. Try a shorter question.")
    return min(default, remaining)
