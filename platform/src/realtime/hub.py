"""RealtimeHub: connection limits, monotonic seq, replay buffer, and Pub/Sub fan-out."""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import time
import uuid
from collections import OrderedDict, deque
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Literal

from pydantic import ValidationError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from cache.clients import RedisControlClient
from events.outbox import allocate_next_seq
from platform_access.policy import Principal
from platform_core.clock import Clock, SystemClock, ensure_utc, format_rfc3339
from realtime.schemas import (
    MAX_FRAME_BYTES,
    ServerEventFrame,
    ServerFrame,
    ServerSubscribedFrame,
    ServerSyncRequiredFrame,
    SessionRevokedMessage,
)

logger = logging.getLogger("realtime.hub")

WS_CLOSE_UNAUTHORIZED = 4401
WS_CLOSE_FORBIDDEN = 4403
WS_CLOSE_SLOW_CLIENT = 4408

MAX_SUBSCRIPTIONS = 50
MAX_BUFFERED_EVENTS = 100
MAX_CONNECTIONS_TOTAL = 10_000
MAX_CONNECTIONS_PER_USER = 20
HEARTBEAT_INTERVAL_SEC = 25
HEARTBEAT_TIMEOUT_SEC = 60
AUTH_TIMEOUT_SEC = 5
REPLAY_WINDOW_SEC = 900  # 15 minutes
EPOCH_BASE_SECONDS = 1_700_000_000
EPOCH_SCALE = 1_000_000

CONTROL_SESSION_REVOKED_CHANNEL = "control.session_revoked"
REALTIME_EVENTS_CHANNEL = "realtime.events"

SubscriptionKey = tuple[str, str]
OwnershipChecker = Callable[[str, str, Principal], Awaitable[bool]]
SubscribeOutcome = Literal["ok", "forbidden", "limit_exceeded", "sync_required"]


def serialize_frame(frame: ServerFrame) -> str:
    """Serialize a typed server frame to compact JSON."""
    return json.dumps(
        frame.model_dump(exclude_none=True),
        separators=(",", ":"),
        ensure_ascii=False,
        allow_nan=False,
    )


def _topic_matches(pattern: str, topic: str) -> bool:
    if pattern == topic:
        return True
    if pattern.endswith(".*"):
        return topic.startswith(pattern[:-1])
    if pattern.endswith("*"):
        return topic.startswith(pattern[:-1])
    return False


class ConnectionLimitExceededError(RuntimeError):
    """Raised when RealtimeHub total or per-user connection limits are reached."""

    def __init__(self, reason: str = "connection_limit") -> None:
        super().__init__(reason)
        self.reason = reason


@dataclass(slots=True)
class _BufferedEvent:
    frame: ServerEventFrame
    stored_at: float


@dataclass(slots=True)
class ClientConnection:
    """Active authenticated WebSocket connection tracked by RealtimeHub."""

    connection_id: str
    principal: Principal
    channel: Literal["user", "admin"]
    session_expires_at: datetime
    send_queue: asyncio.Queue[str]
    subscriptions: set[SubscriptionKey] = field(default_factory=set)
    delivered_event_ids: OrderedDict[str, None] = field(default_factory=OrderedDict)
    last_activity_mono: float = field(default_factory=time.monotonic)
    close_event: asyncio.Event = field(default_factory=asyncio.Event)
    close_code: int | None = None
    close_reason: str = ""
    terminal_frame: str | None = None
    closed: bool = False

    def request_close(
        self,
        code: int,
        reason: str = "",
        *,
        terminal_frame: ServerFrame | None = None,
    ) -> None:
        """Idempotently schedule a graceful close with optional final frame."""
        if self.closed or self.close_event.is_set():
            return
        self.close_code = code
        self.close_reason = reason
        if terminal_frame is not None:
            self.terminal_frame = serialize_frame(terminal_frame)
        self.close_event.set()

    def enqueue(self, frame: ServerFrame) -> bool:
        """Queue a non-event control frame; returns False if slow-client close triggered."""
        if self.closed or self.close_event.is_set():
            return False
        raw = serialize_frame(frame)
        try:
            self.send_queue.put_nowait(raw)
            return True
        except asyncio.QueueFull:
            self.request_close(
                WS_CLOSE_SLOW_CLIENT,
                "slow_client",
                terminal_frame=ServerSyncRequiredFrame(reason="slow_client_overflow"),
            )
            return False

    def enqueue_event(self, frame: ServerEventFrame, *, max_seen_ids: int = 2048) -> bool:
        """Deduplicate and enqueue an event frame; overflow triggers sync_required + 4408."""
        if self.closed or self.close_event.is_set():
            return False
        if frame.event_id in self.delivered_event_ids:
            return True
        raw = serialize_frame(frame)
        try:
            self.send_queue.put_nowait(raw)
        except asyncio.QueueFull:
            self.request_close(
                WS_CLOSE_SLOW_CLIENT,
                "slow_client",
                terminal_frame=ServerSyncRequiredFrame(
                    reason="slow_client_overflow",
                    topic=frame.topic,
                    resource_id=frame.resource_id,
                    latest_seq=frame.seq,
                ),
            )
            return False
        self.delivered_event_ids[frame.event_id] = None
        while len(self.delivered_event_ids) > max_seen_ids:
            self.delivered_event_ids.popitem(last=False)
        return True


