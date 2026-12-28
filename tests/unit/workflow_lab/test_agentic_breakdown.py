"""Unit tests for Stage 2 Agentic dynamic frame breakdown, loopback MCP, and REST API."""

from __future__ import annotations

import contextlib
import json
import shutil
import subprocess
import sys
import textwrap
import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from dtk.api.app import create_app
from dtk.api.deps import Principal
from dtk.core.config import BootstrapSettings
from dtk.core.errors import InvalidParam, NotFound
from dtk.core.types import Scope, UserRole
from dtk.db.models import WorkflowLabItem
from dtk.workflow_lab.acp.agents import AcpAgentStore
from dtk.workflow_lab.acp.engine import AcpSessionManager
from dtk.workflow_lab.breakdown import (
    BreakdownPipelineService,
    ShotBreakdownResult,
)
from dtk.workflow_lab.frames import (
    FRAMES_SUBDIR,
    OVERVIEW_GRID_FILENAME,
    FrameBudget,
    detect_scene_cuts,
    extract_frame_at,
    extract_frames_range,
    generate_overview_grid,
    resolve_frame_file,
)
from dtk.workflow_lab.lab_mcp import (
    LAB_MCP_PATH,
    LabMcpRegistry,
    build_lab_mcp_asgi_app,
)
from dtk.workflow_lab.media import (
    prepare_item_workspace,
    probe_video,
    workspace_relative_dir,
)
from dtk.workflow_lab.transcript import TranscriptResult, TranscriptSegment

