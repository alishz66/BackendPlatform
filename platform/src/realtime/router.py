"""FastAPI HTTP ticket routes and authenticated WebSocket endpoints for realtime."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import time
from typing import Literal

from fastapi import APIRouter, Depends, Request, WebSocket, WebSocketDisconnect

from platform_access.policy import AccessResolver, Principal, require_permission, require_user
from platform_core.errors import ServiceUnavailableError
from platform_core.schemas import Error
from realtime.hub import (
    WS_CLOSE_FORBIDDEN,
    WS_CLOSE_SLOW_CLIENT,
    WS_CLOSE_UNAUTHORIZED,
    ClientConnection,
    ConnectionLimitExceededError,
    serialize_frame,
)
from realtime.schemas import (
    ClientAuthFrame,
    ClientPingFrame,
    ClientPongFrame,
    ClientSubscribeFrame,
    ClientUnsubscribeFrame,
    FrameParseError,
    FrameTooLargeError,
    ServerErrorFrame,
    ServerPingFrame,
    ServerPongFrame,
    ServerReadyFrame,
    ServerUnsubscribedFrame,
    StreamTicket,
    parse_client_frame,
)
from realtime.service import RealtimeService, has_query_string_token, parse_rfc3339

logger = logging.getLogger("realtime.router")

_ERROR_RESPONSES: dict[int | str, dict[str, object]] = {
    "default": {"model": Error, "description": "Error"},
}


def _client_mode_from_request(request: Request) -> Literal["web", "native"]:
    raw = request.headers.get("X-Client-Mode", "").strip().lower()
    return "native" if raw == "native" else "web"


async def _reject_ws(websocket: WebSocket, *, code: int, reason: str) -> None:
    with contextlib.suppress(Exception):
        await websocket.close(code=code, reason=reason)


async def _writer_loop(websocket: WebSocket, conn: ClientConnection) -> None:
    while True:
        queue_task = asyncio.create_task(conn.send_queue.get())
        close_task = asyncio.create_task(conn.close_event.wait())
        done, pending = await asyncio.wait(
            {queue_task, close_task},
            return_when=asyncio.FIRST_COMPLETED,
        )
        for task in pending:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

        if close_task in done or conn.close_event.is_set():
            # Flush any buffered terminal sync_required frame right before closing.
            if conn.terminal_frame is not None:
                with contextlib.suppress(Exception):
                    await asyncio.wait_for(websocket.send_text(conn.terminal_frame), timeout=2.0)
            await _reject_ws(
                websocket,
                code=conn.close_code or WS_CLOSE_UNAUTHORIZED,
                reason=conn.close_reason,
            )
            return

        payload = queue_task.result()
        await websocket.send_text(payload)


async def _heartbeat_loop(service: RealtimeService, conn: ClientConnection) -> None:
    interval = float(service.heartbeat_interval_sec)
    timeout = float(service.heartbeat_timeout_sec)
    while not conn.close_event.is_set():
        await asyncio.sleep(interval)
        if conn.close_event.is_set():
            return
        now_utc = service._clock.now()
        if now_utc >= conn.session_expires_at:
            conn.request_close(WS_CLOSE_UNAUTHORIZED, "session_expired")
            return
        if (time.monotonic() - conn.last_activity_mono) > timeout:
            conn.request_close(WS_CLOSE_SLOW_CLIENT, "heartbeat_timeout")
            return
        ts_ms = int(now_utc.timestamp() * 1000)
        conn.enqueue(ServerPingFrame(ts=ts_ms))


async def _reader_loop(
    websocket: WebSocket,
    service: RealtimeService,
    conn: ClientConnection,
) -> None:
    hub = service.hub
    while not conn.close_event.is_set():
        raw = await websocket.receive_text()
        conn.last_activity_mono = time.monotonic()
        try:
            frame = parse_client_frame(raw, max_frame_bytes=hub.max_frame_bytes)
        except FrameTooLargeError:
            conn.enqueue(
                ServerErrorFrame(
                    code="FRAME_TOO_LARGE",
                    message=f"Frame exceeds {hub.max_frame_bytes} bytes.",
                )
            )
            continue
        except FrameParseError as exc:
            conn.enqueue(ServerErrorFrame(code="INVALID_FRAME", message=str(exc)))
            continue

        if isinstance(frame, ClientPingFrame):
            ts_ms = (
                frame.ts if frame.ts is not None else int(service._clock.now().timestamp() * 1000)
            )
            conn.enqueue(ServerPongFrame(ts=ts_ms))
        elif isinstance(frame, ClientPongFrame):
            conn.last_activity_mono = time.monotonic()
        elif isinstance(frame, ClientSubscribeFrame):
            outcome = await hub.subscribe(
                conn,
                frame.topic,
                frame.resource_id,
                last_seq=frame.last_seq,
            )
            if outcome == "forbidden":
                conn.enqueue(
                    ServerErrorFrame(code="FORBIDDEN", message="Subscription forbidden.")
                )
            elif outcome == "limit_exceeded":
                conn.enqueue(
                    ServerErrorFrame(
                        code="SUBSCRIPTION_LIMIT",
                        message=f"Maximum {hub.max_subscriptions} subscriptions reached.",
                    )
                )
        elif isinstance(frame, ClientUnsubscribeFrame):
            hub.unsubscribe(conn, frame.topic, frame.resource_id)
            conn.enqueue(
                ServerUnsubscribedFrame(topic=frame.topic, resource_id=frame.resource_id)
            )
        elif isinstance(frame, ClientAuthFrame):
            conn.enqueue(ServerErrorFrame(code="INVALID_FRAME", message="Already authenticated."))


async def _handle_websocket(
    websocket: WebSocket,
    service: RealtimeService,
    *,
    expected_channel: Literal["user", "admin"],
) -> None:
    await websocket.accept()

    # Reject query-string tokens immediately without inspecting/logging secret values.
    if has_query_string_token(list(websocket.query_params.multi_items())):
        await _reject_ws(websocket, code=WS_CLOSE_UNAUTHORIZED, reason="query_token_forbidden")
        return

    origin = websocket.headers.get("origin")
    if origin is not None and not service.validate_ws_origin(
        origin, expected_channel=expected_channel
    ):
        await _reject_ws(websocket, code=WS_CLOSE_FORBIDDEN, reason="origin_not_allowed")
        return

    try:
        raw_auth = await asyncio.wait_for(
            websocket.receive_text(),
            timeout=service.auth_timeout_sec,
        )
    except (TimeoutError, WebSocketDisconnect):
        await _reject_ws(websocket, code=WS_CLOSE_UNAUTHORIZED, reason="auth_timeout")
        return

    try:
        auth_frame = parse_client_frame(raw_auth, max_frame_bytes=service.hub.max_frame_bytes)
    except FrameParseError:
        await _reject_ws(websocket, code=WS_CLOSE_UNAUTHORIZED, reason="invalid_auth_frame")
        return

    if not isinstance(auth_frame, ClientAuthFrame):
        await _reject_ws(websocket, code=WS_CLOSE_UNAUTHORIZED, reason="auth_required")
        return

    try:
        auth_result = await service.consume_ticket_for_ws(
            auth_frame.ticket,
            expected_channel=expected_channel,
        )
    except ServiceUnavailableError:
        with contextlib.suppress(Exception):
            await websocket.send_text(
                serialize_frame(
                    ServerErrorFrame(
                        code="SERVICE_UNAVAILABLE",
                        message="Control store unavailable.",
                    )
                )
            )
        await _reject_ws(websocket, code=WS_CLOSE_UNAUTHORIZED, reason="auth_unavailable")
        return

    if auth_result is None:
        await _reject_ws(websocket, code=WS_CLOSE_UNAUTHORIZED, reason="invalid_ticket")
        return

    principal, meta = auth_result
    if origin is None and meta.client_mode != "native":
        await _reject_ws(websocket, code=WS_CLOSE_FORBIDDEN, reason="origin_required")
        return

    session_expires_at = parse_rfc3339(meta.session_expires_at)
    try:
        conn = service.hub.register_connection(
            principal,
            channel=expected_channel,
            session_expires_at=session_expires_at,
        )
    except ConnectionLimitExceededError as limit_exc:
        with contextlib.suppress(Exception):
            await websocket.send_text(
                serialize_frame(
                    ServerErrorFrame(
                        code="CONNECTION_LIMIT",
                        message="Maximum concurrent WebSocket connections reached.",
                    )
                )
            )
        await _reject_ws(websocket, code=WS_CLOSE_SLOW_CLIENT, reason=limit_exc.reason)
        return
    ready_frame = ServerReadyFrame(
        heartbeat_sec=service.heartbeat_interval_sec,
        session_expires_at=meta.session_expires_at,
    )
    conn.enqueue(ready_frame)

    reader_task = asyncio.create_task(_reader_loop(websocket, service, conn))
    writer_task = asyncio.create_task(_writer_loop(websocket, conn))
    heartbeat_task = asyncio.create_task(_heartbeat_loop(service, conn))
    tasks = [reader_task, writer_task, heartbeat_task]
    try:
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in pending:
            # Never cancel writer_task before it flushes terminal_frame + close code.
            if task is writer_task and conn.close_event.is_set():
                continue
            task.cancel()
        if writer_task in pending and conn.close_event.is_set():
            with contextlib.suppress(TimeoutError, WebSocketDisconnect, asyncio.CancelledError):
                await asyncio.wait_for(writer_task, timeout=3.0)
        for task in pending:
            if not task.done():
                task.cancel()
            with contextlib.suppress(asyncio.CancelledError, WebSocketDisconnect):
                await task
        for task in done:
            with contextlib.suppress(WebSocketDisconnect, asyncio.CancelledError):
                exc = task.exception()
                if exc is not None:
                    logger.debug("ws_loop_ended", extra={"error_type": type(exc).__name__})
    finally:
        service.hub.unregister_connection(conn)


def build_realtime_router(
    service: RealtimeService,
    *,
    resolver: AccessResolver | None = None,
    prefix: str = "/api/v1",
) -> APIRouter:
    """Build FastAPI router exposing the 2 OpenAPI ticket routes and 2 WSS endpoints."""
    router = APIRouter(prefix=prefix, tags=["realtime"])

    @router.post(
        "/realtime/tickets",
        operation_id="stream_ticket",
        status_code=201,
        response_model=StreamTicket,
        responses=_ERROR_RESPONSES,
        openapi_extra={"x-access": "user", "x-module": "realtime"},
    )
    async def stream_ticket(
        request: Request,
        principal: Principal = Depends(require_user(resolver=resolver)),
    ) -> StreamTicket:
        return await service.issue_ticket(
            principal,
            expected_admin=False,
            client_mode=_client_mode_from_request(request),
        )

    @router.post(
        "/admin/realtime/tickets",
        operation_id="admin_stream_ticket",
        status_code=201,
        response_model=StreamTicket,
        responses=_ERROR_RESPONSES,
        openapi_extra={
            "x-access": "admin",
            "x-permission": "admin_stream_ticket",
            "x-module": "realtime",
        },
    )
    async def admin_stream_ticket(
        request: Request,
        principal: Principal = Depends(
            require_permission("admin_stream_ticket", resolver=resolver)
        ),
    ) -> StreamTicket:
        return await service.issue_ticket(
            principal,
            expected_admin=True,
            client_mode=_client_mode_from_request(request),
        )

    @router.websocket("/realtime/ws")
    async def realtime_ws(websocket: WebSocket) -> None:
        await _handle_websocket(websocket, service, expected_channel="user")

    @router.websocket("/admin/realtime/ws")
    async def admin_realtime_ws(websocket: WebSocket) -> None:
        await _handle_websocket(websocket, service, expected_channel="admin")

    return router
