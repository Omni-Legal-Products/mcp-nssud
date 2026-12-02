from __future__ import annotations

from collections import defaultdict
from contextlib import contextmanager
from dataclasses import dataclass
import threading
import time
from typing import Any

LATENCY_BUCKETS_MS = (
    5.0,
    10.0,
    25.0,
    50.0,
    100.0,
    250.0,
    500.0,
    1000.0,
    2500.0,
    5000.0,
)


@dataclass(frozen=True)
class HealthStatus:
    status: str
    checks: dict[str, dict[str, Any]]


class ObservabilityRegistry:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started_at = time.time()
        self._counters: dict[str, int] = defaultdict(int)
        self._latency_totals_ms: dict[str, float] = defaultdict(float)
        self._latency_counts: dict[str, int] = defaultdict(int)
        self._latency_buckets: dict[str, dict[float, int]] = defaultdict(
            lambda: {bucket: 0 for bucket in LATENCY_BUCKETS_MS}
        )

    def increment(self, name: str, value: int = 1) -> None:
        with self._lock:
            self._counters[name] += value

    def observe_ms(self, name: str, value_ms: float) -> None:
        with self._lock:
            self._latency_totals_ms[name] += value_ms
            self._latency_counts[name] += 1
            for bucket in LATENCY_BUCKETS_MS:
                if value_ms <= bucket:
                    self._latency_buckets[name][bucket] += 1

    def snapshot(self) -> dict[str, Any]:
        with self._lock:
            counters = dict(self._counters)
            totals = dict(self._latency_totals_ms)
            counts = dict(self._latency_counts)
            buckets = {
                name: dict(bucket_counts)
                for name, bucket_counts in self._latency_buckets.items()
            }

        avg_latency_ms = {}
        for name, total in totals.items():
            count = counts.get(name, 0)
            avg_latency_ms[name] = round(total / count, 2) if count else 0.0

        return {
            "uptime_seconds": round(time.time() - self._started_at, 3),
            "counters": counters,
            "latency_avg_ms": avg_latency_ms,
            "latency_count": counts,
            "latency_sum_ms": totals,
            "latency_buckets_ms": buckets,
        }

    def render_prometheus(self) -> str:
        snapshot = self.snapshot()
        lines = [
            "# HELP gravity_mcp_uptime_seconds Process uptime in seconds.",
            "# TYPE gravity_mcp_uptime_seconds gauge",
            f"gravity_mcp_uptime_seconds {snapshot['uptime_seconds']}",
        ]

        for name, value in sorted(snapshot["counters"].items()):
            metric_name = _prometheus_name(name)
            lines.extend(
                [
                    f"# HELP {metric_name} Counter collected by gravity_mcp_core.",
                    f"# TYPE {metric_name} counter",
                    f"{metric_name} {value}",
                ]
            )

        for name, value in sorted(snapshot["latency_avg_ms"].items()):
            metric_name = f"{_prometheus_name(name)}_avg_ms"
            lines.extend(
                [
                    f"# HELP {metric_name} Average latency in milliseconds.",
                    f"# TYPE {metric_name} gauge",
                    f"{metric_name} {value}",
                ]
            )

        for name, bucket_counts in sorted(snapshot["latency_buckets_ms"].items()):
            metric_name = _prometheus_name(name)
            lines.append(f"# HELP {metric_name} Latency histogram in milliseconds.")
            lines.append(f"# TYPE {metric_name} histogram")
            cumulative = 0
            for bucket in LATENCY_BUCKETS_MS:
                cumulative = bucket_counts.get(bucket, cumulative)
                lines.append(f'{metric_name}_bucket{{le="{_format_bucket(bucket)}"}} {cumulative}')
            total_count = snapshot["latency_count"].get(name, 0)
            total_sum = snapshot["latency_sum_ms"].get(name, 0.0)
            lines.append(f'{metric_name}_bucket{{le="+Inf"}} {total_count}')
            lines.append(f"{metric_name}_sum {round(total_sum, 6)}")
            lines.append(f"{metric_name}_count {total_count}")

        for name, value in sorted(snapshot["latency_count"].items()):
            metric_name = f"{_prometheus_name(name)}_observations_total"
            lines.extend(
                [
                    f"# HELP {metric_name} Latency observation count.",
                    f"# TYPE {metric_name} counter",
                    f"{metric_name} {value}",
                ]
            )

        return "\n".join(lines) + "\n"


def _prometheus_name(name: str) -> str:
    sanitized = []
    for char in name:
        sanitized.append(char if char.isalnum() else "_")
    return "gravity_mcp_" + "".join(sanitized).strip("_")


def _format_bucket(value: float) -> str:
    if value.is_integer():
        return str(int(value))
    return str(value)


_REGISTRY = ObservabilityRegistry()


def get_observability_registry() -> ObservabilityRegistry:
    return _REGISTRY


def record_cache_event(cache_name: str, outcome: str) -> None:
    get_observability_registry().increment(f"cache.{cache_name}.{outcome}")


@contextmanager
def observe_operation(operation_name: str):
    registry = get_observability_registry()
    started_at = time.perf_counter()
    registry.increment(f"{operation_name}.started")
    try:
        yield
    except Exception:
        registry.increment(f"{operation_name}.error")
        raise
    else:
        registry.increment(f"{operation_name}.success")
    finally:
        registry.observe_ms(
            operation_name,
            (time.perf_counter() - started_at) * 1000,
        )


def build_basic_health() -> HealthStatus:
    registry = get_observability_registry()
    snapshot = registry.snapshot()
    failed_requests = snapshot["counters"].get("http_client.requests.error", 0)
    rate_limited_requests = snapshot["counters"].get(
        "http_client.responses.rate_limited", 0
    )
    server_error_requests = snapshot["counters"].get(
        "http_client.responses.server_error", 0
    )
    total_requests = snapshot["counters"].get("http_client.requests.total", 0)
    degraded = failed_requests > 0 and failed_requests * 5 >= max(total_requests, 1)
    status = "degraded" if degraded else "ok"
    return HealthStatus(
        status=status,
        checks={
            "process": {"status": "ok", "uptime_seconds": snapshot["uptime_seconds"]},
            "http_client": {
                "status": status,
                "total_requests": total_requests,
                "failed_requests": failed_requests,
                "rate_limited_requests": rate_limited_requests,
                "server_error_requests": server_error_requests,
            },
        },
    )