MOCK_BREAKDOWN_ACP_SCRIPT = textwrap.dedent(
    """\
    import json
    import os
    import pathlib
    import sys
    import urllib.request

    MODE = os.environ.get("MOCK_BREAKDOWN_MODE", "mcp_full")
    TOKEN_DUMP_PATH = os.environ.get("MOCK_TOKEN_DUMP_PATH", "")


    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()


    def read_msg():
        line = sys.stdin.readline()
        if not line:
            return None
        return json.loads(line)


    def mcp_rpc(url, headers, rpc_id, method, params):
        body = json.dumps({
            "jsonrpc": "2.0",
            "id": rpc_id,
            "method": method,
            "params": params,
        }).encode("utf-8")
        req = urllib.request.Request(
            url,
            data=body,
            method="POST",
            headers={"Content-Type": "application/json", **headers},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return json.loads(resp.read().decode("utf-8"))


    mcp_url = ""
    mcp_headers = {}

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
                    "agentInfo": {"name": "mock-breakdown-acp", "version": "1.0.0"},
                    "agentCapabilities": {
                        "loadSession": False,
                        "promptCapabilities": {
                            "image": True,
                            "audio": False,
                            "embeddedContext": False,
                        },
                    },
                },
            })
        elif method == "session/new":
            servers = params.get("mcpServers") or []
            if servers:
                srv = servers[0]
                mcp_url = srv.get("url", "")
                mcp_headers = {
                    h["name"]: h["value"]
                    for h in (srv.get("headers") or [])
                    if isinstance(h, dict) and "name" in h and "value" in h
                }
                if TOKEN_DUMP_PATH:
                    pathlib.Path(TOKEN_DUMP_PATH).write_text(
                        json.dumps({"url": mcp_url, "headers": mcp_headers}),
                        encoding="utf-8",
                    )
            send({
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {"sessionId": "mock-stage2-session"},
            })
        elif method == "session/prompt":
            session_id = params.get("sessionId", "mock-stage2-session")
            if mcp_url:
                mcp_rpc(mcp_url, mcp_headers, 1, "initialize", {})
                mcp_rpc(mcp_url, mcp_headers, 2, "tools/list", {})
                mcp_rpc(
                    mcp_url,
                    mcp_headers,
                    3,
                    "tools/call",
                    {"name": "get_video_context", "arguments": {}},
                )
                zoom_resp = mcp_rpc(
                    mcp_url,
                    mcp_headers,
                    4,
                    "tools/call",
                    {
                        "name": "extract_frames_range",
                        "arguments": {
                            "start_sec": 0.0,
                            "end_sec": 2.0,
                            "fps": 2.0,
                            "max_frames": 4,
                            "reason": "Inspect first 2s golden hook and cut",
                        },
                    },
                )
                snap_resp = mcp_rpc(
                    mcp_url,
                    mcp_headers,
                    5,
                    "tools/call",
                    {
                        "name": "extract_frame_at",
                        "arguments": {
                            "timestamp_sec": 2.5,
                            "reason": "Inspect mid-video color transition",
                        },
                    },
                )
                zoom_meta = json.loads(zoom_resp["result"]["content"][0]["text"])
                snap_meta = json.loads(snap_resp["result"]["content"][0]["text"])
                first_zoom_file = zoom_meta["frames"][0]["filename"]
                snap_file = snap_meta["frame"]["filename"]
            else:
                first_zoom_file = "overview_grid.jpg"
                snap_file = "overview_grid.jpg"

            if MODE == "fail_after_zoom":
                send({
                    "jsonrpc": "2.0",
                    "id": rpc_id,
                    "result": {"stopReason": "end_turn"},
                })
                continue

            breakdown = {
                "hook_analysis": {
                    "duration_ms": 2000,
                    "visual_hook": "High-contrast red-to-green hard cut on beat 1",
                    "audio_or_speech_hook": "Opening punchline at 00:00.200",
                    "retention_mechanism": "Immediate visual polarity shift inside 1 second",
                },
                "narrative_structure": "4-beat color montage escalating from hook to payoff",
                "pacing_rhythm": {
                    "average_shot_duration_ms": 1000,
                    "cuts_per_minute": 60.0,
                    "rhythm_pattern": "Strict 1.0s hard-cut cadence",
                    "climax_timestamps_ms": [3000],
                },
                "visual_style_recipe": "Flat bold primary color blocks with crisp edges",
                "audio_editing_recipe": "Voiceover anchored to downbeat cuts",
                "parameterizable_variables": [
                    {
                        "name": "hero_color_palette",
                        "category": "style",
                        "observed_value": "red -> green -> blue -> yellow",
                        "reusable_slot_description": "Swap palette to match campaign brand colors",
                        "is_fixed_skeleton": False,
                    }
                ],
                "shots": [
                    {
                        "shot_index": 2,
                        "start_ms": 2000,
                        "end_ms": 4000,
                        "keyframe_files": [snap_file],
                        "shot_scale": "wide shot",
                        "camera_movement": "static",
                        "lighting_and_composition": "High-key saturated blue to yellow",
                        "subject_action": "Color transition payoff",
                        "transcript_text": "Watch the final switch.",
                        "caption_and_sfx": "Whoosh SFX on 3.0s cut",
                        "transition": "hard cut",
                        "production_method": "motion_graphics",
                    },
                    {
                        "shot_index": 1,
                        "start_ms": 0,
                        "end_ms": 2000,
                        "keyframe_files": [first_zoom_file],
                        "shot_scale": "close-up",
                        "camera_movement": "static",
                        "lighting_and_composition": "High-contrast red to green frame",
                        "subject_action": "Opening hook reveal",
                        "transcript_text": "Stop scrolling right now.",
                        "caption_and_sfx": "Bold title pop-in",
                        "transition": "hard cut",
                        "production_method": "live_action",
                    },
                ],
            }

            if mcp_url:
                save_resp = mcp_rpc(
                    mcp_url,
                    mcp_headers,
                    6,
                    "tools/call",
                    {"name": "save_shot_breakdown", "arguments": {"breakdown": breakdown}},
                )
                assert save_resp["result"]["isError"] is False

            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": "Stage 2 breakdown saved via MCP."},
                    },
                },
            })
            send({
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {"stopReason": "end_turn"},
            })
        elif method == "session/cancel":
            pass
    """
)


def _ffmpeg_available() -> bool:
    return shutil.which("ffmpeg") is not None and shutil.which("ffprobe") is not None


