"""Stage 3 ACP capability alignment and director skill draft studio service.

Combines confirmed Stage 1 transcripts, Stage 2 shot-by-shot breakdowns, and a
read-only ``video_maker`` capability catalog snapshot to drive an ACP agent that
produces:
1. A structured ``capability_mapping`` listing reusable ``video_maker`` skills,
   MCP tools, and input modes alongside prioritized ``gaps[]`` with copy-ready
   Plane issue Markdown cards.
2. A parameterized director skill draft bundle (``SKILL.md`` +
   ``references/shot-blueprint.md``, ``references/prompt-templates.md``,
   ``references/audio-pacing.md``) validated against ``video_maker`` static
   rules, editable online, and exportable as a ``<slug>/...`` ZIP archive.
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
from typing import Any, Final, Literal

from pydantic import BaseModel, Field, ValidationError
from sqlalchemy.ext.asyncio import AsyncSession

from dtk.core.db import session_scope
from dtk.core.errors import InvalidParam
from dtk.core.logging import get_logger
from dtk.db.models import WorkflowLabItem
from dtk.workflow_lab.acp.engine import AcpSessionManager
from dtk.workflow_lab.acp.protocol import PermissionPolicy, PromptInput, TextInput
from dtk.workflow_lab.capability_scanner import (
    CapabilityCatalogSnapshot,
    CatalogSource,
    VideoMakerCapabilityScanner,
)
from dtk.workflow_lab.media import atomic_write_json, resolve_workspace_dir
from dtk.workflow_lab.skill_validator import (
    SkillFileInput,
    SkillValidationError,
    SkillValidationReport,
    build_skill_zip_bytes,
    evaluate_skill_files,
    validate_slug,
)
from dtk.workflow_lab.transcript import ERROR_TEXT_MAX_LEN, _extract_json_candidates

log = get_logger(__name__)

DEFAULT_SKILL_TIMEOUT_SECONDS: Final[float] = 300.0
CAPABILITY_CATALOG_FILENAME: Final[str] = "capability_catalog.json"
CAPABILITY_GAP_FILENAME: Final[str] = "capability_gap.json"
SKILL_DRAFT_FILENAME: Final[str] = "skill_draft.json"
SKILL_STUDIO_OUTPUT_FILENAME: Final[str] = "skill_studio_output.json"

RECOMMENDED_SKILL_FILES: Final[tuple[str, ...]] = (
    "SKILL.md",
    "references/shot-blueprint.md",
    "references/prompt-templates.md",
    "references/audio-pacing.md",
)

GapPriority = Literal["high", "medium", "low"]
SessionFactory = Callable[[], AbstractAsyncContextManager[AsyncSession]]


class CapabilityReuseItem(BaseModel):
    """Mapping from one production stage or shot group to existing video_maker capabilities."""

    stage_or_shot: str = Field(
        description="Production stage or shot range (e.g. 'Shot 1-2 Opening Hook').",
    )
    production_requirement: str = Field(
        description="Required visual, audio, or editorial production effect.",
    )
    video_maker_capability: str = Field(
        description="Existing video_maker capability that satisfies this requirement.",
    )
    matched_skills: list[str] = Field(
        default_factory=list,
        description="Reusable video_maker skill slugs matched from the catalog.",
    )
    matched_mcp_tools: list[str] = Field(
        default_factory=list,
        description="Reusable video_maker MCP tool names matched from the catalog.",
    )
    recommended_input_mode: str = Field(
        default="",
        description="Recommended generation mode (text, first_frame, first_last, reference, blender_3d, studio_multitrack).",
    )
    notes: str = Field(
        default="",
        description="Implementation notes or caveats when reusing this capability.",
    )


class CapabilityGapItem(BaseModel):
    """One missing or insufficient video_maker capability blocking full reproduction."""

    gap_id: str = Field(
        description="Short kebab-case identifier for this capability gap.",
    )
    capability_name: str = Field(
        description="Name of the missing video_maker platform capability.",
    )
    blocked_effect: str = Field(
        description="Concrete production effect blocked or degraded by this gap.",
    )
    affected_shots: list[int] = Field(
        default_factory=list,
        description="1-based shot indices affected by this gap.",
    )
    priority: GapPriority = Field(
        default="medium",
        description="Engineering priority for closing this gap (high, medium, low).",
    )
    minimal_evolution_proposal: str = Field(
        description="Minimal engineering change proposal to close the gap in video_maker.",
    )
    plane_issue_markdown: str = Field(
        description="Copy-ready Plane issue Markdown card describing background, gap, minimal scope, and acceptance criteria.",
    )


class CapabilityMappingResult(BaseModel):
    """Complete capability alignment and gap report persisted in ``capability_gap_json``."""

    summary: str = Field(
        description="Executive summary of reuse coverage versus missing platform capabilities.",
    )
    reusable_capabilities: list[CapabilityReuseItem] = Field(
        default_factory=list,
        description="Production stages directly covered by existing video_maker capabilities.",
    )
    gaps: list[CapabilityGapItem] = Field(
        default_factory=list,
        description="Structured capability gaps with copy-ready Plane issue Markdown cards.",
    )
    catalog_source: CatalogSource = Field(
        description="Source of the video_maker capability snapshot used for alignment.",
    )
    catalog_scanned_at: str = Field(
        description="UTC ISO-8601 timestamp when the capability snapshot was captured.",
    )


class SkillDraftFile(BaseModel):
    """One editable text file inside a director skill draft."""

    path: str = Field(
        description="Relative POSIX path inside the skill package (e.g. SKILL.md or references/shot-blueprint.md).",
    )
    content: str = Field(
        description="Full UTF-8 text content of the file.",
    )


class SkillDraftArtifactPayload(BaseModel):
    """Persisted Stage 3 skill draft payload stored in ``WorkflowLabItem.skill_draft_json``."""

    slug: str | None = Field(default=None, description="Skill slug identifier.")
    title: str | None = Field(default=None, description="Human-readable skill title.")
    description: str | None = Field(default=None, description="Skill frontmatter description.")
    category: str | None = Field(default=None, description="Skill category.")
    files: list[SkillDraftFile] = Field(
        default_factory=list,
        description="Editable text files composing the director skill draft.",
    )
    validation: SkillValidationReport | None = Field(
        default=None,
        description="Latest static validation report aligned with video_maker rules.",
    )
    generated_at: str | None = Field(
        default=None,
        description="UTC ISO-8601 timestamp when the draft was generated by ACP.",
    )
    updated_at: str | None = Field(
        default=None,
        description="UTC ISO-8601 timestamp of the latest generation or manual edit.",
    )
    error: str | None = Field(
        default=None,
        description="Last Stage 3 error message when skill_status is failed.",
    )


class _RawCapabilityMapping(BaseModel):
    summary: str
    reusable_capabilities: list[CapabilityReuseItem] = Field(default_factory=list)
    gaps: list[CapabilityGapItem] = Field(default_factory=list)


class _RawSkillDraft(BaseModel):
    slug: str | None = None
    files: list[SkillDraftFile] = Field(min_length=1)


class _RawSkillStudioOutput(BaseModel):
    capability_mapping: _RawCapabilityMapping
    skill_draft: _RawSkillDraft


def _build_stage3_prompt(
    *,
    post_meta: dict[str, Any],
    transcript_json: dict[str, Any],
    breakdown_json: dict[str, Any],
    catalog: CapabilityCatalogSnapshot,
    target_slug: str | None,
) -> str:
    slug_instruction = (
        f"Use the exact skill slug '{target_slug}' in SKILL.md frontmatter 'name' and skill_draft.slug."
        if target_slug
        else "Choose a concise, descriptive kebab-case skill slug matching ^[a-z0-9]+(-[a-z0-9]+)*$ (<= 64 chars, never public/system/import/validate)."
    )
    recommended = ", ".join(RECOMMENDED_SKILL_FILES)
    return (
        "You are a senior AI video workflow architect and director-skill author.\n"
        "Your task is Stage 3 of the internal R&D Video Workflow Lab:\n"
        "1. Align the Stage 1 transcript and Stage 2 shot-by-shot production breakdown against the\n"
        "   existing read-only video_maker platform capability catalog below.\n"
        "2. Produce a structured capability_mapping separating reusable capabilities from concrete gaps\n"
        "   (each gap must include a copy-ready Plane issue Markdown card).\n"
        "3. Distill the reference video's production recipe into a parameterized, case-agnostic\n"
        "   director skill package (do NOT hardcode specific brand names, people, or one-off products;\n"
        "   turn them into reusable parameter slots).\n\n"
        "Strict video_maker static skill validation rules:\n"
        f"- {slug_instruction}\n"
        "- Root must include SKILL.md starting with YAML frontmatter (--- ... ---) containing non-empty\n"
        "  'name' (matching the slug) and 'description' (<= 1024 chars), plus optional 'title' and 'category'.\n"
        f"- Recommended files: {recommended}.\n"
        "  * SKILL.md: trigger scenarios, non-negotiable director rules, and phased orchestration.\n"
        "  * references/shot-blueprint.md: parameterized shot slots, duration, framing, and camera movement rules.\n"
        "  * references/prompt-templates.md: image/video prompt formulas and anti-AI-slop visual constraints.\n"
        "  * references/audio-pacing.md: voiceover pacing, BGM beat-sync cues, and subtitle cadence.\n"
        "- All attachment paths must be POSIX relative under references/, scripts/, or templates/ (no '..', no leading '/', no dotfiles).\n\n"
        f"Output contract: Write the final JSON object to '{SKILL_STUDIO_OUTPUT_FILENAME}' in the current\n"
        "workspace directory OR return it directly as a single JSON code block with this exact shape:\n"
        "{\n"
        '  "capability_mapping": {\n'
        '    "summary": "...",\n'
        '    "reusable_capabilities": [\n'
        "      {\n"
        '        "stage_or_shot": "...",\n'
        '        "production_requirement": "...",\n'
        '        "video_maker_capability": "...",\n'
        '        "matched_skills": ["..."],\n'
        '        "matched_mcp_tools": ["..."],\n'
        '        "recommended_input_mode": "first_frame",\n'
        '        "notes": "..."\n'
        "      }\n"
        "    ],\n"
        '    "gaps": [\n'
        "      {\n"
        '        "gap_id": "gap-example",\n'
        '        "capability_name": "...",\n'
        '        "blocked_effect": "...",\n'
        '        "affected_shots": [1, 2],\n'
        '        "priority": "high",\n'
        '        "minimal_evolution_proposal": "...",\n'
        '        "plane_issue_markdown": "## Background\\n..."\n'
        "      }\n"
        "    ]\n"
        "  },\n"
        '  "skill_draft": {\n'
        '    "slug": "example-director",\n'
        '    "files": [\n'
        '      {"path": "SKILL.md", "content": "---\\nname: example-director\\ndescription: ...\\n---\\n..."},\n'
        '      {"path": "references/shot-blueprint.md", "content": "..."},\n'
        '      {"path": "references/prompt-templates.md", "content": "..."},\n'
        '      {"path": "references/audio-pacing.md", "content": "..."}\n'
        "    ]\n"
        "  }\n"
        "}\n\n"
        "=== VIDEO_MAKER CAPABILITY CATALOG (READ-ONLY) ===\n"
        f"{catalog.to_prompt_context()}\n\n"
        "=== SOURCE POST METADATA ===\n"
        f"{json.dumps(post_meta, ensure_ascii=False, indent=2)}\n\n"
        "=== STAGE 1 CONFIRMED TRANSCRIPT ===\n"
        f"{json.dumps(transcript_json, ensure_ascii=False, indent=2)}\n\n"
        "=== STAGE 2 SHOT BREAKDOWN ===\n"
        f"{json.dumps(breakdown_json, ensure_ascii=False, indent=2)}\n"
    )


def _parse_stage3_output(
    *,
    workspace_dir: Path,
    reply_text: str,
) -> _RawSkillStudioOutput:
    output_file = workspace_dir / SKILL_STUDIO_OUTPUT_FILENAME
    last_error: Exception | None = None

    if output_file.is_file():
        try:
            raw_obj = json.loads(output_file.read_text(encoding="utf-8"))
            return _RawSkillStudioOutput.model_validate(raw_obj)
        except (OSError, json.JSONDecodeError, ValidationError) as exc:
            last_error = exc

    for candidate in _extract_json_candidates(reply_text):
        try:
            raw_obj = json.loads(candidate)
            return _RawSkillStudioOutput.model_validate(raw_obj)
        except (json.JSONDecodeError, ValidationError) as exc:
            last_error = exc

    detail = f": {last_error}" if last_error is not None else ""
    raise InvalidParam(
        f"ACP agent did not return a valid Stage 3 skill studio JSON payload{detail}"
    )


class SkillStudioService:
    """Async orchestrator for Stage 3 capability alignment, skill editing, and ZIP export."""

    def __init__(
        self,
        acp_manager: AcpSessionManager,
        capability_scanner: VideoMakerCapabilityScanner,
        *,
        data_dir: str | Path,
        skill_timeout_seconds: float = DEFAULT_SKILL_TIMEOUT_SECONDS,
        session_factory: SessionFactory | None = None,
    ) -> None:
        self.acp_manager = acp_manager
        self.capability_scanner = capability_scanner
        self.data_dir = Path(data_dir)
        self.skill_timeout_seconds = skill_timeout_seconds
        self._session_factory: SessionFactory = session_factory or session_scope
        self._tasks: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._lock = asyncio.Lock()

    def is_running(self, item_id: uuid.UUID) -> bool:
        """Return True if a Stage 3 background task is active for ``item_id``."""
        task = self._tasks.get(item_id)
        return task is not None and not task.done()

    async def start_generation(
        self,
        db: AsyncSession,
        item: WorkflowLabItem,
        *,
        agent_id: str,
        force: bool = False,
        target_slug: str | None = None,
        stage1_running: bool = False,
        stage2_running: bool = False,
    ) -> WorkflowLabItem:
        """Validate prerequisites, mark skill_status pending, and launch Stage 3 ACP run."""
        await self.acp_manager.agent_store.get_agent(agent_id)

        validated_target_slug: str | None = None
        if target_slug is not None and target_slug.strip():
            try:
                validated_target_slug = validate_slug(target_slug)
            except SkillValidationError as exc:
                raise InvalidParam(
                    exc.message,
                    details={
                        "code": exc.code,
                        "issues": [issue.model_dump() for issue in exc.issues],
                    },
                ) from exc

        async with self._lock:
            if stage1_running or item.transcript_status in ("pending", "running"):
                raise InvalidParam(
                    "Stage 1 transcription is still running for this item",
                    details={"item_id": str(item.id)},
                )
            if stage2_running or item.breakdown_status in ("pending", "running"):
                raise InvalidParam(
                    "Stage 2 frame breakdown is still running for this item",
                    details={"item_id": str(item.id)},
                )
            if item.transcript_status != "done" or not item.transcript_json:
                raise InvalidParam(
                    "Stage 1 transcript must be completed before generating a skill draft",
                    details={"item_id": str(item.id), "transcript_status": item.transcript_status},
                )
            if item.breakdown_status != "done" or not item.breakdown_json:
                raise InvalidParam(
                    "Stage 2 frame breakdown must be completed before generating a skill draft",
                    details={"item_id": str(item.id), "breakdown_status": item.breakdown_status},
                )
            if self.is_running(item.id):
                raise InvalidParam(
                    "Stage 3 skill generation is already running for this item",
                    details={"item_id": str(item.id)},
                )
            if not force and item.skill_status in ("pending", "running"):
                raise InvalidParam(
                    "Stage 3 skill generation is already in progress for this item",
                    details={"item_id": str(item.id), "status": item.skill_status},
                )

            previous_session_id = item.active_acp_session_id
            item.acp_agent_id = agent_id
            item.active_acp_session_id = None
            item.skill_status = "pending"
            if isinstance(item.skill_draft_json, dict) and item.skill_draft_json.get("error"):
                item.skill_draft_json = {**item.skill_draft_json, "error": None}
            item.updated_at = datetime.now(UTC)
            await db.commit()
            await db.refresh(item)

            if previous_session_id:
                with contextlib.suppress(Exception):
                    await self.acp_manager.close_session(previous_session_id)

            task = asyncio.create_task(
                self._run_generation_task(item.id, agent_id, validated_target_slug),
                name=f"workflow-lab-skill-{item.id.hex[:8]}",
            )
            self._tasks[item.id] = task
            item_key = item.id

            def _cleanup(completed: asyncio.Task[None]) -> None:
                if self._tasks.get(item_key) is completed:
                    self._tasks.pop(item_key, None)

            task.add_done_callback(_cleanup)

        return item

    async def save_skill_draft(
        self,
        db: AsyncSession,
        item: WorkflowLabItem,
        *,
        files: list[SkillDraftFile],
        slug: str | None = None,
    ) -> WorkflowLabItem:
        """Persist manual edits to a skill draft and return live static validation."""
        async with self._lock:
            if self.is_running(item.id) or item.skill_status in ("pending", "running"):
                raise InvalidParam(
                    "cannot edit skill draft while Stage 3 skill generation is in progress",
                    details={"item_id": str(item.id), "skill_status": item.skill_status},
                )

            expected_slug = slug.strip() if isinstance(slug, str) and slug.strip() else None
            file_inputs = [SkillFileInput(path=f.path, content=f.content) for f in files]
            report, bundle = evaluate_skill_files(file_inputs, expected_slug=expected_slug)

            existing_generated_at: str | None = None
            if isinstance(item.skill_draft_json, dict):
                raw_gen = item.skill_draft_json.get("generated_at")
                if isinstance(raw_gen, str) and raw_gen:
                    existing_generated_at = raw_gen

            now_iso = datetime.now(UTC).isoformat()
            payload = SkillDraftArtifactPayload(
                slug=bundle.slug if bundle else (report.slug or expected_slug),
                title=bundle.title if bundle else report.title,
                description=bundle.description if bundle else report.description,
                category=bundle.category if bundle else report.category,
                files=files,
                validation=report,
                generated_at=existing_generated_at,
                updated_at=now_iso,
                error=None,
            )

            workspace_dir = resolve_workspace_dir(self.data_dir, item.workspace_dir)
            workspace_dir.mkdir(parents=True, exist_ok=True)
            atomic_write_json(workspace_dir / SKILL_DRAFT_FILENAME, payload.model_dump())

            item.skill_draft_json = payload.model_dump()
            if item.skill_status == "idle":
                item.skill_status = "done"
            item.updated_at = datetime.now(UTC)
            await db.commit()
            await db.refresh(item)
            return item

    def export_skill_zip(self, item: WorkflowLabItem) -> tuple[str, bytes]:
        """Validate the stored skill draft and build a ``<slug>/...`` ZIP archive."""
        if not isinstance(item.skill_draft_json, dict):
            raise InvalidParam(
                "skill draft has not been generated yet",
                details={"item_id": str(item.id)},
            )
        try:
            draft = SkillDraftArtifactPayload.model_validate(item.skill_draft_json)
        except ValidationError as exc:
            raise InvalidParam(
                "stored skill draft payload is malformed",
                details={"item_id": str(item.id), "error": str(exc)},
            ) from exc

        if not draft.files:
            raise InvalidParam(
                "skill draft contains no files to export",
                details={"item_id": str(item.id)},
            )

        file_inputs = [SkillFileInput(path=f.path, content=f.content) for f in draft.files]
        try:
            bundle, zip_bytes = build_skill_zip_bytes(file_inputs, expected_slug=draft.slug)
        except SkillValidationError as exc:
            raise InvalidParam(
                f"skill draft failed static validation: {exc.message}",
                details={
                    "code": exc.code,
                    "issues": [issue.model_dump() for issue in exc.issues],
                },
            ) from exc

        return f"{bundle.slug}.zip", zip_bytes

    async def wait_for_item(self, item_id: uuid.UUID, *, timeout: float | None = None) -> None:
        """Await completion of an in-flight Stage 3 task (useful in tests)."""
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
        """Cancel any active Stage 3 task and close its ACP session if open."""
        task = self._tasks.get(item_id)
        if task is not None and not task.done():
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await task
        if session_id:
            with contextlib.suppress(Exception):
                await self.acp_manager.close_session(session_id)

    async def shutdown(self) -> None:
        """Cancel all running Stage 3 tasks during application shutdown."""
        tasks = list(self._tasks.values())
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.gather(*tasks, return_exceptions=True)
        self._tasks.clear()

    async def _run_generation_task(
        self,
        item_id: uuid.UUID,
        agent_id: str,
        target_slug: str | None,
    ) -> None:
        session_id: str | None = None
        try:
            async with self._session_factory() as db:
                item = await db.get(WorkflowLabItem, item_id)
                if item is None:
                    return
                if not item.transcript_json or not item.breakdown_json:
                    raise InvalidParam("Stage 1 transcript and Stage 2 breakdown are required")
                transcript_json = dict(item.transcript_json)
                breakdown_json = dict(item.breakdown_json)
                workspace_dir = resolve_workspace_dir(self.data_dir, item.workspace_dir)
                post_meta = {
                    "item_id": str(item.id),
                    "platform": item.platform,
                    "content_id": item.content_id,
                    "source_url": item.source_url,
                    "title": item.title,
                    "author": item.author,
                    "post_metadata": item.post_metadata or {},
                }

            workspace_dir.mkdir(parents=True, exist_ok=True)
            stale_output = workspace_dir / SKILL_STUDIO_OUTPUT_FILENAME
            if stale_output.exists():
                with contextlib.suppress(OSError):
                    stale_output.unlink()

            catalog = await asyncio.to_thread(self.capability_scanner.get_snapshot)
            atomic_write_json(workspace_dir / CAPABILITY_CATALOG_FILENAME, catalog.model_dump())

            session = await self.acp_manager.create_session(
                agent_id=agent_id,
                cwd=workspace_dir,
                permission_policy=PermissionPolicy(auto_approve_workspace=True),
            )
            session_id = session.session_id

            async with self._session_factory() as db:
                item = await db.get(WorkflowLabItem, item_id)
                if item is None:
                    return
                item.active_acp_session_id = session_id
                item.skill_status = "running"
                item.updated_at = datetime.now(UTC)
                await db.commit()

            prompt_text = _build_stage3_prompt(
                post_meta=post_meta,
                transcript_json=transcript_json,
                breakdown_json=breakdown_json,
                catalog=catalog,
                target_slug=target_slug,
            )
            inputs: list[PromptInput] = [TextInput(text=prompt_text)]
            prompt_result = await self.acp_manager.prompt(
                session_id,
                inputs,
                timeout=self.skill_timeout_seconds,
            )

            raw_output = _parse_stage3_output(
                workspace_dir=workspace_dir,
                reply_text=prompt_result.assistant_text,
            )

            mapping = CapabilityMappingResult(
                summary=raw_output.capability_mapping.summary,
                reusable_capabilities=raw_output.capability_mapping.reusable_capabilities,
                gaps=raw_output.capability_mapping.gaps,
                catalog_source=catalog.source,
                catalog_scanned_at=catalog.scanned_at,
            )

            draft_files = raw_output.skill_draft.files
            expected_slug = target_slug or (
                raw_output.skill_draft.slug.strip()
                if isinstance(raw_output.skill_draft.slug, str)
                and raw_output.skill_draft.slug.strip()
                else None
            )
            file_inputs = [SkillFileInput(path=f.path, content=f.content) for f in draft_files]
            report, bundle = evaluate_skill_files(file_inputs, expected_slug=expected_slug)

            now_iso = datetime.now(UTC).isoformat()
            draft_payload = SkillDraftArtifactPayload(
                slug=bundle.slug if bundle else (report.slug or expected_slug),
                title=bundle.title if bundle else report.title,
                description=bundle.description if bundle else report.description,
                category=bundle.category if bundle else report.category,
                files=draft_files,
                validation=report,
                generated_at=now_iso,
                updated_at=now_iso,
                error=None,
            )

            atomic_write_json(workspace_dir / CAPABILITY_GAP_FILENAME, mapping.model_dump())
            atomic_write_json(workspace_dir / SKILL_DRAFT_FILENAME, draft_payload.model_dump())

            async with self._session_factory() as db:
                item = await db.get(WorkflowLabItem, item_id)
                if item is None:
                    return
                item.capability_gap_json = mapping.model_dump()
                item.skill_draft_json = draft_payload.model_dump()
                item.skill_status = "done"
                item.active_acp_session_id = None
                item.updated_at = datetime.now(UTC)
                await db.commit()

        except asyncio.CancelledError:
            await self._record_terminal_state(item_id, status="cancelled", error=None)
            raise
        except TimeoutError:
            msg = f"Stage 3 ACP skill generation timed out after {int(self.skill_timeout_seconds)}s"
            await self._record_terminal_state(item_id, status="failed", error=msg)
        except Exception as exc:
            log.warning(
                "workflow_lab.skill_studio.failed",
                item_id=str(item_id),
                error=str(exc),
            )
            await self._record_terminal_state(
                item_id,
                status="failed",
                error=str(exc)[:ERROR_TEXT_MAX_LEN],
            )
        finally:
            if session_id:
                with contextlib.suppress(Exception):
                    await self.acp_manager.close_session(session_id)

    async def _record_terminal_state(
        self,
        item_id: uuid.UUID,
        *,
        status: Literal["failed", "cancelled"],
        error: str | None,
    ) -> None:
        with contextlib.suppress(Exception):
            async with self._session_factory() as db:
                item = await db.get(WorkflowLabItem, item_id)
                if item is None:
                    return
                item.skill_status = status
                item.active_acp_session_id = None
                if error is not None:
                    existing = (
                        dict(item.skill_draft_json)
                        if isinstance(item.skill_draft_json, dict)
                        else {}
                    )
                    existing["error"] = error
                    item.skill_draft_json = existing
                item.updated_at = datetime.now(UTC)
                await db.commit()


__all__ = [
    "CAPABILITY_CATALOG_FILENAME",
    "CAPABILITY_GAP_FILENAME",
    "DEFAULT_SKILL_TIMEOUT_SECONDS",
    "RECOMMENDED_SKILL_FILES",
    "SKILL_DRAFT_FILENAME",
    "SKILL_STUDIO_OUTPUT_FILENAME",
    "CapabilityGapItem",
    "CapabilityMappingResult",
    "CapabilityReuseItem",
    "GapPriority",
    "SkillDraftArtifactPayload",
    "SkillDraftFile",
    "SkillStudioService",
]
