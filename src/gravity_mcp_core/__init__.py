"""Public subset of Gravity's shared support code used by the NSS SR MCP."""
from .cache import build_text_cache_entry, read_text_cache_entry
from .http import AsyncClientPool, create_async_client
from .observability import observe_operation, record_cache_event
from .pdf import download_and_extract_pdf_text
from .persistent_cache import PersistentTTLCache
from .schema import compact_result_envelope, normalize_result_envelope, normalize_search_result

__all__ = [
    "AsyncClientPool",
    "PersistentTTLCache",
    "build_text_cache_entry",
    "compact_result_envelope",
    "create_async_client",
    "download_and_extract_pdf_text",
    "normalize_result_envelope",
    "normalize_search_result",
    "observe_operation",
    "read_text_cache_entry",
    "record_cache_event",
]
