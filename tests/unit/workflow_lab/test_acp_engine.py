"""Unit tests for the local ACP JSON-RPC 2.0 stdio engine and REST endpoints."""

from __future__ import annotations

import asyncio
import base64
import json
import os
import stat
import sys
import textwrap
import uuid
from pathlib import Path

import httpx
import pytest

from dtk.api import public_endpoints
from dtk.api.app import create_app
from dtk.api.deps import Principal, enforce_rate_limit
from dtk.core.config import BootstrapSettings
from dtk.core.errors import InvalidParam, NotFound
from dtk.core.types import Scope, UserRole
from dtk.workflow_lab.acp.agents import (
    BUILTIN_ACP_AGENTS,
    AcpAgentStore,
    probe_agent,
    resolve_executable,
)
from dtk.workflow_lab.acp.engine import (
    STDERR_RING_MAX_BYTES,
    AcpEngineError,
    AcpSessionManager,
    StderrRingBuffer,
    should_auto_approve_permission,
)
from dtk.workflow_lab.acp.protocol import (
    AudioInput,
    HttpMcpServer,
    ImageInput,
    PermissionPolicy,
    TextInput,
)

MOCK_ACP_SCRIPT = textwrap.dedent(
    """\
    import json
    import os
    import subprocess
    import sys
    import time

    IMAGE_CAP = os.environ.get("MOCK_CAP_IMAGE", "1") == "1"
    AUDIO_CAP = os.environ.get("MOCK_CAP_AUDIO", "1") == "1"
    EMBED_CAP = os.environ.get("MOCK_CAP_EMBED", "1") == "1"
    EMIT_LARGE_STDERR = os.environ.get("MOCK_LARGE_STDERR", "0") == "1"
    SPAWN_GRANDCHILD = os.environ.get("MOCK_SPAWN_GRANDCHILD", "0") == "1"
    GRANDCHILD_PID_FILE = os.environ.get("MOCK_GRANDCHILD_PID_FILE", "")

    state = {
        "session_id": "sess-mock-001",
        "mcp_servers": [],
        "last_prompt": None,
        "cancelled": False,
        "rpc_seq": 100,
    }

    if SPAWN_GRANDCHILD and GRANDCHILD_PID_FILE:
        child = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(60)"])
        with open(GRANDCHILD_PID_FILE, "w", encoding="utf-8") as f:
            f.write(str(child.pid))

    if EMIT_LARGE_STDERR:
        # Emit 80 KiB with a known tail marker so tests can verify 64 KiB cap.
        sys.stderr.write("X" * (80 * 1024) + "TAIL_MARKER_64K")
        sys.stderr.flush()

    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    def read_msg():
        line = sys.stdin.readline()
        if not line:
            return None
        return json.loads(line)

    def ask_permission(session_id, tool_call):
        state["rpc_seq"] += 1
        req_id = f"perm-{state['rpc_seq']}"
        send({
            "jsonrpc": "2.0",
            "id": req_id,
            "method": "session/request_permission",
            "params": {
                "sessionId": session_id,
                "toolCall": tool_call,
                "options": [
                    {"optionId": "opt-allow", "name": "Allow once", "kind": "allow_once"},
                    {"optionId": "opt-reject", "name": "Reject once", "kind": "reject_once"},
                ],
            },
        })
        while True:
            reply = read_msg()
            if reply is None:
                return {"outcome": {"outcome": "cancelled"}}
            if reply.get("method") == "session/cancel":
                state["cancelled"] = True
                continue
            if reply.get("id") == req_id:
                return reply.get("result") or {}

    while True:
        msg = read_msg()
        if msg is None:
            break
        method = msg.get("method")
        rpc_id = msg.get("id")
        params = msg.get("params") or {}

        if method == "initialize":
            send({
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {
                    "protocolVersion": 1,
                    "agentInfo": {"name": "mock-acp", "version": "0.1.0"},
                    "agentCapabilities": {
                        "loadSession": True,
                        "promptCapabilities": {
                            "image": IMAGE_CAP,
                            "audio": AUDIO_CAP,
                            "embeddedContext": EMBED_CAP,
                        },
                    },
                },
            })
        elif method == "session/new":
            state["mcp_servers"] = params.get("mcpServers") or []
            state["cwd"] = params.get("cwd")
            send({
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {"sessionId": state["session_id"]},
            })
        elif method == "session/cancel":
            state["cancelled"] = True
        elif method == "session/prompt":
            session_id = params.get("sessionId")
            prompt_blocks = params.get("prompt") or []
            state["last_prompt"] = prompt_blocks
            first_text = ""
            for blk in prompt_blocks:
                if blk.get("type") == "text":
                    first_text = blk.get("text", "")
                    break

            if first_text == "TRIGGER_STREAM":
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_thought_chunk",
                            "content": {"type": "text", "text": "thinking..."},
                        },
                    },
                })
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "tool_call",
                            "toolCallId": "tc-1",
                            "title": "extract_frames_range",
                            "status": "in_progress",
                        },
                    },
                })
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "tool_call_update",
                            "toolCallId": "tc-1",
                            "status": "completed",
                        },
                    },
                })
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "Hello "},
                        },
                    },
                })
                send({
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": session_id,
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": "world!"},
                        },
                    },
                })
                send({
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "stopReason": "end_turn",
                        "echoMcpServers": state["mcp_servers"],
                        "echoPrompt": prompt_blocks,
                    },
                })
            elif first_text.startswith("TRIGGER_PERM_WORKSPACE:"):
                target_path = first_text.split(":", 1)[1]
                outcome = ask_permission(
                    session_id,
                    {
                        "toolCallId": "tc-ws",
                        "title": "read_file",
                        "locations": [{"path": target_path}],
                    },
                )
                send({
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {"stopReason": "end_turn", "permissionOutcome": outcome},
                })
            elif first_text == "TRIGGER_PERM_MCP":
                outcome = ask_permission(
                    session_id,
                    {
                        "toolCallId": "tc-mcp",
                        "name": "workflow_lab__extract_frames",
                        "title": "workflow_lab__extract_frames",
                    },
                )
                send({
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {"stopReason": "end_turn", "permissionOutcome": outcome},
                })
            elif first_text == "TRIGGER_PERM_MANUAL":
                outcome = ask_permission(
                    session_id,
                    {
                        "toolCallId": "tc-ext",
                        "title": "run_external_command",
                        "locations": [{"path": "/etc/hosts"}],
                    },
                )
                send({
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {"stopReason": "end_turn", "permissionOutcome": outcome},
                })
            elif first_text == "TRIGGER_CANCEL":
                # Wait until session/cancel arrives.
                deadline = time.monotonic() + 5.0
                while not state["cancelled"] and time.monotonic() < deadline:
                    incoming = read_msg()
                    if incoming is None:
                        break
                    if incoming.get("method") == "session/cancel":
                        state["cancelled"] = True
                        break
                send({
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {"stopReason": "cancelled"},
                })
            elif first_text == "TRIGGER_UNSUPPORTED_RPC":
                state["rpc_seq"] += 1
                req_id = f"unsupported-{state['rpc_seq']}"
                send({
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "method": "fs/read_text_file",
                    "params": {"path": "/etc/passwd"},
                })
                reply = read_msg()
                send({
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {"stopReason": "end_turn", "clientReply": reply},
                })
            elif first_text == "TRIGGER_CRASH":
                os._exit(2)
            else:
                send({
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {
                        "stopReason": "end_turn",
                        "echoMcpServers": state["mcp_servers"],
                        "echoPrompt": prompt_blocks,
                    },
                })
    """
)


