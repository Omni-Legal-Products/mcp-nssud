from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timezone
from email.utils import parsedate_to_datetime
import random
import time
from typing import Any, Awaitable

import httpx

from .observability import get_observability_registry


DEFAULT_HEADERS = {
    "User-Agent": "gravity-mcp/0.1 (+https://github.com/openai/codex)",
}


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    max_attempts: int = 3
    retry_statuses: frozenset[int] = frozenset({429, 502, 503, 504})
    base_delay_seconds: float = 0.5
    max_delay_seconds: float = 30.0
    jitter_ratio: float = 0.25

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be at least 1")
        if self.base_delay_seconds < 0:
            raise ValueError("base_delay_seconds must not be negative")
        if self.max_delay_seconds < 0:
            raise ValueError("max_delay_seconds must not be negative")
        if not 0 <= self.jitter_ratio <= 1:
            raise ValueError("jitter_ratio must be between 0 and 1")
        object.__setattr__(self, "retry_statuses", frozenset(self.retry_statuses))


def _retry_after_seconds(response: httpx.Response) -> float | None:
    value = response.headers.get("Retry-After")
    if value is None:
        return None

    value = value.strip()
    if value.isdigit():
        return float(value)

    try:
        retry_at = parsedate_to_datetime(value)
    except (TypeError, ValueError, OverflowError):
        return None
    if retry_at.tzinfo is None:
        retry_at = retry_at.replace(tzinfo=timezone.utc)
    return max(0.0, retry_at.timestamp() - time.time())


def _backoff_seconds(
    policy: RetryPolicy,
    retry_number: int,
    random_value: Callable[[], float],
) -> float:
    delay = min(
        policy.max_delay_seconds,
        policy.base_delay_seconds * (2**retry_number),
    )
    if delay == 0 or policy.jitter_ratio == 0:
        return delay
    random_fraction = max(0.0, min(1.0, random_value()))
    jitter = (2 * random_fraction - 1) * policy.jitter_ratio
    return max(0.0, min(policy.max_delay_seconds, delay * (1 + jitter)))


def _can_retry(method: str, read_only: bool) -> bool:
    normalized_method = method.upper()
    return normalized_method == "GET" or (normalized_method == "POST" and read_only)


async def request_with_retry(
    client: httpx.AsyncClient,
    method: str,
    url: str,
    *,
    policy: RetryPolicy = RetryPolicy(),
    read_only: bool = False,
    sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
    random_value: Callable[[], float] = random.random,
    **request_kwargs: Any,
) -> httpx.Response:
    """Perform an eligible idempotent request with bounded transient retries."""

    can_retry = _can_retry(method, read_only)
    for attempt in range(policy.max_attempts):
        try:
            response = await client.request(method, url, **request_kwargs)
        except asyncio.CancelledError:
            raise
        except (httpx.TimeoutException, httpx.NetworkError):
            if not can_retry or attempt + 1 >= policy.max_attempts:
                raise
            await sleep(_backoff_seconds(policy, attempt, random_value))
            continue

        retryable_status = response.status_code in policy.retry_statuses
        if can_retry and retryable_status and attempt + 1 < policy.max_attempts:
            retry_after = _retry_after_seconds(response)
            if retry_after is None:
                delay = _backoff_seconds(policy, attempt, random_value)
            else:
                delay = min(retry_after, policy.max_delay_seconds, 30.0)
            await sleep(delay)
            continue

        response.raise_for_status()
        return response

    raise AssertionError("retry loop exhausted without returning or raising")


class AsyncClientPool:
    """Reuse one AsyncClient during a server lifespan, with safe direct-call fallback."""

    def __init__(self, factory: Callable[[], httpx.AsyncClient]) -> None:
        self._factory = factory
        self._client: httpx.AsyncClient | None = None

    @property
    def active(self) -> bool:
        return self._client is not None

    @asynccontextmanager
    async def lifespan(self, _server: object = None) -> AsyncIterator[dict[str, httpx.AsyncClient]]:
        if self._client is not None:
            raise RuntimeError("AsyncClientPool lifespan is already active")
        async with self._factory() as client:
            self._client = client
            try:
                yield {"http_client": client}
            finally:
                self._client = None

    @asynccontextmanager
    async def lease(self) -> AsyncIterator[httpx.AsyncClient]:
        if self._client is not None:
            yield self._client
            return
        async with self._factory() as client:
            yield client


def create_async_client(
    *,
    timeout: float,
    follow_redirects: bool = False,
    headers: dict[str, str] | None = None,
    verify: bool = True,
    trust_env: bool = False,
) -> httpx.AsyncClient:
    merged_headers = dict(DEFAULT_HEADERS)
    if headers:
        merged_headers.update(headers)
    registry = get_observability_registry()

    async def _on_request(request: httpx.Request) -> None:
        request.extensions["gravity_mcp_started_at"] = time.perf_counter()
        registry.increment("http_client.requests.total")

    async def _on_response(response: httpx.Response) -> None:
        started_at = response.request.extensions.get("gravity_mcp_started_at")
        if isinstance(started_at, (int, float)):
            registry.observe_ms(
                "http_client.requests",
                (time.perf_counter() - started_at) * 1000,
            )
        status_code = response.status_code
        registry.increment(f"http_client.responses.status.{status_code}")
        registry.increment(f"http_client.responses.{status_code // 100}xx")
        if status_code >= 400:
            registry.increment("http_client.responses.failure")
        if status_code in {401, 403, 408, 429} or status_code >= 500:
            registry.increment("http_client.requests.error")
        if status_code == 429:
            registry.increment("http_client.responses.rate_limited")
        if status_code >= 500:
            registry.increment("http_client.responses.server_error")

    return httpx.AsyncClient(
        timeout=timeout,
        follow_redirects=follow_redirects,
        headers=merged_headers,
        verify=verify,
        trust_env=trust_env,
        event_hooks={
            "request": [_on_request],
            "response": [_on_response],
        },
    )
