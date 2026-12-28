"""Async ACP JSON-RPC 2.0 over stdio engine and session lifecycle manager.

Manages local multimodal ACP agent subprocesses with:
- strict ``create_subprocess_exec`` spawning in isolated process groups;
- ``initialize`` capability negotiation and ``session/new`` / ``session/load``
  with ``mcpServers`` injection;
- multimodal ``session/prompt`` assembly with automatic path fallback;
- live ``session/update`` ring buffering and multi-subscriber fan-out for SSE;
- workspace & Lab MCP auto-approval, manual resolution, and timeout fallback
  for ``session/request_permission``;
- 64 KiB rolling stderr diagnostics, idle reclamation, and orphan-free shutdown.
"""

from __future__ import annotations

import asyncio
import contextlib
import os
import signal
import uuid
from collections import deque
from collections.abc import AsyncGenerator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from time import monotonic
from typing import Any, Final

from dtk import __version__
from dtk.core.errors import DtkError, ErrorCode, InvalidParam, NotFound
from dtk.core.logging import get_logger
from dtk.workflow_lab.acp.agents import AcpAgentDefinition, AcpAgentStore, resolve_executable
from dtk.workflow_lab.acp.protocol import (
    ACP_PROTOCOL_VERSION,
    AcpSessionEvent,
    AgentCapabilities,
    DeliveryMode,
    HttpMcpServer,
    InitializeResult,
    PermissionDecision,
    PermissionPolicy,
    PromptInput,
    build_error_response,
    build_notification,
    build_permission_outcome,
    build_request,
    build_response,
    decode_jsonrpc_line,
    encode_jsonrpc_line,
    prepare_prompt_blocks,
)

log = get_logger(__name__)

STDERR_RING_MAX_BYTES: Final[int] = 64 * 1024
STREAM_READER_LIMIT: Final[int] = 16 * 1024 * 1024
EVENT_RING_MAX_ITEMS: Final[int] = 2000
SUBSCRIBER_QUEUE_MAX: Final[int] = 512
PROCESS_TERMINATE_GRACE_SECONDS: Final[float] = 3.0


class AcpEngineError(DtkError):
    """Error raised when an ACP subprocess or JSON-RPC exchange fails."""

    code = ErrorCode.INTERNAL


class StderrRingBuffer:
    """Fixed-capacity byte ring buffer keeping the latest ``max_bytes`` of stderr."""

    def __init__(self, max_bytes: int = STDERR_RING_MAX_BYTES) -> None:
        self._max_bytes = max(1, max_bytes)
        self._buf = bytearray()

    def append(self, chunk: bytes) -> None:
        if not chunk:
            return
        if len(chunk) >= self._max_bytes:
            self._buf = bytearray(chunk[-self._max_bytes :])
            return
        self._buf.extend(chunk)
        overflow = len(self._buf) - self._max_bytes
        if overflow > 0:
            del self._buf[:overflow]

    def read_bytes(self) -> bytes:
        return bytes(self._buf)

    def read_text(self) -> str:
        return self._buf.decode("utf-8", errors="replace")

    def __len__(self) -> int:
        return len(self._buf)


@dataclass(slots=True)
class PromptResult:
    """Completed result of a ``session/prompt`` turn."""

    session_id: str
    stop_reason: str
    raw_result: dict[str, Any]
    delivery_mode: DeliveryMode
    fallback_reasons: tuple[str, ...] = ()
    text_chunks: list[str] = field(default_factory=list)

    @property
    def assistant_text(self) -> str:
        return "".join(self.text_chunks)


@dataclass(slots=True)
class PendingPermission:
    """An in-flight ``session/request_permission`` awaiting operator resolution."""

    request_id: str
    rpc_id: int | str
    session_id: str
    params: dict[str, Any]
    options: list[dict[str, Any]]
    future: asyncio.Future[dict[str, Any]]


_WORKSPACE_AUTO_APPROVE_DENIED_KINDS: Final[frozenset[str]] = frozenset({"execute", "fetch"})
_COMMAND_INPUT_KEYS: Final[tuple[str, ...]] = ("command", "cmd", "shell", "script")
_PATH_INPUT_KEYS: Final[tuple[str, ...]] = (
    "path",
    "file_path",
    "filepath",
    "target_path",
    "source",
    "src",
    "destination",
    "dst",
    "old_path",
    "new_path",
    "from_path",
    "to_path",
)