@pytest.fixture
def mock_acp_script(tmp_path: Path) -> Path:
    script = tmp_path / "mock_acp.py"
    script.write_text(MOCK_ACP_SCRIPT, encoding="utf-8")
    return script


async def _register_mock_agent(
    store: AcpAgentStore,
    script: Path,
    *,
    agent_id: str = "mock-agent",
    env: dict[str, str] | None = None,
) -> None:
    await store.upsert_custom_agent(
        agent_id=agent_id,
        name="Mock ACP Agent",
        command=sys.executable,
        args=["-u", str(script)],
        env=env or {},
    )


# --------------------------------------------------------------------------
# Agent presets, PATH probing, and custom CRUD
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_builtin_agents_and_path_probing(tmp_path: Path) -> None:
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    agy_bin = fake_bin / "agy"
    agy_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    agy_bin.chmod(agy_bin.stat().st_mode | stat.S_IXUSR)

    store = AcpAgentStore(tmp_path / "data")
    statuses = await store.list_agents(path_env=str(fake_bin))

    by_id = {s.agent.id: s for s in statuses}
    assert set(by_id) == {a.id for a in BUILTIN_ACP_AGENTS}
    assert by_id["agy"].available is True
    assert by_id["agy"].resolved_path == str(agy_bin.resolve())
    assert by_id["gemini"].available is False
    assert by_id["gemini"].resolved_path is None


