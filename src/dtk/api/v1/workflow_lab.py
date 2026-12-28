"""REST endpoints for the internal R&D ACP Video Workflow Lab.

Mounted under ``/api/v1/workflow-lab`` and gated behind ``manage_pool``.
The entire ``/api/v1/workflow-lab`` prefix is permanently excluded from
``api.public_endpoints``.
"""

from __future__ import annotations

import mimetypes
import uuid
from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Path, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from dtk.api.deps import Principal
from dtk.api.routes.openapi import ACCEPTED_RESPONSES, CREATED_RESPONSES, I18N_KEY
from dtk.api.routes.support import manage_pool, ok
from dtk.core.config import BootstrapSettings
from dtk.core.errors import InvalidParam, NotFound
from dtk.core.types import Platform
from dtk.db.models import (
    WORKFLOW_LAB_STAGE_STATUSES,
    ArchivedContent,
    MediaDownload,
    WorkflowLabItem,
)
from dtk.services import download_requests
from dtk.workflow_lab.breakdown import BreakdownPipelineService
from dtk.workflow_lab.capability_scanner import VideoMakerCapabilityScanner
from dtk.workflow_lab.frames import resolve_frame_file
from dtk.workflow_lab.media import (
    cleanup_workspace,
    find_download_video_relative_path,
    resolve_workspace_dir,
    workspace_relative_dir,
)
from dtk.workflow_lab.skill_studio import SkillDraftFile, SkillStudioService
from dtk.workflow_lab.transcript import TranscriptPipelineService, TranscriptResult

router = APIRouter(prefix="/api/v1/workflow-lab", tags=["workflow_lab"])

ITEM_ID_PATH = Path(description="UUID of the Workflow Lab item.")
FRAME_FILENAME_PATH = Path(
    description="Filename of overview_grid.jpg or an extracted keyframe image.",
)


class WorkflowLabItemCreateRequest(BaseModel):
    """Payload to register a video in Workflow Lab from a download or post link."""

    download_id: uuid.UUID | None = Field(
        default=None,
        description="UUID of an existing MediaDownload record containing the watermark-free video.",
    )
    source_url: str | None = Field(
        default=None,
        description="Douyin or TikTok post link used to locate or trigger a watermark-free download.",
    )
    platform: Platform | None = Field(
        default=None,
        description="Target platform when identifying a post by platform and content_id.",
    )
    content_id: str | None = Field(
        default=None,
        description="Platform post identifier when creating without a download_id or source_url.",
    )
    title: str | None = Field(
        default=None,
        description="Optional title override for the Workflow Lab item.",
    )
    author: str | None = Field(
        default=None,
        description="Optional author name override for the Workflow Lab item.",
    )


class WorkflowLabTranscribeRequest(BaseModel):
    """Payload to start Stage 1 ACP multimodal timestamped transcript export."""

    agent_id: str = Field(
        description="Identifier of the local ACP agent (built-in or custom) to run Stage 1.",
    )
    force: bool = Field(
        default=False,
        description="Re-run Stage 1 even if a previous transcript already exists or stalled.",
    )


class WorkflowLabAnalyzeFramesRequest(BaseModel):
    """Payload to start Stage 2 Agentic dynamic frame breakdown analysis."""

    agent_id: str = Field(
        description="Identifier of the local ACP agent (built-in or custom) to run Stage 2.",
    )
    force: bool = Field(
        default=False,
        description="Re-run Stage 2 even if a previous breakdown already exists or stalled.",
    )


class WorkflowLabGenerateSkillRequest(BaseModel):
    """Payload to start Stage 3 capability alignment and director skill draft generation."""

    agent_id: str = Field(
        description="Identifier of the local ACP agent (built-in or custom) to run Stage 3.",
    )
    force: bool = Field(
        default=False,
        description="Re-run Stage 3 even if a previous skill draft already exists or stalled.",
    )
    target_slug: str | None = Field(
        default=None,
        description="Optional kebab-case slug override for the generated director skill.",
    )


class WorkflowLabSkillDraftUpdateRequest(BaseModel):
    """Payload to save manual edits to a director skill draft and run static validation."""

    slug: str | None = Field(
        default=None,
        description="Optional expected skill slug verified against SKILL.md frontmatter name.",
    )
    files: list[SkillDraftFile] = Field(
        description="Complete list of relative text files composing the director skill draft.",
    )


