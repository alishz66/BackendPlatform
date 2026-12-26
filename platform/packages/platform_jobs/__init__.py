"""Zero-network job, event envelope, and retry primitives."""

from platform_jobs.envelope import (
    CURRENT_SCHEMA_VERSION,
    DEFAULT_TOPIC_STREAM_MAP,
    STREAM_CORE,
    STREAM_STORAGE_DERIVATIVES,
    STREAM_STORAGE_SCAN,
    EnvelopeValidationError,
    EventEnvelope,
    resolve_stream_for_topic,
)
from platform_jobs.retry import (
    RetryBudget,
    RetryPolicy,
    compute_backoff_seconds,
    compute_next_attempt_at,
    remaining_attempts,
    should_retry,
)

__all__ = [
    "CURRENT_SCHEMA_VERSION",
    "DEFAULT_TOPIC_STREAM_MAP",
    "STREAM_CORE",
    "STREAM_STORAGE_DERIVATIVES",
    "STREAM_STORAGE_SCAN",
    "EnvelopeValidationError",
    "EventEnvelope",
    "RetryBudget",
    "RetryPolicy",
    "compute_backoff_seconds",
    "compute_next_attempt_at",
    "remaining_attempts",
    "resolve_stream_for_topic",
    "should_retry",
]
