"""Request-scoped cache for a chat's rebuilt message map.

One chat request reads the same chat several times: preprocessing, the router's
response, and the write path that returns the chat. Each read currently rebuilds
the whole ``{message_id: message}`` map from ``chat_message`` rows (~3 ms for 500
messages), so a single turn pays that cost three times for identical data.

This module keeps the rebuilt map for the duration of **one request**:

* ``begin()`` installs a fresh store and returns a token; ``end(token)`` resets
  it. Both live in an ASGI middleware's ``try/finally``, so the store is dropped
  on success, on exception and on cancellation — it can never survive into the
  next request, and there is no module-level dictionary to leak through.
* If no store is bound (background tasks, scripts, tests), nothing is cached and
  every call behaves exactly as before.
* The key carries the chat's version (``updated_at``, ``current_message_id``,
  ``messages_normalized_at``), but that alone is **not** trusted: ``updated_at``
  is second-granular, so a read-write-read inside one request can land in the
  same second. Every write entry therefore calls ``invalidate(chat_id)``
  explicitly. The version is a second line of defence, not the mechanism.
* A hit returns ``copy.deepcopy`` of the map. Callers hold and mutate what they
  receive — ``middleware`` edits nested ``output``/``info`` values in place and
  already deep-copies them for exactly that reason — so handing out the cached
  object would let one consumer corrupt another's view inside the same request.
  A 500-message deep copy costs ~1.7 ms against the ~3.1 ms rebuild it replaces,
  so a hit is still cheaper than rebuilding.
"""

from __future__ import annotations

import contextvars
import copy
from typing import Any

# chat_id -> (version, messages)
_STORE: contextvars.ContextVar[dict[str, tuple[tuple, dict]] | None] = contextvars.ContextVar(
    'chat_history_cache', default=None
)


def begin() -> contextvars.Token:
    """Start a fresh per-request store; returns the token for :func:`end`."""
    return _STORE.set({})


def end(token: contextvars.Token) -> None:
    """Drop the store. Safe to call from a ``finally`` on any exit path."""
    try:
        _STORE.reset(token)
    except (ValueError, RuntimeError, TypeError):
        # Reset from a different context/task than the one that set it: the
        # store dies with that task anyway, so there is nothing to undo.
        pass


def version_of(chat: Any) -> tuple:
    """Cache key component for one chat model/row."""
    return (
        getattr(chat, 'updated_at', None),
        getattr(chat, 'current_message_id', None),
        getattr(chat, 'messages_normalized_at', None),
    )


def get(chat_id: str, version: tuple) -> dict | None:
    """A private copy of the cached map, or ``None`` on miss/version change."""
    store = _STORE.get()
    if store is None:
        return None
    entry = store.get(chat_id)
    if entry is None or entry[0] != version:
        return None
    return copy.deepcopy(entry[1])


def put(chat_id: str, version: tuple, messages: dict) -> None:
    """Store a private copy for this request; the caller keeps its own map."""
    store = _STORE.get()
    if store is None:
        return
    store[chat_id] = (version, copy.deepcopy(messages))


def invalidate(chat_id: str) -> None:
    """Forget one chat. Every write entry calls this after mutating rows."""
    store = _STORE.get()
    if store is None:
        return
    store.pop(chat_id, None)
