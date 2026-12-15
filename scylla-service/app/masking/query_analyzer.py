"""Conservative CQL analysis for sources protected by response masking.

The analyzer deliberately supports a small, lineage-preserving SELECT subset.
If a protected query cannot be proven safe, it is rejected before it reaches
Scylla. Queries for other sources are returned to the existing flow unchanged.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import List, Optional, Sequence

from app.masking.ch_policy import CH_KEY_COLUMNS, CH_MASKED_FIELDS
from app.masking.policy import TableMaskingPolicy
from app.masking.registry import (
    get_table_policy,
    is_ch_masked_keyspace,
    is_ch_masked_table_name,
    is_chat_history_source,
    is_protected_keyspace,
    is_protected_source,
)

_UUID_RE = re.compile(
    r"(?<![A-Za-z0-9_$])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-"
    r"[0-9a-f]{4}-[0-9a-f]{12}(?![A-Za-z0-9_$])",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?")
_IDENTIFIER_START_RE = re.compile(r"[A-Za-z_]")
_IDENTIFIER_PART_RE = re.compile(r"[A-Za-z0-9_$]")
_COMPARISON_OPERATORS = {"=", "<", "<=", ">", ">=", "!=", "<>"}
_CLAUSE_STARTS = {"where", "order", "group", "per", "limit", "allow", "using"}
_OPENING = {"(": ")", "[": "]", "{": "}"}
_CLOSING = {value: key for key, value in _OPENING.items()}
_AGGREGATE_FUNCTIONS = {"count", "sum", "avg", "min", "max"}


class ProtectedQueryError(ValueError):
    """A protected query cannot be executed without risking a masking bypass."""


@dataclass(frozen=True)
class _Token:
    kind: str
    value: str
    start: int = 0
    end: int = 0

    @property
    def keyword(self) -> str:
        return self.value.casefold() if self.kind == "IDENT" else ""


@dataclass(frozen=True)
class ChatHistoryQuery:
    """How to run a chat-history SELECT whose rows need chat masking.

    Chat masking finds each row's place in its conversation by the table's
    primary key, so the key columns are added to the projection when the
    caller left them out, and ``hidden_columns`` are dropped again before the
    rows are returned.
    """

    query: str
    hidden_columns: tuple[str, ...] = ()


@dataclass(frozen=True)
class ProtectedQuery:
    keyspace: str
    table: str
    policy: TableMaskingPolicy
    fingerprint: str
    projection_visibility: Optional[tuple[bool, ...]] = None
    # Set when the rows must go through chat masking (app/masking/chat_history.py)
    # rather than placeholder masking.
    chat: Optional[ChatHistoryQuery] = None

    def result_policy(self, columns: Sequence[str]) -> TableMaskingPolicy:
        """Map validated aggregate outputs to the database's actual labels.

        Visibility follows each source expression, never an alias chosen by
        the caller. Duplicate labels cannot safely represent mixed visibility.
        """
        if self.projection_visibility is None:
            return self.policy
        if (
            len(columns) != len(self.projection_visibility)
            or len(set(columns)) != len(columns)
        ):
            _unsafe("Aggregate result columns do not match the validated projections")
        return TableMaskingPolicy(
            visible_fields=frozenset(
                column
                for column, visible in zip(columns, self.projection_visibility)
                if visible
            ),
            json_text_fields=self.policy.json_text_fields,
        )


def _unsafe(message: str = "Unsupported query for protected PFR data") -> None:
    raise ProtectedQueryError(message)


def _tokenize(query: str) -> List[_Token]:
    tokens: List[_Token] = []
    i = 0
    size = len(query)

    while i < size:
        token_start = i
        char = query[i]
        if char.isspace():
            i += 1
            continue

        if query.startswith("--", i) or query.startswith("//", i):
            newline = query.find("\n", i + 2)
            i = size if newline == -1 else newline + 1
            continue

        if query.startswith("/*", i):
            end = query.find("*/", i + 2)
            if end == -1:
                _unsafe()
            i = end + 2
            continue

        if query.startswith("$$", i):
            end = query.find("$$", i + 2)
            if end == -1:
                _unsafe()
            i = end + 2
            tokens.append(_Token("STRING", "", token_start, i))
            continue

        if char == "'":
            i += 1
            while i < size:
                if query[i] != "'":
                    i += 1
                    continue
                if i + 1 < size and query[i + 1] == "'":
                    i += 2
                    continue
                i += 1
                tokens.append(_Token("STRING", "", token_start, i))
                break
            else:
                _unsafe()
            continue

        if char == '"':
            i += 1
            value: List[str] = []
            while i < size:
                if query[i] != '"':
                    value.append(query[i])
                    i += 1
                    continue
                if i + 1 < size and query[i + 1] == '"':
                    value.append('"')
                    i += 2
                    continue
                i += 1
                tokens.append(_Token("QIDENT", "".join(value), token_start, i))
                break
            else:
                _unsafe()
            continue

        # UUIDs can start with a digit or a letter, so recognize them before
        # numbers and identifiers. As with strings, discard the literal value.
        uuid = _UUID_RE.match(query, i)
        if uuid:
            tokens.append(_Token("UUID", "", i, uuid.end()))
            i = uuid.end()
            continue

        number = _NUMBER_RE.match(query, i)
        if number:
            tokens.append(_Token("NUMBER", number.group(0), i, number.end()))
            i = number.end()
            continue

        if _IDENTIFIER_START_RE.fullmatch(char):
            end = i + 1
            while end < size and _IDENTIFIER_PART_RE.fullmatch(query[end]):
                end += 1
            tokens.append(_Token("IDENT", query[i:end], i, end))
            i = end
            continue

        two_char = query[i : i + 2]
        if two_char in {"<=", ">=", "!=", "<>"}:
            tokens.append(_Token("SYMBOL", two_char, i, i + 2))
            i += 2
            continue

        tokens.append(_Token("SYMBOL", char, i, i + 1))
        i += 1

    return tokens


def _identifier(token: _Token) -> Optional[str]:
    if token.kind == "IDENT":
        return token.value.casefold()
    if token.kind == "QIDENT":
        return token.value
    return None


def _strip_trailing_semicolon(tokens: Sequence[_Token]) -> List[_Token]:
    semicolons = [index for index, token in enumerate(tokens) if token.value == ";"]
    if not semicolons:
        return list(tokens)
    if len(semicolons) != 1 or semicolons[0] != len(tokens) - 1:
        _unsafe("Multiple statements are not supported for protected PFR data")
    return list(tokens[:-1])


def _qualified_keyspace_reference(tokens: Sequence[_Token]) -> bool:
    for index, token in enumerate(tokens):
        # The chat-history table named without its keyspace would be read from
        # whatever keyspace the shared session is in, past this analysis.
        # Treat it as protected so it is rejected as unqualified.
        identifier = _identifier(token)
        if (
            identifier is not None
            and is_ch_masked_table_name(identifier)
            and (index == 0 or tokens[index - 1].value != ".")
        ):
            return True
    for index, token in enumerate(tokens[:-2]):
        identifier = _identifier(token)
        table = _identifier(tokens[index + 2])
        if (
            identifier is not None
            and tokens[index + 1].value == "."
            and table is not None
            and is_protected_source(identifier, table)
        ):
            return True
    if len(tokens) >= 2 and tokens[0].keyword == "use":
        identifier = _identifier(tokens[1])
        # USE changes the keyspace of the session every request shares, which
        # would let unqualified table names reach protected data.
        return identifier is not None and (
            is_protected_keyspace(identifier) or is_ch_masked_keyspace(identifier)
        )
    return False


def _find_top_level_keyword(
    tokens: Sequence[_Token],
    keyword: str,
    *,
    start: int = 0,
) -> Optional[int]:
    stack: List[str] = []
    for index in range(start, len(tokens)):
        value = tokens[index].value
        if value in _OPENING:
            stack.append(value)
        elif value in _CLOSING:
            if not stack or stack.pop() != _CLOSING[value]:
                _unsafe()
        elif not stack and tokens[index].keyword == keyword:
            return index
    if stack:
        _unsafe()
    return None


def _split_top_level(
    tokens: Sequence[_Token],
    *,
    symbol: Optional[str] = None,
    keyword: Optional[str] = None,
) -> List[List[_Token]]:
    parts: List[List[_Token]] = []
    current: List[_Token] = []
    stack: List[str] = []

    for token in tokens:
        if token.value in _OPENING:
            stack.append(token.value)
        elif token.value in _CLOSING:
            if not stack or stack.pop() != _CLOSING[token.value]:
                _unsafe()

        is_separator = not stack and (
            (symbol is not None and token.value == symbol)
            or (keyword is not None and token.keyword == keyword)
        )
        if is_separator:
            if not current:
                _unsafe()
            parts.append(current)
            current = []
        else:
            current.append(token)

    if stack or not current:
        _unsafe()
    parts.append(current)
    return parts


def _validate_projection(
    tokens: Sequence[_Token],
    policy: TableMaskingPolicy,
) -> Optional[tuple[bool, ...]]:
    if len(tokens) == 1 and tokens[0].value == "*":
        return None

    visibility: List[bool] = []
    has_aggregate = False
    for projection in _split_top_level(tokens, symbol=","):
        if projection[0].keyword in {"json", "distinct"}:
            _unsafe(
                "JSON, DISTINCT, and calculated projections are not supported for protected PFR data"
            )
        field = _identifier(projection[0])
        if len(projection) == 1 and field is not None:
            visibility.append(policy.is_visible(field))
            continue

        # Only native aggregates with one direct argument are supported. Do
        # not allow nested expressions, arbitrary functions, or UDA namespaces.
        expression = projection
        if len(expression) >= 3 and expression[-2].keyword == "as":
            if _identifier(expression[-1]) is None:
                _unsafe("Invalid aggregate alias for protected data")
            expression = expression[:-2]
        if (
            len(expression) >= 3
            and _identifier(expression[0]) == "system"
            and expression[1].value == "."
        ):
            expression = expression[2:]
        if (
            len(expression) != 4
            or expression[0].keyword not in _AGGREGATE_FUNCTIONS
            or expression[1].value != "("
            or expression[3].value != ")"
        ):
            _unsafe("Only direct columns and native aggregates are supported for protected data")

        argument = expression[2]
        is_row_count = expression[0].keyword == "count" and (
            (argument.kind == "SYMBOL" and argument.value == "*")
            or (argument.kind == "NUMBER" and argument.value == "1")
        )
        field = _identifier(argument)
        if not is_row_count and (field is None or not policy.is_visible(field)):
            _unsafe("Aggregates are allowed only on visible fields or COUNT(*)/COUNT(1)")
        visibility.append(True)
        has_aggregate = True

    return tuple(visibility) if has_aggregate else None


def _contains_function_call(tokens: Sequence[_Token]) -> bool:
    for index, token in enumerate(tokens[:-1]):
        if token.kind not in {"IDENT", "QIDENT"} or tokens[index + 1].value != "(":
            continue
        if token.keyword != "in":
            return True
    return False


def _validate_where(tokens: Sequence[_Token], policy: TableMaskingPolicy) -> None:
    if not tokens or _contains_function_call(tokens):
        _unsafe("Only direct visible-field filters are supported for protected PFR data")

    for condition in _split_top_level(tokens, keyword="and"):
        if any(token.keyword in {"or", "as"} for token in condition):
            _unsafe("Only AND filters on visible fields are supported for protected PFR data")
        if len(condition) < 3:
            _unsafe("Invalid filter for protected PFR data")

        field = _identifier(condition[0])
        if field is None or not policy.is_visible(field):
            _unsafe("Filtering is allowed only on visible PFR fields")

        for token in condition[2:]:
            if token.kind == "QIDENT":
                _unsafe("Filter values cannot reference PFR columns")
            if token.kind == "IDENT" and token.keyword not in {
                "false", "key", "not", "null", "true",
            }:
                _unsafe("Filter values must be CQL literals")

        operator = condition[1]
        if operator.value in _COMPARISON_OPERATORS:
            continue
        if operator.keyword == "in":
            if len(condition) < 4 or condition[2].value != "(" or condition[-1].value != ")":
                _unsafe("Invalid IN filter for protected PFR data")
            continue
        if operator.keyword in {"contains", "like", "is"}:
            continue
        _unsafe("Unsupported filter operator for protected PFR data")


def _validate_order_by(tokens: Sequence[_Token], policy: TableMaskingPolicy) -> None:
    if not tokens or _contains_function_call(tokens):
        _unsafe("Only direct visible-field ordering is supported for protected PFR data")

    for ordering in _split_top_level(tokens, symbol=","):
        field = _identifier(ordering[0]) if ordering else None
        if field is None or not policy.is_visible(field):
            _unsafe("Ordering is allowed only on visible PFR fields")
        if len(ordering) == 2 and ordering[1].keyword in {"asc", "desc"}:
            continue
        if len(ordering) != 1:
            _unsafe("Invalid ordering for protected PFR data")


def _next_clause(tokens: Sequence[_Token], start: int) -> int:
    stack: List[str] = []
    for index in range(start, len(tokens)):
        token = tokens[index]
        if token.value in _OPENING:
            stack.append(token.value)
        elif token.value in _CLOSING:
            if not stack or stack.pop() != _CLOSING[token.value]:
                _unsafe()
        elif not stack and token.keyword in _CLAUSE_STARTS:
            return index
    if stack:
        _unsafe()
    return len(tokens)


def _validate_tail(tokens: Sequence[_Token], policy: TableMaskingPolicy) -> None:
    cursor = 0
    seen = set()

    while cursor < len(tokens):
        keyword = tokens[cursor].keyword
        if not keyword or keyword in seen:
            _unsafe()
        seen.add(keyword)

        if keyword == "where":
            end = _next_clause(tokens, cursor + 1)
            _validate_where(tokens[cursor + 1 : end], policy)
            cursor = end
            continue

        if keyword == "order":
            if cursor + 1 >= len(tokens) or tokens[cursor + 1].keyword != "by":
                _unsafe()
            end = _next_clause(tokens, cursor + 2)
            _validate_order_by(tokens[cursor + 2 : end], policy)
            cursor = end
            continue

        if keyword == "group":
            if cursor + 1 >= len(tokens) or tokens[cursor + 1].keyword != "by":
                _unsafe()
            end = _next_clause(tokens, cursor + 2)
            for grouping in _split_top_level(tokens[cursor + 2 : end], symbol=","):
                field = _identifier(grouping[0])
                if len(grouping) != 1 or field is None or not policy.is_visible(field):
                    _unsafe("GROUP BY is allowed only on direct visible fields")
            cursor = end
            continue

        if keyword == "per":
            clause = tokens[cursor : cursor + 4]
            if (
                len(clause) != 4
                or clause[1].keyword != "partition"
                or clause[2].keyword != "limit"
                or clause[3].kind != "NUMBER"
                or not clause[3].value.isdigit()
            ):
                _unsafe("Invalid PER PARTITION LIMIT for protected PFR data")
            cursor += 4
            continue

        if keyword == "limit":
            if (
                cursor + 1 >= len(tokens)
                or tokens[cursor + 1].kind != "NUMBER"
                or not tokens[cursor + 1].value.isdigit()
            ):
                _unsafe("Invalid LIMIT for protected PFR data")
            cursor += 2
            continue

        if keyword == "allow":
            if cursor + 1 >= len(tokens) or tokens[cursor + 1].keyword != "filtering":
                _unsafe()
            cursor += 2
            continue

        if keyword == "using":
            _validate_timeout_clause(tokens[cursor:])
            return

        _unsafe()


def _shape_fingerprint(tokens: Sequence[_Token]) -> str:
    """Fingerprint query structure without making literals dictionary-attackable."""
    shape = []
    for token in tokens:
        if token.kind in {"STRING", "UUID"}:
            shape.append(f"{token.kind}:?")
        elif token.kind == "NUMBER":
            shape.append("NUMBER:#")
        elif token.kind == "IDENT":
            shape.append(f"IDENT:{token.value.casefold()}")
        else:
            shape.append(f"{token.kind}:{token.value}")
    return hashlib.sha256("\x1f".join(shape).encode("utf-8")).hexdigest()[:16]


def analyze_protected_query(query: str) -> Optional[ProtectedQuery]:
    """Return masking context for a protected source, otherwise ``None``."""
    raw_tokens = _tokenize(query)
    if not raw_tokens or not _qualified_keyspace_reference(raw_tokens):
        return None
    tokens = _strip_trailing_semicolon(raw_tokens)

    if tokens[0].keyword != "select":
        _unsafe("Only SELECT queries are supported for protected PFR data")

    from_index = _find_top_level_keyword(tokens, "from", start=1)
    if from_index is None or from_index + 1 >= len(tokens):
        _unsafe()
    if from_index + 3 >= len(tokens) or tokens[from_index + 2].value != ".":
        _unsafe("Name protected tables with their keyspace, e.g. SELECT * FROM keyspace.table")

    keyspace = _identifier(tokens[from_index + 1])
    table = _identifier(tokens[from_index + 3])
    if (
        keyspace is None
        or tokens[from_index + 2].value != "."
        or table is None
    ):
        _unsafe()

    if not is_protected_source(keyspace, table):
        _unsafe()

    policy = get_table_policy(keyspace, table)
    if policy is None:
        _unsafe("Unknown table in protected PFR keyspace")

    projection = tokens[1:from_index]
    chat_source = is_chat_history_source(keyspace, table)
    # SELECT DISTINCT lists the chats themselves (Scylla allows it only on the
    # partition key), so it is allowed on the chat table for visible columns.
    distinct = chat_source and bool(projection) and projection[0].keyword == "distinct"
    if distinct:
        projection = projection[1:]
        _validate_distinct(projection, policy)

    projection_visibility = _validate_projection(projection, policy)
    _validate_tail(tokens[from_index + 4 :], policy)

    # Aggregate queries keep placeholder masking: their rows are groups, not
    # messages, so there is no conversation to read them against. DISTINCT
    # reads no masked column, so it needs no masking either.
    chat = None
    if projection_visibility is None and chat_source and not distinct:
        chat = _chat_history_query(query, projection)

    return ProtectedQuery(
        keyspace=keyspace,
        table=table,
        policy=policy,
        fingerprint=_shape_fingerprint(tokens),
        projection_visibility=projection_visibility,
        chat=chat,
    )


def _validate_distinct(projection: Sequence[_Token], policy: TableMaskingPolicy) -> None:
    if not projection:
        _unsafe()
    for part in _split_top_level(projection, symbol=","):
        field = _identifier(part[0])
        if len(part) != 1 or field is None or not policy.is_visible(field):
            _unsafe("SELECT DISTINCT is allowed only on visible columns, e.g. SELECT DISTINCT cp_ip_id")


def _chat_history_query(
    query: str,
    projection: Sequence[_Token],
) -> Optional[ChatHistoryQuery]:
    """Chat masking for a validated, non-aggregate projection, or None when
    it selects no masked column and so needs none."""
    if len(projection) == 1 and projection[0].value == "*":
        return ChatHistoryQuery(query=query)

    # Validated as direct columns only, so each part is one identifier.
    names = [_identifier(part[0]) for part in _split_top_level(projection, symbol=",")]
    if not any(name in CH_MASKED_FIELDS for name in names):
        return None

    missing = tuple(column for column in CH_KEY_COLUMNS if column not in names)
    end = projection[-1].end
    return ChatHistoryQuery(
        query=query[:end] + "".join(f", {column}" for column in missing) + query[end:],
        hidden_columns=missing,
    )


def _validate_timeout_clause(tokens: Sequence[_Token]) -> None:
    """Recognize a trailing Scylla request timeout without accepting more CQL."""
    if (
        len(tokens) != 4
        or tokens[0].keyword != "using"
        or tokens[1].keyword != "timeout"
        or tokens[2].kind != "NUMBER"
        or not tokens[2].value.isdigit()
        or tokens[3].keyword not in {"ms", "s", "m", "h"}
    ):
        _unsafe("USING TIMEOUT requires an integer duration in ms, s, m, or h")


@dataclass(frozen=True)
class AggregateExecution:
    query: str
    timeout_start: int
    statement_end: int

    def with_timeout(self, seconds: int) -> str:
        # Insert before the original semicolon/comments. Literal text and
        # quoted identifiers are preserved byte for byte.
        return (
            self.query[:self.timeout_start]
            + f" USING TIMEOUT {seconds}s"
            + self.query[self.statement_end:]
        )


def analyze_aggregate_execution(query: str) -> Optional[AggregateExecution]:
    """Find native SELECT aggregates for execution without a total deadline."""
    raw_tokens = _tokenize(query)
    if not raw_tokens or raw_tokens[0].keyword != "select":
        return None
    from_index = _find_top_level_keyword(raw_tokens, "from", start=1)
    if from_index is None:
        return None

    aggregate = False
    for index in range(1, from_index - 1):
        if (
            raw_tokens[index].keyword in _AGGREGATE_FUNCTIONS
            and raw_tokens[index + 1].value == "("
        ):
            if raw_tokens[index - 1].value == "." and (
                index < 3 or _identifier(raw_tokens[index - 2]) != "system"
            ):
                continue
            aggregate = True
            break
    if not aggregate:
        return None

    tokens = _strip_trailing_semicolon(raw_tokens)
    statement_end = tokens[-1].end
    using_index = _find_top_level_keyword(tokens, "using", start=from_index + 1)
    if using_index is not None:
        _validate_timeout_clause(tokens[using_index:])
    return AggregateExecution(
        query=query,
        timeout_start=tokens[using_index].start if using_index is not None else statement_end,
        statement_end=statement_end,
    )