def _service(request: Request) -> TranscriptPipelineService:
    service: TranscriptPipelineService = request.app.state.workflow_lab_transcripts
    return service


def _breakdown_service(request: Request) -> BreakdownPipelineService:
    service: BreakdownPipelineService = request.app.state.workflow_lab_breakdown
    return service


def _capability_scanner(request: Request) -> VideoMakerCapabilityScanner:
    scanner: VideoMakerCapabilityScanner = request.app.state.workflow_lab_capability_scanner
    return scanner


def _skill_studio_service(request: Request) -> SkillStudioService:
    service: SkillStudioService = request.app.state.workflow_lab_skill_studio
    return service


def _serialize_item(item: WorkflowLabItem) -> dict[str, Any]:
    breakdown_error: str | None = None
    if isinstance(item.breakdown_json, dict):
        raw_err = item.breakdown_json.get("error")
        if isinstance(raw_err, str) and raw_err:
            breakdown_error = raw_err
    skill_error: str | None = None
    if isinstance(item.skill_draft_json, dict):
        raw_skill_err = item.skill_draft_json.get("error")
        if isinstance(raw_skill_err, str) and raw_skill_err:
            skill_error = raw_skill_err
    return {
        "id": str(item.id),
        "download_id": str(item.download_id) if item.download_id else None,
        "platform": item.platform,
        "content_id": item.content_id,
        "source_url": item.source_url,
        "title": item.title,
        "author": item.author,
        "post_metadata": item.post_metadata,
        "media_path": item.media_path,
        "media_ready": bool(item.media_path),
        "workspace_dir": item.workspace_dir,
        "media_probe": item.media_probe_json,
        "acp_agent_id": item.acp_agent_id,
        "active_acp_session_id": item.active_acp_session_id,
        "transcript_status": item.transcript_status,
        "breakdown_status": item.breakdown_status,
        "skill_status": item.skill_status,
        "transcript_error": item.transcript_error,
        "breakdown_error": breakdown_error,
        "skill_error": skill_error,
        "transcript": item.transcript_json,
        "breakdown": item.breakdown_json,
        "capability_gap": item.capability_gap_json,
        "skill_draft": item.skill_draft_json,
        "created_by": str(item.created_by) if item.created_by else None,
        "created_at": item.created_at.isoformat() if item.created_at else None,
        "updated_at": item.updated_at.isoformat() if item.updated_at else None,
    }


def _metadata_from_archive(archived: ArchivedContent | None) -> dict[str, Any] | None:
    if archived is None:
        return None
    return {
        "description": archived.description,
        "duration_ms": archived.duration_ms,
        "author_uid": archived.author_uid,
        "author_nickname": archived.author_nickname,
        "music_id": archived.music_id,
        "music_title": archived.music_title,
        "tags": list(archived.tags or []),
        "location": archived.location,
        "cover_url": archived.cover_url,
        "orientation": archived.orientation,
        "resolution_class": archived.resolution_class,
    }


async def _find_latest_completed_download(
    db: AsyncSession,
    *,
    platform: str,
    content_id: str,
) -> tuple[MediaDownload, str] | None:
    stmt = (
        select(MediaDownload)
        .where(
            MediaDownload.platform == platform,
            MediaDownload.content_id == content_id,
            MediaDownload.state.in_(("done", "partial")),
            MediaDownload.files_removed_at.is_(None),
        )
        .order_by(MediaDownload.finished_at.desc(), MediaDownload.created_at.desc())
        .limit(10)
    )
    result = await db.execute(stmt)
    for candidate in result.scalars().all():
        video_rel = find_download_video_relative_path(candidate)
        if video_rel is not None:
            return candidate, video_rel
    return None


async def _get_item_or_404(db: AsyncSession, item_id: uuid.UUID) -> WorkflowLabItem:
    item = await db.get(WorkflowLabItem, item_id)
    if item is None:
        raise NotFound("Workflow Lab item not found", details={"item_id": str(item_id)})
    return item