def _extract_candidate_paths(tool_call: Mapping[str, Any]) -> list[str]:
    paths: list[str] = []
    locations = tool_call.get("locations")
    if isinstance(locations, list):
        for loc in locations:
            if isinstance(loc, Mapping) and isinstance(loc.get("path"), str):
                paths.append(loc["path"])
    raw_input = tool_call.get("rawInput")
    if isinstance(raw_input, Mapping):
        for key in _PATH_INPUT_KEYS:
            value = raw_input.get(key)
            if isinstance(value, str):
                paths.append(value)
        extra_paths = raw_input.get("paths")
        if isinstance(extra_paths, list):
            for entry in extra_paths:
                if isinstance(entry, str):
                    paths.append(entry)
    return paths


def _path_is_within(candidate: str, workspace: Path) -> bool:
    if not candidate or not candidate.strip():
        return False
    try:
        base = workspace.resolve()
        target = Path(candidate)
        if not target.is_absolute():
            target = base / target
        resolved = target.resolve()
        return resolved == base or base in resolved.parents
    except (OSError, ValueError):
        return False


def should_auto_approve_permission(
    params: Mapping[str, Any],
    *,
    cwd: Path,
    policy: PermissionPolicy,
) -> bool:
    """Decide whether a permission request can be auto-approved under policy."""
    tool_call = params.get("toolCall")
    if not isinstance(tool_call, Mapping):
        return False

    kind = str(tool_call.get("kind") or "").strip().lower()
    if kind in _WORKSPACE_AUTO_APPROVE_DENIED_KINDS:
        return False
    raw_input = tool_call.get("rawInput")
    if isinstance(raw_input, Mapping) and any(
        raw_input.get(k) not in (None, "") for k in _COMMAND_INPUT_KEYS
    ):
        return False

    raw_name = tool_call.get("name")
    title = str(tool_call.get("title") or "")
    tool_name = str(raw_name) if isinstance(raw_name, str) and raw_name.strip() else title
    if policy.auto_approve_mcp_prefixes:
        for prefix in policy.auto_approve_mcp_prefixes:
            if prefix and tool_name.startswith(prefix):
                return True

    if policy.auto_approve_workspace:
        candidate_paths = _extract_candidate_paths(tool_call)
        if candidate_paths and all(_path_is_within(p, cwd) for p in candidate_paths):
            return True

    return False