def _make_multicut_video(path: Path) -> None:
    """Create a 4-second synthetic MP4 with 4 distinct solid-color 1s scenes."""
    path.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "color=c=red:s=320x240:d=1:r=24",
        "-f",
        "lavfi",
        "-i",
        "color=c=green:s=320x240:d=1:r=24",
        "-f",
        "lavfi",
        "-i",
        "color=c=blue:s=320x240:d=1:r=24",
        "-f",
        "lavfi",
        "-i",
        "color=c=yellow:s=320x240:d=1:r=24",
        "-filter_complex",
        "[0:v][1:v][2:v][3:v]concat=n=4:v=1:a=0[v]",
        "-map",
        "[v]",
        "-c:v",
        "libx264",
        "-pix_fmt",
        "yuv420p",
        str(path),
    ]
    subprocess.run(cmd, check=True, capture_output=True)


def _sample_transcript() -> TranscriptResult:
    return TranscriptResult(
        has_speech=True,
        language="en",
        full_text="Stop scrolling right now. Watch the final switch.",
        hook_opening_line="Stop scrolling right now.",
        bgm_and_sfx_notes="Upbeat electronic pulse with whoosh on 3s.",
        segments=[
            TranscriptSegment(
                start_ms=0,
                end_ms=2000,
                speaker="narrator",
                text="Stop scrolling right now.",
                on_screen_caption="STOP SCROLLING",
                audio_cue="beat drop",
            ),
            TranscriptSegment(
                start_ms=2000,
                end_ms=4000,
                speaker="narrator",
                text="Watch the final switch.",
                on_screen_caption="FINAL SWITCH",
                audio_cue="whoosh",
            ),
        ],
    )


def _sample_valid_breakdown() -> dict[str, Any]:
    return {
        "hook_analysis": {
            "duration_ms": 2000,
            "visual_hook": "Red to green cut",
            "audio_or_speech_hook": "Stop scrolling",
            "retention_mechanism": "Fast visual contrast",
        },
        "narrative_structure": "Two-part reveal",
        "pacing_rhythm": {
            "average_shot_duration_ms": 2000,
            "cuts_per_minute": 30.0,
            "rhythm_pattern": "Steady beat cuts",
            "climax_timestamps_ms": [3000],
        },
        "visual_style_recipe": "Primary color blocks",
        "audio_editing_recipe": "Clean voiceover with SFX",
        "parameterizable_variables": [],
        "shots": [
            {
                "shot_index": 1,
                "start_ms": 0,
                "end_ms": 2000,
                "keyframe_files": ["init_01_00m00s000.jpg"],
                "shot_scale": "close-up",
                "camera_movement": "static",
                "lighting_and_composition": "Flat red lighting",
                "subject_action": "Hook opener",
                "transcript_text": "Stop scrolling",
                "caption_and_sfx": "Pop-in",
                "transition": "hard cut",
                "production_method": "live_action",
            }
        ],
    }


class _FakeDb:
    """Minimal in-memory AsyncSession stand-in for WorkflowLabItem tests."""

    def __init__(self, items: dict[uuid.UUID, WorkflowLabItem]) -> None:
        self._items = items

    async def get(self, model: type[Any], ident: Any) -> Any:
        if model is WorkflowLabItem:
            return self._items.get(ident)
        return None

    async def commit(self) -> None:
        return None

    async def refresh(self, obj: Any) -> None:
        return None

    async def delete(self, obj: Any) -> None:
        if isinstance(obj, WorkflowLabItem):
            self._items.pop(obj.id, None)


def _make_session_factory(items: dict[uuid.UUID, WorkflowLabItem]) -> Any:
    @contextlib.asynccontextmanager
    async def _factory() -> AsyncIterator[Any]:
        yield _FakeDb(items)

    return _factory


def _operator_principal() -> Principal:
    return Principal(
        user_id=uuid.uuid4(),
        role=UserRole.OPERATOR,
        scopes=frozenset({Scope.ADMIN}),
        api_key_id=None,
        rate_limit_per_min=None,
    )


async def _install_mock_agent(
    tmp_path: Path,
    store: AcpAgentStore,
    *,
    agent_id: str = "mock-breakdown",
    mode: str = "mcp_full",
    token_dump_path: Path | None = None,
) -> Path:
    script_path = tmp_path / f"{agent_id}.py"
    script_path.write_text(MOCK_BREAKDOWN_ACP_SCRIPT, encoding="utf-8")
    env = {"MOCK_BREAKDOWN_MODE": mode}
    if token_dump_path is not None:
        env["MOCK_TOKEN_DUMP_PATH"] = str(token_dump_path)
    await store.upsert_custom_agent(
        agent_id=agent_id,
        name="Mock Breakdown ACP",
        command=sys.executable,
        args=["-u", str(script_path)],
        env=env,
    )
    return script_path