@router.post(
    "/items",
    summary="Create a Workflow Lab item",
    status_code=201,
    openapi_extra={I18N_KEY: "workflow_lab_items_create", **CREATED_RESPONSES},
)
async def create_workflow_lab_item(
    request: Request,
    body: WorkflowLabItemCreateRequest,
    principal: Principal = Depends(manage_pool),
) -> Any:
    """Create a Workflow Lab item from an existing download or a Douyin/TikTok post link.

    When ``download_id`` is supplied, the item binds directly to that stored media
    download. When ``source_url`` (or ``platform`` and ``content_id``) is supplied,
    any existing completed download on disk is reused; otherwise a download job is
    enqueued through the configured media downloader.
    """
    db: AsyncSession = request.state.db
    settings: BootstrapSettings = request.app.state.settings

    download: MediaDownload | None = None
    download_id: uuid.UUID | None = None
    platform_str: str
    content_id_str: str
    source_url: str | None = body.source_url.strip() if body.source_url else None
    media_path: str | None = None

    if body.download_id is not None:
        download = await db.get(MediaDownload, body.download_id)
        if download is None:
            raise NotFound(
                "referenced media download not found",
                details={"download_id": str(body.download_id)},
            )
        download_id = download.id
        platform_str = str(download.platform)
        content_id_str = str(download.content_id)
        media_path = find_download_video_relative_path(download)
    else:
        target_platform, target_content_id = download_requests.resolve_target(
            url=source_url,
            platform=body.platform,
            content_id=body.content_id,
        )
        platform_str = target_platform.value
        content_id_str = target_content_id

        existing_match = await _find_latest_completed_download(
            db,
            platform=platform_str,
            content_id=content_id_str,
        )
        if existing_match is not None:
            download, media_path = existing_match
            download_id = download.id
        else:
            started = await download_requests.start(
                db,
                config=request.app.state.config,
                downloader_configured=bool(settings.downloader_url),
                url=source_url,
                platform=target_platform,
                content_id=target_content_id,
                requested_by=principal.api_key_id,
            )
            download_id = started.download_id
            download = await db.get(MediaDownload, download_id)
            if download is not None:
                media_path = find_download_video_relative_path(download)

    archived = await db.get(ArchivedContent, (platform_str, content_id_str))
    title = (
        body.title.strip()
        if body.title is not None
        else (archived.title if archived and archived.title else "")
    )
    author = (
        body.author.strip()
        if body.author is not None
        else (archived.author_nickname if archived else None)
    )
    if not source_url and archived is not None and archived.web_url:
        source_url = archived.web_url

    item_id = uuid.uuid4()
    now = datetime.now(UTC)
    item = WorkflowLabItem(
        id=item_id,
        download_id=download_id,
        platform=platform_str,
        content_id=content_id_str,
        source_url=source_url,
        title=title,
        author=author,
        post_metadata=_metadata_from_archive(archived),
        media_path=media_path,
        workspace_dir=workspace_relative_dir(item_id),
        transcript_status="idle",
        breakdown_status="idle",
        skill_status="idle",
        created_by=principal.user_id,
        created_at=now,
        updated_at=now,
    )
    db.add(item)
    await db.commit()
    await db.refresh(item)
    return ok(request, _serialize_item(item), status_code=201)


@router.get(
    "/items",
    summary="List Workflow Lab items",
    openapi_extra={I18N_KEY: "workflow_lab_items_list"},
)
async def list_workflow_lab_items(
    request: Request,
    limit: int = Query(
        default=20,
        ge=1,
        le=100,
        description="Maximum number of Workflow Lab items to return.",
    ),
    offset: int = Query(
        default=0,
        ge=0,
        description="Number of newest items to skip for pagination.",
    ),
    platform: Literal["douyin", "tiktok", "local"] | None = Query(
        default=None,
        description="Filter Workflow Lab items by source platform.",
    ),
    transcript_status: str | None = Query(
        default=None,
        description="Filter Workflow Lab items by Stage 1 transcript status.",
    ),
    principal: Principal = Depends(manage_pool),
) -> Any:
    """List Workflow Lab items newest first with optional platform and status filters."""
    _ = principal
    if transcript_status is not None and transcript_status not in WORKFLOW_LAB_STAGE_STATUSES:
        raise InvalidParam(
            "invalid transcript_status filter",
            details={"field": "transcript_status", "allowed": list(WORKFLOW_LAB_STAGE_STATUSES)},
        )

    db: AsyncSession = request.state.db
    stmt = select(WorkflowLabItem)
    count_stmt = select(func.count()).select_from(WorkflowLabItem)
    if platform is not None:
        stmt = stmt.where(WorkflowLabItem.platform == platform)
        count_stmt = count_stmt.where(WorkflowLabItem.platform == platform)
    if transcript_status is not None:
        stmt = stmt.where(WorkflowLabItem.transcript_status == transcript_status)
        count_stmt = count_stmt.where(WorkflowLabItem.transcript_status == transcript_status)

    stmt = stmt.order_by(WorkflowLabItem.created_at.desc()).offset(offset).limit(limit)
    rows = list((await db.execute(stmt)).scalars().all())
    total = int((await db.execute(count_stmt)).scalar_one())
    return ok(
        request,
        {
            "items": [_serialize_item(row) for row in rows],
            "total": total,
            "limit": limit,
            "offset": offset,
        },
    )


