"""Unit tests for Stage 1 Workflow Lab media probing, ACP transcript pipeline, and REST API."""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import shutil
import stat
import subprocess
import sys
import textwrap
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from dtk.api.app import create_app
from dtk.api.deps import Principal, enforce_rate_limit
from dtk.core.config import BootstrapSettings
from dtk.core.errors import InvalidParam
from dtk.core.types import Platform, Scope, UserRole
from dtk.db.models import ArchivedContent, MediaDownload, WorkflowLabItem
from dtk.services import download_requests
from dtk.workflow_lab.acp.agents import AcpAgentStore
from dtk.workflow_lab.acp.engine import AcpSessionManager
from dtk.workflow_lab.media import (
    AUDIO_FILENAME,
    POST_META_FILENAME,
    TRANSCRIPT_FILENAME,
    VIDEO_FILENAME,
    MediaProbeResult,
    extract_mono_audio,
    prepare_item_workspace,
    probe_video,
    resolve_media_file,
    resolve_workspace_dir,
    workspace_relative_dir,
)
from dtk.workflow_lab.transcript import (
    TranscriptPipelineService,
    TranscriptResult,
    TranscriptSegment,
    extract_transcript_from_outputs,
)

MOCK_TRANSCRIPT_ACP_SCRIPT = textwrap.dedent(
    """\
    import json
    import os
    import pathlib
    import sys

    AUDIO_CAP = os.environ.get("MOCK_CAP_AUDIO", "1") == "1"
    MODE = os.environ.get("MOCK_MODE", "file")

    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()

    def read_msg():
        line = sys.stdin.readline()
        if not line:
            return None
        return json.loads(line)

    cwd = pathlib.Path(os.getcwd())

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
                    "agentInfo": {"name": "mock-transcript-acp", "version": "1.0.0"},
                    "agentCapabilities": {
                        "loadSession": False,
                        "promptCapabilities": {
                            "image": True,
                            "audio": AUDIO_CAP,
                            "embeddedContext": True,
                        },
                    },
                },
            })
        elif method == "session/new":
            cwd = pathlib.Path(params.get("cwd") or os.getcwd())
            send({
                "jsonrpc": "2.0",
                "id": rpc_id,
                "result": {"sessionId": "sess-transcript-001"},
            })
        elif method == "session/prompt":
            session_id = params.get("sessionId")
            prompt_blocks = params.get("prompt") or []
            (cwd / "received_prompt.json").write_text(
                json.dumps(prompt_blocks, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            if MODE == "crash":
                sys.stderr.write("simulated crash during transcription\\n")
                sys.stderr.flush()
                sys.exit(2)
            if MODE == "slow":
                import time
                time.sleep(10)

            if MODE == "silent":
                payload = {
                    "has_speech": False,
                    "language": "und",
                    "full_text": "",
                    "hook_opening_line": "",
                    "bgm_and_sfx_notes": "Silent visual test clip with no audio stream.",
                    "segments": [
                        {
                            "start_ms": 0,
                            "end_ms": 1000,
                            "speaker": "",
                            "text": "",
                            "on_screen_caption": "Color bars intro",
                            "audio_cue": "silence",
                        }
                    ],
                }
            elif MODE == "invalid_schema":
                payload = {
                    "has_speech": True,
                    "language": "en",
                    "full_text": "bad timestamps",
                    "hook_opening_line": "bad",
                    "bgm_and_sfx_notes": "",
                    "segments": [
                        {
                            "start_ms": 1500,
                            "end_ms": 500,
                            "speaker": "host",
                            "text": "invalid range",
                            "on_screen_caption": "",
                            "audio_cue": "",
                        }
                    ],
                }
            else:
                payload = {
                    "has_speech": True,
                    "language": "en",
                    "full_text": "Stop scrolling and watch this three second hook.",
                    "hook_opening_line": "Stop scrolling and watch this three second hook.",
                    "bgm_and_sfx_notes": "Upbeat synth beat with 440Hz tone cue.",
                    "segments": [
                        {
                            "start_ms": 0,
                            "end_ms": 1000,
                            "speaker": "host",
                            "text": "Stop scrolling and watch this three second hook.",
                            "on_screen_caption": "3-Second Hook",
                            "audio_cue": "beat drop",
                        }
                    ],
                }

            if MODE == "file":
                (cwd / "transcript.json").write_text(
                    json.dumps(payload, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
                reply_text = "Wrote structured transcript to transcript.json."
            else:
                reply_text = "Here is the transcript:\\n```json\\n" + json.dumps(payload) + "\\n```"

            send({
                "jsonrpc": "2.0",
                "method": "session/update",
                "params": {
                    "sessionId": session_id,
                    "update": {
                        "sessionUpdate": "agent_message_chunk",
                        "content": {"type": "text", "text": reply_text},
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


def _install_media_tool_shims(bin_dir: Path) -> None:
    """Create executable Python shims for ffprobe and ffmpeg when absent from PATH."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    shebang = f"#!{sys.executable}\n"

    ffprobe_shim = bin_dir / "ffprobe"
    ffprobe_shim.write_text(
        shebang
        + textwrap.dedent(
            """\
            import json
            import pathlib
            import sys

            target = pathlib.Path(sys.argv[-1])
            raw = target.read_bytes()
            is_silent = b"SHIM_SILENT" in raw
            streams = [
                {
                    "codec_type": "video",
                    "codec_name": "h264",
                    "width": 160,
                    "height": 120,
                    "avg_frame_rate": "15/1",
                    "r_frame_rate": "15/1",
                    "duration": "1.000000",
                }
            ]
            if not is_silent:
                streams.append(
                    {
                        "codec_type": "audio",
                        "codec_name": "aac",
                        "sample_rate": "44100",
                        "channels": 1,
                    }
                )
            payload = {
                "format": {"duration": "1.000000", "size": str(len(raw))},
                "streams": streams,
            }
            sys.stdout.write(json.dumps(payload))
            sys.stdout.flush()
            """
        ),
        encoding="utf-8",
    )
    ffprobe_shim.chmod(ffprobe_shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)

    ffmpeg_shim = bin_dir / "ffmpeg"
    ffmpeg_shim.write_text(
        shebang
        + textwrap.dedent(
            """\
            import pathlib
            import sys

            out_path = pathlib.Path(sys.argv[-1])
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(b"ID3\\x03\\x00\\x00\\x00\\x00\\x00\\x00" + b"\\xff\\xfb\\x90\\x00" * 16)
            """
        ),
        encoding="utf-8",
    )
    ffmpeg_shim.chmod(ffmpeg_shim.stat().st_mode | stat.S_IXUSR | stat.S_IXGRP | stat.S_IXOTH)


def _generate_synthetic_video(target: Path, *, with_audio: bool, use_real_ffmpeg: bool) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    if not use_real_ffmpeg:
        marker = b"SHIM_WITH_AUDIO" if with_audio else b"SHIM_SILENT"
        target.write_bytes(b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + marker)
        return
    cmd = [
        "ffmpeg",
        "-y",
        "-v",
        "error",
        "-f",
        "lavfi",
        "-i",
        "testsrc=duration=1:size=160x120:rate=15",
    ]
    if with_audio:
        cmd.extend(["-f", "lavfi", "-i", "sine=frequency=440:duration=1"])
        cmd.extend(["-c:v", "libx264", "-pix_fmt", "yuv420p", "-c:a", "aac", "-shortest"])
    else:
        cmd.extend(["-an", "-c:v", "libx264", "-pix_fmt", "yuv420p"])
    cmd.append(str(target))
    subprocess.run(cmd, check=True)


@pytest.fixture(scope="module")
def synthetic_videos(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, Path]]:
    root = tmp_path_factory.mktemp("workflow_lab_media")
    has_real_tools = bool(shutil.which("ffmpeg") and shutil.which("ffprobe"))
    original_path = os.environ.get("PATH", "")

    if not has_real_tools:
        shim_bin = tmp_path_factory.mktemp("workflow_lab_shims")
        _install_media_tool_shims(shim_bin)
        os.environ["PATH"] = f"{shim_bin}{os.pathsep}{original_path}"

    try:
        with_audio = root / "douyin" / "author1" / "1001" / "video.mp4"
        silent = root / "douyin" / "author1" / "1002" / "video.mp4"
        _generate_synthetic_video(with_audio, with_audio=True, use_real_ffmpeg=has_real_tools)
        _generate_synthetic_video(silent, with_audio=False, use_real_ffmpeg=has_real_tools)
        yield {
            "root": root,
            "with_audio": with_audio,
            "silent": silent,
        }
    finally:
        if not has_real_tools:
            os.environ["PATH"] = original_path