@pytest.mark.skipif(not _ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
async def test_frames_scene_cuts_overview_and_bounded_extraction(tmp_path: Path) -> None:
    video_path = tmp_path / "multicut.mp4"
    _make_multicut_video(video_path)
    workspace_dir = tmp_path / "ws"
    video_link = prepare_item_workspace(workspace_dir, video_path, {"item_id": "test"})
    probe = await probe_video(video_link)
    assert probe.duration_ms is not None and probe.duration_ms >= 3500

    # 1. Scene detection & overview grid generation.
    cuts = await detect_scene_cuts(video_link, duration_sec=probe.duration_ms / 1000.0)
    assert len(cuts) >= 2

    overview = await generate_overview_grid(video_link, workspace_dir, probe=probe)
    grid_path = resolve_frame_file(workspace_dir, OVERVIEW_GRID_FILENAME)
    assert grid_path.is_file()
    assert grid_path.read_bytes()[:2] == b"\xff\xd8"
    assert overview.overview_grid_bytes == grid_path.stat().st_size
    assert len(overview.initial_keyframes) >= 3
    first_init = resolve_frame_file(workspace_dir, overview.initial_keyframes[0].filename)
    assert first_init.is_file()

    # 2. Bounded range and single-frame extraction + budget enforcement.
    duration_sec = probe.duration_ms / 1000.0
    budget = FrameBudget(max_total_frames=5, max_frames_per_call=4)

    zoom_frames = await extract_frames_range(
        video_link,
        workspace_dir,
        start_sec=0.0,
        end_sec=2.0,
        fps=2.0,
        max_frames=4,
        duration_sec=duration_sec,
        budget=budget,
        call_index=1,
    )
    assert 1 <= len(zoom_frames) <= 4
    assert budget.used_frames == len(zoom_frames)
    for frame in zoom_frames:
        resolved = resolve_frame_file(workspace_dir, frame.filename)
        assert resolved.read_bytes()[:2] == b"\xff\xd8"

    snap = await extract_frame_at(
        video_link,
        workspace_dir,
        timestamp_sec=2.5,
        duration_sec=duration_sec,
        budget=budget,
        call_index=2,
    )
    assert snap.source == "single_frame"
    assert resolve_frame_file(workspace_dir, snap.filename).is_file()
    assert budget.remaining == 0

    # Exhausted budget rejects further extraction.
    with pytest.raises(InvalidParam, match="budget exhausted"):
        await extract_frame_at(
            video_link,
            workspace_dir,
            timestamp_sec=3.0,
            duration_sec=duration_sec,
            budget=budget,
            call_index=3,
        )

    # Out-of-bounds and invalid fps / max_frames checks.
    fresh_budget = FrameBudget(max_total_frames=20, max_frames_per_call=4)
    with pytest.raises(InvalidParam):
        await extract_frames_range(
            video_link,
            workspace_dir,
            start_sec=-0.5,
            end_sec=1.0,
            fps=2.0,
            max_frames=2,
            duration_sec=duration_sec,
            budget=fresh_budget,
        )
    with pytest.raises(InvalidParam):
        await extract_frames_range(
            video_link,
            workspace_dir,
            start_sec=2.0,
            end_sec=1.5,
            fps=2.0,
            max_frames=2,
            duration_sec=duration_sec,
            budget=fresh_budget,
        )
    with pytest.raises(InvalidParam):
        await extract_frames_range(
            video_link,
            workspace_dir,
            start_sec=0.0,
            end_sec=99.0,
            fps=2.0,
            max_frames=2,
            duration_sec=duration_sec,
            budget=fresh_budget,
        )
    with pytest.raises(InvalidParam):
        await extract_frames_range(
            video_link,
            workspace_dir,
            start_sec=0.0,
            end_sec=1.0,
            fps=12.0,
            max_frames=2,
            duration_sec=duration_sec,
            budget=fresh_budget,
        )
    with pytest.raises(InvalidParam):
        await extract_frames_range(
            video_link,
            workspace_dir,
            start_sec=0.0,
            end_sec=1.0,
            fps=2.0,
            max_frames=10,
            duration_sec=duration_sec,
            budget=fresh_budget,
        )
    with pytest.raises(InvalidParam, match="finite"):
        await extract_frames_range(
            video_link,
            workspace_dir,
            start_sec=float("nan"),
            end_sec=1.0,
            fps=2.0,
            max_frames=2,
            duration_sec=duration_sec,
            budget=fresh_budget,
        )
    with pytest.raises(InvalidParam, match="finite"):
        await extract_frames_range(
            video_link,
            workspace_dir,
            start_sec=0.0,
            end_sec=float("inf"),
            fps=2.0,
            max_frames=2,
            duration_sec=None,
            budget=fresh_budget,
        )
    with pytest.raises(InvalidParam, match="finite"):
        await extract_frame_at(
            video_link,
            workspace_dir,
            timestamp_sec=float("nan"),
            duration_sec=duration_sec,
            budget=fresh_budget,
        )


def test_frames_resolve_path_traversal_and_symlink_escape(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    frames_dir = workspace / FRAMES_SUBDIR
    frames_dir.mkdir(parents=True)
    outside = tmp_path / "secret.jpg"
    outside.write_bytes(b"\xff\xd8\xff\xd9")

    with pytest.raises(InvalidParam):
        resolve_frame_file(workspace, "../secret.jpg")
    with pytest.raises(InvalidParam):
        resolve_frame_file(workspace, "sub/frame.jpg")
    with pytest.raises(InvalidParam):
        resolve_frame_file(workspace, "post_meta.json")
    with pytest.raises(NotFound):
        resolve_frame_file(workspace, "nonexistent.jpg")

    escaped_link = frames_dir / "escape.jpg"
    escaped_link.symlink_to(outside)
    with pytest.raises(InvalidParam):
        resolve_frame_file(workspace, "escape.jpg")


@pytest.mark.skipif(not _ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
async def test_mcp_auth_and_tool_calls_over_asgi(tmp_path: Path) -> None:
    video_path = tmp_path / "multicut.mp4"
    _make_multicut_video(video_path)
    workspace_dir = tmp_path / "ws"
    video_link = prepare_item_workspace(workspace_dir, video_path, {"item_id": "mcp-test"})
    probe = await probe_video(video_link)
    overview = await generate_overview_grid(video_link, workspace_dir, probe=probe)

    registry = LabMcpRegistry()
    scope = registry.register_scope(
        item_id=uuid.uuid4(),
        workspace_dir=workspace_dir,
        video_path=video_link,
        probe=probe,
        post_metadata={"title": "Color Demo"},
        transcript=_sample_transcript(),
        overview=overview,
        budget=FrameBudget(max_total_frames=10, max_frames_per_call=4),
        validate_breakdown=ShotBreakdownResult.model_validate,
    )
    app = build_lab_mcp_asgi_app(registry)

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://127.0.0.1"
    ) as client:
        # Missing or invalid token -> 401.
        r_unauth = await client.post(
            LAB_MCP_PATH, json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
        )
        assert r_unauth.status_code == 401

        r_wrong = await client.post(
            LAB_MCP_PATH,
            headers={"Authorization": "Bearer wrong-token"},
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
        )
        assert r_wrong.status_code == 401

        headers = {"Authorization": f"Bearer {scope.token}"}

        r_list = await client.post(
            LAB_MCP_PATH,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/list"},
        )
        assert r_list.status_code == 200
        tools = r_list.json()["result"]["tools"]
        tool_names = [t["name"] for t in tools]
        assert set(tool_names) == {
            "get_video_context",
            "extract_frames_range",
            "extract_frame_at",
            "save_shot_breakdown",
        }
        range_tool = next(t for t in tools if t["name"] == "extract_frames_range")
        assert range_tool["inputSchema"]["properties"]["max_frames"]["maximum"] == 4
        assert range_tool["inputSchema"]["properties"]["max_frames"]["default"] == 4

        r_ctx = await client.post(
            LAB_MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "get_video_context", "arguments": {}},
            },
        )
        assert r_ctx.status_code == 200
        ctx_data = json.loads(r_ctx.json()["result"]["content"][0]["text"])
        assert ctx_data["post_metadata"]["title"] == "Color Demo"
        assert ctx_data["transcript"]["has_speech"] is True

        r_zoom = await client.post(
            LAB_MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 4,
                "method": "tools/call",
                "params": {
                    "name": "extract_frames_range",
                    "arguments": {
                        "start_sec": 0.0,
                        "end_sec": 1.5,
                        "fps": 2.0,
                        "reason": "hook check",
                    },
                },
            },
        )
        zoom_content = r_zoom.json()["result"]["content"]
        assert r_zoom.json()["result"]["isError"] is False
        assert zoom_content[0]["type"] == "text"
        assert any(block["type"] == "image" for block in zoom_content[1:])
        assert len(scope.zoom_history) == 1
        assert scope.zoom_history[0].reason == "hook check"

        # Non-finite float strings are rejected cleanly as MCP tool errors.
        r_nan = await client.post(
            LAB_MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 40,
                "method": "tools/call",
                "params": {
                    "name": "extract_frame_at",
                    "arguments": {"timestamp_sec": "nan", "reason": "bad"},
                },
            },
        )
        assert r_nan.status_code == 200
        assert r_nan.json()["result"]["isError"] is True

        # Invalid breakdown returns MCP isError=True with validation details.
        r_bad = await client.post(
            LAB_MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 5,
                "method": "tools/call",
                "params": {
                    "name": "save_shot_breakdown",
                    "arguments": {"breakdown": {"shots": []}},
                },
            },
        )
        assert r_bad.json()["result"]["isError"] is True

        # Valid breakdown saves cleanly.
        r_save = await client.post(
            LAB_MCP_PATH,
            headers=headers,
            json={
                "jsonrpc": "2.0",
                "id": 6,
                "method": "tools/call",
                "params": {
                    "name": "save_shot_breakdown",
                    "arguments": {"breakdown": _sample_valid_breakdown()},
                },
            },
        )
        assert r_save.json()["result"]["isError"] is False
        assert scope.submitted_breakdown is not None

        # Revoked token immediately fails with 401.
        registry.unregister_scope(scope.token)
        r_revoked = await client.post(
            LAB_MCP_PATH,
            headers=headers,
            json={"jsonrpc": "2.0", "id": 7, "method": "ping"},
        )
        assert r_revoked.status_code == 401