@router.get(
    "/items/{item_id}",
    summary="Get a Workflow Lab item",
    openapi_extra={I18N_KEY: "workflow_lab_items_get"},
)
async def get_workflow_lab_item(
    request: Request,
    item_id: uuid.UUID = ITEM_ID_PATH,
    principal: Principal = Depends(manage_pool),
) -> Any:
    """Fetch full details for one Workflow Lab item, including media probe and transcript.

    If the item was created while a download was still in progress, this call
    automatically refreshes ``media_path`` once the linked download completes.
    """
    _ = principal
    db: AsyncSession = request.state.db
    item = await _get_item_or_404(db, item_id)
    if item.media_path is None and item.download_id is not None:
        resolved = await _service(request).resolve_item_media_path(db, item)
        if resolved:
            await db.commit()
            await db.refresh(item)
    return ok(request, _serialize_item(item))


@router.delete(
    "/items/{item_id}",
    summary="Delete a Workflow Lab item",
    openapi_extra={I18N_KEY: "workflow_lab_items_delete"},
)
async def delete_workflow_lab_item(
    request: Request,
    item_id: uuid.UUID = ITEM_ID_PATH,
    principal: Principal = Depends(manage_pool),
) -> Any:
    """Delete a Workflow Lab item and clean up its isolated workspace directory.

    Any in-flight Stage 1 transcription task and active ACP session are cancelled
    first. The original downloaded video under ``media_downloads`` is preserved.
    """
    _ = principal
    db: AsyncSession = request.state.db
    item = await _get_item_or_404(db, item_id)

    service = _service(request)
    breakdown_service = _breakdown_service(request)
    skill_studio_service = _skill_studio_service(request)
    await skill_studio_service.cancel_item(item.id, session_id=item.active_acp_session_id)
    await breakdown_service.cancel_item(item.id, session_id=item.active_acp_session_id)
    await service.cancel_item(item.id, session_id=item.active_acp_session_id)
    cleanup_workspace(service.data_dir, item.workspace_dir)

    await db.delete(item)
    await db.commit()
    return ok(request, {"id": str(item_id), "deleted": True})


@router.post(
    "/items/{item_id}/transcribe",
    summary="Start Stage 1 ACP transcription",
    status_code=202,
    openapi_extra={I18N_KEY: "workflow_lab_items_transcribe", **ACCEPTED_RESPONSES},
)
async def start_workflow_lab_transcription(
    request: Request,
    body: WorkflowLabTranscribeRequest,
    item_id: uuid.UUID = ITEM_ID_PATH,
    principal: Principal = Depends(manage_pool),
) -> Any:
    """Start Stage 1 ACP multimodal timestamped transcript export asynchronously.

    Runs ffprobe and mono audio extraction in the item's isolated workspace,
    then launches the selected ACP agent. Subscribe to live progress via
    ``GET /api/v1/workflow-lab/acp/sessions/{active_acp_session_id}/events``.
    """
    _ = principal
    db: AsyncSession = request.state.db
    item = await _get_item_or_404(db, item_id)
    if _breakdown_service(request).is_running(item.id) or item.breakdown_status in (
        "pending",
        "running",
    ):
        raise InvalidParam(
            "cannot run Stage 1 transcription while Stage 2 frame breakdown is in progress",
            details={"item_id": str(item.id), "breakdown_status": item.breakdown_status},
        )
    if _skill_studio_service(request).is_running(item.id) or item.skill_status in (
        "pending",
        "running",
    ):
        raise InvalidParam(
            "cannot run Stage 1 transcription while Stage 3 skill generation is in progress",
            details={"item_id": str(item.id), "skill_status": item.skill_status},
        )
    updated = await _service(request).start_transcription(
        db,
        item,
        agent_id=body.agent_id,
        force=body.force,
    )
    return ok(request, _serialize_item(updated), status_code=202)


