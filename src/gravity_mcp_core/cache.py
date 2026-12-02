from __future__ import annotations

from typing import Any, Optional


def build_text_cache_entry(text: str, max_chars: int) -> dict[str, Any]:
    return {
        "text": text[:max_chars],
        "truncated": len(text) > max_chars,
    }


def read_text_cache_entry(value: Any, max_chars: Optional[int] = None) -> tuple[Optional[str], bool]:
    if isinstance(value, dict) and "text" in value:
        text = value.get("text")
        return text, bool(value.get("truncated"))
    if isinstance(value, str):
        truncated = bool(max_chars is not None and len(value) >= max_chars)
        return value, truncated
    return None, False
