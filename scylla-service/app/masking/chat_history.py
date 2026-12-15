"""Chat masking for the configured chat-history table.

Rows are masked by ChatMasker, copied from rm-service, so a message reads the
same here as it does in the RM portal's live chat.

ChatMasker has to read a conversation from its start: a user's bare reply
("Rajesh Kumar Sharma") is only known to be a name from the bot question
before it, and a value found once is hidden wherever it comes back. A query
page rarely holds that: it may start mid-chat, skip rows through a filter, mix
chats, or leave out the role column. So for every chat on a page the whole
conversation is read again by its partition key, masked oldest first in one
pass - as the RM portal does when it opens the chat - and each page row takes
the masked values of its own message, found by its primary key.

A row whose message cannot be found there, or whose value cannot be put back
in its own shape, gets a placeholder instead: it is never returned unmasked.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Dict, Hashable, Iterable, List, Tuple

from cassandra.query import SimpleStatement

from app.masking.ch_policy import (
    CH_ACTION_FIELDS,
    CH_CLUSTERING_KEY,
    CH_DATA_FIELD,
    CH_KEY_COLUMNS,
    CH_MASKED_FIELDS,
    CH_PARTITION_KEY,
    CH_TEXT_FIELDS,
)
from app.masking.chat_masking import ChatMasker
from app.masking.masker import MaskingError, mask_value
from app.masking.query_analyzer import ProtectedQuery
from app.services.result_serialization import serialize_value

# Columns read to rebuild a conversation: the key, who spoke, and the fields
# ChatMasker reads and rewrites.
CONTEXT_COLUMNS = (*CH_KEY_COLUMNS, "role", *CH_MASKED_FIELDS)
CONTEXT_FETCH_SIZE = 1000
CONTEXT_TIMEOUT = 10.0
# Conversations read at once for one page.
CONTEXT_CONCURRENCY = 16

_MessageKey = Tuple[Hashable, ...]


def mask_chat_history_rows(
    session: Any,
    protected: ProtectedQuery,
    rows: List[Dict[str, Any]],
) -> List[Dict[str, Any]]:
    """Mask one page of chat-history rows, dropping the columns that were only
    added to the query for masking. Blocking: run it off the event loop."""
    if protected.chat is None:
        raise MaskingError("Query was not prepared for chat masking")

    masked_messages = _mask_conversations(
        session,
        protected.keyspace,
        protected.table,
        {row.get(CH_PARTITION_KEY) for row in rows} - {None},
    )
    hidden = frozenset(protected.chat.hidden_columns)
    return [_mask_row(row, masked_messages, hidden) for row in rows]


def _mask_conversations(
    session: Any,
    keyspace: str,
    table: str,
    chat_ids: Iterable[Hashable],
) -> Dict[_MessageKey, Dict[str, Any]]:
    """Read and mask each chat in full. Returns the masked fields of every
    message, by primary key."""
    # The names matched the configured pair, which is validated as a plain
    # identifier, so they are safe to quote here. Read in rm-service's order
    # (its ChatHistoryRepository query), oldest first, as ChatMasker expects.
    statement = SimpleStatement(
        f'SELECT {", ".join(CONTEXT_COLUMNS)} FROM "{keyspace}"."{table}" '
        f"WHERE {CH_PARTITION_KEY} = %s ORDER BY {CH_CLUSTERING_KEY} ASC",
        fetch_size=CONTEXT_FETCH_SIZE,
    )
    ids = list(chat_ids)
    masked: Dict[_MessageKey, Dict[str, Any]] = {}
    for start in range(0, len(ids), CONTEXT_CONCURRENCY):
        futures = [
            (chat_id, session.execute_async(statement, (chat_id,), timeout=CONTEXT_TIMEOUT))
            for chat_id in ids[start : start + CONTEXT_CONCURRENCY]
        ]
        for chat_id, future in futures:
            # Iterating the result fetches the rest of a long chat's pages.
            history = [_as_dict(row) for row in future.result()]
            masked.update(_mask_conversation(history))
    return masked


def _mask_conversation(history: List[Dict[str, Any]]) -> Dict[_MessageKey, Dict[str, Any]]:
    messages = [
        {
            "role": row.get("role"),
            **{field: row.get(field) for field in CH_TEXT_FIELDS},
            **{field: _action_in(row.get(field)) for field in CH_ACTION_FIELDS},
            CH_DATA_FIELD: _data_in(row.get(CH_DATA_FIELD)),
        }
        for row in history
    ]
    ChatMasker().mask_rows(messages)
    return {_key(row): message for row, message in zip(history, messages)}


def _key(row: Dict[str, Any]) -> _MessageKey:
    return tuple(row.get(column) for column in CH_KEY_COLUMNS)


def _mask_row(
    row: Dict[str, Any],
    masked_messages: Dict[_MessageKey, Dict[str, Any]],
    hidden: frozenset,
) -> Dict[str, Any]:
    message = masked_messages.get(_key(row))
    result: Dict[str, Any] = {}
    for column, value in row.items():
        if column in hidden:
            continue
        if column in CH_MASKED_FIELDS and value is not None:
            value = _put_back(column, value, message)
        result[column] = value
    return result


def _put_back(column: str, original: Any, message: Dict[str, Any] | None) -> Any:
    """The masked value of a column, in the shape the row had it."""
    if message is None or message.get(column) is None:
        # Not in the chat when it was read again (written or removed in
        # between): nothing to read it against, so hide all of it.
        return mask_value(original)
    masked = message[column]
    if column in CH_ACTION_FIELDS:
        if not isinstance(masked, Mapping):
            return mask_value(original)
        if hasattr(original, "_replace") and hasattr(original, "_fields"):
            # A UDT comes back from the driver as a named tuple.
            return original._replace(**{f: masked.get(f) for f in original._fields})
        if isinstance(original, Mapping):
            return dict(masked)
        return mask_value(original)
    if isinstance(original, str) and not isinstance(masked, str):
        return mask_value(original)
    return masked


def _as_dict(row: Any) -> Dict[str, Any]:
    if isinstance(row, Mapping):
        return dict(row)
    if callable(getattr(row, "_asdict", None)):
        return dict(row._asdict())
    raise MaskingError("Chat-history row is not a mapping")


def _action_in(value: Any) -> Any:
    """An action key as ChatMasker expects it: a dict with id/title/description."""
    if value is None:
        return None
    if callable(getattr(value, "_asdict", None)):
        return dict(value._asdict())
    if isinstance(value, Mapping):
        return dict(value)
    return value


def _data_in(value: Any) -> Any:
    """data_response as ChatMasker expects it: JSON text, or plain dicts/lists."""
    if value is None or isinstance(value, str):
        return value
    return serialize_value(value)
