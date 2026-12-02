from __future__ import annotations

from datetime import datetime, timezone
from typing import Any, Literal, Mapping, Sequence


_EMPTY_VALUES = (None, "", [], {})
ResultStatus = Literal["ok", "not_found", "partial", "inconclusive"]
_RESULT_STATUSES = frozenset({"ok", "not_found", "partial", "inconclusive"})
_REQUIRED_ITEM_ALIASES = frozenset({"nazov", "datum_vydania", "hudoc_url"})
_REQUIRED_ENVELOPE_KEYS = frozenset(
    {"status", "results", "count", "partial", "warnings", "source", "verified_at"}
)
NATIVE_ENVELOPE_LIST_KEYS = frozenset(
    {
        "results",
        "items",
        "rozhodnutieList",
        "documents",
        "contracts",
        "companies",
        "poverenia",
        "subjekty",
        "jednotky",
        "uctovne_zavierky",
    }
)
_DUPLICATE_ALIASES = (
    ("title", "nazov"),
    ("date", "datum_vydania"),
    ("date", "datum_vydania_rozhodnutia"),
    ("url", "hudoc_url"),
)


def compact_search_result(item: dict[str, Any]) -> dict[str, Any]:
    """Remove token-heavy duplicate aliases and empty fields from a search hit."""
    compacted = {
        k: v
        for k, v in item.items()
        if k in _REQUIRED_ITEM_ALIASES or v not in _EMPTY_VALUES
    }
    for preferred, alias in _DUPLICATE_ALIASES:
        if alias in _REQUIRED_ITEM_ALIASES:
            continue
        if preferred in compacted and alias in compacted and compacted[preferred] == compacted[alias]:
            compacted.pop(alias, None)
    return compacted


def compact_result_envelope(payload: dict[str, Any], *, items_key: str = "results") -> dict[str, Any]:
    """Compact a result envelope without changing the meaning of returned results."""
    preserved_list_keys = NATIVE_ENVELOPE_LIST_KEYS | {items_key, "results"}
    compacted = {
        k: v
        for k, v in payload.items()
        if k in _REQUIRED_ENVELOPE_KEYS
        or v not in _EMPTY_VALUES
        or (k in preserved_list_keys and isinstance(v, list))
    }
    items = compacted.get(items_key)
    if isinstance(items, list):
        compacted[items_key] = [
            compact_search_result(item) if isinstance(item, dict) else item
            for item in items
        ]
    if items_key != "results" and items_key in compacted:
        compacted["results"] = compacted[items_key]
    return compacted


def normalize_search_result(
    item: dict[str, Any],
    *,
    id: Any = None,
    title: str | None = None,
    url: str | None = None,
    source: str | None = None,
    date: str | None = None,
    text_tool: str | None = None,
    document_type: str | None = None,
) -> dict[str, Any]:
    normalized = dict(item)
    if id is not None:
        normalized.setdefault("id", id)
    if title is not None:
        normalized.setdefault("title", title)
    if title is not None:
        normalized.setdefault("nazov", title)
    if url is not None:
        normalized.setdefault("url", url)
    if source is not None:
        normalized.setdefault("source", source)
    if date is not None:
        normalized.setdefault("date", date)
    if date is not None:
        normalized.setdefault("datum_vydania", date)
    if text_tool is not None:
        normalized.setdefault("text_tool", text_tool)
    if document_type is not None:
        normalized.setdefault("document_type", document_type)
    return normalized


def _utc_timestamp(value: datetime | None) -> str:
    timestamp = value or datetime.now(timezone.utc)
    if timestamp.tzinfo is None:
        timestamp = timestamp.replace(tzinfo=timezone.utc)
    else:
        timestamp = timestamp.astimezone(timezone.utc)
    return timestamp.isoformat().replace("+00:00", "Z")


def result_envelope(
    payload: Mapping[str, Any],
    *,
    items_key: str = "results",
    count_key: str = "count",
    source: str,
    status: ResultStatus | None = None,
    partial: bool | None = None,
    warnings: Sequence[Mapping[str, Any] | str] = (),
    verified_at: datetime | None = None,
) -> dict[str, Any]:
    """Return a normalized, compatibility-friendly collection result envelope."""
    if status is not None and status not in _RESULT_STATUSES:
        raise ValueError(f"unsupported result status: {status}")
    if status == "ok" and partial is True:
        raise ValueError('status="ok" cannot be combined with partial=True')
    if status == "partial" and partial is False:
        raise ValueError('status="partial" cannot be combined with partial=False')

    normalized = dict(payload)
    items = normalized.get(items_key)
    if not isinstance(items, list):
        items = normalized.get("results")
    if not isinstance(items, list):
        items = []

    resolved_status: ResultStatus
    if status is not None:
        resolved_status = status
    elif partial:
        resolved_status = "partial"
    elif items:
        resolved_status = "ok"
    else:
        resolved_status = "not_found"

    resolved_partial = resolved_status == "partial" if partial is None else partial
    if resolved_status == "ok" and resolved_partial:
        raise ValueError('status="ok" cannot be combined with partial=True')
    if resolved_status == "partial" and not resolved_partial:
        raise ValueError('status="partial" cannot be combined with partial=False')
    if resolved_partial and not items:
        raise ValueError("partial result envelopes require at least one usable result")

    normalized["results"] = items
    if items_key != "results" and items_key not in normalized:
        normalized[items_key] = items
    if count_key != "count" and count_key not in normalized:
        normalized[count_key] = len(items)
    normalized["count"] = len(items)
    normalized["status"] = resolved_status
    normalized["partial"] = bool(resolved_partial)
    normalized["warnings"] = list(warnings)
    normalized["source"] = source
    normalized["verified_at"] = _utc_timestamp(verified_at)
    return normalized


def normalize_result_envelope(
    payload: dict[str, Any],
    *,
    items_key: str = "results",
    count_key: str = "count",
) -> dict[str, Any]:
    normalized = dict(payload)
    items = normalized.get(items_key)
    if isinstance(items, list):
        normalized.setdefault("results", items)
        normalized.setdefault("count", len(items))
    if count_key in normalized and normalized.get("count") is None:
        normalized["count"] = normalized.get(count_key)
    if "results" in normalized and count_key not in normalized:
        normalized.setdefault(count_key, len(normalized["results"]))
    return normalized