@pytest.fixture
def mock_acp_script(tmp_path: Path) -> Path:
    script = tmp_path / "mock_transcript_acp.py"
    script.write_text(MOCK_TRANSCRIPT_ACP_SCRIPT, encoding="utf-8")
    return script


class _ScalarResult:
    def __init__(self, rows: list[Any]) -> None:
        self._rows = rows

    def all(self) -> list[Any]:
        return list(self._rows)


class _ExecResult:
    def __init__(self, *, rows: list[Any] | None = None, scalar: Any = None) -> None:
        self._rows = rows or []
        self._scalar = scalar

    def scalars(self) -> _ScalarResult:
        return _ScalarResult(self._rows)

    def scalar_one(self) -> Any:
        return self._scalar

    def scalar_one_or_none(self) -> Any:
        return self._rows[0] if self._rows else self._scalar


class _FakeDatabase:
    """In-memory store backing _FakeSession so unit tests run without PostgreSQL."""

    def __init__(self) -> None:
        self.items: dict[uuid.UUID, WorkflowLabItem] = {}
        self.downloads: dict[uuid.UUID, MediaDownload] = {}
        self.archived: dict[tuple[str, str], ArchivedContent] = {}

    @contextlib.asynccontextmanager
    async def session_scope(self) -> AsyncIterator[_FakeSession]:
        yield _FakeSession(self)