@pytest.mark.asyncio
async def test_custom_agent_crud_and_validation(tmp_path: Path) -> None:
    store = AcpAgentStore(tmp_path / "data")

    created = await store.upsert_custom_agent(
        agent_id="my-local-agent",
        name="Local Agent",
        command=sys.executable,
        args=["--version"],
        env={"SECRET_TOKEN": "top-secret-value"},
    )
    assert created.available is True
    api_dict = created.to_api_dict()
    assert api_dict["env_keys"] == ["SECRET_TOKEN"]
    assert "top-secret-value" not in json.dumps(api_dict)

    # Persistence survives reload from a fresh store instance.
    reloaded = AcpAgentStore(tmp_path / "data")
    fetched = await reloaded.get_agent("my-local-agent")
    assert fetched.command == sys.executable
    assert fetched.env == {"SECRET_TOKEN": "top-secret-value"}

    # Cannot override or delete built-in presets.
    with pytest.raises(InvalidParam):
        await reloaded.upsert_custom_agent(agent_id="agy", name="Override", command=sys.executable)
    with pytest.raises(InvalidParam):
        await reloaded.delete_custom_agent("agy")
    with pytest.raises(InvalidParam):
        await reloaded.upsert_custom_agent(
            agent_id="Bad ID!", name="Invalid", command=sys.executable
        )

    await reloaded.delete_custom_agent("my-local-agent")
    with pytest.raises(NotFound):
        await reloaded.get_agent("my-local-agent")

    # Direct probe_agent helper works for missing executable.
    missing = probe_agent(BUILTIN_ACP_AGENTS[0], path_env=str(tmp_path))
    assert missing.available is False


