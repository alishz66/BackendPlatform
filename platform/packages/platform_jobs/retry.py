"""Exponential backoff with jitter and sliding-window retry budget helpers."""

from __future__ import annotations

import random
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass
from datetime import datetime, timedelta

from platform_core.clock import ensure_utc

_MAX_EXPONENT = 30


@dataclass(frozen=True, slots=True)
class RetryPolicy:
    """Configuration for bounded exponential backoff retry behavior."""

    max_attempts: int = 5
    base_delay_seconds: float = 1.0
    max_delay_seconds: float = 300.0
    jitter_ratio: float = 0.2

    def __post_init__(self) -> None:
        if self.max_attempts < 1:
            raise ValueError("max_attempts must be >= 1.")
        if self.base_delay_seconds <= 0.0:
            raise ValueError("base_delay_seconds must be > 0.")
        if self.max_delay_seconds < self.base_delay_seconds:
            raise ValueError("max_delay_seconds must be >= base_delay_seconds.")
        if not 0.0 <= self.jitter_ratio <= 1.0:
            raise ValueError("jitter_ratio must be between 0.0 and 1.0.")


DEFAULT_RETRY_POLICY = RetryPolicy()


def should_retry(attempt: int, policy: RetryPolicy | None = None) -> bool:
    """Return True when failed attempt count is still strictly below max_attempts."""
    if attempt < 0:
        raise ValueError("attempt must be >= 0.")
    cfg = DEFAULT_RETRY_POLICY if policy is None else policy
    return attempt < cfg.max_attempts


def remaining_attempts(attempt: int, policy: RetryPolicy | None = None) -> int:
    """Return remaining allowed attempts after `attempt` failed tries."""
    if attempt < 0:
        raise ValueError("attempt must be >= 0.")
    cfg = DEFAULT_RETRY_POLICY if policy is None else policy
    return max(0, cfg.max_attempts - attempt)


def compute_backoff_seconds(
    attempt: int,
    policy: RetryPolicy | None = None,
    *,
    rng: random.Random | None = None,
) -> float:
    """Calculate bounded exponential backoff delay in seconds with jitter.

    Uses 1-based `attempt` (attempt=1 uses base_delay_seconds). With jitter_ratio > 0,
    samples uniformly from `[cap * (1 - jitter_ratio), cap]` so delays never exceed
    `max_delay_seconds` and remain strictly positive.
    """
    if attempt < 1:
        raise ValueError("attempt must be >= 1.")
    cfg = DEFAULT_RETRY_POLICY if policy is None else policy
    exponent = min(attempt - 1, _MAX_EXPONENT)
    cap = min(cfg.max_delay_seconds, cfg.base_delay_seconds * (2.0**exponent))
    if cfg.jitter_ratio == 0.0:
        return cap
    generator = rng if rng is not None else random.Random()
    low = cap * (1.0 - cfg.jitter_ratio)
    return generator.uniform(low, cap)


def compute_next_attempt_at(
    now: datetime,
    attempt: int,
    policy: RetryPolicy | None = None,
    *,
    rng: random.Random | None = None,
) -> datetime:
    """Compute the UTC timestamp for the next retry attempt."""
    base_utc = ensure_utc(now)
    delay = compute_backoff_seconds(attempt, policy, rng=rng)
    return base_utc + timedelta(seconds=delay)


class RetryBudget:
    """Sliding-window retry budget protecting downstream dependencies from retry storms."""

    def __init__(
        self,
        *,
        window_seconds: float = 60.0,
        max_retry_ratio: float = 0.2,
        min_retries_per_window: int = 3,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if window_seconds <= 0.0:
            raise ValueError("window_seconds must be > 0.")
        if not 0.0 <= max_retry_ratio <= 1.0:
            raise ValueError("max_retry_ratio must be between 0.0 and 1.0.")
        if min_retries_per_window < 0:
            raise ValueError("min_retries_per_window must be >= 0.")
        self.window_seconds = window_seconds
        self.max_retry_ratio = max_retry_ratio
        self.min_retries_per_window = min_retries_per_window
        self._clock = clock
        self._attempts: deque[float] = deque()
        self._retries: deque[float] = deque()

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_seconds
        while self._attempts and self._attempts[0] < cutoff:
            self._attempts.popleft()
        while self._retries and self._retries[0] < cutoff:
            self._retries.popleft()

    def record_attempt(self, now: float | None = None) -> None:
        """Record an initial message/job processing attempt."""
        ts = self._clock() if now is None else now
        self._prune(ts)
        self._attempts.append(ts)

    def record_retry(self, now: float | None = None) -> None:
        """Record a retry scheduled inside the current window."""
        ts = self._clock() if now is None else now
        self._prune(ts)
        self._retries.append(ts)

    def can_retry(self, now: float | None = None) -> bool:
        """Return True if granting one more retry stays within the sliding budget."""
        ts = self._clock() if now is None else now
        self._prune(ts)
        retry_count = len(self._retries)
        if retry_count < self.min_retries_per_window:
            return True
        attempt_count = len(self._attempts)
        if attempt_count == 0:
            return False
        return (retry_count + 1) / attempt_count <= self.max_retry_ratio