@router.put(
    "/items/{item_id}/transcript",
    summary="Update Stage 1 transcript manually",
    openapi_extra={I18N_KEY: "workflow_lab_items_transcript_update"},
)
async def update_workflow_lab_transcript(
    request: Request,
    body: TranscriptResult,
    item_id: uuid.UUID = ITEM_ID_PATH,
    principal: Principal = Depends(manage_pool),
) -> Any:
    """Validate and save manual edits to an item's Stage 1 timestamped transcript.

    Persists the revised transcript JSON to the database and synchronizes
    ``transcript.json`` in the item workspace so Stage 2 reads the edited version.
    """
    _ = principal
    db: AsyncSession = request.state.db
    item = await _get_item_or_404(db, item_id)
    if _breakdown_service(request).is_running(item.id) or item.breakdown_status in (
        "pending",
        "running",
    ):
        raise InvalidParam(
            "cannot edit transcript while Stage 2 frame breakdown is in progress",
            details={"item_id": str(item.id), "breakdown_status": item.breakdown_status},
        )
    if _skill_studio_service(request).is_running(item.id) or item.skill_status in (
        "pending",
        "running",
    ):
        raise InvalidParam(
            "cannot edit transcript while Stage 3 skill generation is in progress",
            details={"item_id": str(item.id), "skill_status": item.skill_status},
        )
    updated = await _service(request).save_manual_transcript(db, item, body)
    return ok(request, _serialize_item(updated))


@router.post(
    "/items/{item_id}/analyze-frames",
    summary="Start Stage 2 Agentic frame breakdown",
    status_code=202,
    openapi_extra={I18N_KEY: "workflow_lab_items_analyze_frames", **ACCEPTED_RESPONSES},
)
async def start_workflow_lab_frame_analysis(
    request: Request,
    body: WorkflowLabAnalyzeFramesRequest,
    item_id: uuid.UUID = ITEM_ID_PATH,
    principal: Principal = Depends(manage_pool),
) -> Any:
    """Start Stage 2 Agentic dynamic frame breakdown asynchronously.

    Requires a completed Stage 1 transcript. Generates an overview contact sheet,
    injects a scoped loopback HTTP MCP frame-extraction server into the ACP
    session, and lets the agent dynamically zoom into hooks, transitions, and
    climax moments before submitting a shot-by-shot production breakdown.
    """
    _ = principal
    db: AsyncSession = request.state.db
    item = await _get_item_or_404(db, item_id)
    if _skill_studio_service(request).is_running(item.id) or item.skill_status in (
        "pending",
        "running",
    ):
        raise InvalidParam(
            "cannot run Stage 2 frame breakdown while Stage 3 skill generation is in progress",
            details={"item_id": str(item.id), "skill_status": item.skill_status},
        )
    stage1_running = _service(request).is_running(item.id)
    updated = await _breakdown_service(request).start_breakdown(
        db,
        item,
        agent_id=body.agent_id,
        force=body.force,
        stage1_running=stage1_running,
    )
    return ok(request, _serialize_item(updated), status_code=202)


@router.get(
    "/items/{item_id}/frames/{filename}",
    summary="Fetch a Workflow Lab frame image",
    openapi_extra={I18N_KEY: "workflow_lab_items_frame_get"},
)
async def get_workflow_lab_frame(
    request: Request,
    item_id: uuid.UUID = ITEM_ID_PATH,
    filename: str = FRAME_FILENAME_PATH,
    principal: Principal = Depends(manage_pool),
) -> FileResponse:
    """Fetch ``overview_grid.jpg`` or an extracted keyframe image from the item workspace.

    Strictly validates ``filename`` against workspace containment rules so
    callers cannot traverse outside the item's frame directory.
    """
    _ = principal
    db: AsyncSession = request.state.db
    item = await _get_item_or_404(db, item_id)
    workspace_dir = resolve_workspace_dir(_service(request).data_dir, item.workspace_dir)
    frame_path = resolve_frame_file(workspace_dir, filename)
    media_type = mimetypes.guess_type(frame_path.name)[0] or "image/jpeg"
    return FileResponse(
        path=frame_path,
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=3600"},
    )


