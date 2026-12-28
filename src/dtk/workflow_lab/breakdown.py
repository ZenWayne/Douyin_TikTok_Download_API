"""Stage 2 Agentic dynamic frame breakdown orchestrator and schemas.

Builds on Stage 1 confirmed transcripts to run an Agentic multimodal analysis
loop:
1. Detect scene cuts and render a timestamped ``overview_grid.jpg`` contact sheet.
2. Inject a loopback-only HTTP MCP server (scoped by a one-time Bearer token)
   into the ACP session so the agent can dynamically zoom into hooks, fast cuts,
   effects, and climax moments via ``extract_frames_range`` / ``extract_frame_at``.
3. Persist the validated macro + shot-by-shot production breakdown alongside
   ``zoom_history`` and keyframe metadata in ``WorkflowLabItem.breakdown_json``.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import uuid
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

from pydantic import BaseModel, Field, ValidationError, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from dtk.core.db import session_scope
from dtk.core.errors import InvalidParam
from dtk.core.logging import get_logger
from dtk.db.models import MediaDownload, WorkflowLabItem
from dtk.workflow_lab.acp.engine import AcpSessionManager
from dtk.workflow_lab.acp.protocol import ImageInput, PermissionPolicy, PromptInput, TextInput
from dtk.workflow_lab.frames import (
    DEFAULT_MAX_FRAMES_PER_CALL,
    DEFAULT_MAX_TOTAL_FRAMES,
    OVERVIEW_GRID_FILENAME,
    ExtractedFrame,
    FrameBudget,
    OverviewGridResult,
    generate_overview_grid,
)
from dtk.workflow_lab.lab_mcp import (
    BREAKDOWN_FILENAME,
    LAB_MCP_AUTO_APPROVE_PREFIXES,
    LAB_MCP_SERVER_NAME,
    LabMcpHttpServer,
    LabMcpSessionScope,
    ZoomHistoryEntry,
)
from dtk.workflow_lab.media import (
    POST_META_FILENAME,
    TRANSCRIPT_FILENAME,
    VIDEO_FILENAME,
    MediaProbeResult,
    atomic_write_json,
    find_download_video_relative_path,
    prepare_item_workspace,
    probe_video,
    resolve_media_file,
    resolve_media_root,
    resolve_workspace_dir,
)
from dtk.workflow_lab.transcript import (
    ERROR_TEXT_MAX_LEN,
    TranscriptResult,
    _extract_json_candidates,
)

log = get_logger(__name__)

DEFAULT_BREAKDOWN_TIMEOUT_SECONDS: Final[float] = 600.0

ProductionMethod = Literal[
    "live_action",
    "t2i_i2v",
    "first_last_frame",
    "cg_3d_previs",
    "motion_graphics",
]

SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class HookAnalysis(BaseModel):
    """Analysis of the opening retention hook (typically the first 3 seconds)."""

    duration_ms: int = Field(
        default=3000,
        ge=0,
        description="Duration of the opening hook segment in milliseconds.",
    )
    visual_hook: str = Field(
        description="Visual attention grabber used in the opening frames.",
    )
    audio_or_speech_hook: str = Field(
        default="",
        description="Spoken hook line, music drop, or sound effect in the opening.",
    )
    retention_mechanism: str = Field(
        description="Why this opening prevents viewers from scrolling away.",
    )


class PacingRhythm(BaseModel):
    """Editing density, tempo cadence, and climax structure across the video."""

    average_shot_duration_ms: int | None = Field(
        default=None,
        ge=0,
        description="Average shot duration in milliseconds.",
    )
    cuts_per_minute: float | None = Field(
        default=None,
        ge=0.0,
        description="Estimated number of cuts per minute.",
    )
    rhythm_pattern: str = Field(
        description="Macro editing cadence and beat-sync pattern across the timeline.",
    )
    climax_timestamps_ms: list[int] = Field(
        default_factory=list,
        description="Key emotional or visual climax timestamps in milliseconds.",
    )


class ParameterizableVariable(BaseModel):
    """Reusable creative slot versus fixed structural skeleton in the production recipe."""

    name: str = Field(
        description="Short snake_case or descriptive name of the variable.",
    )
    category: str = Field(
        description="Variable category (e.g. subject, setting, copy, product, music, style).",
    )
    observed_value: str = Field(
        description="Concrete value observed in the reference video.",
    )
    reusable_slot_description: str = Field(
        description="Guidance on how to swap or parameterize this slot in future productions.",
    )
    is_fixed_skeleton: bool = Field(
        default=False,
        description="True when this element is part of the invariant structural skeleton.",
    )


class ShotBreakdownItem(BaseModel):
    """Director-level production breakdown for a single shot."""

    shot_index: int = Field(
        ge=1,
        description="1-based sequential index of the shot.",
    )
    start_ms: int = Field(
        ge=0,
        description="Shot start timestamp in milliseconds.",
    )
    end_ms: int = Field(
        ge=0,
        description="Shot end timestamp in milliseconds (must be >= start_ms).",
    )
    keyframe_files: list[str] = Field(
        default_factory=list,
        description="Workspace frame filenames illustrating this shot.",
    )
    shot_scale: str = Field(
        description="Framing / shot scale (e.g. close-up, medium shot, wide shot, POV).",
    )
    camera_movement: str = Field(
        description="Camera motion (e.g. static, handheld push-in, whip pan, orbit).",
    )
    lighting_and_composition: str = Field(
        description="Lighting setup, color contrast, and visual composition notes.",
    )
    subject_action: str = Field(
        description="Primary subject action, blocking, or visual transformation in this shot.",
    )
    transcript_text: str = Field(
        default="",
        description="Spoken voiceover or dialogue aligned to this shot.",
    )
    caption_and_sfx: str = Field(
        default="",
        description="On-screen captions, graphic overlays, and sound effects in this shot.",
    )
    transition: str = Field(
        default="",
        description="Transition out of this shot (e.g. hard cut, match cut, whip pan, J-cut).",
    )
    production_method: ProductionMethod = Field(
        description=(
            "Recommended production pipeline classification: live_action, t2i_i2v, "
            "first_last_frame, cg_3d_previs, or motion_graphics."
        ),
    )

    @model_validator(mode="after")
    def _validate_time_order(self) -> ShotBreakdownItem:
        if self.end_ms < self.start_ms:
            raise ValueError("shot end_ms must be greater than or equal to start_ms")
        return self


class ShotBreakdownResult(BaseModel):
    """Complete Stage 2 macro and shot-by-shot production breakdown."""

    hook_analysis: HookAnalysis = Field(
        description="Detailed breakdown of the opening retention hook.",
    )
    narrative_structure: str = Field(
        description="Overall story arc, act breakdown, and information reveal order.",
    )
    pacing_rhythm: PacingRhythm = Field(
        description="Editing tempo, shot duration density, and climax rhythm.",
    )
    visual_style_recipe: str = Field(
        description="Color grading, lens feel, typography, and art-direction recipe.",
    )
    audio_editing_recipe: str = Field(
        description="Voiceover delivery, BGM layering, beat-sync cuts, and SFX design.",
    )
    parameterizable_variables: list[ParameterizableVariable] = Field(
        default_factory=list,
        description="Replaceable creative variables versus fixed production skeleton elements.",
    )
    shots: list[ShotBreakdownItem] = Field(
        min_length=1,
        description="Chronologically ordered shot-by-shot production breakdown.",
    )

    @model_validator(mode="after")
    def _sort_shots(self) -> ShotBreakdownResult:
        self.shots = sorted(self.shots, key=lambda s: (s.start_ms, s.end_ms, s.shot_index))
        return self


class BreakdownArtifactPayload(BaseModel):
    """Persisted Stage 2 payload stored in ``WorkflowLabItem.breakdown_json``."""

    overview_grid_file: str | None = Field(
        default=None,
        description="Filename of the rendered overview contact sheet (overview_grid.jpg).",
    )
    scene_cut_timestamps_ms: list[int] = Field(
        default_factory=list,
        description="Detected initial scene cut timestamps in milliseconds.",
    )
    initial_keyframes: list[ExtractedFrame] = Field(
        default_factory=list,
        description="Initial keyframes sampled for the overview contact sheet.",
    )
    zoom_history: list[ZoomHistoryEntry] = Field(
        default_factory=list,
        description="Chronological log of agent-initiated dynamic frame zoom calls.",
    )
    frames_used: int = Field(
        default=0,
        ge=0,
        description="Total dynamic frames extracted during this Stage 2 session.",
    )
    frames_budget: int = Field(
        default=DEFAULT_MAX_TOTAL_FRAMES,
        ge=0,
        description="Maximum dynamic frame budget allocated to this Stage 2 session.",
    )
    result: ShotBreakdownResult | None = Field(
        default=None,
        description="Validated macro and shot-by-shot production breakdown.",
    )
    error: str | None = Field(
        default=None,
        description="Latest Stage 2 failure or cancellation reason when not done.",
    )


def build_breakdown_prompt(
    *,
    workspace_dir: Path,
    probe: MediaProbeResult,
    transcript: TranscriptResult,
    overview: OverviewGridResult,
    item: WorkflowLabItem,
    budget: FrameBudget,
) -> str:
    """Build the structured English instruction prompt for Stage 2 Agentic frame breakdown."""
    overview_file = workspace_dir / OVERVIEW_GRID_FILENAME
    transcript_file = workspace_dir / TRANSCRIPT_FILENAME
    meta_file = workspace_dir / POST_META_FILENAME
    output_file = workspace_dir / BREAKDOWN_FILENAME

    lines = [
        "You are running Stage 2 (Agentic Dynamic Frame Breakdown) for the Workflow Lab.",
        "Your goal is to produce a director-level macro and shot-by-shot production breakdown.",
        "",
        "Available MCP server and tools:",
        f"- MCP Server: {LAB_MCP_SERVER_NAME}",
        "- get_video_context(): fetch full video probe, post metadata, transcript, and budget.",
        "- extract_frames_range(start_sec, end_sec, fps, max_frames, reason): extract a",
        "  high-density burst of frames (1-6 fps) for any interval you want to inspect closely.",
        "- extract_frame_at(timestamp_sec, reason): capture a single high-resolution frame.",
        "- save_shot_breakdown(breakdown): validate and save your final ShotBreakdownResult.",
        "",
        "Workspace files:",
        f"- Overview contact sheet: {overview_file} ({overview.grid_cols}x{overview.grid_rows} grid)",
        f"- Confirmed Stage 1 transcript: {transcript_file}",
        f"- Post metadata: {meta_file}",
        f"- Video: {workspace_dir / VIDEO_FILENAME}",
        "",
        "Item context:",
        f"- Platform: {item.platform}",
        f"- Content ID: {item.content_id}",
        f"- Title: {item.title or '(untitled)'}",
        f"- Author: {item.author or '(unknown)'}",
        f"- Media probe: {json.dumps(probe.model_dump(mode='json'), ensure_ascii=False)}",
        f"- Detected scene cuts (ms): {overview.scene_cut_timestamps_ms}",
        f"- Frame budget: max {budget.max_frames_per_call} per call, {budget.max_total_frames} total",
        "",
        "Confirmed Stage 1 transcript summary:",
        json.dumps(transcript.model_dump(mode="json"), ensure_ascii=False),
        "",
        "Required Agentic workflow:",
        "1. Study overview_grid.jpg and the Stage 1 transcript to map the macro narrative.",
        "2. Autonomously call extract_frames_range and/or extract_frame_at to zoom into:",
        "   - the first 3 seconds (golden hook) at 2-4 fps,",
        "   - any fast-cut transitions, visual effects, product reveals, or climax moments.",
        "3. Submit the final validated JSON via save_shot_breakdown(breakdown).",
        f"   (As a fallback, you may also write {output_file} or include a ```json block.)",
        "",
        "ShotBreakdownResult schema:",
        "{",
        '  "hook_analysis": {',
        '    "duration_ms": 3000,',
        '    "visual_hook": "...",',
        '    "audio_or_speech_hook": "...",',
        '    "retention_mechanism": "..."',
        "  },",
        '  "narrative_structure": "...",',
        '  "pacing_rhythm": {',
        '    "average_shot_duration_ms": 1500,',
        '    "cuts_per_minute": 40.0,',
        '    "rhythm_pattern": "...",',
        '    "climax_timestamps_ms": [6000]',
        "  },",
        '  "visual_style_recipe": "...",',
        '  "audio_editing_recipe": "...",',
        '  "parameterizable_variables": [',
        "    {",
        '      "name": "hero_subject",',
        '      "category": "subject",',
        '      "observed_value": "...",',
        '      "reusable_slot_description": "...",',
        '      "is_fixed_skeleton": false',
        "    }",
        "  ],",
        '  "shots": [',
        "    {",
        '      "shot_index": 1,',
        '      "start_ms": 0,',
        '      "end_ms": 1500,',
        '      "keyframe_files": ["init_01_00m00s000.jpg"],',
        '      "shot_scale": "close-up",',
        '      "camera_movement": "handheld push-in",',
        '      "lighting_and_composition": "...",',
        '      "subject_action": "...",',
        '      "transcript_text": "...",',
        '      "caption_and_sfx": "...",',
        '      "transition": "hard cut",',
        '      "production_method": "live_action|t2i_i2v|first_last_frame|cg_3d_previs|motion_graphics"',
        "    }",
        "  ]",
        "}",
    ]
    return "\n".join(lines)


def extract_breakdown_from_outputs(
    submitted: BaseModel | None,
    workspace_dir: Path,
    response_text: str,
) -> ShotBreakdownResult:
    """Resolve Stage 2 output from MCP submission first, then workspace file or reply JSON."""
    if isinstance(submitted, ShotBreakdownResult):
        return submitted
    if submitted is not None:
        return ShotBreakdownResult.model_validate(submitted.model_dump(mode="json"))

    errors: list[str] = []
    output_file = workspace_dir / BREAKDOWN_FILENAME
    if output_file.is_file():
        try:
            raw = json.loads(output_file.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and isinstance(raw.get("result"), dict):
                return ShotBreakdownResult.model_validate(raw["result"])
            return ShotBreakdownResult.model_validate(raw)
        except (OSError, json.JSONDecodeError, ValidationError) as exc:
            errors.append(f"{BREAKDOWN_FILENAME}: {exc}")

    for candidate in _extract_json_candidates(response_text):
        try:
            raw = json.loads(candidate)
            return ShotBreakdownResult.model_validate(raw)
        except (json.JSONDecodeError, ValidationError) as exc:
            errors.append(f"response_text: {exc}")

    detail = "; ".join(errors[:2]) if errors else "no valid ShotBreakdownResult produced"
    raise ValueError(f"failed to parse valid ShotBreakdownResult: {detail}")


class BreakdownPipelineService:
    """Coordinates asynchronous Stage 2 Agentic dynamic frame breakdown runs."""

    def __init__(
        self,
        acp_manager: AcpSessionManager,
        *,
        data_dir: Path | str,
        media_dir: str = "",
        breakdown_timeout_seconds: float = DEFAULT_BREAKDOWN_TIMEOUT_SECONDS,
        max_frames_per_call: int = DEFAULT_MAX_FRAMES_PER_CALL,
        max_total_frames: int = DEFAULT_MAX_TOTAL_FRAMES,
        session_factory: SessionFactory | None = None,
        mcp_server: LabMcpHttpServer | None = None,
    ) -> None:
        self.acp_manager = acp_manager
        self.data_dir = Path(data_dir)
        self.media_dir = media_dir
        self.breakdown_timeout_seconds = breakdown_timeout_seconds
        self.max_frames_per_call = max_frames_per_call
        self.max_total_frames = max_total_frames
        self._session_factory: SessionFactory = session_factory or session_scope
        self.mcp_server = mcp_server or LabMcpHttpServer()
        self._tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()

    def is_running(self, item_id: uuid.UUID) -> bool:
        task = self._tasks.get(item_id)
        return task is not None and not task.done()

    async def _resolve_item_media_path(
        self,
        db: AsyncSession,
        item: WorkflowLabItem,
    ) -> str | None:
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

    async def start_breakdown(
        self,
        db: AsyncSession,
        item: WorkflowLabItem,
        *,
        agent_id: str,
        force: bool = False,
        stage1_running: bool = False,
    ) -> WorkflowLabItem:
        """Validate prerequisites, mark breakdown pending, and launch Stage 2 ACP run."""
        await self.acp_manager.agent_store.get_agent(agent_id)

        async with self._lock:
            if stage1_running or item.transcript_status in ("pending", "running"):
                raise InvalidParam(
                    "Stage 1 transcription is still running for this item",
                    details={"item_id": str(item.id)},
                )
            if item.transcript_status != "done" or not item.transcript_json:
                raise InvalidParam(
                    "Stage 1 transcript must be completed before running Stage 2 frame analysis",
                    details={"item_id": str(item.id), "transcript_status": item.transcript_status},
                )
            if self.is_running(item.id):
                raise InvalidParam(
                    "Stage 2 frame breakdown is already running for this item",
                    details={"item_id": str(item.id)},
                )
            if not force and item.breakdown_status in ("pending", "running"):
                raise InvalidParam(
                    "Stage 2 frame breakdown is already in progress for this item",
                    details={"item_id": str(item.id), "status": item.breakdown_status},
                )

            media_rel = await self._resolve_item_media_path(db, item)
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
            item.breakdown_status = "pending"
            if (
                isinstance(item.breakdown_json, dict)
                and item.breakdown_json.get("error") is not None
            ):
                item.breakdown_json = {**item.breakdown_json, "error": None}
            item.updated_at = datetime.now(UTC)
            await db.commit()
            await db.refresh(item)

            if previous_session_id:
                with contextlib.suppress(Exception):
                    await self.acp_manager.close_session(previous_session_id)

            task = asyncio.create_task(
                self._run_breakdown_task(item.id, agent_id),
                name=f"workflow-lab-breakdown-{item.id.hex[:8]}",
            )
            self._tasks[item.id] = task
            item_key = item.id

            def _cleanup(completed: asyncio.Task[None]) -> None:
                if self._tasks.get(item_key) is completed:
                    self._tasks.pop(item_key, None)

            task.add_done_callback(_cleanup)

        return item

    async def wait_for_item(self, item_id: uuid.UUID, *, timeout: float | None = None) -> None:
        """Await completion of an in-flight Stage 2 task (useful in tests)."""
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
        """Cancel any active Stage 2 task and close its ACP session if open."""
        task = self._tasks.get(item_id)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if session_id:
            with contextlib.suppress(Exception):
                await self.acp_manager.close_session(session_id)

    async def shutdown(self) -> None:
        """Cancel all running Stage 2 tasks and stop the loopback HTTP MCP server."""
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()
        await self.mcp_server.shutdown()

    async def _run_breakdown_task(self, item_id: uuid.UUID, agent_id: str) -> None:
        session_id: str | None = None
        scope: LabMcpSessionScope | None = None
        overview: OverviewGridResult | None = None
        budget = FrameBudget(
            max_total_frames=self.max_total_frames,
            max_frames_per_call=self.max_frames_per_call,
        )
        try:
            # 1. Load item, confirmed transcript, and resolve workspace/media paths.
            async with self._session_factory() as db:
                item = await db.get(WorkflowLabItem, item_id)
                if item is None:
                    return
                if not item.transcript_json:
                    raise InvalidParam("confirmed Stage 1 transcript is missing")
                transcript = TranscriptResult.model_validate(item.transcript_json)
                media_rel = await self._resolve_item_media_path(db, item)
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
                existing_probe: MediaProbeResult | None = None
                if item.media_probe_json:
                    with contextlib.suppress(ValidationError):
                        existing_probe = MediaProbeResult.model_validate(item.media_probe_json)
                item_snapshot = WorkflowLabItem(
                    id=item.id,
                    platform=item.platform,
                    content_id=item.content_id,
                    source_url=item.source_url,
                    title=item.title,
                    author=item.author,
                    workspace_dir=item.workspace_dir,
                )

            # 2. Ensure workspace files, probe, and overview contact sheet are ready.
            video_link = prepare_item_workspace(workspace_dir, source_video, post_meta)
            atomic_write_json(
                workspace_dir / TRANSCRIPT_FILENAME,
                transcript.model_dump(mode="json"),
            )
            stale_breakdown = workspace_dir / BREAKDOWN_FILENAME
            if stale_breakdown.exists():
                with contextlib.suppress(OSError):
                    stale_breakdown.unlink()

            probe = existing_probe or await probe_video(video_link)
            overview = await generate_overview_grid(
                video_link,
                workspace_dir,
                probe=probe,
            )

            # 3. Start loopback HTTP MCP server and register one-time scoped Bearer token.
            await self.mcp_server.ensure_started()
            scope = self.mcp_server.registry.register_scope(
                item_id=item_id,
                workspace_dir=workspace_dir,
                video_path=video_link,
                probe=probe,
                post_metadata=post_meta,
                transcript=transcript,
                overview=overview,
                budget=budget,
                validate_breakdown=ShotBreakdownResult.model_validate,
            )
            mcp_config = self.mcp_server.build_acp_server_config(scope.token)

            # 4. Open ACP session with injected MCP server and auto-approve lab MCP tools.
            session = await self.acp_manager.create_session(
                agent_id=agent_id,
                cwd=workspace_dir,
                mcp_servers=[mcp_config],
                permission_policy=PermissionPolicy(
                    auto_approve_workspace=True,
                    auto_approve_mcp_prefixes=LAB_MCP_AUTO_APPROVE_PREFIXES,
                    timeout_seconds=self.acp_manager.permission_timeout_seconds,
                ),
            )
            session_id = session.session_id

            running_artifact = BreakdownArtifactPayload(
                overview_grid_file=overview.overview_grid_file,
                scene_cut_timestamps_ms=overview.scene_cut_timestamps_ms,
                initial_keyframes=overview.initial_keyframes,
                zoom_history=[],
                frames_used=0,
                frames_budget=budget.max_total_frames,
                result=None,
                error=None,
            )
            async with self._session_factory() as db:
                item = await db.get(WorkflowLabItem, item_id)
                if item is None:
                    with contextlib.suppress(Exception):
                        await self.acp_manager.close_session(session_id)
                    return
                item.media_probe_json = probe.model_dump(mode="json")
                item.active_acp_session_id = session_id
                item.breakdown_status = "running"
                item.breakdown_json = running_artifact.model_dump(mode="json")
                item.updated_at = datetime.now(UTC)
                await db.commit()

            # 5. Send multimodal prompt (instructions + overview_grid.jpg).
            overview_path = workspace_dir / OVERVIEW_GRID_FILENAME
            prompt_text = build_breakdown_prompt(
                workspace_dir=workspace_dir,
                probe=probe,
                transcript=transcript,
                overview=overview,
                item=item_snapshot,
                budget=budget,
            )
            inputs: list[PromptInput] = [
                TextInput(text=prompt_text),
                ImageInput(mime_type="image/jpeg", file_path=overview_path),
            ]
            prompt_result = await self.acp_manager.prompt(
                session_id,
                inputs,
                timeout=self.breakdown_timeout_seconds,
            )

            # 6. Validate and persist final breakdown + zoom_history.
            breakdown = extract_breakdown_from_outputs(
                scope.submitted_breakdown,
                workspace_dir,
                prompt_result.assistant_text,
            )
            final_artifact = BreakdownArtifactPayload(
                overview_grid_file=overview.overview_grid_file,
                scene_cut_timestamps_ms=overview.scene_cut_timestamps_ms,
                initial_keyframes=overview.initial_keyframes,
                zoom_history=list(scope.zoom_history),
                frames_used=budget.used_frames,
                frames_budget=budget.max_total_frames,
                result=breakdown,
                error=None,
            )
            serialized = final_artifact.model_dump(mode="json")
            atomic_write_json(workspace_dir / BREAKDOWN_FILENAME, serialized)

            async with self._session_factory() as db:
                item = await db.get(WorkflowLabItem, item_id)
                if item is None:
                    return
                item.breakdown_json = serialized
                item.breakdown_status = "done"
                item.updated_at = datetime.now(UTC)
                await db.commit()

            log.info(
                "workflow_lab.breakdown_done",
                item_id=str(item_id),
                agent_id=agent_id,
                delivery_mode=prompt_result.delivery_mode,
                shots=len(breakdown.shots),
                zoom_calls=len(scope.zoom_history),
                frames_used=budget.used_frames,
            )
        except asyncio.CancelledError:
            if session_id:
                with contextlib.suppress(Exception):
                    await self.acp_manager.cancel_session(session_id)
                with contextlib.suppress(Exception):
                    await self.acp_manager.close_session(session_id)
            with contextlib.suppress(Exception):
                await self._mark_terminal(
                    item_id,
                    status="cancelled",
                    error="frame breakdown cancelled",
                    overview=overview,
                    scope=scope,
                    budget=budget,
                )
            raise
        except Exception as exc:
            log.warning(
                "workflow_lab.breakdown_failed",
                item_id=str(item_id),
                agent_id=agent_id,
                error=str(exc),
            )
            with contextlib.suppress(Exception):
                await self._mark_terminal(
                    item_id,
                    status="failed",
                    error=str(exc)[:ERROR_TEXT_MAX_LEN],
                    overview=overview,
                    scope=scope,
                    budget=budget,
                )
        finally:
            if scope is not None:
                self.mcp_server.registry.unregister_scope(scope.token)

    async def _mark_terminal(
        self,
        item_id: uuid.UUID,
        *,
        status: str,
        error: str | None,
        overview: OverviewGridResult | None,
        scope: LabMcpSessionScope | None,
        budget: FrameBudget,
    ) -> None:
        artifact = BreakdownArtifactPayload(
            overview_grid_file=overview.overview_grid_file if overview else None,
            scene_cut_timestamps_ms=overview.scene_cut_timestamps_ms if overview else [],
            initial_keyframes=overview.initial_keyframes if overview else [],
            zoom_history=list(scope.zoom_history) if scope else [],
            frames_used=budget.used_frames,
            frames_budget=budget.max_total_frames,
            result=None,
            error=error,
        )
        async with self._session_factory() as db:
            item = await db.get(WorkflowLabItem, item_id)
            if item is None:
                return
            item.breakdown_status = status
            item.breakdown_json = artifact.model_dump(mode="json")
            item.updated_at = datetime.now(UTC)
            await db.commit()


__all__ = [
    "BREAKDOWN_FILENAME",
    "DEFAULT_BREAKDOWN_TIMEOUT_SECONDS",
    "BreakdownArtifactPayload",
    "BreakdownPipelineService",
    "HookAnalysis",
    "PacingRhythm",
    "ParameterizableVariable",
    "ProductionMethod",
    "ShotBreakdownItem",
    "ShotBreakdownResult",
    "ZoomHistoryEntry",
    "build_breakdown_prompt",
    "extract_breakdown_from_outputs",
]