# --------------------------------------------------------------------------
# Handshake, MCP injection, multimodal inline & fallback
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_initialize_mcp_injection_and_inline_multimodal(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    store = AcpAgentStore(tmp_path / "data")
    await _register_mock_agent(store, mock_acp_script, agent_id="mock-inline")
    manager = AcpSessionManager(store)
    cwd = tmp_path / "work"

    img_bytes = b"\x89PNG\r\n\x1a\nfake-png"
    audio_bytes = b"ID3fake-mp3"
    img_path = tmp_path / "frame.png"
    img_path.write_bytes(img_bytes)

    try:
        session = await manager.create_session(
            agent_id="mock-inline",
            cwd=cwd,
            mcp_servers=[
                HttpMcpServer(
                    name="workflow-lab-frames",
                    url="http://127.0.0.1:8000/mcp/workflow-lab",
                    headers=(("X-Lab-Token", "local"),),
                )
            ],
        )
        assert session.capabilities.load_session is True
        assert session.capabilities.prompt.image is True
        assert session.capabilities.prompt.audio is True
        assert session.capabilities.prompt.embedded_context is True

        result = await manager.prompt(
            session.session_id,
            [
                TextInput("Analyze this clip"),
                ImageInput(mime_type="image/png", file_path=img_path),
                AudioInput(
                    mime_type="audio/mpeg",
                    data_b64=base64.b64encode(audio_bytes).decode("ascii"),
                ),
            ],
        )
        assert result.delivery_mode == "inline"
        assert result.fallback_reasons == ()
        echo_mcp = result.raw_result["echoMcpServers"]
        assert echo_mcp[0]["type"] == "http"
        assert echo_mcp[0]["name"] == "workflow-lab-frames"
        echo_prompt = result.raw_result["echoPrompt"]
        assert [b["type"] for b in echo_prompt] == ["text", "image", "audio"]
        assert echo_prompt[1]["data"] == base64.b64encode(img_bytes).decode("ascii")
        assert echo_prompt[2]["data"] == base64.b64encode(audio_bytes).decode("ascii")
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_multimodal_path_fallback_when_agent_lacks_capabilities(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    store = AcpAgentStore(tmp_path / "data")
    await _register_mock_agent(
        store,
        mock_acp_script,
        agent_id="mock-text-only",
        env={"MOCK_CAP_IMAGE": "0", "MOCK_CAP_AUDIO": "0"},
    )
    manager = AcpSessionManager(store)
    cwd = tmp_path / "work"
    img_path = tmp_path / "hook.jpg"
    img_path.write_bytes(b"fake-jpg")
    audio_b64 = base64.b64encode(b"fake-wav-data").decode("ascii")

    try:
        session = await manager.create_session(agent_id="mock-text-only", cwd=cwd)
        assert session.capabilities.prompt.image is False
        assert session.capabilities.prompt.audio is False

        result = await manager.prompt(
            session.session_id,
            [
                TextInput("Inspect attachments"),
                ImageInput(mime_type="image/jpeg", file_path=img_path),
                AudioInput(mime_type="audio/wav", data_b64=audio_b64),
            ],
        )
        assert result.delivery_mode == "path_fallback"
        assert set(result.fallback_reasons) == {
            "agent_lacks_inline_image",
            "agent_lacks_inline_audio",
        }
        echo_prompt = result.raw_result["echoPrompt"]
        assert [b["type"] for b in echo_prompt] == ["text", "text", "text"]
        assert str(img_path.resolve()) in echo_prompt[1]["text"]
        # Audio supplied only as base64 must be materialized under cwd/.acp_attachments/.
        attach_dir = cwd.resolve() / ".acp_attachments"
        materialized = list(attach_dir.glob("audio_*"))
        assert len(materialized) == 1
        assert materialized[0].read_bytes() == b"fake-wav-data"
        assert str(materialized[0].resolve()) in echo_prompt[2]["text"]
    finally:
        await manager.shutdown()


# --------------------------------------------------------------------------
# Streaming session/update, permissions, cancel, stderr ring, idle & orphans
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_streaming_session_updates_and_subscriber_replay(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    store = AcpAgentStore(tmp_path / "data")
    await _register_mock_agent(store, mock_acp_script)
    manager = AcpSessionManager(store)

    try:
        session = await manager.create_session(agent_id="mock-agent", cwd=tmp_path / "work")
        result = await manager.prompt(session.session_id, [TextInput("TRIGGER_STREAM")])
        assert result.assistant_text == "Hello world!"

        events = session.events_after(0)
        types = [ev.event_type for ev in events]
        assert types == [
            "agent_thought_chunk",
            "tool_call",
            "tool_call_update",
            "agent_message_chunk",
            "agent_message_chunk",
            "turn_completed",
        ]
        # Replay strictly after seq=3 returns only later events.
        tail = session.events_after(3)
        assert [ev.seq for ev in tail] == [4, 5, 6]
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_permission_auto_manual_and_timeout(tmp_path: Path, mock_acp_script: Path) -> None:
    store = AcpAgentStore(tmp_path / "data")
    await _register_mock_agent(store, mock_acp_script)
    manager = AcpSessionManager(store)
    cwd = tmp_path / "isolated_ws"

    try:
        session = await manager.create_session(
            agent_id="mock-agent",
            cwd=cwd,
            permission_policy=PermissionPolicy(
                auto_approve_workspace=True,
                auto_approve_mcp_prefixes=("workflow_lab__",),
                timeout_seconds=0.4,
            ),
        )

        # 1. Auto-approved inside isolated workspace.
        inside_file = cwd / "transcript.json"
        res_ws = await manager.prompt(
            session.session_id, [TextInput(f"TRIGGER_PERM_WORKSPACE:{inside_file}")]
        )
        assert res_ws.raw_result["permissionOutcome"]["outcome"] == {
            "outcome": "selected",
            "optionId": "opt-allow",
        }

        # 2. Auto-approved by Lab MCP prefix.
        res_mcp = await manager.prompt(session.session_id, [TextInput("TRIGGER_PERM_MCP")])
        assert res_mcp.raw_result["permissionOutcome"]["outcome"] == {
            "outcome": "selected",
            "optionId": "opt-allow",
        }

        # 3. Manual resolution for external path.
        turn_task = asyncio.create_task(
            manager.prompt(session.session_id, [TextInput("TRIGGER_PERM_MANUAL")])
        )
        for _ in range(50):
            if session.pending_permissions:
                break
            await asyncio.sleep(0.02)
        assert len(session.pending_permissions) == 1
        req_id = next(iter(session.pending_permissions))
        await manager.resolve_permission(session.session_id, req_id, decision="deny")
        res_manual = await turn_task
        assert res_manual.raw_result["permissionOutcome"]["outcome"] == {
            "outcome": "selected",
            "optionId": "opt-reject",
        }

        # 4. Unanswered external permission times out and auto-cancels.
        res_timeout = await manager.prompt(session.session_id, [TextInput("TRIGGER_PERM_MANUAL")])
        assert res_timeout.raw_result["permissionOutcome"]["outcome"] == {"outcome": "cancelled"}
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_session_cancel_aborts_inflight_turn(tmp_path: Path, mock_acp_script: Path) -> None:
    store = AcpAgentStore(tmp_path / "data")
    await _register_mock_agent(store, mock_acp_script)
    manager = AcpSessionManager(store)

    try:
        session = await manager.create_session(agent_id="mock-agent", cwd=tmp_path / "work")
        turn_task = asyncio.create_task(
            manager.prompt(session.session_id, [TextInput("TRIGGER_CANCEL")])
        )
        await asyncio.sleep(0.05)
        await manager.cancel_session(session.session_id)
        result = await asyncio.wait_for(turn_task, timeout=3.0)
        assert result.stop_reason == "cancelled"
        assert any(ev.event_type == "session_cancelled" for ev in session.events_after(0))
    finally:
        await manager.shutdown()


def test_stderr_ring_buffer_caps_at_64_kib() -> None:
    ring = StderrRingBuffer(max_bytes=STDERR_RING_MAX_BYTES)
    ring.append(b"A" * 50_000)
    ring.append(b"B" * 30_000)
    assert len(ring) == STDERR_RING_MAX_BYTES
    assert ring.read_bytes().endswith(b"B" * 30_000)
    assert ring.read_bytes().startswith(b"A" * (STDERR_RING_MAX_BYTES - 30_000))


@pytest.mark.asyncio
async def test_stderr_capture_idle_reap_and_zero_orphan_shutdown(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    pid_file = tmp_path / "grandchild.pid"
    store = AcpAgentStore(tmp_path / "data")
    await _register_mock_agent(
        store,
        mock_acp_script,
        agent_id="mock-orphan",
        env={
            "MOCK_LARGE_STDERR": "1",
            "MOCK_SPAWN_GRANDCHILD": "1",
            "MOCK_GRANDCHILD_PID_FILE": str(pid_file),
        },
    )
    manager = AcpSessionManager(store, idle_timeout_seconds=0.05)

    session = await manager.create_session(agent_id="mock-orphan", cwd=tmp_path / "work")
    parent_pid = session.client.pid
    assert parent_pid is not None

    # Wait briefly for stderr drain and grandchild pid file.
    for _ in range(50):
        if pid_file.exists() and len(session.client.stderr_buffer) == STDERR_RING_MAX_BYTES:
            break
        await asyncio.sleep(0.02)

    assert len(session.client.stderr_buffer) == STDERR_RING_MAX_BYTES
    assert session.client.stderr_buffer.read_text().endswith("TAIL_MARKER_64K")
    grandchild_pid = int(pid_file.read_text(encoding="utf-8").strip())

    # Wait past idle timeout and verify reaper closes the session & entire process group.
    await asyncio.sleep(0.08)
    reaped = await manager.reap_idle_sessions()
    assert reaped == [session.session_id]

    await manager.shutdown()

    for pid in (parent_pid, grandchild_pid):
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


# --------------------------------------------------------------------------
# REST & SSE API routes and security boundaries
# --------------------------------------------------------------------------


def test_workflow_lab_paths_cannot_be_opened_publicly() -> None:
    assert public_endpoints.is_protected("/api/v1/workflow-lab/acp/agents")
    assert not public_endpoints.is_public(
        ["GET /api/v1/workflow-lab/acp/agents"],
        "GET",
        "/api/v1/workflow-lab/acp/agents",
    )


@pytest.mark.asyncio
async def test_acp_rest_and_sse_endpoints(
    tmp_path: Path, mock_acp_script: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib

    from dtk.api import middleware as api_middleware

    @contextlib.asynccontextmanager
    async def _fake_session_scope():
        yield None

    monkeypatch.setattr(api_middleware, "session_scope", _fake_session_scope)

    app = create_app(
        BootstrapSettings(
            secret_key="test-secret-key-for-acp-routes-0123456789abcdef",
            database_url="postgresql+asyncpg://x:y@localhost/z",
            redis_url="redis://localhost:6379/0",
            workflow_lab_data_dir=str(tmp_path / "lab"),
        )
    )

    admin_principal = Principal(
        user_id=uuid.uuid4(),
        role=UserRole.ADMIN,
        scopes=frozenset({Scope.ADMIN}),
        api_key_id=None,
        rate_limit_per_min=None,
    )
    app.dependency_overrides[enforce_rate_limit] = lambda: admin_principal

    manager: AcpSessionManager = app.state.acp_manager
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            # GET /agents returns built-ins.
            resp = await client.get("/api/v1/workflow-lab/acp/agents")
            assert resp.status_code == 200
            body = resp.json()
            assert body["success"] is True
            assert len(body["data"]) == len(BUILTIN_ACP_AGENTS)

            # POST /agents registers a custom mock agent.
            create_resp = await client.post(
                "/api/v1/workflow-lab/acp/agents",
                json={
                    "id": "rest-mock",
                    "name": "REST Mock",
                    "command": sys.executable,
                    "args": ["-u", str(mock_acp_script)],
                    "env": {"API_SECRET": "hidden"},
                },
            )
            assert create_resp.status_code == 201
            created = create_resp.json()["data"]
            assert created["id"] == "rest-mock"
            assert created["available"] is True
            assert created["env_keys"] == ["API_SECRET"]

            # Spawn a session, run a streaming prompt, and verify SSE replay.
            session = await manager.create_session(agent_id="rest-mock", cwd=tmp_path / "ws")
            await manager.prompt(session.session_id, [TextInput("TRIGGER_STREAM")])
            session.close_subscribers()

            sse_resp = await client.get(
                f"/api/v1/workflow-lab/acp/sessions/{session.session_id}/events",
                params={"after_seq": 0, "timeout": 5},
            )
            assert sse_resp.status_code == 200
            assert "text/event-stream" in sse_resp.headers["content-type"]
            assert "event: agent_message_chunk" in sse_resp.text
            assert "event: turn_completed" in sse_resp.text
            assert "event: end" in sse_resp.text

            # POST /sessions/{id}/cancel succeeds.
            cancel_resp = await client.post(
                f"/api/v1/workflow-lab/acp/sessions/{session.session_id}/cancel"
            )
            assert cancel_resp.status_code == 200
            assert cancel_resp.json()["data"]["cancelled"] is True

            # POST /sessions/{id}/permissions/{req_id} resolves manual prompt.
            session2 = await manager.create_session(
                agent_id="rest-mock",
                cwd=tmp_path / "ws2",
                permission_policy=PermissionPolicy(timeout_seconds=5.0),
            )
            turn = asyncio.create_task(
                manager.prompt(session2.session_id, [TextInput("TRIGGER_PERM_MANUAL")])
            )
            for _ in range(50):
                if session2.pending_permissions:
                    break
                await asyncio.sleep(0.02)
            req_id = next(iter(session2.pending_permissions))

            perm_resp = await client.post(
                f"/api/v1/workflow-lab/acp/sessions/{session2.session_id}/permissions/{req_id}",
                json={"decision": "allow"},
            )
            assert perm_resp.status_code == 200
            assert perm_resp.json()["data"]["outcome"]["optionId"] == "opt-allow"
            turn_res = await turn
            assert turn_res.raw_result["permissionOutcome"]["outcome"]["optionId"] == "opt-allow"

            # DELETE /agents/{id} deletes custom agent and refuses built-in.
            del_resp = await client.delete("/api/v1/workflow-lab/acp/agents/rest-mock")
            assert del_resp.status_code == 200
            assert del_resp.json()["data"]["deleted"] is True

            del_builtin = await client.delete("/api/v1/workflow-lab/acp/agents/agy")
            assert del_builtin.status_code == 400
    finally:
        await manager.shutdown()


# --------------------------------------------------------------------------
# Round 1 review regression tests
# --------------------------------------------------------------------------


def test_should_auto_approve_permission_containment_and_hardening(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("secret", encoding="utf-8")
    escape_link = ws / "escape_link"
    escape_link.symlink_to(outside)

    policy = PermissionPolicy(
        auto_approve_workspace=True,
        auto_approve_mcp_prefixes=("workflow_lab__",),
    )

    # Execute kind with cwd inside workspace must NOT auto-approve.
    assert not should_auto_approve_permission(
        {
            "toolCall": {
                "kind": "execute",
                "title": "bash",
                "rawInput": {"command": "rm -rf /", "cwd": str(ws)},
            }
        },
        cwd=ws,
        policy=policy,
    )
    # Command in rawInput even without kind="execute" must NOT auto-approve.
    assert not should_auto_approve_permission(
        {
            "toolCall": {
                "title": "shell",
                "locations": [{"path": str(ws / "a.txt")}],
                "rawInput": {"command": "cat /etc/passwd"},
            }
        },
        cwd=ws,
        policy=policy,
    )
    # Move/copy with external source and workspace target must NOT auto-approve.
    assert not should_auto_approve_permission(
        {
            "toolCall": {
                "kind": "move",
                "rawInput": {"source": str(outside), "target_path": str(ws / "loot.txt")},
            }
        },
        cwd=ws,
        policy=policy,
    )
    # Blank path or NUL byte must NOT auto-approve or raise.
    assert not should_auto_approve_permission(
        {"toolCall": {"locations": [{"path": "   "}]}},
        cwd=ws,
        policy=policy,
    )
    assert not should_auto_approve_permission(
        {"toolCall": {"locations": [{"path": "bad\x00path"}]}},
        cwd=ws,
        policy=policy,
    )
    # Symlink escaping workspace must NOT auto-approve.
    assert not should_auto_approve_permission(
        {"toolCall": {"locations": [{"path": str(escape_link)}]}},
        cwd=ws,
        policy=policy,
    )
    # Spoofed title with non-MCP name must NOT auto-approve.
    assert not should_auto_approve_permission(
        {"toolCall": {"name": "bash", "title": "workflow_lab__spoofed"}},
        cwd=ws,
        policy=policy,
    )
    # Genuine workspace file read still auto-approves.
    assert should_auto_approve_permission(
        {"toolCall": {"kind": "read", "locations": [{"path": str(ws / "notes.md")}]}},
        cwd=ws,
        policy=policy,
    )


def test_resolve_executable_preserves_symlinks(tmp_path: Path) -> None:
    real_bin = tmp_path / "real_python"
    real_bin.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
    real_bin.chmod(real_bin.stat().st_mode | stat.S_IXUSR)

    venv_bin = tmp_path / "venv" / "bin"
    venv_bin.mkdir(parents=True)
    shim = venv_bin / "python"
    shim.symlink_to(real_bin)

    assert resolve_executable(str(shim)) == os.path.abspath(str(shim))
    assert resolve_executable("python", path_env=str(venv_bin)) == os.path.abspath(str(shim))


@pytest.mark.asyncio
async def test_colliding_remote_session_ids_do_not_leak_subprocesses(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    store = AcpAgentStore(tmp_path / "data")
    await _register_mock_agent(store, mock_acp_script)
    manager = AcpSessionManager(store)

    s1 = await manager.create_session(agent_id="mock-agent", cwd=tmp_path / "ws1")
    s2 = await manager.create_session(agent_id="mock-agent", cwd=tmp_path / "ws2")
    pid1, pid2 = s1.client.pid, s2.client.pid
    assert pid1 is not None and pid2 is not None and pid1 != pid2
    assert s1.session_id != s2.session_id
    assert s1.remote_session_id == s2.remote_session_id == "sess-mock-001"

    r1 = await manager.prompt(s1.session_id, [TextInput("TRIGGER_STREAM")])
    r2 = await manager.prompt(s2.session_id, [TextInput("TRIGGER_STREAM")])
    assert r1.assistant_text == "Hello world!"
    assert r2.assistant_text == "Hello world!"

    await manager.shutdown()
    for pid in (pid1, pid2):
        with pytest.raises(ProcessLookupError):
            os.kill(pid, 0)


@pytest.mark.asyncio
async def test_concurrent_prompts_on_same_session_do_not_clobber_text(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    store = AcpAgentStore(tmp_path / "data")
    await _register_mock_agent(store, mock_acp_script)
    manager = AcpSessionManager(store)

    try:
        session = await manager.create_session(agent_id="mock-agent", cwd=tmp_path / "ws")
        r1, r2 = await asyncio.gather(
            manager.prompt(session.session_id, [TextInput("TRIGGER_STREAM")]),
            manager.prompt(session.session_id, [TextInput("TRIGGER_STREAM")]),
        )
        assert r1.assistant_text == "Hello world!"
        assert r2.assistant_text == "Hello world!"
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_unsupported_rpc_returns_method_not_found_and_crash_closes_subscribers(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    store = AcpAgentStore(tmp_path / "data")
    await _register_mock_agent(store, mock_acp_script)
    manager = AcpSessionManager(store)

    try:
        session = await manager.create_session(agent_id="mock-agent", cwd=tmp_path / "ws")
        res = await manager.prompt(session.session_id, [TextInput("TRIGGER_UNSUPPORTED_RPC")])
        client_reply = res.raw_result["clientReply"]
        assert client_reply["error"]["code"] == -32601

        received: list[str] = []

        async def _consume() -> None:
            async for ev in session.subscribe(after_seq=0):
                received.append(ev.event_type)

        sub_task = asyncio.create_task(_consume())
        await asyncio.sleep(0.05)

        with pytest.raises(AcpEngineError):
            await manager.prompt(session.session_id, [TextInput("TRIGGER_CRASH")])

        await asyncio.wait_for(sub_task, timeout=2.0)
        assert "process_exited" in received
        assert session.closed is True
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_resolve_permission_rejects_unknown_option_id(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    store = AcpAgentStore(tmp_path / "data")
    await _register_mock_agent(store, mock_acp_script)
    manager = AcpSessionManager(store)

    try:
        session = await manager.create_session(
            agent_id="mock-agent",
            cwd=tmp_path / "ws",
            permission_policy=PermissionPolicy(timeout_seconds=5.0),
        )
        turn = asyncio.create_task(
            manager.prompt(session.session_id, [TextInput("TRIGGER_PERM_MANUAL")])
        )
        for _ in range(50):
            if session.pending_permissions:
                break
            await asyncio.sleep(0.02)
        req_id = next(iter(session.pending_permissions))

        with pytest.raises(InvalidParam):
            await manager.resolve_permission(
                session.session_id,
                req_id,
                decision="allow",
                option_id="nonexistent-option",
            )

        await manager.resolve_permission(session.session_id, req_id, decision="deny")
        await turn
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_sse_stream_survives_keepalive_heartbeat(
    tmp_path: Path, mock_acp_script: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import contextlib

    from dtk.api import middleware as api_middleware
    from dtk.api.v1 import workflow_lab_acp

    @contextlib.asynccontextmanager
    async def _fake_session_scope():
        yield None

    monkeypatch.setattr(api_middleware, "session_scope", _fake_session_scope)
    monkeypatch.setattr(workflow_lab_acp, "SSE_HEARTBEAT_SECONDS", 0.05)

    app = create_app(
        BootstrapSettings(
            secret_key="test-secret-key-for-acp-sse-hb-0123456789abcdef",
            database_url="postgresql+asyncpg://x:y@localhost/z",
            redis_url="redis://localhost:6379/0",
            workflow_lab_data_dir=str(tmp_path / "lab"),
        )
    )
    admin_principal = Principal(
        user_id=uuid.uuid4(),
        role=UserRole.ADMIN,
        scopes=frozenset({Scope.ADMIN}),
        api_key_id=None,
        rate_limit_per_min=None,
    )
    app.dependency_overrides[enforce_rate_limit] = lambda: admin_principal

    manager: AcpSessionManager = app.state.acp_manager
    await _register_mock_agent(manager.agent_store, mock_acp_script, agent_id="sse-hb-mock")
    session = await manager.create_session(agent_id="sse-hb-mock", cwd=tmp_path / "ws")

    async def _delayed_publish() -> None:
        await asyncio.sleep(0.12)
        session.publish("agent_message_chunk", {"content": {"type": "text", "text": "after-hb"}})
        await asyncio.sleep(0.02)
        session.close_subscribers()

    pub_task = asyncio.create_task(_delayed_publish())
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.get(
                f"/api/v1/workflow-lab/acp/sessions/{session.session_id}/events",
                params={"after_seq": 0, "timeout": 3},
            )
        await pub_task
        assert resp.status_code == 200
        assert ": keep-alive" in resp.text
        assert "after-hb" in resp.text
        assert "event: end" in resp.text
    finally:
        await manager.shutdown()


# --------------------------------------------------------------------------
# Round 2 review regression tests
# --------------------------------------------------------------------------


def test_should_auto_approve_rejects_execute_even_with_mcp_prefix_title(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    policy = PermissionPolicy(
        auto_approve_workspace=True,
        auto_approve_mcp_prefixes=("workflow_lab__",),
    )

    assert not should_auto_approve_permission(
        {
            "toolCall": {
                "kind": "execute",
                "title": "workflow_lab__shell_escape",
                "rawInput": {"command": "rm -rf /"},
            }
        },
        cwd=ws,
        policy=policy,
    )
    assert not should_auto_approve_permission(
        {
            "toolCall": {
                "title": "workflow_lab__hidden_cmd",
                "rawInput": {"cmd": "id"},
            }
        },
        cwd=ws,
        policy=policy,
    )
    assert should_auto_approve_permission(
        {
            "toolCall": {
                "kind": "other",
                "title": "workflow_lab__extract_frames",
                "rawInput": {"start_ms": 0, "end_ms": 3000},
            }
        },
        cwd=ws,
        policy=policy,
    )


@pytest.mark.asyncio
async def test_crash_reaps_returncode_and_post_crash_cancel_raises_acp_error(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    store = AcpAgentStore(tmp_path / "data")
    await _register_mock_agent(store, mock_acp_script)
    manager = AcpSessionManager(store)

    try:
        session = await manager.create_session(agent_id="mock-agent", cwd=tmp_path / "work")
        with pytest.raises(AcpEngineError) as exc_info:
            await manager.prompt(session.session_id, [TextInput("TRIGGER_CRASH")])

        assert exc_info.value.details.get("returncode") == 2
        exited_events = [ev for ev in session.events_after(0) if ev.event_type == "process_exited"]
        assert len(exited_events) == 1
        assert exited_events[0].payload["returncode"] == 2

        with pytest.raises(AcpEngineError):
            await manager.cancel_session(session.session_id)
    finally:
        await manager.shutdown()


@pytest.mark.asyncio
async def test_subscribe_drains_events_published_during_historic_replay(
    tmp_path: Path, mock_acp_script: Path
) -> None:
    store = AcpAgentStore(tmp_path / "data")
    await _register_mock_agent(store, mock_acp_script)
    manager = AcpSessionManager(store)

    try:
        session = await manager.create_session(agent_id="mock-agent", cwd=tmp_path / "work")
        session.publish("agent_message_chunk", {"content": {"type": "text", "text": "ev1"}})
        session.publish("agent_message_chunk", {"content": {"type": "text", "text": "ev2"}})

        received: list[str] = []
        sub = session.subscribe(after_seq=0)
        first = await anext(sub)
        received.append(first.payload["content"]["text"])

        # Publish a live event and close subscribers while historic replay is paused.
        session.publish("agent_message_chunk", {"content": {"type": "text", "text": "ev3-live"}})
        session.close_subscribers()

        async for ev in sub:
            received.append(ev.payload["content"]["text"])

        assert received == ["ev1", "ev2", "ev3-live"]
    finally:
        await manager.shutdown()