@pytest.mark.skipif(not _ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
async def test_pipeline_e2e_agentic_breakdown_and_token_revocation(tmp_path: Path) -> None:
    media_root = tmp_path / "media"
    video_rel = "douyin/author1/post1/video.mp4"
    _make_multicut_video(media_root / video_rel)

    data_dir = tmp_path / "lab_data"
    store = AcpAgentStore(data_dir)
    token_dump = tmp_path / "token_dump.json"
    await _install_mock_agent(
        tmp_path, store, agent_id="mock-breakdown", token_dump_path=token_dump
    )

    acp_manager = AcpSessionManager(store)
    item_id = uuid.uuid4()
    item = WorkflowLabItem(
        id=item_id,
        platform="douyin",
        content_id="post1",
        title="Color Montage",
        author="tester",
        media_path=video_rel,
        workspace_dir=workspace_relative_dir(item_id),
        transcript_status="done",
        transcript_json=_sample_transcript().model_dump(mode="json"),
        breakdown_status="idle",
        skill_status="idle",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    items = {item_id: item}
    service = BreakdownPipelineService(
        acp_manager,
        data_dir=data_dir,
        media_dir=str(media_root),
        breakdown_timeout_seconds=30.0,
        session_factory=_make_session_factory(items),
    )
    try:
        db = _FakeDb(items)
        await service.start_breakdown(db, item, agent_id="mock-breakdown")  # type: ignore[arg-type]
        await service.wait_for_item(item_id, timeout=30.0)

        assert item.breakdown_status == "done"
        assert item.breakdown_json is not None
        assert item.breakdown_json["overview_grid_file"] == OVERVIEW_GRID_FILENAME
        assert len(item.breakdown_json["zoom_history"]) == 2
        assert item.breakdown_json["zoom_history"][0]["tool"] == "extract_frames_range"
        assert item.breakdown_json["zoom_history"][1]["tool"] == "extract_frame_at"
        assert item.breakdown_json["frames_used"] >= 2

        result = item.breakdown_json["result"]
        assert result is not None
        assert len(result["shots"]) == 2
        # Shots are normalized in chronological order.
        assert result["shots"][0]["start_ms"] == 0
        assert result["shots"][1]["start_ms"] == 2000

        # Verify the one-time Bearer token captured by the mock agent is now revoked.
        dumped = json.loads(token_dump.read_text(encoding="utf-8"))
        async with httpx.AsyncClient() as client:
            revoked_resp = await client.post(
                dumped["url"],
                headers=dumped["headers"],
                json={"jsonrpc": "2.0", "id": 99, "method": "ping"},
            )
            assert revoked_resp.status_code == 401
    finally:
        await service.shutdown()
        await acp_manager.shutdown()


@pytest.mark.skipif(not _ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
async def test_pipeline_requires_stage1_and_preserves_zoom_on_failure(tmp_path: Path) -> None:
    media_root = tmp_path / "media"
    video_rel = "douyin/author1/post2/video.mp4"
    _make_multicut_video(media_root / video_rel)

    data_dir = tmp_path / "lab_data"
    store = AcpAgentStore(data_dir)
    await _install_mock_agent(
        tmp_path,
        store,
        agent_id="mock-fail",
        mode="fail_after_zoom",
    )

    acp_manager = AcpSessionManager(store)
    item_id = uuid.uuid4()
    item = WorkflowLabItem(
        id=item_id,
        platform="douyin",
        content_id="post2",
        title="Fail Case",
        media_path=video_rel,
        workspace_dir=workspace_relative_dir(item_id),
        transcript_status="idle",
        transcript_json=None,
        breakdown_status="idle",
        skill_status="idle",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    items = {item_id: item}
    service = BreakdownPipelineService(
        acp_manager,
        data_dir=data_dir,
        media_dir=str(media_root),
        breakdown_timeout_seconds=30.0,
        session_factory=_make_session_factory(items),
    )
    try:
        db = _FakeDb(items)
        with pytest.raises(InvalidParam, match="Stage 1 transcript must be completed"):
            await service.start_breakdown(db, item, agent_id="mock-fail")  # type: ignore[arg-type]

        # Now provide Stage 1 transcript and trigger failure after zoom calls.
        item.transcript_status = "done"
        item.transcript_json = _sample_transcript().model_dump(mode="json")
        await service.start_breakdown(db, item, agent_id="mock-fail")  # type: ignore[arg-type]
        await service.wait_for_item(item_id, timeout=30.0)

        assert item.breakdown_status == "failed"
        assert item.breakdown_json is not None
        assert item.breakdown_json["overview_grid_file"] == OVERVIEW_GRID_FILENAME
        assert len(item.breakdown_json["zoom_history"]) == 2
        assert item.breakdown_json["error"]

        # Retrying a failed run clears the stale error while status is pending.
        restarted = await service.start_breakdown(db, item, agent_id="mock-fail")  # type: ignore[arg-type]
        assert restarted.breakdown_status == "pending"
        assert restarted.breakdown_json is not None
        assert restarted.breakdown_json["error"] is None
        await service.wait_for_item(item_id, timeout=30.0)
        assert item.breakdown_status == "failed"
        assert item.breakdown_json["error"]
    finally:
        await service.shutdown()
        await acp_manager.shutdown()


@pytest.mark.skipif(not _ffmpeg_available(), reason="ffmpeg/ffprobe not installed")
async def test_api_analyze_frames_and_frame_serving(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import dtk.api.middleware as api_middleware

    media_root = tmp_path / "media"
    video_rel = "douyin/author1/post3/video.mp4"
    _make_multicut_video(media_root / video_rel)
    data_dir = tmp_path / "lab_data"

    app = create_app(
        BootstrapSettings(
            secret_key="test-secret-key-for-stage2-breakdown-api-0123456",
            database_url="postgresql+asyncpg://x:y@localhost/z",
            redis_url="redis://localhost:6379/0",
            workflow_lab_data_dir=str(data_dir),
            workflow_lab_media_dir=str(media_root),
        )
    )
    await _install_mock_agent(
        tmp_path, app.state.acp_manager.agent_store, agent_id="mock-api-stage2"
    )

    item_id = uuid.uuid4()
    item = WorkflowLabItem(
        id=item_id,
        platform="douyin",
        content_id="post3",
        title="API Demo",
        media_path=video_rel,
        workspace_dir=workspace_relative_dir(item_id),
        transcript_status="done",
        transcript_json=_sample_transcript().model_dump(mode="json"),
        breakdown_status="idle",
        skill_status="idle",
        created_at=datetime.now(UTC),
        updated_at=datetime.now(UTC),
    )
    items = {item_id: item}
    fake_factory = _make_session_factory(items)
    monkeypatch.setattr(api_middleware, "session_scope", fake_factory)
    app.state.workflow_lab_breakdown._session_factory = fake_factory

    try:
        # 1. Unauthenticated requests must be rejected.
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as anon_client:
            r_post = await anon_client.post(
                f"/api/v1/workflow-lab/items/{item_id}/analyze-frames",
                json={"agent_id": "mock-api-stage2"},
            )
            assert r_post.status_code == 401
            r_img = await anon_client.get(
                f"/api/v1/workflow-lab/items/{item_id}/frames/{OVERVIEW_GRID_FILENAME}"
            )
            assert r_img.status_code == 401

        # 2. Authenticated operator runs Stage 2 and fetches frames.
        from dtk.api.routes.support import manage_pool

        app.dependency_overrides[manage_pool] = _operator_principal

        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://testserver"
        ) as client:
            r_start = await client.post(
                f"/api/v1/workflow-lab/items/{item_id}/analyze-frames",
                json={"agent_id": "mock-api-stage2"},
            )
            assert r_start.status_code == 202
            assert r_start.json()["data"]["breakdown_status"] == "pending"

            await app.state.workflow_lab_breakdown.wait_for_item(item_id, timeout=30.0)

            r_get = await client.get(f"/api/v1/workflow-lab/items/{item_id}")
            assert r_get.status_code == 200
            data = r_get.json()["data"]
            assert data["breakdown_status"] == "done"
            assert data["breakdown_error"] is None
            assert len(data["breakdown"]["zoom_history"]) == 2

            # Fetch overview_grid.jpg
            r_grid = await client.get(
                f"/api/v1/workflow-lab/items/{item_id}/frames/{OVERVIEW_GRID_FILENAME}"
            )
            assert r_grid.status_code == 200
            assert r_grid.headers["content-type"].startswith("image/jpeg")
            assert r_grid.content[:2] == b"\xff\xd8"

            # Fetch dynamically extracted zoom frame.
            zoom_file = data["breakdown"]["zoom_history"][0]["frames"][0]["filename"]
            r_zoom = await client.get(f"/api/v1/workflow-lab/items/{item_id}/frames/{zoom_file}")
            assert r_zoom.status_code == 200
            assert r_zoom.content[:2] == b"\xff\xd8"

            # Invalid filename / missing frame errors.
            r_bad = await client.get(f"/api/v1/workflow-lab/items/{item_id}/frames/post_meta.json")
            assert r_bad.status_code == 400
            r_missing = await client.get(
                f"/api/v1/workflow-lab/items/{item_id}/frames/missing_frame.jpg"
            )
            assert r_missing.status_code == 404

            # Stage 1 transcribe & manual transcript edits are blocked while Stage 2 is running.
            item.breakdown_status = "running"
            r_stage1_blocked = await client.post(
                f"/api/v1/workflow-lab/items/{item_id}/transcribe",
                json={"agent_id": "mock-api-stage2", "force": True},
            )
            assert r_stage1_blocked.status_code == 400
            r_edit_blocked = await client.put(
                f"/api/v1/workflow-lab/items/{item_id}/transcript",
                json=_sample_transcript().model_dump(mode="json"),
            )
            assert r_edit_blocked.status_code == 400
    finally:
        await app.state.workflow_lab_breakdown.shutdown()
        await app.state.workflow_lab_transcripts.shutdown()
        await app.state.acp_manager.shutdown()
