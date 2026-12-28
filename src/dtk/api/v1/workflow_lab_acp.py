"""Management and debugging endpoints for the local ACP multimodal engine.

Mounted under ``/api/v1/workflow-lab/acp`` and gated by the existing API
authentication and role/scope guards. These routes are permanently excluded
from ``api.public_endpoints``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from collections.abc import AsyncIterator
from time import monotonic
from typing import Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import StreamingResponse
from pydantic import BaseModel, Field

from dtk.api.deps import Principal
from dtk.api.routes.openapi import CREATED_RESPONSES, I18N_KEY
from dtk.api.routes.support import admin_only, manage_pool, ok
from dtk.core.logging import get_logger
from dtk.workflow_lab.acp.engine import AcpSessionManager

log = get_logger(__name__)

router = APIRouter(prefix="/api/v1/workflow-lab/acp", tags=["workflow_lab_acp"])

SSE_MAX_SECONDS = 300
SSE_HEARTBEAT_SECONDS = 15

AGENT_ID_PATH = Path(description="Identifier of the ACP agent definition.")
SESSION_ID_PATH = Path(description="Identifier of the active ACP session.")
REQUEST_ID_PATH = Path(description="Identifier of the pending ACP permission request.")


class AcpAgentCreateRequest(BaseModel):
    """Payload to create or update a custom local ACP agent definition."""

    id: str = Field(
        description="Unique slug identifier for the custom ACP agent (lowercase, digits, - or _)."
    )
    name: str = Field(description="Human-readable display name for the ACP agent.")
    command: str = Field(description="Executable name on PATH or absolute binary path to launch.")
    args: list[str] = Field(
        default_factory=list,
        description="Command-line argument list passed directly to create_subprocess_exec.",
    )
    env: dict[str, str] = Field(
        default_factory=dict,
        description="Optional environment variables merged into the agent subprocess environment.",
    )


class AcpPermissionResolveRequest(BaseModel):
    """Payload to manually resolve a pending ACP permission request."""

    decision: Literal["allow", "deny", "cancel"] = Field(
        description="Operator decision for the permission prompt: allow, deny, or cancel."
    )
    option_id: str | None = Field(
        default=None,
        description="Optional ACP optionId selected from the permission prompt options.",
    )


def _manager(request: Request) -> AcpSessionManager:
    manager: AcpSessionManager = request.app.state.acp_manager
    return manager


@router.get(
    "/agents",
    summary="List ACP agents",
    openapi_extra={I18N_KEY: "workflow_lab_acp_agents_list"},
)
async def list_acp_agents(
    request: Request,
    principal: Principal = Depends(manage_pool),
) -> Any:
    """List built-in and custom local ACP agents with live PATH availability.

    Each entry reports whether the configured command resolves to an executable
    on the host PATH without exposing raw custom environment variable values.
    """
    _ = principal
    statuses = await _manager(request).agent_store.list_agents()
    return ok(request, [status.to_api_dict() for status in statuses])


@router.post(
    "/agents",
    summary="Register a custom ACP agent",
    status_code=201,
    openapi_extra={I18N_KEY: "workflow_lab_acp_agents_create", **CREATED_RESPONSES},
)
async def create_acp_agent(
    request: Request,
    body: AcpAgentCreateRequest,
    principal: Principal = Depends(admin_only),
) -> Any:
    """Validate and persist a custom local ACP agent definition.

    Built-in preset identifiers cannot be overridden. Commands are stored as an
    explicit executable and argument vector so subprocess launch never invokes a
    shell.
    """
    _ = principal
    status = await _manager(request).agent_store.upsert_custom_agent(
        agent_id=body.id,
        name=body.name,
        command=body.command,
        args=body.args,
        env=body.env,
    )
    return ok(request, status.to_api_dict(), status_code=201)


@router.delete(
    "/agents/{agent_id}",
    summary="Delete a custom ACP agent",
    openapi_extra={I18N_KEY: "workflow_lab_acp_agents_delete"},
)
async def delete_acp_agent(
    request: Request,
    agent_id: str = AGENT_ID_PATH,
    principal: Principal = Depends(admin_only),
) -> Any:
    """Remove a previously registered custom ACP agent definition.

    Built-in presets are protected and cannot be deleted.
    """
    _ = principal
    await _manager(request).agent_store.delete_custom_agent(agent_id)
    return ok(request, {"id": agent_id, "deleted": True})


@router.get(
    "/sessions/{session_id}/events",
    summary="Stream ACP session events",
    openapi_extra={I18N_KEY: "workflow_lab_acp_session_events"},
)
async def stream_acp_session_events(
    request: Request,
    session_id: str = SESSION_ID_PATH,
    after_seq: int = Query(
        default=0,
        ge=0,
        description="Replay buffered events strictly after this sequence number.",
    ),
    timeout: float = Query(
        default=SSE_MAX_SECONDS,
        ge=1,
        le=SSE_MAX_SECONDS,
        description="Seconds to hold the stream open before closing it.",
    ),
    principal: Principal = Depends(manage_pool),
) -> StreamingResponse:
    """Stream live and buffered ACP ``session/update`` events over Server-Sent Events.

    Honours both ``?after_seq=`` and the standard ``Last-Event-ID`` header for
    resumable streaming, and emits keep-alive comments while idle.
    """
    _ = principal
    session = _manager(request).get_session(session_id)

    resume_seq = after_seq
    last_event_id = request.headers.get("last-event-id")
    if resume_seq == 0 and last_event_id and last_event_id.isdigit():
        resume_seq = int(last_event_id)

    async def event_stream() -> AsyncIterator[bytes]:
        deadline = monotonic() + timeout
        subscription = session.subscribe(after_seq=resume_seq)
        iterator = subscription.__aiter__()

        async def _next_event() -> Any:
            return await iterator.__anext__()

        pending_next: asyncio.Task[Any] | None = None
        try:
            while True:
                if await request.is_disconnected():
                    break
                remaining = deadline - monotonic()
                if remaining <= 0:
                    yield _sse_frame("timeout", {"session_id": session_id})
                    break
                wait_for = min(float(SSE_HEARTBEAT_SECONDS), remaining)
                if pending_next is None:
                    pending_next = asyncio.create_task(_next_event())
                done, _ = await asyncio.wait({pending_next}, timeout=wait_for)
                if not done:
                    yield b": keep-alive\n\n"
                    continue
                task = pending_next
                pending_next = None
                try:
                    event = task.result()
                except StopAsyncIteration:
                    yield _sse_frame("end", {"session_id": session_id})
                    break
                yield _sse_frame(event.event_type, event.to_dict(), event_id=event.seq)
        except asyncio.CancelledError:
            raise
        finally:
            if pending_next is not None:
                if not pending_next.done():
                    pending_next.cancel()
                with contextlib.suppress(asyncio.CancelledError, StopAsyncIteration, Exception):
                    await pending_next
            await subscription.aclose()
            log.debug("acp.sse_closed", session_id=session_id)

    return StreamingResponse(
        event_stream(),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.post(
    "/sessions/{session_id}/cancel",
    summary="Cancel an ACP session turn",
    openapi_extra={I18N_KEY: "workflow_lab_acp_session_cancel"},
)
async def cancel_acp_session(
    request: Request,
    session_id: str = SESSION_ID_PATH,
    principal: Principal = Depends(manage_pool),
) -> Any:
    """Send ``session/cancel`` to abort an in-flight ACP turn and clear pending permissions."""
    _ = principal
    await _manager(request).cancel_session(session_id)
    return ok(request, {"session_id": session_id, "cancelled": True})


@router.post(
    "/sessions/{session_id}/permissions/{request_id}",
    summary="Resolve an ACP permission request",
    openapi_extra={I18N_KEY: "workflow_lab_acp_permission_resolve"},
)
async def resolve_acp_permission(
    request: Request,
    body: AcpPermissionResolveRequest,
    session_id: str = SESSION_ID_PATH,
    request_id: str = REQUEST_ID_PATH,
    principal: Principal = Depends(manage_pool),
) -> Any:
    """Approve, deny, or cancel a pending ``session/request_permission`` prompt."""
    _ = principal
    outcome = await _manager(request).resolve_permission(
        session_id,
        request_id,
        decision=body.decision,
        option_id=body.option_id,
    )
    return ok(
        request,
        {
            "session_id": session_id,
            "request_id": request_id,
            "decision": body.decision,
            "outcome": outcome,
        },
    )


def _sse_frame(name: str, payload: dict[str, Any], *, event_id: int | None = None) -> bytes:
    safe_name = name.replace("\r", "").replace("\n", "") or "message"
    body = json.dumps(payload, ensure_ascii=False, default=str)
    prefix = f"id: {event_id}\n" if event_id is not None else ""
    return f"{prefix}event: {safe_name}\ndata: {body}\n\n".encode()


__all__ = [
    "SSE_HEARTBEAT_SECONDS",
    "SSE_MAX_SECONDS",
    "AcpAgentCreateRequest",
    "AcpPermissionResolveRequest",
    "router",
]
