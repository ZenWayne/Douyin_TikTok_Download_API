"""Loopback HTTP MCP server providing dynamic frame extraction tools to ACP agents.

Injected into Stage 2 ACP sessions via ``session/new`` ``mcpServers`` with a
one-time per-item Bearer token. Listens exclusively on ``127.0.0.1`` with an
OS-assigned ephemeral port so internal frame tools are never exposed on the
external API port while remaining reachable by local stdio ACP subprocesses in
both production and unit tests.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import json
import secrets
import socket
import uuid
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

import uvicorn
from pydantic import BaseModel, Field, ValidationError
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from dtk import __version__
from dtk.core.errors import DtkError
from dtk.core.logging import get_logger
from dtk.workflow_lab.acp.protocol import HttpMcpServer
from dtk.workflow_lab.frames import (
    DEFAULT_MAX_FRAMES_PER_CALL,
    FRAMES_SUBDIR,
    MAX_FPS,
    MIN_FPS,
    OVERVIEW_GRID_FILENAME,
    ExtractedFrame,
    FrameBudget,
    OverviewGridResult,
    extract_frame_at,
    extract_frames_range,
)
from dtk.workflow_lab.media import MediaProbeResult, WorkflowLabMediaError, atomic_write_json
from dtk.workflow_lab.transcript import TranscriptResult

log = get_logger(__name__)

LAB_MCP_SERVER_NAME: Final[str] = "workflow_lab_frames"
LAB_MCP_PATH: Final[str] = "/mcp"
LAB_MCP_PROTOCOL_VERSION: Final[str] = "2025-03-26"
BREAKDOWN_FILENAME: Final[str] = "breakdown.json"
DEFAULT_MAX_INLINE_IMAGES_PER_CALL: Final[int] = 8

LAB_MCP_TOOL_NAMES: Final[tuple[str, ...]] = (
    "get_video_context",
    "extract_frames_range",
    "extract_frame_at",
    "save_shot_breakdown",
)

LAB_MCP_AUTO_APPROVE_PREFIXES: Final[tuple[str, ...]] = (
    LAB_MCP_SERVER_NAME,
    *LAB_MCP_TOOL_NAMES,
)


class ZoomHistoryEntry(BaseModel):
    """Record of one dynamic frame zoom or single-frame capture invoked by the agent."""

    call_index: int = Field(
        ge=1,
        description="1-based sequence number of this frame inspection call.",
    )
    tool: Literal["extract_frames_range", "extract_frame_at"] = Field(
        description="MCP tool invoked by the agent.",
    )
    reason: str = Field(
        default="",
        description="Agent-supplied reason for inspecting this time range or timestamp.",
    )
    start_sec: float = Field(
        ge=0.0,
        description="Requested start timestamp in seconds.",
    )
    end_sec: float = Field(
        ge=0.0,
        description="Requested end timestamp in seconds (equals start_sec for single frame).",
    )
    fps: float | None = Field(
        default=None,
        description="Sampling frame rate in frames per second for range zooms.",
    )
    frames: list[ExtractedFrame] = Field(
        default_factory=list,
        description="Frames extracted during this call.",
    )
    called_at: str = Field(
        default_factory=lambda: datetime.now(UTC).isoformat(),
        description="UTC ISO-8601 timestamp when the tool call completed.",
    )


@dataclass
class LabMcpSessionScope:
    """Isolated per-item execution context bound to one ephemeral Bearer token."""

    token: str
    item_id: uuid.UUID
    workspace_dir: Path
    video_path: Path
    probe: MediaProbeResult
    post_metadata: dict[str, Any]
    transcript: TranscriptResult
    overview: OverviewGridResult
    budget: FrameBudget
    validate_breakdown: Callable[[Any], BaseModel]
    max_inline_images_per_call: int = DEFAULT_MAX_INLINE_IMAGES_PER_CALL
    zoom_history: list[ZoomHistoryEntry] = field(default_factory=list)
    submitted_breakdown: BaseModel | None = None
    call_counter: int = 0
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    @property
    def duration_sec(self) -> float | None:
        if self.probe.duration_ms is None:
            return None
        return self.probe.duration_ms / 1000.0


class LabMcpRegistry:
    """In-memory registry of active per-session scoped Bearer tokens."""

    def __init__(self) -> None:
        self._scopes: dict[str, LabMcpSessionScope] = {}

    def register_scope(
        self,
        *,
        item_id: uuid.UUID,
        workspace_dir: Path,
        video_path: Path,
        probe: MediaProbeResult,
        post_metadata: Mapping[str, Any],
        transcript: TranscriptResult,
        overview: OverviewGridResult,
        budget: FrameBudget,
        validate_breakdown: Callable[[Any], BaseModel],
        max_inline_images_per_call: int = DEFAULT_MAX_INLINE_IMAGES_PER_CALL,
    ) -> LabMcpSessionScope:
        token = secrets.token_urlsafe(32)
        scope = LabMcpSessionScope(
            token=token,
            item_id=item_id,
            workspace_dir=workspace_dir.resolve(),
            video_path=video_path.resolve(),
            probe=probe,
            post_metadata=dict(post_metadata),
            transcript=transcript,
            overview=overview,
            budget=budget,
            validate_breakdown=validate_breakdown,
            max_inline_images_per_call=max_inline_images_per_call,
        )
        self._scopes[token] = scope
        return scope

    def unregister_scope(self, token: str) -> None:
        self._scopes.pop(token, None)

    def authenticate(self, auth_header: str | None) -> LabMcpSessionScope | None:
        if not auth_header:
            return None
        parts = auth_header.strip().split(" ", 1)
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        candidate = parts[1].strip()
        if not candidate:
            return None
        for registered_token, scope in list(self._scopes.items()):
            if hmac.compare_digest(candidate, registered_token):
                return scope
        return None


def _tool_definitions(
    *,
    max_frames_per_call: int = DEFAULT_MAX_FRAMES_PER_CALL,
) -> list[dict[str, Any]]:
    default_max_frames = min(8, max(1, max_frames_per_call))
    return [
        {
            "name": "get_video_context",
            "description": (
                "Return video technical metadata, post metadata, confirmed Stage 1 "
                "timestamped transcript, overview grid keyframes, and remaining frame budget."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {},
                "additionalProperties": False,
            },
        },
        {
            "name": "extract_frames_range",
            "description": (
                "Extract a high-density burst of frames from [start_sec, end_sec] at "
                f"{MIN_FPS}-{MAX_FPS} fps (up to {max_frames_per_call} frames per call) "
                "to inspect hooks, fast cuts, visual effects, or climax details."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "start_sec": {
                        "type": "number",
                        "minimum": 0,
                        "description": "Interval start time in seconds.",
                    },
                    "end_sec": {
                        "type": "number",
                        "exclusiveMinimum": 0,
                        "description": "Interval end time in seconds (must exceed start_sec).",
                    },
                    "fps": {
                        "type": "number",
                        "minimum": MIN_FPS,
                        "maximum": MAX_FPS,
                        "default": 2.0,
                        "description": "Sampling rate in frames per second.",
                    },
                    "max_frames": {
                        "type": "integer",
                        "minimum": 1,
                        "maximum": max_frames_per_call,
                        "default": default_max_frames,
                        "description": "Maximum number of frames to extract in this call.",
                    },
                    "reason": {
                        "type": "string",
                        "default": "",
                        "description": "Short explanation of why this interval needs closer inspection.",
                    },
                },
                "required": ["start_sec", "end_sec"],
                "additionalProperties": False,
            },
        },
        {
            "name": "extract_frame_at",
            "description": (
                "Capture one high-resolution frame at an exact timestamp_sec to inspect "
                "fine visual details, transitions, or on-screen text."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "timestamp_sec": {
                        "type": "number",
                        "minimum": 0,
                        "description": "Exact timestamp in seconds to capture.",
                    },
                    "reason": {
                        "type": "string",
                        "default": "",
                        "description": "Short explanation of why this timestamp is being captured.",
                    },
                },
                "required": ["timestamp_sec"],
                "additionalProperties": False,
            },
        },
        {
            "name": "save_shot_breakdown",
            "description": (
                "Validate and persist the final structured macro and shot-by-shot "
                "production breakdown for this video."
            ),
            "inputSchema": {
                "type": "object",
                "properties": {
                    "breakdown": {
                        "type": "object",
                        "description": "Complete ShotBreakdownResult JSON object.",
                    },
                },
                "required": ["breakdown"],
                "additionalProperties": False,
            },
        },
    ]


def _jsonrpc_ok(rpc_id: Any, result: Mapping[str, Any]) -> JSONResponse:
    return JSONResponse({"jsonrpc": "2.0", "id": rpc_id, "result": dict(result)})


def _jsonrpc_error(
    rpc_id: Any,
    code: int,
    message: str,
    *,
    status_code: int = 200,
) -> JSONResponse:
    return JSONResponse(
        {
            "jsonrpc": "2.0",
            "id": rpc_id,
            "error": {"code": code, "message": message},
        },
        status_code=status_code,
    )


def _tool_error(message: str) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": message}],
        "isError": True,
    }


def _encode_image_content(path: Path) -> dict[str, Any]:
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return {
        "type": "image",
        "data": encoded,
        "mimeType": "image/jpeg",
    }


async def _handle_tool_call(
    scope: LabMcpSessionScope,
    name: str,
    arguments: Mapping[str, Any],
) -> dict[str, Any]:
    if name == "get_video_context":
        payload = {
            "item_id": str(scope.item_id),
            "post_metadata": scope.post_metadata,
            "media_probe": scope.probe.model_dump(mode="json"),
            "transcript": scope.transcript.model_dump(mode="json"),
            "overview_grid_file": scope.overview.overview_grid_file,
            "overview_grid_path": str(scope.workspace_dir / OVERVIEW_GRID_FILENAME),
            "scene_cut_timestamps_ms": scope.overview.scene_cut_timestamps_ms,
            "initial_keyframes": [
                f.model_dump(mode="json") for f in scope.overview.initial_keyframes
            ],
            "frame_budget": scope.budget.to_dict(),
        }
        return {
            "content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}],
            "isError": False,
        }

    if name == "extract_frames_range":
        default_max_frames = min(8, max(1, scope.budget.max_frames_per_call))
        try:
            start_sec = float(arguments["start_sec"])
            end_sec = float(arguments["end_sec"])
            fps = float(arguments.get("fps", 2.0))
            max_frames = int(arguments.get("max_frames", default_max_frames))
            reason = str(arguments.get("reason", "") or "").strip()
        except (KeyError, TypeError, ValueError) as exc:
            return _tool_error(f"invalid arguments for extract_frames_range: {exc}")

        async with scope.lock:
            next_call = scope.call_counter + 1
            try:
                extracted = await extract_frames_range(
                    scope.video_path,
                    scope.workspace_dir,
                    start_sec=start_sec,
                    end_sec=end_sec,
                    fps=fps,
                    max_frames=max_frames,
                    duration_sec=scope.duration_sec,
                    budget=scope.budget,
                    call_index=next_call,
                )
            except (DtkError, WorkflowLabMediaError, ValueError) as exc:
                return _tool_error(str(exc))

            scope.call_counter = next_call
            scope.zoom_history.append(
                ZoomHistoryEntry(
                    call_index=next_call,
                    tool="extract_frames_range",
                    reason=reason,
                    start_sec=start_sec,
                    end_sec=end_sec,
                    fps=fps,
                    frames=extracted,
                )
            )
            frames_dir = scope.workspace_dir / FRAMES_SUBDIR
            workspace_paths = [str(frames_dir / frame.filename) for frame in extracted]
            meta_payload = {
                "call_index": next_call,
                "reason": reason,
                "frames": [frame.model_dump(mode="json") for frame in extracted],
                "workspace_paths": workspace_paths,
                "frame_budget": scope.budget.to_dict(),
            }
            content: list[dict[str, Any]] = [
                {"type": "text", "text": json.dumps(meta_payload, ensure_ascii=False)}
            ]
            for frame in extracted[: scope.max_inline_images_per_call]:
                frame_path = frames_dir / frame.filename
                if frame_path.is_file():
                    content.append(_encode_image_content(frame_path))
            return {"content": content, "isError": False}

    if name == "extract_frame_at":
        try:
            timestamp_sec = float(arguments["timestamp_sec"])
            reason = str(arguments.get("reason", "") or "").strip()
        except (KeyError, TypeError, ValueError) as exc:
            return _tool_error(f"invalid arguments for extract_frame_at: {exc}")

        async with scope.lock:
            next_call = scope.call_counter + 1
            try:
                frame = await extract_frame_at(
                    scope.video_path,
                    scope.workspace_dir,
                    timestamp_sec=timestamp_sec,
                    duration_sec=scope.duration_sec,
                    budget=scope.budget,
                    call_index=next_call,
                )
            except (DtkError, WorkflowLabMediaError, ValueError) as exc:
                return _tool_error(str(exc))

            scope.call_counter = next_call
            scope.zoom_history.append(
                ZoomHistoryEntry(
                    call_index=next_call,
                    tool="extract_frame_at",
                    reason=reason,
                    start_sec=timestamp_sec,
                    end_sec=timestamp_sec,
                    fps=None,
                    frames=[frame],
                )
            )
            frame_path = scope.workspace_dir / FRAMES_SUBDIR / frame.filename
            meta_payload = {
                "call_index": next_call,
                "reason": reason,
                "frame": frame.model_dump(mode="json"),
                "workspace_path": str(frame_path),
                "frame_budget": scope.budget.to_dict(),
            }
            content = [{"type": "text", "text": json.dumps(meta_payload, ensure_ascii=False)}]
            if frame_path.is_file():
                content.append(_encode_image_content(frame_path))
            return {"content": content, "isError": False}

    if name == "save_shot_breakdown":
        raw_breakdown = arguments.get("breakdown")
        if raw_breakdown is None:
            return _tool_error("missing required argument: breakdown")
        try:
            validated = scope.validate_breakdown(raw_breakdown)
        except ValidationError as exc:
            first_errors = [
                f"{'.'.join(str(p) for p in err.get('loc', ()))}: {err.get('msg', 'invalid')}"
                for err in exc.errors()[:6]
            ]
            return _tool_error(
                "breakdown validation failed; please fix and resubmit: " + "; ".join(first_errors)
            )
        except ValueError as exc:
            return _tool_error(f"breakdown validation failed: {exc}")

        async with scope.lock:
            scope.submitted_breakdown = validated
            serialized = validated.model_dump(mode="json")
            atomic_write_json(scope.workspace_dir / BREAKDOWN_FILENAME, serialized)
            shot_count = len(serialized.get("shots", []))
            return {
                "content": [
                    {
                        "type": "text",
                        "text": json.dumps(
                            {"saved": True, "shot_count": shot_count},
                            ensure_ascii=False,
                        ),
                    }
                ],
                "isError": False,
            }

    return _tool_error(f"unknown tool: {name}")


def build_lab_mcp_asgi_app(registry: LabMcpRegistry) -> Starlette:
    """Build the minimal Streamable HTTP JSON-RPC 2.0 ASGI app for Workflow Lab MCP."""

    async def mcp_endpoint(request: Request) -> Response:
        scope = registry.authenticate(request.headers.get("authorization"))
        if scope is None:
            return _jsonrpc_error(None, -32001, "Unauthorized", status_code=401)

        if request.method == "DELETE":
            return JSONResponse({"ok": True}, status_code=200)

        try:
            payload = await request.json()
        except Exception:
            return _jsonrpc_error(None, -32700, "Parse error", status_code=400)

        if not isinstance(payload, dict):
            return _jsonrpc_error(None, -32600, "Invalid Request", status_code=400)

        rpc_id = payload.get("id")
        method = payload.get("method")
        params = payload.get("params") or {}
        if not isinstance(method, str):
            return _jsonrpc_error(rpc_id, -32600, "Invalid Request", status_code=400)

        # JSON-RPC notifications have no id and expect 202 Accepted.
        if rpc_id is None:
            return Response(status_code=202)

        if method == "initialize":
            return _jsonrpc_ok(
                rpc_id,
                {
                    "protocolVersion": LAB_MCP_PROTOCOL_VERSION,
                    "capabilities": {"tools": {"listChanged": False}},
                    "serverInfo": {
                        "name": LAB_MCP_SERVER_NAME,
                        "version": __version__,
                    },
                },
            )

        if method == "ping":
            return _jsonrpc_ok(rpc_id, {})

        if method == "tools/list":
            return _jsonrpc_ok(
                rpc_id,
                {"tools": _tool_definitions(max_frames_per_call=scope.budget.max_frames_per_call)},
            )

        if method == "tools/call":
            if not isinstance(params, Mapping):
                return _jsonrpc_error(rpc_id, -32602, "Invalid params")
            tool_name = params.get("name")
            tool_args = params.get("arguments") or {}
            if not isinstance(tool_name, str) or not isinstance(tool_args, Mapping):
                return _jsonrpc_error(rpc_id, -32602, "Invalid tool call params")
            result = await _handle_tool_call(scope, tool_name, tool_args)
            return _jsonrpc_ok(rpc_id, result)

        return _jsonrpc_error(rpc_id, -32601, f"Method not found: {method}")

    return Starlette(
        routes=[Route(LAB_MCP_PATH, mcp_endpoint, methods=["POST", "DELETE"])],
    )


class _NoSignalUvicornServer(uvicorn.Server):
    """Uvicorn server subclass that never hijacks host process signal handlers."""

    @contextlib.contextmanager
    def capture_signals(self) -> Iterator[None]:
        yield


class LabMcpHttpServer:
    """Manages an in-process loopback-only HTTP MCP server bound to ``127.0.0.1:0``."""

    def __init__(self, registry: LabMcpRegistry | None = None) -> None:
        self.registry = registry or LabMcpRegistry()
        self._app = build_lab_mcp_asgi_app(self.registry)
        self._server: uvicorn.Server | None = None
        self._task: asyncio.Task[None] | None = None
        self._socket: socket.socket | None = None
        self._port: int | None = None
        self._lock = asyncio.Lock()

    @property
    def port(self) -> int | None:
        return self._port

    @property
    def mcp_url(self) -> str:
        if self._port is None:
            raise RuntimeError("LabMcpHttpServer has not been started")
        return f"http://127.0.0.1:{self._port}{LAB_MCP_PATH}"

    def build_acp_server_config(self, token: str) -> HttpMcpServer:
        """Build the ACP ``HttpMcpServer`` descriptor for ``session/new``."""
        return HttpMcpServer(
            name=LAB_MCP_SERVER_NAME,
            url=self.mcp_url,
            headers=(("Authorization", f"Bearer {token}"),),
        )

    async def ensure_started(self, *, startup_timeout: float = 5.0) -> str:
        """Start the loopback server if not running and return its MCP endpoint URL."""
        async with self._lock:
            if self._task is not None and not self._task.done() and self._port is not None:
                return self.mcp_url
            self._reset_state()

            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
            sock.bind(("127.0.0.1", 0))
            sock.listen(64)
            sock.setblocking(False)
            port = int(sock.getsockname()[1])

            config = uvicorn.Config(
                self._app,
                host="127.0.0.1",
                port=port,
                log_level="warning",
                access_log=False,
                lifespan="off",
            )
            server = _NoSignalUvicornServer(config)

            task = asyncio.create_task(
                server.serve(sockets=[sock]),
                name=f"workflow-lab-mcp-{port}",
            )
            self._socket = sock
            self._server = server
            self._task = task
            self._port = port

            deadline = asyncio.get_running_loop().time() + startup_timeout
            while not server.started:
                if task.done():
                    exc = task.exception()
                    self._reset_state()
                    raise RuntimeError(f"LabMcpHttpServer failed to start: {exc}")
                if asyncio.get_running_loop().time() >= deadline:
                    await self._stop_locked()
                    raise TimeoutError("LabMcpHttpServer timed out waiting to bind")
                await asyncio.sleep(0.01)

            log.info("workflow_lab.mcp_started", url=self.mcp_url)
            return self.mcp_url

    def _reset_state(self) -> None:
        if self._socket is not None:
            with contextlib.suppress(OSError):
                self._socket.close()
        self._socket = None
        self._server = None
        self._task = None
        self._port = None

    async def _stop_locked(self) -> None:
        server = self._server
        task = self._task
        if server is not None:
            server.should_exit = True
        if task is not None and not task.done():
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await asyncio.wait_for(task, timeout=5.0)
            if not task.done():
                task.cancel()
                with contextlib.suppress(asyncio.CancelledError, Exception):
                    await task
        self._reset_state()

    async def shutdown(self) -> None:
        """Stop the loopback HTTP MCP server and release its bound port."""
        async with self._lock:
            await self._stop_locked()


__all__ = [
    "BREAKDOWN_FILENAME",
    "DEFAULT_MAX_INLINE_IMAGES_PER_CALL",
    "LAB_MCP_AUTO_APPROVE_PREFIXES",
    "LAB_MCP_PATH",
    "LAB_MCP_PROTOCOL_VERSION",
    "LAB_MCP_SERVER_NAME",
    "LAB_MCP_TOOL_NAMES",
    "LabMcpHttpServer",
    "LabMcpRegistry",
    "LabMcpSessionScope",
    "ZoomHistoryEntry",
    "build_lab_mcp_asgi_app",
]