class _FakeSession:
    def __init__(self, db: _FakeDatabase) -> None:
        self._db = db

    async def get(self, model: type[Any], ident: Any) -> Any:
        if model is WorkflowLabItem:
            return self._db.items.get(ident)
        if model is MediaDownload:
            return self._db.downloads.get(ident)
        if model is ArchivedContent:
            return self._db.archived.get(ident)
        return None

    def add(self, obj: Any) -> None:
        if isinstance(obj, WorkflowLabItem):
            if obj.id is None:
                obj.id = uuid.uuid4()
            self._db.items[obj.id] = obj
        elif isinstance(obj, MediaDownload):
            if obj.id is None:
                obj.id = uuid.uuid4()
            self._db.downloads[obj.id] = obj
        elif isinstance(obj, ArchivedContent):
            self._db.archived[(obj.platform, obj.content_id)] = obj

    async def delete(self, obj: Any) -> None:
        if isinstance(obj, WorkflowLabItem):
            self._db.items.pop(obj.id, None)

    async def commit(self) -> None:
        return None

    async def refresh(self, _obj: Any) -> None:
        return None

    async def execute(self, stmt: Any) -> _ExecResult:
        sql = str(stmt)
        if "count(*)" in sql.lower():
            rows = self._filter_items(stmt)
            return _ExecResult(scalar=len(rows))
        if "FROM media_downloads" in sql:
            params = stmt.compile().params
            matches = [
                dl
                for dl in self._db.downloads.values()
                if dl.files_removed_at is None
                and dl.state in ("done", "partial")
                and (not params or dl.platform in params.values())
                and (not params or dl.content_id in params.values())
            ]
            matches.sort(
                key=lambda d: (d.finished_at or datetime.min.replace(tzinfo=UTC), d.created_at),
                reverse=True,
            )
            return _ExecResult(rows=matches)
        if "FROM workflow_lab_items" in sql:
            rows = self._filter_items(stmt)
            rows.sort(key=lambda r: r.created_at, reverse=True)
            offset = getattr(stmt, "_offset", None) or 0
            limit = getattr(stmt, "_limit", None)
            sliced = rows[offset : offset + limit] if limit is not None else rows[offset:]
            return _ExecResult(rows=sliced)
        return _ExecResult(rows=[])

    def _filter_items(self, stmt: Any) -> list[WorkflowLabItem]:
        rows = list(self._db.items.values())
        compiled = stmt.compile()
        sql = str(compiled)
        params = compiled.params
        if "workflow_lab_items.platform =" in sql:
            for key, val in params.items():
                if key.startswith("platform"):
                    rows = [r for r in rows if r.platform == val]
        if "workflow_lab_items.transcript_status =" in sql:
            for key, val in params.items():
                if key.startswith("transcript_status"):
                    rows = [r for r in rows if r.transcript_status == val]
        return rows


def _make_principal(role: UserRole = UserRole.OPERATOR) -> Principal:
    scopes = (
        frozenset({Scope.ADMIN})
        if role is UserRole.ADMIN
        else frozenset({Scope.IDENTITY_MANAGE})
        if role is UserRole.OPERATOR
        else frozenset({Scope.DOUYIN_READ})
    )
    return Principal(
        user_id=uuid.uuid4(),
        role=role,
        scopes=scopes,
        api_key_id=None,
        rate_limit_per_min=None,
    )


def _make_settings(data_dir: Path, media_dir: Path) -> BootstrapSettings:
    return BootstrapSettings(
        secret_key="x" * 48,
        workflow_lab_data_dir=str(data_dir),
        workflow_lab_media_dir=str(media_dir),
    )