class RealtimeHub:
    """In-process WebSocket fan-out hub backed by DB seq and Redis Control Pub/Sub."""

    def __init__(
        self,
        *,
        redis_control: RedisControlClient | None = None,
        session_factory: async_sessionmaker[AsyncSession] | None = None,
        clock: Clock | None = None,
        default_ownership_checker: OwnershipChecker | None = None,
        max_frame_bytes: int = MAX_FRAME_BYTES,
        max_subscriptions: int = MAX_SUBSCRIPTIONS,
        max_buffered_events: int = MAX_BUFFERED_EVENTS,
        max_connections_total: int = MAX_CONNECTIONS_TOTAL,
        max_connections_per_user: int = MAX_CONNECTIONS_PER_USER,
        replay_window_sec: int = REPLAY_WINDOW_SEC,
        max_replay_per_key: int = 1000,
        max_seen_event_ids: int = 50_000,
        seq_epoch: int = 0,
    ) -> None:
        if max_frame_bytes < 128:
            raise ValueError("max_frame_bytes must be >= 128.")
        if max_subscriptions < 1:
            raise ValueError("max_subscriptions must be >= 1.")
        if max_buffered_events < 1:
            raise ValueError("max_buffered_events must be >= 1.")
        if max_connections_total < 1:
            raise ValueError("max_connections_total must be >= 1.")
        if max_connections_per_user < 1:
            raise ValueError("max_connections_per_user must be >= 1.")
        if replay_window_sec < 1:
            raise ValueError("replay_window_sec must be >= 1.")
        if max_replay_per_key < 1:
            raise ValueError("max_replay_per_key must be >= 1.")
        if seq_epoch < 0:
            raise ValueError("seq_epoch must be >= 0.")

        self._redis = redis_control
        self._session_factory = session_factory
        self._clock: Clock = clock or SystemClock()
        self._default_ownership_checker = default_ownership_checker
        self._ownership_checkers: dict[str, OwnershipChecker] = {}

        self.max_frame_bytes = max_frame_bytes
        self.max_subscriptions = max_subscriptions
        self.max_buffered_events = max_buffered_events
        self.max_connections_total = max_connections_total
        self.max_connections_per_user = max_connections_per_user
        self.replay_window_sec = replay_window_sec
        self.max_replay_per_key = max_replay_per_key
        self._max_seen_event_ids = max_seen_event_ids
        self._seq_epoch = seq_epoch

        self._connections: dict[str, ClientConnection] = {}
        self._user_connection_counts: dict[str, int] = {}
        self._subscribers: dict[SubscriptionKey, set[str]] = {}
        self._replay_buffers: dict[SubscriptionKey, deque[_BufferedEvent]] = {}
        self._head_seq: dict[SubscriptionKey, int] = {}
        self._oldest_evicted_seq: dict[SubscriptionKey, int] = {}
        self._seen_event_ids: OrderedDict[str, float] = OrderedDict()
        self._local_seq: dict[SubscriptionKey, int] = {}
        self._seq_lock = asyncio.Lock()
        self._listener_task: asyncio.Task[None] | None = None

    def register_ownership_checker(self, topic_pattern: str, checker: OwnershipChecker) -> None:
        """Register an ownership checker for an exact topic or trailing `*` pattern."""
        cleaned = topic_pattern.strip()
        if not cleaned:
            raise ValueError("topic_pattern must be non-empty.")
        self._ownership_checkers[cleaned] = checker

    def _resolve_ownership_checker(self, topic: str) -> OwnershipChecker | None:
        exact = self._ownership_checkers.get(topic)
        if exact is not None:
            return exact
        best_pattern = ""
        best_checker: OwnershipChecker | None = None
        for pattern, checker in self._ownership_checkers.items():
            if (
                pattern != topic
                and _topic_matches(pattern, topic)
                and len(pattern) > len(best_pattern)
            ):
                best_pattern = pattern
                best_checker = checker
        return best_checker if best_checker is not None else self._default_ownership_checker

    async def check_ownership(self, topic: str, resource_id: str, principal: Principal) -> bool:
        """Fail-closed resource ownership check for `(topic, resource_id, principal)`."""
        checker = self._resolve_ownership_checker(topic)
        if checker is None:
            return False
        return bool(await checker(topic, resource_id, principal))

    def register_connection(
        self,
        principal: Principal,
        *,
        channel: Literal["user", "admin"],
        session_expires_at: datetime,
    ) -> ClientConnection:
        if len(self._connections) >= self.max_connections_total:
            raise ConnectionLimitExceededError("max_connections_total")
        user_id = principal.user_id
        current_user_count = self._user_connection_counts.get(user_id, 0)
        if current_user_count >= self.max_connections_per_user:
            raise ConnectionLimitExceededError("max_connections_per_user")
        conn_id = uuid.uuid4().hex
        conn = ClientConnection(
            connection_id=conn_id,
            principal=principal,
            channel=channel,
            session_expires_at=ensure_utc(session_expires_at),
            send_queue=asyncio.Queue(maxsize=self.max_buffered_events),
        )
        self._connections[conn_id] = conn
        self._user_connection_counts[user_id] = current_user_count + 1
        return conn

    def unregister_connection(self, conn: ClientConnection) -> None:
        conn.closed = True
        removed = self._connections.pop(conn.connection_id, None)
        if removed is not None:
            user_id = removed.principal.user_id
            remaining = self._user_connection_counts.get(user_id, 0) - 1
            if remaining > 0:
                self._user_connection_counts[user_id] = remaining
            else:
                self._user_connection_counts.pop(user_id, None)
        for key in list(conn.subscriptions):
            subs = self._subscribers.get(key)
            if subs is not None:
                subs.discard(conn.connection_id)
                if not subs:
                    del self._subscribers[key]
        conn.subscriptions.clear()

    @property
    def active_connection_count(self) -> int:
        return len(self._connections)

    def _now_ts(self) -> float:
        return ensure_utc(self._clock.now()).timestamp()

    def _prune_replay_buffer(self, key: SubscriptionKey, now_ts: float) -> deque[_BufferedEvent]:
        buf = self._replay_buffers.get(key)
        if buf is None:
            buf = deque()
            self._replay_buffers[key] = buf
            return buf
        evicted = self._oldest_evicted_seq.get(key, 0)
        while buf and (
            (now_ts - buf[0].stored_at) > self.replay_window_sec
            or len(buf) > self.max_replay_per_key
        ):
            dropped = buf.popleft()
            if dropped.frame.seq > evicted:
                evicted = dropped.frame.seq
        if evicted > 0:
            self._oldest_evicted_seq[key] = evicted
        return buf

    def _prune_seen_event_ids(self, now_ts: float) -> None:
        while self._seen_event_ids:
            oldest_id, stored_at = next(iter(self._seen_event_ids.items()))
            if (now_ts - stored_at) > self.replay_window_sec or len(
                self._seen_event_ids
            ) > self._max_seen_event_ids:
                self._seen_event_ids.pop(oldest_id, None)
            else:
                break

    async def allocate_seq(self, topic: str, resource_id: str) -> int:
        """Allocate DB-persisted or epoch-prefixed monotonic seq (never resets on Redis loss)."""
        now = ensure_utc(self._clock.now())
        if self._session_factory is not None:
            async with self._session_factory() as session:
                db_seq = await allocate_next_seq(
                    session,
                    topic=topic,
                    resource_id=resource_id,
                    now=now,
                )
                await session.commit()
            return (self._seq_epoch * EPOCH_SCALE) + db_seq

        key = (topic, resource_id)
        async with self._seq_lock:
            current = self._local_seq.get(key)
            if current is None:
                epoch_unit = self._seq_epoch if self._seq_epoch > 0 else max(
                    1, int(now.timestamp()) - EPOCH_BASE_SECONDS
                )
                current = epoch_unit * EPOCH_SCALE
            next_seq = max(current + 1, self._head_seq.get(key, 0) + 1)
            self._local_seq[key] = next_seq
            return next_seq

    async def subscribe(
        self,
        conn: ClientConnection,
        topic: str,
        resource_id: str,
        *,
        last_seq: int | None = None,
    ) -> SubscribeOutcome:
        """Check ownership, cap subscriptions, replay missed events, or emit sync_required."""
        if not await self.check_ownership(topic, resource_id, conn.principal):
            return "forbidden"

        key = (topic, resource_id)
        if key not in conn.subscriptions and len(conn.subscriptions) >= self.max_subscriptions:
            return "limit_exceeded"

        now_ts = self._now_ts()
        buf = self._prune_replay_buffer(key, now_ts)
        head_seq = self._head_seq.get(key, 0)
        evicted_seq = self._oldest_evicted_seq.get(key, 0)

        if last_seq is not None:
            if last_seq > head_seq:
                conn.request_close(
                    WS_CLOSE_SLOW_CLIENT,
                    "sync_required",
                    terminal_frame=ServerSyncRequiredFrame(
                        reason="seq_ahead",
                        topic=topic,
                        resource_id=resource_id,
                        latest_seq=head_seq,
                    ),
                )
                return "sync_required"
            if last_seq < evicted_seq or (last_seq < head_seq and not buf):
                conn.request_close(
                    WS_CLOSE_SLOW_CLIENT,
                    "sync_required",
                    terminal_frame=ServerSyncRequiredFrame(
                        reason="replay_gap",
                        topic=topic,
                        resource_id=resource_id,
                        latest_seq=head_seq,
                    ),
                )
                return "sync_required"

        conn.subscriptions.add(key)
        self._subscribers.setdefault(key, set()).add(conn.connection_id)
        if not conn.enqueue(
            ServerSubscribedFrame(topic=topic, resource_id=resource_id, last_seq=head_seq)
        ):
            return "sync_required"

        if last_seq is not None and last_seq < head_seq:
            for entry in list(buf):
                if entry.frame.seq <= last_seq:
                    continue
                if not await self.check_ownership(
                    entry.frame.topic, entry.frame.resource_id, conn.principal
                ):
                    self.unsubscribe(conn, topic, resource_id)
                    return "forbidden"
                if not conn.enqueue_event(entry.frame):
                    return "sync_required"

        return "ok"

    def unsubscribe(self, conn: ClientConnection, topic: str, resource_id: str) -> None:
        key = (topic, resource_id)
        conn.subscriptions.discard(key)
        subs = self._subscribers.get(key)
        if subs is not None:
            subs.discard(conn.connection_id)
            if not subs:
                del self._subscribers[key]

    async def publish_event(
        self,
        *,
        topic: str,
        resource_id: str,
        data: Mapping[str, Any],
        event_id: str | None = None,
        seq: int | None = None,
        version: int = 1,
        occurred_at: datetime | None = None,
        fanout: bool = True,
    ) -> ServerEventFrame:
        """Build an event frame, deliver locally (deduped), and optionally fan out via Pub/Sub."""
        resolved_seq = await self.allocate_seq(topic, resource_id) if seq is None else seq
        ts = ensure_utc(self._clock.now() if occurred_at is None else occurred_at)
        frame = ServerEventFrame(
            event_id=event_id or uuid.uuid4().hex,
            topic=topic,
            resource_id=resource_id,
            seq=resolved_seq,
            version=version,
            occurred_at=format_rfc3339(ts),
            data=dict(data),
        )
        await self.ingest_event(frame)
        if fanout and self._redis is not None:
            await self._redis.publish(REALTIME_EVENTS_CHANNEL, serialize_frame(frame))
        return frame

    async def ingest_event(self, frame: ServerEventFrame) -> int:
        """Deduplicate by event_id, buffer for replay, and fan out with ownership checks."""
        now_ts = self._now_ts()
        self._prune_seen_event_ids(now_ts)
        if frame.event_id in self._seen_event_ids:
            return 0
        self._seen_event_ids[frame.event_id] = now_ts

        key = (frame.topic, frame.resource_id)
        buf = self._prune_replay_buffer(key, now_ts)
        buf.append(_BufferedEvent(frame=frame, stored_at=now_ts))
        self._prune_replay_buffer(key, now_ts)
        if frame.seq > self._head_seq.get(key, 0):
            self._head_seq[key] = frame.seq

        delivered = 0
        for conn_id in list(self._subscribers.get(key, ())):
            conn = self._connections.get(conn_id)
            if conn is None or conn.closed:
                continue
            if not await self.check_ownership(frame.topic, frame.resource_id, conn.principal):
                self.unsubscribe(conn, frame.topic, frame.resource_id)
                continue
            if conn.enqueue_event(frame):
                delivered += 1
        return delivered

    def disconnect_matching(
        self,
        *,
        principal_id: str | None = None,
        session_id: str | None = None,
        reason: str = "session_revoked",
    ) -> int:
        """Immediately close all live sockets matching session_id and/or principal_id with 4401."""
        if not principal_id and not session_id:
            return 0
        closed = 0
        for conn in list(self._connections.values()):
            match_session = session_id is not None and conn.principal.session_id == session_id
            match_principal = (
                principal_id is not None and conn.principal.user_id == principal_id
            )
            if match_session or match_principal:
                conn.request_close(WS_CLOSE_UNAUTHORIZED, reason)
                closed += 1
        return closed

    async def revoke_session(
        self,
        *,
        principal_id: str | None = None,
        session_id: str | None = None,
        reason: str = "session_revoked",
    ) -> int:
        """Disconnect local sockets immediately and broadcast revocation over Redis Control."""
        msg = SessionRevokedMessage(
            principal_id=principal_id,
            session_id=session_id,
            reason=reason,
        )
        closed = self.disconnect_matching(
            principal_id=msg.principal_id,
            session_id=msg.session_id,
            reason=msg.reason,
        )
        if self._redis is not None:
            await self._redis.publish(
                CONTROL_SESSION_REVOKED_CHANNEL,
                msg.model_dump_json(exclude_none=True),
            )
        return closed

    async def _run_pubsub_listener(self) -> None:
        if self._redis is None:
            return
        events_key = self._redis.namespace.key(f"channel:{REALTIME_EVENTS_CHANNEL}")
        revoked_key = self._redis.namespace.key(f"channel:{CONTROL_SESSION_REVOKED_CHANNEL}")
        async for message in self._redis.subscribe_messages(
            REALTIME_EVENTS_CHANNEL,
            CONTROL_SESSION_REVOKED_CHANNEL,
        ):
            if message.channel == revoked_key:
                try:
                    rev = SessionRevokedMessage.model_validate_json(message.data)
                except (ValidationError, ValueError):
                    logger.warning("invalid_session_revoked_payload")
                    continue
                self.disconnect_matching(
                    principal_id=rev.principal_id,
                    session_id=rev.session_id,
                    reason=rev.reason,
                )
            elif message.channel == events_key:
                try:
                    frame = ServerEventFrame.model_validate_json(message.data)
                except (ValidationError, ValueError):
                    logger.warning("invalid_realtime_event_payload")
                    continue
                await self.ingest_event(frame)

    async def start_listeners(self) -> None:
        """Start background Redis Control Pub/Sub listener (idempotent)."""
        if self._redis is None or (
            self._listener_task is not None and not self._listener_task.done()
        ):
            return
        self._listener_task = asyncio.create_task(self._run_pubsub_listener())
        await asyncio.sleep(0)

    async def stop_listeners(self) -> None:
        """Cancel and await background Redis Control Pub/Sub listener."""
        task = self._listener_task
        self._listener_task = None
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task
