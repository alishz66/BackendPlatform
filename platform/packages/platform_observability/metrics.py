"""Low-cardinality Prometheus metrics registry implementing OpsMetricsPort."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import Any

from prometheus_client import (
    CONTENT_TYPE_LATEST,
    CollectorRegistry,
    Counter,
    Histogram,
    generate_latest,
)

ALLOWED_METRIC_LABELS: frozenset[str] = frozenset(
    {"app_id", "env", "route_template", "method", "status", "version", "provider"}
)

FORBIDDEN_HIGH_CARDINALITY_LABELS: frozenset[str] = frozenset(
    {"user_id", "mobile", "payment_id", "session_id", "email", "ip", "token", "request_id"}
)

_HTTP_LABELS: tuple[str, ...] = ("app_id", "env", "route_template", "method", "status", "version")
_PROVIDER_LABELS: tuple[str, ...] = ("app_id", "env", "provider", "status", "version")


def validate_label_names(label_names: Iterable[str]) -> tuple[str, ...]:
    """Ensure every metric label belongs to the approved low-cardinality allowlist."""
    validated: list[str] = []
    for raw in label_names:
        name = raw.strip()
        if name in FORBIDDEN_HIGH_CARDINALITY_LABELS or name not in ALLOWED_METRIC_LABELS:
            raise ValueError(
                f"Metric label '{name}' is disallowed; only low-cardinality labels are permitted."
            )
        validated.append(name)
    return tuple(validated)


def sanitize_labels(labels: Mapping[str, Any]) -> dict[str, str]:
    """Drop disallowed/high-cardinality labels and coerce retained values to strings."""
    return {
        key: str(value)
        for key, value in labels.items()
        if key in ALLOWED_METRIC_LABELS and key not in FORBIDDEN_HIGH_CARDINALITY_LABELS
    }


class MetricsRegistry:
    """Isolated Prometheus registry enforcing low-cardinality labels across all metrics."""

    def __init__(
        self,
        *,
        app_id: str = "core",
        env: str = "development",
        version: str = "4.0.0",
        registry: CollectorRegistry | None = None,
    ) -> None:
        self.app_id = app_id
        self.env = env
        self.version = version
        self.registry = registry or CollectorRegistry()

        self._http_requests_total = Counter(
            "platform_http_requests_total",
            "Total HTTP requests grouped by low-cardinality route template and status.",
            labelnames=_HTTP_LABELS,
            registry=self.registry,
        )
        self._http_request_duration_seconds = Histogram(
            "platform_http_request_duration_seconds",
            "HTTP request latency histogram grouped by low-cardinality route template.",
            labelnames=_HTTP_LABELS,
            registry=self.registry,
        )
        self._provider_calls_total = Counter(
            "platform_provider_calls_total",
            "External provider call outcomes grouped by provider and status.",
            labelnames=_PROVIDER_LABELS,
            registry=self.registry,
        )
        self._request_counts: dict[str, int] = {}
        self._provider_counts: dict[str, int] = {}

    def record_http_request(
        self,
        *,
        route_template: str,
        method: str,
        status: int | str,
        duration_seconds: float,
    ) -> None:
        """Record an HTTP request observation using strictly low-cardinality labels."""
        stripped = route_template.strip() if route_template else ""
        safe_route = stripped or "unmatched"
        safe_method = method.strip().upper() or "UNKNOWN"
        safe_status = str(status)

        labels = {
            "app_id": self.app_id,
            "env": self.env,
            "route_template": safe_route,
            "method": safe_method,
            "status": safe_status,
            "version": self.version,
        }
        self._http_requests_total.labels(**labels).inc()
        self._http_request_duration_seconds.labels(**labels).observe(max(0.0, duration_seconds))

        key = f"{safe_method} {safe_route} {safe_status}"
        self._request_counts[key] = self._request_counts.get(key, 0) + 1

    def record_provider_call(self, *, provider: str, status: str) -> None:
        """Record an external provider outcome using strictly low-cardinality labels."""
        safe_provider = provider.strip().lower() or "unknown"
        safe_status = status.strip().lower() or "unknown"
        self._provider_calls_total.labels(
            app_id=self.app_id,
            env=self.env,
            provider=safe_provider,
            status=safe_status,
            version=self.version,
        ).inc()
        key = f"{safe_provider}:{safe_status}"
        self._provider_counts[key] = self._provider_counts.get(key, 0) + 1

    def render_prometheus(self) -> tuple[bytes, str]:
        """Serialize registered metrics in Prometheus exposition format."""
        return generate_latest(self.registry), CONTENT_TYPE_LATEST

    async def snapshot(self) -> Mapping[str, Any]:
        """Implement OpsMetricsPort with JSON-serializable low-cardinality summaries."""
        return {
            "app_id": self.app_id,
            "env": self.env,
            "version": self.version,
            "allowed_labels": sorted(ALLOWED_METRIC_LABELS),
            "http_requests_total": sum(self._request_counts.values()),
            "http_requests_by_route_status": dict(sorted(self._request_counts.items())),
            "provider_calls_by_status": dict(sorted(self._provider_counts.items())),
        }