class ManagedAcpSession:
    """State, event ring buffer, and subscribers for one active ACP session."""

    def __init__(
        self,
        *,
        session_id: str,
        remote_session_id: str | None = None,
        agent_id: str,
        cwd: Path,
        client: AcpProcessClient,
        capabilities: AgentCapabilities,
        permission_policy: PermissionPolicy,
        event_ring_size: int = EVENT_RING_MAX_ITEMS,
    ) -> None:
        self.session_id = session_id
        self.remote_session_id = remote_session_id or session_id
        self.agent_id = agent_id
        self.cwd = cwd.resolve()
        self.client = client
        self.capabilities = capabilities
        self.permission_policy = permission_policy
        self.created_at = monotonic()
        self.last_activity_at = self.created_at
        self.active_turns = 0
        self.closed = False

        self._seq = 0
        self._events: deque[AcpSessionEvent] = deque(maxlen=event_ring_size)
        self._subscribers: set[asyncio.Queue[AcpSessionEvent | None]] = set()
        self.pending_permissions: dict[str, PendingPermission] = {}
        self._turn_text_sink: list[str] | None = None
        self._turn_lock = asyncio.Lock()

    def touch(self) -> None:
        self.last_activity_at = monotonic()

    def publish(self, event_type: str, payload: Mapping[str, Any]) -> AcpSessionEvent:
        self.touch()
        self._seq += 1
        event = AcpSessionEvent(
            seq=self._seq,
            session_id=self.session_id,
            event_type=event_type,
            payload=dict(payload),
        )
        self._events.append(event)

        if event_type == "agent_message_chunk" and self._turn_text_sink is not None:
            content = payload.get("content")
            if isinstance(content, Mapping) and content.get("type") == "text":
                text = content.get("text")
                if isinstance(text, str):
                    self._turn_text_sink.append(text)

        for queue in list(self._subscribers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(event)
        return event

    def close_subscribers(self) -> None:
        self.closed = True
        for queue in list(self._subscribers):
            if queue.full():
                with contextlib.suppress(asyncio.QueueEmpty):
                    queue.get_nowait()
            with contextlib.suppress(asyncio.QueueFull):
                queue.put_nowait(None)

    def events_after(self, after_seq: int = 0) -> list[AcpSessionEvent]:
        return [ev for ev in self._events if ev.seq > after_seq]

    async def subscribe(self, *, after_seq: int = 0) -> AsyncGenerator[AcpSessionEvent, None]:
        """Yield historical events after ``after_seq`` followed by live events."""
        if self.closed:
            for historic in self.events_after(after_seq):
                yield historic
            return
        queue: asyncio.Queue[AcpSessionEvent | None] = asyncio.Queue(maxsize=SUBSCRIBER_QUEUE_MAX)
        self._subscribers.add(queue)
        try:
            last_sent = after_seq
            for historic in self.events_after(after_seq):
                last_sent = historic.seq
                yield historic
            while True:
                event = await queue.get()
                if event is None:
                    return
                if event.seq <= last_sent:
                    continue
                last_sent = event.seq
                yield event
        finally:
            self._subscribers.discard(queue)


class AcpProcessClient:
    """Single-subprocess ACP JSON-RPC 2.0 stdio transport."""

    def __init__(
        self,
        agent: AcpAgentDefinition,
        *,
        cwd: Path,
        path_env: str | None = None,
        stderr_max_bytes: int = STDERR_RING_MAX_BYTES,
    ) -> None:
        self.agent = agent
        self.cwd = cwd.resolve()
        self._path_env = path_env
        self._proc: asyncio.subprocess.Process | None = None
        self._write_lock = asyncio.Lock()
        self._next_id = 0
        self._pending_rpc: dict[int, asyncio.Future[dict[str, Any]]] = {}
        self._stdout_task: asyncio.Task[None] | None = None
        self._stderr_task: asyncio.Task[None] | None = None
        self._bg_tasks: set[asyncio.Task[None]] = set()
        self.stderr_buffer = StderrRingBuffer(max_bytes=stderr_max_bytes)
        self.init_result: InitializeResult | None = None
        self._sessions: dict[str, ManagedAcpSession] = {}
        self._closed = False

    @property
    def pid(self) -> int | None:
        return self._proc.pid if self._proc is not None else None

    @property
    def is_running(self) -> bool:
        return self._proc is not None and self._proc.returncode is None

    def register_session(self, session: ManagedAcpSession) -> None:
        self._sessions[session.remote_session_id] = session

    async def start(self) -> None:
        """Spawn the ACP agent subprocess with an isolated process group."""
        if self._proc is not None:
            return
        resolved = resolve_executable(self.agent.command, path_env=self._path_env)
        if resolved is None:
            raise AcpEngineError(
                f"ACP agent executable not found: {self.agent.command}",
                details={"agent_id": self.agent.id, "command": self.agent.command},
            )
        self.cwd.mkdir(parents=True, exist_ok=True)
        env = dict(os.environ)
        if self._path_env is not None:
            env["PATH"] = self._path_env
        env.update(self.agent.env)

        self._proc = await asyncio.create_subprocess_exec(
            resolved,
            *self.agent.args,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=str(self.cwd),
            env=env,
            start_new_session=True,
            limit=STREAM_READER_LIMIT,
        )
        self._stdout_task = asyncio.create_task(
            self._stdout_loop(), name=f"acp-stdout-{self.agent.id}-{self._proc.pid}"
        )
        self._stderr_task = asyncio.create_task(
            self._stderr_loop(), name=f"acp-stderr-{self.agent.id}-{self._proc.pid}"
        )

    async def _send_raw(self, payload: Mapping[str, Any]) -> None:
        if (
            self._closed
            or self._proc is None
            or self._proc.stdin is None
            or self._proc.returncode is not None
        ):
            raise AcpEngineError(
                "ACP subprocess is not running",
                details={"agent_id": self.agent.id, "stderr": self.stderr_buffer.read_text()},
            )
        line = encode_jsonrpc_line(payload)
        try:
            async with self._write_lock:
                self._proc.stdin.write(line)
                await self._proc.stdin.drain()
        except (BrokenPipeError, ConnectionResetError, OSError) as exc:
            raise AcpEngineError(
                "ACP subprocess stdin closed unexpectedly",
                details={
                    "agent_id": self.agent.id,
                    "returncode": self._proc.returncode,
                    "stderr": self.stderr_buffer.read_text(),
                },
            ) from exc

    async def request(
        self,
        method: str,
        params: Mapping[str, Any],
        *,
        timeout: float | None = 60.0,
    ) -> dict[str, Any]:
        """Send a JSON-RPC 2.0 request and await its result."""
        self._next_id += 1
        rpc_id = self._next_id
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        self._pending_rpc[rpc_id] = future
        try:
            await self._send_raw(build_request(rpc_id, method, params))
            if timeout is not None:
                return await asyncio.wait_for(future, timeout=timeout)
            return await future
        except TimeoutError as exc:
            raise AcpEngineError(
                f"ACP RPC request timed out: {method}",
                details={
                    "agent_id": self.agent.id,
                    "method": method,
                    "stderr": self.stderr_buffer.read_text(),
                },
            ) from exc
        finally:
            self._pending_rpc.pop(rpc_id, None)

    async def notify(self, method: str, params: Mapping[str, Any]) -> None:
        """Send a JSON-RPC 2.0 notification."""
        await self._send_raw(build_notification(method, params))

    async def initialize(self, *, timeout: float = 30.0) -> InitializeResult:
        """Perform the ACP ``initialize`` handshake and cache capabilities."""
        if self._proc is None:
            await self.start()
        result = await self.request(
            "initialize",
            {
                "protocolVersion": ACP_PROTOCOL_VERSION,
                "clientCapabilities": {},
                "clientInfo": {
                    "name": "dtk-workflow-lab",
                    "version": __version__,
                },
            },
            timeout=timeout,
        )
        self.init_result = InitializeResult.from_raw(result)
        return self.init_result

    async def new_session(
        self,
        *,
        cwd: Path | None = None,
        mcp_servers: Sequence[HttpMcpServer | Mapping[str, Any]] = (),
        timeout: float = 30.0,
    ) -> str:
        """Create a new ACP session bound to ``cwd`` with optional MCP servers."""
        target_cwd = (cwd or self.cwd).resolve()
        target_cwd.mkdir(parents=True, exist_ok=True)
        wire_servers = [
            srv.to_wire_dict() if isinstance(srv, HttpMcpServer) else dict(srv)
            for srv in mcp_servers
        ]
        result = await self.request(
            "session/new",
            {
                "cwd": str(target_cwd),
                "mcpServers": wire_servers,
            },
            timeout=timeout,
        )
        session_id = result.get("sessionId")
        if not isinstance(session_id, str) or not session_id.strip():
            raise AcpEngineError(
                "ACP session/new response did not include sessionId",
                details={"agent_id": self.agent.id, "result": result},
            )
        return session_id

    async def load_session(
        self,
        *,
        session_id: str,
        cwd: Path | None = None,
        mcp_servers: Sequence[HttpMcpServer | Mapping[str, Any]] = (),
        timeout: float = 30.0,
    ) -> None:
        """Resume an existing ACP session via ``session/load``."""
        target_cwd = (cwd or self.cwd).resolve()
        wire_servers = [
            srv.to_wire_dict() if isinstance(srv, HttpMcpServer) else dict(srv)
            for srv in mcp_servers
        ]
        await self.request(
            "session/load",
            {
                "sessionId": session_id,
                "cwd": str(target_cwd),
                "mcpServers": wire_servers,
            },
            timeout=timeout,
        )

    async def _stderr_loop(self) -> None:
        assert self._proc is not None and self._proc.stderr is not None
        try:
            while True:
                chunk = await self._proc.stderr.read(4096)
                if not chunk:
                    break
                self.stderr_buffer.append(chunk)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            log.debug("acp.stderr_loop_error", agent_id=self.agent.id, error=str(exc))

    async def _stdout_loop(self) -> None:
        assert self._proc is not None and self._proc.stdout is not None
        cancelled = False
        try:
            while True:
                raw_line = await self._proc.stdout.readline()
                if not raw_line:
                    break
                try:
                    message = decode_jsonrpc_line(raw_line)
                except (ValueError, UnicodeDecodeError) as exc:
                    log.warning(
                        "acp.stdout_invalid_json",
                        agent_id=self.agent.id,
                        error=str(exc),
                    )
                    continue
                if message is None:
                    continue
                await self._dispatch_message(message)
        except asyncio.CancelledError:
            cancelled = True
            raise
        except Exception as exc:
            log.warning("acp.stdout_loop_error", agent_id=self.agent.id, error=str(exc))
        finally:
            if not cancelled and not self._closed:
                with contextlib.suppress(TimeoutError, OSError):
                    await asyncio.wait_for(self._proc.wait(), timeout=0.5)
                if self._stderr_task is not None and not self._stderr_task.done():
                    with contextlib.suppress(TimeoutError, asyncio.CancelledError):
                        await asyncio.wait_for(asyncio.shield(self._stderr_task), timeout=0.2)
            self._fail_pending_rpcs()

    def _fail_pending_rpcs(self) -> None:
        stderr_tail = self.stderr_buffer.read_text()
        returncode = self._proc.returncode if self._proc is not None else None
        for fut in list(self._pending_rpc.values()):
            if not fut.done():
                fut.set_exception(
                    AcpEngineError(
                        "ACP subprocess closed stdout unexpectedly",
                        details={
                            "agent_id": self.agent.id,
                            "returncode": returncode,
                            "stderr": stderr_tail,
                        },
                    )
                )
        for session in list(self._sessions.values()):
            for pending in list(session.pending_permissions.values()):
                if not pending.future.done():
                    pending.future.set_result(build_permission_outcome("cancel"))
            session.pending_permissions.clear()
            if not self._closed and not session.closed:
                session.publish(
                    "process_exited",
                    {"returncode": returncode, "stderr_tail": stderr_tail[-2048:]},
                )
                session.close_subscribers()

    async def _dispatch_message(self, message: dict[str, Any]) -> None:
        has_id = "id" in message and message["id"] is not None
        method = message.get("method")

        if has_id and method is None:
            rpc_id = message["id"]
            fut = self._pending_rpc.get(rpc_id)
            if fut is None or fut.done():
                return
            if "error" in message and message["error"] is not None:
                err = message["error"]
                err_msg = err.get("message", "ACP RPC error") if isinstance(err, dict) else str(err)
                fut.set_exception(
                    AcpEngineError(
                        str(err_msg),
                        details={
                            "agent_id": self.agent.id,
                            "rpc_error": err,
                            "stderr": self.stderr_buffer.read_text(),
                        },
                    )
                )
            else:
                res = message.get("result")
                fut.set_result(res if isinstance(res, dict) else {"value": res})
            return

        if not has_id and method == "session/update":
            params = message.get("params")
            if isinstance(params, Mapping):
                self._handle_session_update(params)
            return

        if has_id and method == "session/request_permission":
            params = message.get("params")
            if isinstance(params, Mapping):
                task = asyncio.create_task(
                    self._handle_permission_request(message["id"], dict(params))
                )
                self._bg_tasks.add(task)
                task.add_done_callback(self._bg_tasks.discard)
            return

        if has_id and isinstance(method, str):
            log.debug("acp.unsupported_client_request", agent_id=self.agent.id, method=method)
            task = asyncio.create_task(
                self._send_method_not_found(message["id"], method),
            )
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
            return

        log.debug("acp.unhandled_message", agent_id=self.agent.id, method=method, has_id=has_id)

    async def _send_method_not_found(self, rpc_id: int | str, method: str) -> None:
        with contextlib.suppress(Exception):
            await self._send_raw(
                build_error_response(rpc_id, -32601, f"Method not found: {method}")
            )

    def _handle_session_update(self, params: Mapping[str, Any]) -> None:
        session_id = params.get("sessionId")
        if not isinstance(session_id, str):
            return
        session = self._sessions.get(session_id)
        if session is None:
            return
        update = params.get("update")
        if isinstance(update, Mapping):
            event_type = str(update.get("sessionUpdate") or "session_update")
            session.publish(event_type, update)
        else:
            session.publish("session_update", params)

    async def _handle_permission_request(
        self,
        rpc_id: int | str,
        params: dict[str, Any],
    ) -> None:
        session_id = str(params.get("sessionId") or "")
        session = self._sessions.get(session_id)
        raw_options = params.get("options")
        options: list[dict[str, Any]] = (
            [dict(opt) for opt in raw_options if isinstance(opt, Mapping)]
            if isinstance(raw_options, list)
            else []
        )

        if session is None:
            outcome = build_permission_outcome("cancel")
            with contextlib.suppress(Exception):
                await self._send_raw(build_response(rpc_id, outcome))
            return

        if should_auto_approve_permission(
            params,
            cwd=session.cwd,
            policy=session.permission_policy,
        ):
            outcome = build_permission_outcome("allow", options=options)
            session.publish(
                "permission_resolved",
                {
                    "request_id": str(rpc_id),
                    "decision": "allow",
                    "auto": True,
                    "outcome": outcome["outcome"],
                },
            )
            with contextlib.suppress(Exception):
                await self._send_raw(build_response(rpc_id, outcome))
            return

        request_id = uuid.uuid4().hex
        loop = asyncio.get_running_loop()
        future: asyncio.Future[dict[str, Any]] = loop.create_future()
        pending = PendingPermission(
            request_id=request_id,
            rpc_id=rpc_id,
            session_id=session.session_id,
            params=params,
            options=options,
            future=future,
        )
        session.pending_permissions[request_id] = pending
        session.publish(
            "permission_requested",
            {
                "request_id": request_id,
                "tool_call": params.get("toolCall"),
                "options": options,
                "timeout_seconds": session.permission_policy.timeout_seconds,
            },
        )

        timed_out = False
        try:
            outcome = await asyncio.wait_for(
                future, timeout=session.permission_policy.timeout_seconds
            )
        except TimeoutError:
            timed_out = True
            outcome = build_permission_outcome("cancel")
        finally:
            session.pending_permissions.pop(request_id, None)

        if timed_out:
            session.publish(
                "permission_resolved",
                {
                    "request_id": request_id,
                    "decision": "cancel",
                    "auto": True,
                    "reason": "timeout",
                    "outcome": outcome["outcome"],
                },
            )
        with contextlib.suppress(Exception):
            await self._send_raw(build_response(rpc_id, outcome))

    async def close(self) -> None:
        """Terminate the subprocess and its process group without leaving orphans."""
        if self._closed:
            return
        self._closed = True

        for task in list(self._bg_tasks):
            task.cancel()
        if self._bg_tasks:
            await asyncio.gather(*self._bg_tasks, return_exceptions=True)

        proc = self._proc
        if proc is not None:
            if proc.stdin is not None and not proc.stdin.is_closing():
                with contextlib.suppress(Exception):
                    proc.stdin.close()
            if proc.returncode is None:
                self._signal_process_group(proc, signal.SIGTERM)
                try:
                    await asyncio.wait_for(proc.wait(), timeout=PROCESS_TERMINATE_GRACE_SECONDS)
                except TimeoutError:
                    self._signal_process_group(proc, signal.SIGKILL)
                    with contextlib.suppress(Exception):
                        await proc.wait()
            else:
                self._signal_process_group(proc, signal.SIGTERM)
            if self._process_group_alive(proc.pid):
                await asyncio.sleep(0.05)
                if self._process_group_alive(proc.pid):
                    self._signal_process_group(proc, signal.SIGKILL)
                    await asyncio.sleep(0.02)
            transport = getattr(proc, "_transport", None)
            if transport is not None:
                with contextlib.suppress(Exception):
                    transport.close()
                await asyncio.sleep(0)

        for io_task in (self._stdout_task, self._stderr_task):
            if io_task is not None and not io_task.done():
                io_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await io_task

        for session in list(self._sessions.values()):
            session.close_subscribers()

    @staticmethod
    def _process_group_alive(pgid: int) -> bool:
        try:
            os.killpg(pgid, 0)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            return True

    @staticmethod
    def _signal_process_group(proc: asyncio.subprocess.Process, sig: signal.Signals) -> None:
        try:
            os.killpg(proc.pid, sig)
        except ProcessLookupError:
            return
        except PermissionError:
            with contextlib.suppress(ProcessLookupError):
                proc.send_signal(sig)


class AcpSessionManager:
    """Registry for active ACP sessions, agent store, and idle process reaper."""

    def __init__(
        self,
        agent_store: AcpAgentStore,
        *,
        idle_timeout_seconds: float = 300.0,
        permission_timeout_seconds: float = 60.0,
        reaper_interval_seconds: float = 15.0,
    ) -> None:
        self.agent_store = agent_store
        self.idle_timeout_seconds = idle_timeout_seconds
        self.permission_timeout_seconds = permission_timeout_seconds
        self._reaper_interval = reaper_interval_seconds
        self._sessions: dict[str, ManagedAcpSession] = {}
        self._reaper_task: asyncio.Task[None] | None = None
        self._lock = asyncio.Lock()

    def start(self) -> None:
        """Start the background idle subprocess reaper."""
        if self._reaper_task is None or self._reaper_task.done():
            self._reaper_task = asyncio.create_task(self._reaper_loop(), name="acp-idle-reaper")

    async def shutdown(self) -> None:
        """Stop the reaper and cleanly terminate every active ACP subprocess."""
        if self._reaper_task is not None and not self._reaper_task.done():
            self._reaper_task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._reaper_task
        self._reaper_task = None

        async with self._lock:
            sessions = list(self._sessions.values())
            self._sessions.clear()

        for session in sessions:
            await session.client.close()

    async def _reaper_loop(self) -> None:
        try:
            while True:
                await asyncio.sleep(self._reaper_interval)
                await self.reap_idle_sessions()
        except asyncio.CancelledError:
            raise

    async def reap_idle_sessions(self) -> list[str]:
        """Close sessions that have been idle past ``idle_timeout_seconds``."""
        now = monotonic()
        expired: list[ManagedAcpSession] = []
        async with self._lock:
            for session_id, session in list(self._sessions.items()):
                if (
                    session.active_turns == 0
                    and not session.pending_permissions
                    and (now - session.last_activity_at) >= self.idle_timeout_seconds
                ):
                    expired.append(self._sessions.pop(session_id))
        for session in expired:
            log.info("acp.session.reaped_idle", session_id=session.session_id)
            await session.client.close()
        return [s.session_id for s in expired]

    async def create_session(
        self,
        *,
        agent_id: str,
        cwd: Path,
        mcp_servers: Sequence[HttpMcpServer | Mapping[str, Any]] = (),
        permission_policy: PermissionPolicy | None = None,
        path_env: str | None = None,
        initialize_timeout: float = 30.0,
    ) -> ManagedAcpSession:
        """Spawn an ACP agent, negotiate capabilities, and open a new session."""
        agent = await self.agent_store.get_agent(agent_id)
        client = AcpProcessClient(agent, cwd=cwd, path_env=path_env)
        try:
            init_result = await client.initialize(timeout=initialize_timeout)
            remote_session_id = await client.new_session(
                cwd=cwd,
                mcp_servers=mcp_servers,
                timeout=initialize_timeout,
            )
        except Exception:
            await client.close()
            raise

        policy = permission_policy or PermissionPolicy(
            timeout_seconds=self.permission_timeout_seconds
        )
        async with self._lock:
            session_id = remote_session_id
            while session_id in self._sessions:
                session_id = f"{remote_session_id}-{uuid.uuid4().hex[:8]}"
            session = ManagedAcpSession(
                session_id=session_id,
                remote_session_id=remote_session_id,
                agent_id=agent.id,
                cwd=cwd,
                client=client,
                capabilities=init_result.capabilities,
                permission_policy=policy,
            )
            client.register_session(session)
            self._sessions[session_id] = session
        return session

    def get_session(self, session_id: str) -> ManagedAcpSession:
        session = self._sessions.get(session_id)
        if session is None:
            raise NotFound("ACP session not found", details={"session_id": session_id})
        return session

    async def prompt(
        self,
        session_id: str,
        inputs: Sequence[PromptInput],
        *,
        timeout: float | None = 300.0,
    ) -> PromptResult:
        """Send a multimodal prompt turn and collect its streaming response."""
        session = self.get_session(session_id)
        prepared = prepare_prompt_blocks(
            inputs,
            capabilities=session.capabilities.prompt,
            cwd=session.cwd,
        )
        async with session._turn_lock:
            text_chunks: list[str] = []
            session.active_turns += 1
            session._turn_text_sink = text_chunks
            session.touch()
            try:
                raw = await session.client.request(
                    "session/prompt",
                    {
                        "sessionId": session.remote_session_id,
                        "prompt": prepared.blocks,
                    },
                    timeout=timeout,
                )
                stop_reason = str(raw.get("stopReason") or "end_turn")
                session.publish(
                    "turn_completed",
                    {
                        "stop_reason": stop_reason,
                        "delivery_mode": prepared.delivery_mode,
                        "fallback_reasons": list(prepared.fallback_reasons),
                    },
                )
                return PromptResult(
                    session_id=session_id,
                    stop_reason=stop_reason,
                    raw_result=raw,
                    delivery_mode=prepared.delivery_mode,
                    fallback_reasons=prepared.fallback_reasons,
                    text_chunks=text_chunks,
                )
            finally:
                session._turn_text_sink = None
                session.active_turns = max(0, session.active_turns - 1)
                session.touch()

    async def cancel_session(self, session_id: str) -> None:
        """Send ``session/cancel`` and cancel any awaiting permission requests."""
        session = self.get_session(session_id)
        session.touch()
        for pending in list(session.pending_permissions.values()):
            if not pending.future.done():
                pending.future.set_result(build_permission_outcome("cancel"))
        session.pending_permissions.clear()
        await session.client.notify("session/cancel", {"sessionId": session.remote_session_id})
        session.publish("session_cancelled", {"session_id": session_id})

    async def resolve_permission(
        self,
        session_id: str,
        request_id: str,
        *,
        decision: PermissionDecision,
        option_id: str | None = None,
    ) -> dict[str, Any]:
        """Manually resolve a pending ``session/request_permission``."""
        session = self.get_session(session_id)
        pending = session.pending_permissions.get(request_id)
        if pending is None or pending.future.done():
            raise NotFound(
                "pending ACP permission request not found",
                details={"session_id": session_id, "request_id": request_id},
            )
        if decision not in ("allow", "deny", "cancel"):
            raise InvalidParam(
                "decision must be allow, deny, or cancel",
                details={"field": "decision"},
            )
        if option_id is not None and pending.options:
            valid_option_ids = {
                str(opt["optionId"])
                for opt in pending.options
                if isinstance(opt.get("optionId"), str)
            }
            if option_id not in valid_option_ids:
                raise InvalidParam(
                    "option_id is not present in pending permission options",
                    details={"field": "option_id", "option_id": option_id},
                )
        outcome = build_permission_outcome(
            decision,
            options=pending.options,
            option_id=option_id,
        )
        pending.future.set_result(outcome)
        session.publish(
            "permission_resolved",
            {
                "request_id": request_id,
                "decision": decision,
                "auto": False,
                "outcome": outcome["outcome"],
            },
        )
        return outcome["outcome"]

    async def close_session(self, session_id: str) -> None:
        """Close and remove one active ACP session."""
        async with self._lock:
            session = self._sessions.pop(session_id, None)
        if session is not None:
            await session.client.close()


__all__ = [
    "EVENT_RING_MAX_ITEMS",
    "PROCESS_TERMINATE_GRACE_SECONDS",
    "STDERR_RING_MAX_BYTES",
    "STREAM_READER_LIMIT",
    "AcpEngineError",
    "AcpProcessClient",
    "AcpSessionManager",
    "ManagedAcpSession",
    "PendingPermission",
    "PromptResult",
    "StderrRingBuffer",
    "should_auto_approve_permission",
]
