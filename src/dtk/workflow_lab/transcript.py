"""Stage 1 ACP multimodal timestamped transcript export pipeline.

Prepares an isolated per-video workspace, probes media streams, extracts
lightweight 16 kHz mono audio when an audio track exists, drives a local
multimodal ACP agent to produce a strictly validated timestamped transcript,
and supports operator manual edits before advancing to Stage 2.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import re
import uuid
from collections.abc import Callable, Mapping
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final

from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from dtk.core.db import session_scope
from dtk.core.errors import InvalidParam
from dtk.core.logging import get_logger
from dtk.db.models import MediaDownload, WorkflowLabItem
from dtk.workflow_lab.acp.engine import AcpSessionManager
from dtk.workflow_lab.acp.protocol import AudioInput, PermissionPolicy, PromptInput, TextInput
from dtk.workflow_lab.media import (
    AUDIO_FILENAME,
    POST_META_FILENAME,
    TRANSCRIPT_FILENAME,
    VIDEO_FILENAME,
    MediaProbeResult,
    atomic_write_json,
    extract_mono_audio,
    find_download_video_relative_path,
    prepare_item_workspace,
    probe_video,
    resolve_media_file,
    resolve_media_root,
    resolve_workspace_dir,
)

log = get_logger(__name__)

DEFAULT_AUDIO_INLINE_MAX_BYTES: Final[int] = 10 * 1024 * 1024
DEFAULT_TRANSCRIPT_TIMEOUT_SECONDS: Final[float] = 300.0
ERROR_TEXT_MAX_LEN: Final[int] = 2000

_JSON_FENCE_RE: Final[re.Pattern[str]] = re.compile(
    r"```(?:json)?\s*(\{.*?\})\s*```",
    re.DOTALL | re.IGNORECASE,
)

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class TranscriptSegment(BaseModel):
    """One timestamped speech, caption, or audio-cue segment in a video."""

    start_ms: int = Field(
        ge=0,
        description="Segment start timestamp in milliseconds.",
    )
    end_ms: int = Field(
        ge=0,
        description="Segment end timestamp in milliseconds (must be >= start_ms).",
    )
    speaker: str = Field(
        default="",
        description="Speaker label or role for this segment.",
    )
    text: str = Field(
        default="",
        description="Spoken voiceover or dialogue text heard in this segment.",
    )
    on_screen_caption: str = Field(
        default="",
        description="Visible on-screen subtitle or burnt-in caption text.",
    )
    audio_cue: str = Field(
        default="",
        description="Notable BGM beat drop, sound effect, or vocal tone cue.",
    )

    @model_validator(mode="after")
    def _validate_time_order(self) -> TranscriptSegment:
        if self.end_ms < self.start_ms:
            raise ValueError("segment end_ms must be greater than or equal to start_ms")
        return self


class TranscriptResult(BaseModel):
    """Structured Stage 1 transcript output produced by ACP or edited manually."""

    has_speech: bool = Field(
        description="True when spoken dialogue or voiceover is present; false for music-only videos.",
    )
    language: str = Field(
        default="und",
        description="Primary detected language code (e.g. zh, en, und).",
    )
    full_text: str = Field(
        default="",
        description="Concatenated full spoken transcript across all segments.",
    )
    hook_opening_line: str = Field(
        default="",
        description="Opening hook line spoken or shown in the first 3 seconds.",
    )
    bgm_and_sfx_notes: str = Field(
        default="",
        description="Summary of background music style, rhythm beats, and sound effects.",
    )
    segments: list[TranscriptSegment] = Field(
        default_factory=list,
        description="Chronologically ordered list of timestamped transcript segments.",
    )

    @model_validator(mode="after")
    def _normalize_segments(self) -> TranscriptResult:
        self.language = self.language.strip() or "und"
        self.segments = sorted(self.segments, key=lambda seg: (seg.start_ms, seg.end_ms))
        return self


def build_transcript_prompt(
    *,
    workspace_dir: Path,
    probe: MediaProbeResult,
    audio_path: Path | None,
    inline_audio_attached: bool,
    item: WorkflowLabItem,
) -> str:
    """Build the structured English instruction prompt for Stage 1 ACP transcription."""
    video_file = workspace_dir / VIDEO_FILENAME
    meta_file = workspace_dir / POST_META_FILENAME
    output_file = workspace_dir / TRANSCRIPT_FILENAME

    lines = [
        "You are running Stage 1 (Timestamped Transcript Export) for the Workflow Lab.",
        "Inspect the media and metadata in the current workspace directory and produce a",
        "strictly structured JSON transcript.",
        "",
        "Workspace files:",
        f"- Video: {video_file}",
        f"- Post metadata: {meta_file}",
    ]
    if audio_path is not None:
        note = " (also attached inline as an audio block)" if inline_audio_attached else ""
        lines.append(f"- Extracted mono audio (16kHz MP3): {audio_path}{note}")
    else:
        lines.append(
            "- Audio track: NONE (silent or audio-less video; set has_speech=false and "
            "capture visible on_screen_caption and pacing notes)."
        )

    lines.extend(
        [
            "",
            "Item context:",
            f"- Platform: {item.platform}",
            f"- Content ID: {item.content_id}",
            f"- Title: {item.title or '(untitled)'}",
            f"- Author: {item.author or '(unknown)'}",
            f"- Media probe: {json.dumps(probe.model_dump(mode='json'), ensure_ascii=False)}",
            "",
            "Output contract:",
            f"1. Write the final JSON object to {output_file}.",
            "2. Also include the exact same JSON object inside a ```json ... ``` block in your final reply.",
            "3. Follow this exact schema:",
            "{",
            '  "has_speech": boolean,',
            '  "language": string,',
            '  "full_text": string,',
            '  "hook_opening_line": string,',
            '  "bgm_and_sfx_notes": string,',
            '  "segments": [',
            "    {",
            '      "start_ms": integer (>= 0),',
            '      "end_ms": integer (>= start_ms),',
            '      "speaker": string,',
            '      "text": string,',
            '      "on_screen_caption": string,',
            '      "audio_cue": string',
            "    }",
            "  ]",
            "}",
            "",
            "Rules:",
            "- Keep timestamps accurate in milliseconds (end_ms >= start_ms).",
            "- If the video is pure music/montage with no spoken dialogue, set has_speech=false,",
            "  leave full_text empty, and summarize music beats/captions in bgm_and_sfx_notes and segments.",
            "- Do not wrap the JSON inside extra envelope keys.",
        ]
    )
    return "\n".join(lines)


def _extract_json_candidates(text: str) -> list[str]:
    candidates: list[str] = []
    fenced = _JSON_FENCE_RE.findall(text)
    for block in reversed(fenced):
        candidates.append(block.strip())

    stripped = text.strip()
    if stripped.startswith("{") and stripped.endswith("}"):
        candidates.append(stripped)
    else:
        start = stripped.find("{")
        end = stripped.rfind("}")
        if start != -1 and end > start:
            candidates.append(stripped[start : end + 1])
    return candidates


def extract_transcript_from_outputs(workspace_dir: Path, response_text: str) -> TranscriptResult:
    """Validate Stage 1 output from ``transcript.json`` first, then fallback to reply JSON."""
    errors: list[str] = []
    output_file = workspace_dir / TRANSCRIPT_FILENAME

    if output_file.is_file():
        try:
            raw = json.loads(output_file.read_text(encoding="utf-8"))
            return TranscriptResult.model_validate(raw)
        except (OSError, json.JSONDecodeError, ValidationError) as exc:
            errors.append(f"{TRANSCRIPT_FILENAME}: {exc}")

    for candidate in _extract_json_candidates(response_text):
        try:
            raw = json.loads(candidate)
            return TranscriptResult.model_validate(raw)
        except (json.JSONDecodeError, ValidationError) as exc:
            errors.append(f"response_text: {exc}")

    detail = "; ".join(errors[:2]) if errors else "no JSON transcript produced"
    raise ValueError(f"failed to parse valid TranscriptResult: {detail}")


class TranscriptPipelineService:
    """Coordinates asynchronous Stage 1 ACP transcription tasks and manual edits."""

    def __init__(
        self,
        acp_manager: AcpSessionManager,
        *,
        data_dir: Path | str,
        media_dir: str = "",
        audio_inline_max_bytes: int = DEFAULT_AUDIO_INLINE_MAX_BYTES,
        transcript_timeout_seconds: float = DEFAULT_TRANSCRIPT_TIMEOUT_SECONDS,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self.acp_manager = acp_manager
        self.data_dir = Path(data_dir)
        self.media_dir = media_dir
        self.audio_inline_max_bytes = audio_inline_max_bytes
        self.transcript_timeout_seconds = transcript_timeout_seconds
        self._session_factory: SessionFactory = session_factory or session_scope
        self._tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()

    def is_running(self, item_id: uuid.UUID) -> bool:
        task = self._tasks.get(item_id)
        return task is not None and not task.done()

    async def resolve_item_media_path(
        self,
        db: AsyncSession,
        item: WorkflowLabItem,
    ) -> str | None:
        """Backfill ``item.media_path`` from its linked ``MediaDownload`` when available."""
        if item.media_path:
            return item.media_path
        if item.download_id is None:
            return None
        download = await db.get(MediaDownload, item.download_id)
        if download is None:
            return None
        found = find_download_video_relative_path(download)
        if found:
            item.media_path = found
            item.updated_at = datetime.now(UTC)
        return found

    async def start_transcription(
        self,
        db: AsyncSession,
        item: WorkflowLabItem,
        *,
        agent_id: str,
        force: bool = False,
    ) -> WorkflowLabItem:
        """Validate prerequisites, mark item pending, and launch background Stage 1 ACP run."""
        # Validate agent_id against built-in + custom ACP agent registry.
        await self.acp_manager.agent_store.get_agent(agent_id)

        async with self._lock:
            if self.is_running(item.id):
                raise InvalidParam(
                    "Stage 1 transcription is already running for this item",
                    details={"item_id": str(item.id)},
                )
            if not force and item.transcript_status in ("pending", "running"):
                raise InvalidParam(
                    "Stage 1 transcription is already in progress for this item",
                    details={"item_id": str(item.id), "status": item.transcript_status},
                )

            media_rel = await self.resolve_item_media_path(db, item)
            if not media_rel:
                raise InvalidParam(
                    "source video is not downloaded yet; wait for media download to finish",
                    details={"item_id": str(item.id)},
                )
            media_root = resolve_media_root(self.media_dir)
            resolve_media_file(media_root, media_rel)

            previous_session_id = item.active_acp_session_id
            item.acp_agent_id = agent_id
            item.active_acp_session_id = None
            item.transcript_status = "pending"
            item.transcript_error = None
            item.updated_at = datetime.now(UTC)
            await db.commit()
            await db.refresh(item)

            if previous_session_id:
                with contextlib.suppress(Exception):
                    await self.acp_manager.close_session(previous_session_id)

            task = asyncio.create_task(
                self._run_transcription_task(item.id, agent_id),
                name=f"workflow-lab-transcript-{item.id.hex[:8]}",
            )
            self._tasks[item.id] = task
            item_key = item.id

            def _cleanup(completed: asyncio.Task[None]) -> None:
                if self._tasks.get(item_key) is completed:
                    self._tasks.pop(item_key, None)

            task.add_done_callback(_cleanup)

        return item

    async def wait_for_item(self, item_id: uuid.UUID, *, timeout: float | None = None) -> None:
        """Await completion of an in-flight transcription task (useful in tests)."""
        task = self._tasks.get(item_id)
        if task is None:
            return
        if timeout is None:
            await task
        else:
            await asyncio.wait_for(asyncio.shield(task), timeout=timeout)

    async def cancel_item(
        self,
        item_id: uuid.UUID,
        *,
        session_id: str | None = None,
    ) -> None:
        """Cancel any active Stage 1 task and close its ACP session if open."""
        task = self._tasks.get(item_id)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if session_id:
            with contextlib.suppress(Exception):
                await self.acp_manager.close_session(session_id)

    async def shutdown(self) -> None:
        """Cancel and await all running Stage 1 tasks on application shutdown."""
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def save_manual_transcript(
        self,
        db: AsyncSession,
        item: WorkflowLabItem,
        payload: Mapping[str, Any] | TranscriptResult,
    ) -> WorkflowLabItem:
        """Validate and persist operator-edited transcript JSON and sync workspace file."""
        try:
            validated = (
                payload
                if isinstance(payload, TranscriptResult)
                else TranscriptResult.model_validate(payload)
            )
        except ValidationError as exc:
            raise InvalidParam(
                f"invalid transcript payload: {exc.errors()[0].get('msg', 'validation error')}",
                details={"field": "transcript"},
            ) from exc

        async with self._lock:
            if self.is_running(item.id) or item.transcript_status in ("pending", "running"):
                raise InvalidParam(
                    "cannot edit transcript while Stage 1 transcription is running",
                    details={"item_id": str(item.id)},
                )

            serialized = validated.model_dump(mode="json")
            item.transcript_json = serialized
            item.transcript_status = "done"
            item.transcript_error = None
            item.updated_at = datetime.now(UTC)
            await db.commit()
            await db.refresh(item)

            workspace_dir = resolve_workspace_dir(self.data_dir, item.workspace_dir)
            workspace_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(workspace_dir / TRANSCRIPT_FILENAME, serialized)
        return item

    async def _run_transcription_task(self, item_id: uuid.UUID, agent_id: str) -> None:
        session_id: str | None = None
        try:
            # 1. Load item and resolve paths.
            async with self._session_factory() as db:
                item = await db.get(WorkflowLabItem, item_id)
                if item is None:
                    return
                media_rel = await self.resolve_item_media_path(db, item)
                if not media_rel:
                    raise InvalidParam("source video is not available on disk")
                workspace_dir = resolve_workspace_dir(self.data_dir, item.workspace_dir)
                media_root = resolve_media_root(self.media_dir)
                source_video = resolve_media_file(media_root, media_rel)
                post_meta = {
                    "item_id": str(item.id),
                    "platform": item.platform,
                    "content_id": item.content_id,
                    "source_url": item.source_url,
                    "title": item.title,
                    "author": item.author,
                    "post_metadata": item.post_metadata or {},
                }
                item_snapshot = WorkflowLabItem(
                    id=item.id,
                    platform=item.platform,
                    content_id=item.content_id,
                    source_url=item.source_url,
                    title=item.title,
                    author=item.author,
                    workspace_dir=item.workspace_dir,
                )

            # 2. Prepare isolated workspace, probe video, extract mono audio.
            video_link = prepare_item_workspace(workspace_dir, source_video, post_meta)
            probe = await probe_video(video_link)
            audio_path = await extract_mono_audio(video_link, workspace_dir, probe=probe)

            # Remove stale transcript.json before running a fresh ACP pass.
            stale_output = workspace_dir / TRANSCRIPT_FILENAME
            if stale_output.exists():
                with contextlib.suppress(OSError):
                    stale_output.unlink()

            # 3. Create ACP session and persist running status + session ID for SSE streaming.
            session = await self.acp_manager.create_session(
                agent_id=agent_id,
                cwd=workspace_dir,
                permission_policy=PermissionPolicy(
                    auto_approve_workspace=True,
                    timeout_seconds=self.acp_manager.permission_timeout_seconds,
                ),
            )
            session_id = session.session_id

            async with self._session_factory() as db:
                item = await db.get(WorkflowLabItem, item_id)
                if item is None:
                    with contextlib.suppress(Exception):
                        await self.acp_manager.close_session(session_id)
                    return
                item.media_probe_json = probe.model_dump(mode="json")
                item.active_acp_session_id = session_id
                item.transcript_status = "running"
                item.transcript_error = None
                item.updated_at = datetime.now(UTC)
                await db.commit()

            # 4. Assemble multimodal prompt inputs (inline audio within size cap, else path).
            inline_audio = False
            inputs: list[PromptInput] = []
            if audio_path is not None and audio_path.is_file():
                audio_size = audio_path.stat().st_size
                if audio_size <= self.audio_inline_max_bytes:
                    inline_audio = True
                else:
                    log.info(
                        "workflow_lab.audio_inline_skipped_size",
                        item_id=str(item_id),
                        audio_bytes=audio_size,
                        max_bytes=self.audio_inline_max_bytes,
                    )

            prompt_text = build_transcript_prompt(
                workspace_dir=workspace_dir,
                probe=probe,
                audio_path=audio_path,
                inline_audio_attached=inline_audio,
                item=item_snapshot,
            )
            inputs.append(TextInput(text=prompt_text))
            if inline_audio and audio_path is not None:
                inputs.append(AudioInput(mime_type="audio/mpeg", file_path=audio_path))

            # 5. Execute ACP turn and validate structured output.
            prompt_result = await self.acp_manager.prompt(
                session_id,
                inputs,
                timeout=self.transcript_timeout_seconds,
            )
            transcript = extract_transcript_from_outputs(
                workspace_dir, prompt_result.assistant_text
            )
            serialized = transcript.model_dump(mode="json")
            atomic_write_json(workspace_dir / TRANSCRIPT_FILENAME, serialized)

            async with self._session_factory() as db:
                item = await db.get(WorkflowLabItem, item_id)
                if item is None:
                    return
                item.transcript_json = serialized
                item.transcript_status = "done"
                item.transcript_error = None
                item.updated_at = datetime.now(UTC)
                await db.commit()

            log.info(
                "workflow_lab.transcript_done",
                item_id=str(item_id),
                agent_id=agent_id,
                delivery_mode=prompt_result.delivery_mode,
                has_speech=transcript.has_speech,
                segments=len(transcript.segments),
            )
        except asyncio.CancelledError:
            if session_id:
                with contextlib.suppress(Exception):
                    await self.acp_manager.cancel_session(session_id)
                with contextlib.suppress(Exception):
                    await self.acp_manager.close_session(session_id)
            with contextlib.suppress(Exception):
                await self._mark_terminal(
                    item_id, status="cancelled", error="transcription cancelled"
                )
            raise
        except Exception as exc:
            log.warning(
                "workflow_lab.transcript_failed",
                item_id=str(item_id),
                agent_id=agent_id,
                error=str(exc),
            )
            with contextlib.suppress(Exception):
                await self._mark_terminal(
                    item_id,
                    status="failed",
                    error=str(exc)[:ERROR_TEXT_MAX_LEN],
                )

    async def _mark_terminal(
        self,
        item_id: uuid.UUID,
        *,
        status: str,
        error: str | None,
    ) -> None:
        async with self._session_factory() as db:
            item = await db.get(WorkflowLabItem, item_id)
            if item is None:
                return
            item.transcript_status = status
            item.transcript_error = error
            item.updated_at = datetime.now(UTC)
            await db.commit()


__all__ = [
    "AUDIO_FILENAME",
    "DEFAULT_AUDIO_INLINE_MAX_BYTES",
    "DEFAULT_TRANSCRIPT_TIMEOUT_SECONDS",
    "TranscriptPipelineService",
    "TranscriptResult",
    "TranscriptSegment",
    "build_transcript_prompt",
    "extract_transcript_from_outputs",
]