class TestMediaProbeAndAudio:
    async def test_probe_and_extract_with_audio(
        self,
        synthetic_videos: dict[str, Path],
        tmp_path: Path,
    ) -> None:
        workspace = tmp_path / "workspaces" / "item-audio"
        video_link = prepare_item_workspace(
            workspace,
            synthetic_videos["with_audio"],
            {"title": "Sample With Audio"},
        )
        assert (workspace / VIDEO_FILENAME).exists()
        assert (workspace / POST_META_FILENAME).is_file()

        probe = await probe_video(video_link)
        assert probe.has_audio is True
        assert probe.width == 160
        assert probe.height == 120
        assert probe.duration_ms is not None and probe.duration_ms >= 800
        assert probe.fps is not None and probe.fps > 0
        assert probe.file_size_bytes > 0

        audio_path = await extract_mono_audio(video_link, workspace, probe=probe)
        assert audio_path is not None
        assert audio_path.name == AUDIO_FILENAME
        assert audio_path.is_file()
        assert audio_path.stat().st_size > 0

    async def test_probe_and_extract_silent_video(
        self,
        synthetic_videos: dict[str, Path],
        tmp_path: Path,
    ) -> None:
        workspace = tmp_path / "workspaces" / "item-silent"
        video_link = prepare_item_workspace(
            workspace,
            synthetic_videos["silent"],
            {"title": "Silent Video"},
        )
        probe = await probe_video(video_link)
        assert probe.has_audio is False
        assert probe.audio_codec is None

        audio_path = await extract_mono_audio(video_link, workspace, probe=probe)
        assert audio_path is None
        assert not (workspace / AUDIO_FILENAME).exists()

    def test_path_traversal_rejected(self, tmp_path: Path) -> None:
        data_dir = tmp_path / "lab"
        media_root = tmp_path / "media"
        media_root.mkdir()

        with pytest.raises(InvalidParam):
            resolve_workspace_dir(data_dir, "../escape")
        with pytest.raises(InvalidParam):
            resolve_workspace_dir(data_dir, "/etc/passwd")
        with pytest.raises(InvalidParam):
            resolve_workspace_dir(data_dir, "workspaces")
        with pytest.raises(InvalidParam):
            resolve_media_file(media_root, "../secret.mp4")
        with pytest.raises(InvalidParam):
            resolve_media_file(media_root, "/etc/passwd")

    async def test_extract_mono_audio_cancellation_kills_subprocess_and_removes_tmp(
        self,
        synthetic_videos: dict[str, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        import dtk.workflow_lab.media as media_mod

        workspace = tmp_path / "workspaces" / "item-cancel-ffmpeg"
        workspace.mkdir(parents=True, exist_ok=True)
        started = asyncio.Event()
        killed = False

        class _SlowProc:
            returncode: int | None = None

            async def communicate(self) -> tuple[bytes, bytes]:
                started.set()
                await asyncio.sleep(30)
                return b"", b""

            def kill(self) -> None:
                nonlocal killed
                killed = True
                self.returncode = -9

            async def wait(self) -> int:
                return -9

        async def _fake_exec(*args: Any, **kwargs: Any) -> _SlowProc:
            _ = kwargs
            # Create the temp output file to verify cleanup on CancelledError.
            Path(str(args[-1])).write_bytes(b"partial-mp3")
            return _SlowProc()

        monkeypatch.setattr(media_mod.asyncio, "create_subprocess_exec", _fake_exec)
        probe = MediaProbeResult(has_audio=True)
        task = asyncio.create_task(
            extract_mono_audio(synthetic_videos["with_audio"], workspace, probe=probe)
        )
        await asyncio.wait_for(started.wait(), timeout=5.0)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

        assert killed is True
        assert list(workspace.glob("*.tmp")) == []
        assert not (workspace / AUDIO_FILENAME).exists()


class TestTranscriptSchemaAndExtraction:
    def test_segment_rejects_inverted_timestamps(self) -> None:
        with pytest.raises(ValidationError):
            TranscriptSegment(start_ms=2000, end_ms=1000, text="bad")

    def test_result_sorts_segments_by_start_ms(self) -> None:
        result = TranscriptResult(
            has_speech=True,
            language="en",
            segments=[
                TranscriptSegment(start_ms=1500, end_ms=2000, text="second"),
                TranscriptSegment(start_ms=0, end_ms=1000, text="first"),
            ],
        )
        assert [s.text for s in result.segments] == ["first", "second"]

    def test_extract_prefers_file_and_falls_back_to_reply(self, tmp_path: Path) -> None:
        payload = {
            "has_speech": True,
            "language": "en",
            "full_text": "From file",
            "hook_opening_line": "From file",
            "bgm_and_sfx_notes": "",
            "segments": [],
        }
        (tmp_path / TRANSCRIPT_FILENAME).write_text(json.dumps(payload), encoding="utf-8")
        extracted = extract_transcript_from_outputs(tmp_path, "not json")
        assert extracted.full_text == "From file"

        (tmp_path / TRANSCRIPT_FILENAME).unlink()
        reply = 'Summary:\n```json\n{"has_speech": false, "bgm_and_sfx_notes": "Lo-fi beat"}\n```'
        fallback = extract_transcript_from_outputs(tmp_path, reply)
        assert fallback.has_speech is False
        assert fallback.bgm_and_sfx_notes == "Lo-fi beat"

        with pytest.raises(ValueError, match="TranscriptResult"):
            extract_transcript_from_outputs(tmp_path, "no json at all")


class TestTranscriptPipeline:
    async def _register_mock_agent(
        self,
        manager: AcpSessionManager,
        *,
        agent_id: str,
        script: Path,
        env: dict[str, str],
    ) -> None:
        await manager.agent_store.upsert_custom_agent(
            agent_id=agent_id,
            name=f"Mock {agent_id}",
            command=sys.executable,
            args=[str(script)],
            env=env,
        )

    def _seed_item(
        self,
        db: _FakeDatabase,
        *,
        media_rel: str,
        content_id: str = "1001",
    ) -> WorkflowLabItem:
        item_id = uuid.uuid4()
        now = datetime.now(UTC)
        item = WorkflowLabItem(
            id=item_id,
            platform="douyin",
            content_id=content_id,
            title="Test Video",
            author="Tester",
            media_path=media_rel,
            workspace_dir=workspace_relative_dir(item_id),
            transcript_status="idle",
            breakdown_status="idle",
            skill_status="idle",
            created_at=now,
            updated_at=now,
        )
        db.items[item_id] = item
        return item

    async def test_inline_audio_and_workspace_file_output(
        self,
        synthetic_videos: dict[str, Path],
        mock_acp_script: Path,
        tmp_path: Path,
    ) -> None:
        data_dir = tmp_path / "lab"
        manager = AcpSessionManager(AcpAgentStore(data_dir))
        await self._register_mock_agent(
            manager,
            agent_id="mock-inline",
            script=mock_acp_script,
            env={"MOCK_CAP_AUDIO": "1", "MOCK_MODE": "file"},
        )
        fake_db = _FakeDatabase()
        item = self._seed_item(fake_db, media_rel="douyin/author1/1001/video.mp4")

        service = TranscriptPipelineService(
            manager,
            data_dir=data_dir,
            media_dir=str(synthetic_videos["root"]),
            session_factory=fake_db.session_scope,
        )
        try:
            async with fake_db.session_scope() as session:
                await service.start_transcription(session, item, agent_id="mock-inline")
            await service.wait_for_item(item.id, timeout=20.0)

            assert item.transcript_status == "done"
            assert item.transcript_error is None
            assert item.active_acp_session_id is not None
            assert item.media_probe_json is not None
            assert item.media_probe_json["has_audio"] is True
            assert item.transcript_json is not None
            assert item.transcript_json["has_speech"] is True
            assert len(item.transcript_json["segments"]) == 1

            workspace = resolve_workspace_dir(data_dir, item.workspace_dir)
            received = json.loads((workspace / "received_prompt.json").read_text(encoding="utf-8"))
            assert any(block.get("type") == "audio" for block in received)
        finally:
            await service.shutdown()
            await manager.shutdown()

    async def test_path_fallback_and_reply_json_output(
        self,
        synthetic_videos: dict[str, Path],
        mock_acp_script: Path,
        tmp_path: Path,
    ) -> None:
        data_dir = tmp_path / "lab"
        manager = AcpSessionManager(AcpAgentStore(data_dir))
        await self._register_mock_agent(
            manager,
            agent_id="mock-fallback",
            script=mock_acp_script,
            env={"MOCK_CAP_AUDIO": "0", "MOCK_MODE": "reply_json"},
        )
        fake_db = _FakeDatabase()
        item = self._seed_item(fake_db, media_rel="douyin/author1/1001/video.mp4")

        service = TranscriptPipelineService(
            manager,
            data_dir=data_dir,
            media_dir=str(synthetic_videos["root"]),
            session_factory=fake_db.session_scope,
        )
        try:
            async with fake_db.session_scope() as session:
                await service.start_transcription(session, item, agent_id="mock-fallback")
            await service.wait_for_item(item.id, timeout=20.0)

            assert item.transcript_status == "done"
            assert item.transcript_json is not None
            assert item.transcript_json["has_speech"] is True

            workspace = resolve_workspace_dir(data_dir, item.workspace_dir)
            received = json.loads((workspace / "received_prompt.json").read_text(encoding="utf-8"))
            assert not any(block.get("type") == "audio" for block in received)
            assert any("audio.mp3" in str(block.get("text", "")) for block in received)
            assert (workspace / TRANSCRIPT_FILENAME).is_file()
        finally:
            await service.shutdown()
            await manager.shutdown()

    async def test_silent_video_sets_has_speech_false(
        self,
        synthetic_videos: dict[str, Path],
        mock_acp_script: Path,
        tmp_path: Path,
    ) -> None:
        data_dir = tmp_path / "lab"
        manager = AcpSessionManager(AcpAgentStore(data_dir))
        await self._register_mock_agent(
            manager,
            agent_id="mock-silent",
            script=mock_acp_script,
            env={"MOCK_CAP_AUDIO": "1", "MOCK_MODE": "silent"},
        )
        fake_db = _FakeDatabase()
        item = self._seed_item(
            fake_db,
            media_rel="douyin/author1/1002/video.mp4",
            content_id="1002",
        )

        service = TranscriptPipelineService(
            manager,
            data_dir=data_dir,
            media_dir=str(synthetic_videos["root"]),
            session_factory=fake_db.session_scope,
        )
        try:
            async with fake_db.session_scope() as session:
                await service.start_transcription(session, item, agent_id="mock-silent")
            await service.wait_for_item(item.id, timeout=20.0)

            assert item.transcript_status == "done"
            assert item.media_probe_json is not None
            assert item.media_probe_json["has_audio"] is False
            assert item.transcript_json is not None
            assert item.transcript_json["has_speech"] is False
            workspace = resolve_workspace_dir(data_dir, item.workspace_dir)
            assert not (workspace / AUDIO_FILENAME).exists()
        finally:
            await service.shutdown()
            await manager.shutdown()

    async def test_schema_failure_and_crash_recovery(
        self,
        synthetic_videos: dict[str, Path],
        mock_acp_script: Path,
        tmp_path: Path,
    ) -> None:
        data_dir = tmp_path / "lab"
        manager = AcpSessionManager(AcpAgentStore(data_dir))
        await self._register_mock_agent(
            manager,
            agent_id="mock-invalid",
            script=mock_acp_script,
            env={"MOCK_CAP_AUDIO": "1", "MOCK_MODE": "invalid_schema"},
        )
        await self._register_mock_agent(
            manager,
            agent_id="mock-crash",
            script=mock_acp_script,
            env={"MOCK_CAP_AUDIO": "1", "MOCK_MODE": "crash"},
        )
        await self._register_mock_agent(
            manager,
            agent_id="mock-good",
            script=mock_acp_script,
            env={"MOCK_CAP_AUDIO": "1", "MOCK_MODE": "file"},
        )
        fake_db = _FakeDatabase()
        item = self._seed_item(fake_db, media_rel="douyin/author1/1001/video.mp4")

        service = TranscriptPipelineService(
            manager,
            data_dir=data_dir,
            media_dir=str(synthetic_videos["root"]),
            session_factory=fake_db.session_scope,
        )
        try:
            async with fake_db.session_scope() as session:
                await service.start_transcription(session, item, agent_id="mock-invalid")
            await service.wait_for_item(item.id, timeout=20.0)
            assert item.transcript_status == "failed"
            assert item.transcript_error is not None

            async with fake_db.session_scope() as session:
                await service.start_transcription(session, item, agent_id="mock-crash")
            await service.wait_for_item(item.id, timeout=20.0)
            assert item.transcript_status == "failed"
            assert item.transcript_error is not None

            # Retry with a healthy agent recovers to done.
            async with fake_db.session_scope() as session:
                await service.start_transcription(session, item, agent_id="mock-good")
            await service.wait_for_item(item.id, timeout=20.0)
            assert item.transcript_status == "done"
            assert item.transcript_error is None
        finally:
            await service.shutdown()
            await manager.shutdown()

    async def test_retry_clears_stale_session_and_cancel_closes_active_session(
        self,
        synthetic_videos: dict[str, Path],
        mock_acp_script: Path,
        tmp_path: Path,
    ) -> None:
        data_dir = tmp_path / "lab"
        manager = AcpSessionManager(AcpAgentStore(data_dir))
        await self._register_mock_agent(
            manager,
            agent_id="mock-good",
            script=mock_acp_script,
            env={"MOCK_CAP_AUDIO": "1", "MOCK_MODE": "file"},
        )
        await self._register_mock_agent(
            manager,
            agent_id="mock-slow",
            script=mock_acp_script,
            env={"MOCK_CAP_AUDIO": "1", "MOCK_MODE": "slow"},
        )
        fake_db = _FakeDatabase()
        item = self._seed_item(fake_db, media_rel="douyin/author1/1001/video.mp4")

        service = TranscriptPipelineService(
            manager,
            data_dir=data_dir,
            media_dir=str(synthetic_videos["root"]),
            session_factory=fake_db.session_scope,
        )
        try:
            async with fake_db.session_scope() as session:
                await service.start_transcription(session, item, agent_id="mock-good")
            await service.wait_for_item(item.id, timeout=20.0)
            first_session_id = item.active_acp_session_id
            assert first_session_id is not None

            # Starting a forced re-run clears active_acp_session_id and closes old session.
            async with fake_db.session_scope() as session:
                restarted = await service.start_transcription(
                    session, item, agent_id="mock-slow", force=True
                )
            assert restarted.active_acp_session_id is None
            assert first_session_id not in manager._sessions

            # Wait until the slow run has created its ACP session and entered running state.
            for _ in range(50):
                if item.transcript_status == "running" and item.active_acp_session_id:
                    break
                await asyncio.sleep(0.05)
            second_session_id = item.active_acp_session_id
            assert second_session_id is not None

            # Cancel without passing session_id; task cleanup must still close the ACP session.
            await service.cancel_item(item.id, session_id=None)
            assert item.transcript_status == "cancelled"
            assert second_session_id not in manager._sessions
        finally:
            await service.shutdown()
            await manager.shutdown()

    async def test_manual_edit_rejected_while_pending(
        self,
        synthetic_videos: dict[str, Path],
        tmp_path: Path,
    ) -> None:
        data_dir = tmp_path / "lab"
        manager = AcpSessionManager(AcpAgentStore(data_dir))
        fake_db = _FakeDatabase()
        item = self._seed_item(fake_db, media_rel="douyin/author1/1001/video.mp4")
        item.transcript_status = "pending"

        service = TranscriptPipelineService(
            manager,
            data_dir=data_dir,
            media_dir=str(synthetic_videos["root"]),
            session_factory=fake_db.session_scope,
        )
        try:
            async with fake_db.session_scope() as session:
                with pytest.raises(InvalidParam, match="running"):
                    await service.save_manual_transcript(
                        session,
                        item,
                        {"has_speech": False, "bgm_and_sfx_notes": "blocked"},
                    )
        finally:
            await service.shutdown()
            await manager.shutdown()


class TestWorkflowLabRestApi:
    async def test_crud_transcribe_manual_edit_and_delete(
        self,
        synthetic_videos: dict[str, Path],
        mock_acp_script: Path,
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        data_dir = tmp_path / "lab"
        app = create_app(_make_settings(data_dir, synthetic_videos["root"]))
        fake_db = _FakeDatabase()

        dl_id = uuid.uuid4()
        now = datetime.now(UTC)
        fake_db.downloads[dl_id] = MediaDownload(
            id=dl_id,
            platform="douyin",
            content_id="1001",
            author_uid="author1",
            state="done",
            directory="douyin/author1/1001",
            bytes_total=synthetic_videos["with_audio"].stat().st_size,
            file_count=1,
            files=[{"name": "video.mp4", "kind": "video", "state": "done"}],
            created_at=now,
            finished_at=now,
        )
        fake_db.archived[("douyin", "1001")] = ArchivedContent(
            platform="douyin",
            content_id="1001",
            kind="video",
            web_url="https://www.douyin.com/video/1001",
            title="Hook Demo Video",
            description="Sample description",
            author_uid="author1",
            author_nickname="Creator A",
            tags=["hook", "demo"],
            first_seen_at=now,
            last_seen_at=now,
        )

        # Inject in-memory DB session into FastAPI middleware & pipeline service.
        async def _fake_session_scope() -> AsyncIterator[_FakeSession]:
            yield _FakeSession(fake_db)

        app.state.workflow_lab_transcripts = TranscriptPipelineService(
            app.state.acp_manager,
            data_dir=data_dir,
            media_dir=str(synthetic_videos["root"]),
            session_factory=fake_db.session_scope,
        )
        await app.state.acp_manager.agent_store.upsert_custom_agent(
            agent_id="mock-api",
            name="Mock API ACP",
            command=sys.executable,
            args=[str(mock_acp_script)],
            env={"MOCK_CAP_AUDIO": "1", "MOCK_MODE": "file"},
        )

        import dtk.api.middleware as api_middleware

        monkeypatch.setattr(
            api_middleware,
            "session_scope",
            fake_db.session_scope,
        )
        app.dependency_overrides[enforce_rate_limit] = lambda: _make_principal(UserRole.OPERATOR)

        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                # 1. Create item from existing download_id.
                created = await client.post(
                    "/api/v1/workflow-lab/items",
                    json={"download_id": str(dl_id)},
                )
                assert created.status_code == 201
                item_data = created.json()["data"]
                item_id = item_data["id"]
                assert item_data["title"] == "Hook Demo Video"
                assert item_data["author"] == "Creator A"
                assert item_data["media_ready"] is True

                # 2. List items with filter.
                listed = await client.get("/api/v1/workflow-lab/items?platform=douyin")
                assert listed.status_code == 200
                assert listed.json()["data"]["total"] == 1

                # 3. Start Stage 1 transcription asynchronously.
                started = await client.post(
                    f"/api/v1/workflow-lab/items/{item_id}/transcribe",
                    json={"agent_id": "mock-api"},
                )
                assert started.status_code == 202
                await app.state.workflow_lab_transcripts.wait_for_item(
                    uuid.UUID(item_id),
                    timeout=20.0,
                )

                fetched = await client.get(f"/api/v1/workflow-lab/items/{item_id}")
                assert fetched.status_code == 200
                fetched_data = fetched.json()["data"]
                assert fetched_data["transcript_status"] == "done"
                assert fetched_data["transcript"]["has_speech"] is True

                # 4. Manual edit of transcript persists and syncs workspace file.
                edited_payload = {
                    "has_speech": True,
                    "language": "en",
                    "full_text": "Manually refined opening hook.",
                    "hook_opening_line": "Manually refined opening hook.",
                    "bgm_and_sfx_notes": "Edited BGM note",
                    "segments": [
                        {
                            "start_ms": 0,
                            "end_ms": 950,
                            "speaker": "host",
                            "text": "Manually refined opening hook.",
                            "on_screen_caption": "Refined Hook",
                            "audio_cue": "whoosh",
                        }
                    ],
                }
                edited = await client.put(
                    f"/api/v1/workflow-lab/items/{item_id}/transcript",
                    json=edited_payload,
                )
                assert edited.status_code == 200
                assert edited.json()["data"]["transcript"]["full_text"] == (
                    "Manually refined opening hook."
                )
                workspace = resolve_workspace_dir(data_dir, fetched_data["workspace_dir"])
                disk_transcript = json.loads(
                    (workspace / TRANSCRIPT_FILENAME).read_text(encoding="utf-8")
                )
                assert disk_transcript["full_text"] == "Manually refined opening hook."

                # Invalid timestamp range rejected with 400.
                bad_edit = await client.put(
                    f"/api/v1/workflow-lab/items/{item_id}/transcript",
                    json={
                        "has_speech": True,
                        "segments": [{"start_ms": 500, "end_ms": 100}],
                    },
                )
                assert bad_edit.status_code == 400

                # 5. Delete cleans workspace but preserves source video.
                deleted = await client.delete(f"/api/v1/workflow-lab/items/{item_id}")
                assert deleted.status_code == 200
                assert not workspace.exists()
                assert synthetic_videos["with_audio"].is_file()
        finally:
            await app.state.workflow_lab_transcripts.shutdown()
            await app.state.acp_manager.shutdown()

    async def test_create_from_source_url_triggers_download(
        self,
        synthetic_videos: dict[str, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        data_dir = tmp_path / "lab"
        app = create_app(_make_settings(data_dir, synthetic_videos["root"]))
        fake_db = _FakeDatabase()

        triggered_dl_id = uuid.uuid4()

        async def _fake_start(
            session: Any,
            *,
            config: Any,
            downloader_configured: bool,
            url: str | None,
            platform: Platform | None,
            content_id: str | None,
            requested_by: uuid.UUID | None = None,
            **kwargs: Any,
        ) -> download_requests.DownloadStart:
            _ = (config, downloader_configured, url, requested_by, kwargs)
            assert platform is Platform.DOUYIN
            assert content_id == "7355123456789012345"
            dl = MediaDownload(
                id=triggered_dl_id,
                platform="douyin",
                content_id="7355123456789012345",
                author_uid="u1",
                state="queued",
                directory="douyin/u1/7355123456789012345",
                created_at=datetime.now(UTC),
            )
            session.add(dl)
            return download_requests.DownloadStart(
                download_id=triggered_dl_id,
                task_id=uuid.uuid4(),
                state="queued",
                directory=dl.directory,
            )

        import dtk.api.middleware as api_middleware

        monkeypatch.setattr(api_middleware, "session_scope", fake_db.session_scope)
        monkeypatch.setattr(download_requests, "start", _fake_start)
        app.dependency_overrides[enforce_rate_limit] = lambda: _make_principal(UserRole.OPERATOR)

        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/v1/workflow-lab/items",
                    json={"source_url": "https://www.douyin.com/video/7355123456789012345"},
                )
                assert resp.status_code == 201
                data = resp.json()["data"]
                assert data["download_id"] == str(triggered_dl_id)
                assert data["platform"] == "douyin"
                assert data["content_id"] == "7355123456789012345"
                assert data["media_ready"] is False
        finally:
            await app.state.workflow_lab_transcripts.shutdown()
            await app.state.acp_manager.shutdown()

    async def test_create_skips_partial_download_without_video(
        self,
        synthetic_videos: dict[str, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        data_dir = tmp_path / "lab"
        app = create_app(_make_settings(data_dir, synthetic_videos["root"]))
        fake_db = _FakeDatabase()
        now = datetime.now(UTC)

        # Latest download is partial and contains only a cover image, no video file.
        partial_dl_id = uuid.uuid4()
        fake_db.downloads[partial_dl_id] = MediaDownload(
            id=partial_dl_id,
            platform="douyin",
            content_id="7355123456789019999",
            author_uid="u1",
            state="partial",
            directory="douyin/u1/7355123456789019999",
            files=[{"name": "cover.jpg", "kind": "cover", "state": "done"}],
            created_at=now,
            finished_at=now,
        )

        triggered_dl_id = uuid.uuid4()

        async def _fake_start(
            session: Any,
            *,
            config: Any,
            downloader_configured: bool,
            url: str | None,
            platform: Platform | None,
            content_id: str | None,
            requested_by: uuid.UUID | None = None,
            **kwargs: Any,
        ) -> download_requests.DownloadStart:
            _ = (config, downloader_configured, url, platform, content_id, requested_by, kwargs)
            dl = MediaDownload(
                id=triggered_dl_id,
                platform="douyin",
                content_id="7355123456789019999",
                author_uid="u1",
                state="queued",
                directory="douyin/u1/7355123456789019999",
                created_at=now,
            )
            session.add(dl)
            return download_requests.DownloadStart(
                download_id=triggered_dl_id,
                task_id=uuid.uuid4(),
                state="queued",
                directory=dl.directory,
            )

        import dtk.api.middleware as api_middleware

        monkeypatch.setattr(api_middleware, "session_scope", fake_db.session_scope)
        monkeypatch.setattr(download_requests, "start", _fake_start)
        app.dependency_overrides[enforce_rate_limit] = lambda: _make_principal(UserRole.OPERATOR)

        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.post(
                    "/api/v1/workflow-lab/items",
                    json={"source_url": "https://www.douyin.com/video/7355123456789019999"},
                )
                assert resp.status_code == 201
                data = resp.json()["data"]
                assert data["download_id"] == str(triggered_dl_id)
                assert data["download_id"] != str(partial_dl_id)
        finally:
            await app.state.workflow_lab_transcripts.shutdown()
            await app.state.acp_manager.shutdown()

    async def test_viewer_role_forbidden(
        self,
        synthetic_videos: dict[str, Path],
        tmp_path: Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        app = create_app(_make_settings(tmp_path / "lab", synthetic_videos["root"]))
        fake_db = _FakeDatabase()
        import dtk.api.middleware as api_middleware

        monkeypatch.setattr(api_middleware, "session_scope", fake_db.session_scope)
        app.dependency_overrides[enforce_rate_limit] = lambda: _make_principal(UserRole.VIEWER)

        transport = httpx.ASGITransport(app=app)
        try:
            async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
                resp = await client.get("/api/v1/workflow-lab/items")
                assert resp.status_code == 403
        finally:
            await app.state.workflow_lab_transcripts.shutdown()
            await app.state.acp_manager.shutdown()