@router.get(
    "/capabilities",
    summary="Inspect video_maker capability catalog",
    openapi_extra={I18N_KEY: "workflow_lab_capabilities_get"},
)
async def get_workflow_lab_capabilities(
    request: Request,
    refresh: bool = Query(
        default=False,
        description="Bypass the in-memory cache and rescan the configured video_maker repository.",
    ),
    principal: Principal = Depends(manage_pool),
) -> Any:
    """Return a read-only snapshot of ``video_maker`` skills, MCP tools, and video modes.

    When ``DTK_VIDEO_MAKER_REPO_PATH`` is absent or unmounted, returns the
    built-in baseline capability snapshot without raising an error.
    """
    _ = principal
    snapshot = _capability_scanner(request).get_snapshot(refresh=refresh)
    return ok(request, snapshot.model_dump())


@router.post(
    "/items/{item_id}/generate-skill",
    summary="Start Stage 3 skill draft generation",
    status_code=202,
    openapi_extra={I18N_KEY: "workflow_lab_items_generate_skill", **ACCEPTED_RESPONSES},
)
async def start_workflow_lab_skill_generation(
    request: Request,
    body: WorkflowLabGenerateSkillRequest,
    item_id: uuid.UUID = ITEM_ID_PATH,
    principal: Principal = Depends(manage_pool),
) -> Any:
    """Start Stage 3 ACP capability alignment and director skill draft generation asynchronously.

    Requires completed Stage 1 transcript and Stage 2 shot breakdown. Aligns the
    breakdown against the read-only ``video_maker`` capability catalog, generates
    copy-ready Plane gap cards and a parameterized director skill draft, and
    executes static validation automatically.
    """
    _ = principal
    db: AsyncSession = request.state.db
    item = await _get_item_or_404(db, item_id)
    updated = await _skill_studio_service(request).start_generation(
        db,
        item,
        agent_id=body.agent_id,
        force=body.force,
        target_slug=body.target_slug,
        stage1_running=_service(request).is_running(item.id),
        stage2_running=_breakdown_service(request).is_running(item.id),
    )
    return ok(request, _serialize_item(updated), status_code=202)


@router.put(
    "/items/{item_id}/skill-draft",
    summary="Update and validate skill draft",
    openapi_extra={I18N_KEY: "workflow_lab_items_skill_draft_update"},
)
async def update_workflow_lab_skill_draft(
    request: Request,
    body: WorkflowLabSkillDraftUpdateRequest,
    item_id: uuid.UUID = ITEM_ID_PATH,
    principal: Principal = Depends(manage_pool),
) -> Any:
    """Save online edits to a director skill draft and return live static validation.

    Persists the edited files to the database and item workspace while running
    the ``video_maker``-aligned static validator on every save.
    """
    _ = principal
    db: AsyncSession = request.state.db
    item = await _get_item_or_404(db, item_id)
    updated = await _skill_studio_service(request).save_skill_draft(
        db,
        item,
        files=body.files,
        slug=body.slug,
    )
    return ok(request, _serialize_item(updated))


@router.get(
    "/items/{item_id}/skill-draft.zip",
    summary="Download validated skill draft ZIP",
    openapi_extra={I18N_KEY: "workflow_lab_items_skill_draft_zip"},
)
async def download_workflow_lab_skill_draft_zip(
    request: Request,
    item_id: uuid.UUID = ITEM_ID_PATH,
    principal: Principal = Depends(manage_pool),
) -> Response:
    """Export a validated director skill draft as a ``<slug>/...`` ZIP archive.

    Re-runs static validation before packing and rejects invalid drafts with
    HTTP 400 and structured issue diagnostics.
    """
    _ = principal
    db: AsyncSession = request.state.db
    item = await _get_item_or_404(db, item_id)
    filename, zip_bytes = _skill_studio_service(request).export_skill_zip(item)
    return Response(
        content=zip_bytes,
        media_type="application/zip",
        headers={
            "Content-Disposition": f'attachment; filename="{filename}"',
            "Cache-Control": "no-store",
        },
    )


__all__ = ["router"]
