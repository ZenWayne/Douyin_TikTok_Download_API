"""Read-only capability scanner for a local ``video_maker`` checkout.

This module inspects ``deploy/skills/*/SKILL.md``, ``backend/mcp_server/*.py``,
and ``backend/app/models/schemas.py`` purely through read-only file reads,
``yaml.safe_load``, and Python ``ast.parse``. It never writes to, modifies, or
imports code from the target repository.

When ``DTK_VIDEO_MAKER_REPO_PATH`` does not exist or is not mounted (such as in
containerized deployments or CI), the scanner gracefully falls back to a
built-in baseline capability snapshot.
"""

from __future__ import annotations

import ast
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Final, Literal

import yaml
from pydantic import BaseModel, Field

from dtk.core.logging import get_logger

log = get_logger(__name__)

DEFAULT_VIDEO_MAKER_REPO_PATH: Final[str] = "/home/wayne/tools/video_maker"

CostTier = Literal["readonly", "write", "billable", "destructive"]
CatalogSource = Literal["repo_scan", "builtin_snapshot"]

_VALID_COST_TIERS: Final[frozenset[str]] = frozenset(
    {"readonly", "write", "billable", "destructive"}
)

_VIDEO_MODE_SPECS: Final[tuple[tuple[str, str], ...]] = (
    ("text", "Text-to-video generation without image anchors."),
    ("first_frame", "Image-to-video anchored on a single opening keyframe."),
    ("first_last", "Keyframe interpolation constrained by both first and last frames."),
    ("tail_frame", "Video generation guided by a target ending keyframe."),
    ("reference", "Reference-image or multi-asset consistency guided video generation."),
    (
        "blender_3d",
        "Blender 3D scene modeling, multi-pass camera previz, and CG shot rendering.",
    ),
    (
        "studio_multitrack",
        "Studio multi-track timeline editing for audio, BGM, SFX, subtitles, and export.",
    ),
)

_INPUT_MODE_TOKENS: Final[tuple[str, ...]] = (
    "text",
    "first_frame",
    "first_last",
    "tail_frame",
    "reference",
)


class VideoMakerSkillSummary(BaseModel):
    """Metadata extracted from one ``deploy/skills/<slug>/SKILL.md`` package."""

    slug: str = Field(description="Skill directory slug / frontmatter name.")
    title: str = Field(description="Human-readable skill title.")
    description: str = Field(description="Short skill description from frontmatter.")
    category: str = Field(default="system", description="Skill category.")
    files: list[str] = Field(
        default_factory=list,
        description="Sorted relative file paths inside the skill directory.",
    )


class VideoMakerMcpToolSummary(BaseModel):
    """Static summary of one MCP tool registered in ``video_maker``."""

    name: str = Field(description="Registered MCP tool name.")
    module: str = Field(description="Source module stem or builtin group.")
    cost_tier: CostTier = Field(description="Tool cost tier (readonly/write/billable/destructive).")
    display_label: str = Field(
        default="",
        description="First-line summary label extracted from the tool docstring.",
    )


class VideoGenerationModeSummary(BaseModel):
    """Availability and evidence for one ``video_maker`` production mode."""

    mode: str = Field(
        description=(
            "Production mode key: text, first_frame, first_last, tail_frame, "
            "reference, blender_3d, or studio_multitrack."
        ),
    )
    available: bool = Field(description="Whether this capability was detected.")
    description: str = Field(description="Concise capability description.")
    evidence: list[str] = Field(
        default_factory=list,
        description="Matched skill slugs, MCP tool names, or schema tokens.",
    )


class CapabilityCatalogSnapshot(BaseModel):
    """Read-only snapshot of ``video_maker`` skills, MCP tools, and production modes."""

    source: CatalogSource = Field(
        description="Whether this snapshot came from live repo_scan or builtin_snapshot fallback.",
    )
    repo_path: str = Field(description="Configured video_maker repository path.")
    repo_available: bool = Field(
        description="True when the configured repository path existed and yielded scan data.",
    )
    scanned_at: str = Field(description="UTC ISO-8601 timestamp when the snapshot was built.")
    skills: list[VideoMakerSkillSummary] = Field(
        default_factory=list,
        description="Discovered video_maker system skills.",
    )
    mcp_tools: list[VideoMakerMcpToolSummary] = Field(
        default_factory=list,
        description="Discovered video_maker MCP tools.",
    )
    video_generation_modes: list[VideoGenerationModeSummary] = Field(
        default_factory=list,
        description="Supported video generation, 3D previz, and Studio editing modes.",
    )
    summary: dict[str, int] = Field(
        default_factory=dict,
        description="Aggregate counts of skills, MCP tools, and available production modes.",
    )

    def to_prompt_context(self) -> str:
        """Render a compact English summary suitable for Stage 3 ACP prompts."""
        lines: list[str] = [
            f"Catalog source: {self.source} (repo_available={self.repo_available})",
            "",
            "Available video_maker production modes:",
        ]
        for mode in self.video_generation_modes:
            status = "available" if mode.available else "unavailable"
            ev = ", ".join(mode.evidence[:6]) if mode.evidence else "none"
            lines.append(f"- {mode.mode} [{status}]: {mode.description} (evidence: {ev})")

        lines.append("")
        lines.append(f"Available video_maker skills ({len(self.skills)}):")
        for skill in self.skills:
            desc = " ".join(skill.description.split())
            if len(desc) > 180:
                desc = desc[:177] + "..."
            lines.append(f"- {skill.slug}: {desc}")

        by_module: dict[str, list[str]] = {}
        for tool in self.mcp_tools:
            by_module.setdefault(tool.module, []).append(f"{tool.name}({tool.cost_tier})")
        lines.append("")
        lines.append(f"Available video_maker MCP tools ({len(self.mcp_tools)}):")
        for module_name in sorted(by_module):
            tools_joined = ", ".join(sorted(by_module[module_name]))
            lines.append(f"- [{module_name}] {tools_joined}")

        return "\n".join(lines)


def _is_within(child: Path, parent: Path) -> bool:
    try:
        child.resolve().relative_to(parent.resolve())
        return True
    except ValueError:
        return False


def _parse_frontmatter_dict(text: str) -> dict[str, object]:
    normalized = text.replace("\r\n", "\n")
    if not normalized.startswith("---\n"):
        return {}
    end_idx = normalized.find("\n---\n", 4)
    if end_idx == -1:
        if normalized.endswith("\n---"):
            end_idx = len(normalized) - 4
        else:
            return {}
    raw_front = normalized[4:end_idx]
    try:
        parsed = yaml.safe_load(raw_front)
    except yaml.YAMLError:
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _scan_skills_dir(repo_root: Path) -> list[VideoMakerSkillSummary]:
    skills_dir = repo_root / "deploy" / "skills"
    if not skills_dir.is_dir() or not _is_within(skills_dir, repo_root):
        return []

    skills: list[VideoMakerSkillSummary] = []
    try:
        entries = sorted(skills_dir.iterdir(), key=lambda p: p.name)
    except OSError:
        return []

    for entry in entries:
        if entry.name.startswith(".") or not entry.is_dir() or not _is_within(entry, skills_dir):
            continue
        skill_md = entry / "SKILL.md"
        if not skill_md.is_file() or not _is_within(skill_md, entry):
            continue
        try:
            content = skill_md.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        meta = _parse_frontmatter_dict(content)
        raw_name = meta.get("name")
        slug = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else entry.name
        raw_title = meta.get("title")
        title = raw_title.strip() if isinstance(raw_title, str) and raw_title.strip() else slug
        raw_desc = meta.get("description")
        description = (
            raw_desc.strip() if isinstance(raw_desc, str) and raw_desc.strip() else f"Skill {slug}"
        )
        raw_cat = meta.get("category")
        category = raw_cat.strip() if isinstance(raw_cat, str) and raw_cat.strip() else "system"

        rel_files: list[str] = []
        try:
            for file_path in sorted(entry.rglob("*")):
                if not file_path.is_file() or not _is_within(file_path, entry):
                    continue
                rel = file_path.relative_to(entry).as_posix()
                if any(part.startswith(".") for part in rel.split("/")):
                    continue
                rel_files.append(rel)
        except OSError:
            rel_files = ["SKILL.md"]

        skills.append(
            VideoMakerSkillSummary(
                slug=slug,
                title=title,
                description=description,
                category=category,
                files=rel_files or ["SKILL.md"],
            )
        )
    return skills


def _first_docstring_line(node: ast.AST) -> str:
    if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return ""
    doc = ast.get_docstring(node, clean=True) or ""
    for line in doc.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def _extract_str_constant(node: ast.AST | None) -> str | None:
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        return node.value
    return None


def _scan_mcp_server_dir(repo_root: Path) -> list[VideoMakerMcpToolSummary]:
    mcp_dir = repo_root / "backend" / "mcp_server"
    if not mcp_dir.is_dir() or not _is_within(mcp_dir, repo_root):
        return []

    discovered: dict[str, VideoMakerMcpToolSummary] = {}
    try:
        py_files = sorted(mcp_dir.glob("*.py"), key=lambda p: p.name)
    except OSError:
        return []

    for py_file in py_files:
        if (
            py_file.name.startswith("_")
            or not py_file.is_file()
            or not _is_within(py_file, mcp_dir)
        ):
            continue
        try:
            source = py_file.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source, filename=str(py_file))
        except (OSError, SyntaxError) as exc:
            log.debug(
                "workflow_lab.capability_scanner.parse_skip", file=str(py_file), error=str(exc)
            )
            continue

        module_stem = py_file.stem
        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            for dec in node.decorator_list:
                if not isinstance(dec, ast.Call):
                    continue
                func_name = ""
                if isinstance(dec.func, ast.Name):
                    func_name = dec.func.id
                elif isinstance(dec.func, ast.Attribute):
                    func_name = dec.func.attr
                if func_name != "mcp_tool":
                    continue

                cost_tier_raw: str | None = None
                explicit_name: str | None = None
                for kw in dec.keywords:
                    if kw.arg == "cost_tier":
                        cost_tier_raw = _extract_str_constant(kw.value)
                    elif kw.arg == "name":
                        explicit_name = _extract_str_constant(kw.value)

                cost_tier: CostTier = (
                    cost_tier_raw  # type: ignore[assignment]
                    if cost_tier_raw in _VALID_COST_TIERS
                    else "readonly"
                )
                tool_name = explicit_name or node.name
                discovered[tool_name] = VideoMakerMcpToolSummary(
                    name=tool_name,
                    module=module_stem,
                    cost_tier=cost_tier,
                    display_label=_first_docstring_line(node),
                )

    return sorted(discovered.values(), key=lambda t: (t.module, t.name))


def _scan_input_modes_from_schemas(repo_root: Path) -> set[str]:
    schemas_path = repo_root / "backend" / "app" / "models" / "schemas.py"
    if not schemas_path.is_file() or not _is_within(schemas_path, repo_root):
        return set()
    try:
        content = schemas_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return set()

    found: set[str] = set()
    # Look for input_mode Literal declarations containing known mode names.
    for match in re.finditer(r"input_mode\s*:\s*Literal\[([^\]]+)\]", content):
        literal_body = match.group(1)
        for token in _INPUT_MODE_TOKENS:
            if f"'{token}'" in literal_body or f'"{token}"' in literal_body:
                found.add(token)
    return found


def _build_video_modes(
    *,
    skills: list[VideoMakerSkillSummary],
    mcp_tools: list[VideoMakerMcpToolSummary],
    schema_modes: set[str],
) -> list[VideoGenerationModeSummary]:
    skill_slugs = {s.slug for s in skills}
    tools_by_module: dict[str, list[str]] = {}
    for tool in mcp_tools:
        tools_by_module.setdefault(tool.module, []).append(tool.name)

    video_tools = tools_by_module.get("video", [])
    blender_tools = tools_by_module.get("blender", [])
    timeline_tools = tools_by_module.get("timeline", [])
    has_video_prompt_skills = any(
        slug in skill_slugs for slug in ("seedance-prompting", "veo-prompting", "generic-prompt")
    )

    results: list[VideoGenerationModeSummary] = []
    for mode_key, desc in _VIDEO_MODE_SPECS:
        evidence: list[str] = []
        available = False
        if mode_key in _INPUT_MODE_TOKENS:
            if mode_key in schema_modes:
                available = True
                evidence.append(f"schemas.py:input_mode={mode_key}")
            if video_tools:
                available = True
                evidence.extend(video_tools[:2])
            if has_video_prompt_skills and mode_key in (
                "text",
                "first_frame",
                "first_last",
                "reference",
            ):
                available = True
                evidence.append("video-prompting-skills")
        elif mode_key == "blender_3d":
            if "blender-3d-studio" in skill_slugs:
                available = True
                evidence.append("skill:blender-3d-studio")
            if blender_tools:
                available = True
                evidence.extend(blender_tools[:4])
        elif mode_key == "studio_multitrack":
            if "studio-editing" in skill_slugs:
                available = True
                evidence.append("skill:studio-editing")
            if timeline_tools:
                available = True
                evidence.extend(timeline_tools[:4])

        results.append(
            VideoGenerationModeSummary(
                mode=mode_key,
                available=available,
                description=desc,
                evidence=evidence,
            )
        )
    return results


def build_builtin_capability_snapshot(
    *,
    repo_path: str = DEFAULT_VIDEO_MAKER_REPO_PATH,
) -> CapabilityCatalogSnapshot:
    """Return a built-in baseline snapshot when the local repo is unavailable."""
    skills = [
        VideoMakerSkillSummary(
            slug="creative-director",
            title="Creative Director",
            description="End-to-end narrative film and showcase directing workflow.",
            files=["SKILL.md"],
        ),
        VideoMakerSkillSummary(
            slug="tvc-director",
            title="TVC Director",
            description="Commercial product TVC directing with visual anchors and multi-phase video generation.",
            files=["SKILL.md"],
        ),
        VideoMakerSkillSummary(
            slug="one-shot-director",
            title="One-Shot Director",
            description="Rapid 5-stage validation for single-shot creative concepts.",
            files=["SKILL.md"],
        ),
        VideoMakerSkillSummary(
            slug="shot-breakdown",
            title="Shot Breakdown",
            description="Storyboard decomposition into ordered shots with framing and camera cues.",
            files=["SKILL.md"],
        ),
        VideoMakerSkillSummary(
            slug="script-development",
            title="Script Development",
            description="Story arc, beat sheet, and script authoring.",
            files=["SKILL.md"],
        ),
        VideoMakerSkillSummary(
            slug="dialogue-authoring",
            title="Dialogue Authoring",
            description="Voiceover and character dialogue timing and phrasing.",
            files=["SKILL.md"],
        ),
        VideoMakerSkillSummary(
            slug="continuity-review",
            title="Continuity Review",
            description="Cross-shot visual, wardrobe, lighting, and character consistency audit.",
            files=["SKILL.md"],
        ),
        VideoMakerSkillSummary(
            slug="blender-3d-studio",
            title="Blender 3D Studio",
            description="Blender 3D scene modeling, multi-pass camera previz, and CG shot rendering.",
            files=["SKILL.md"],
        ),
        VideoMakerSkillSummary(
            slug="studio-editing",
            title="Studio Editing",
            description="Multi-track timeline editing for audio, BGM, SFX, subtitles, and final export.",
            files=["SKILL.md"],
        ),
        VideoMakerSkillSummary(
            slug="seedance-prompting",
            title="Seedance Prompting",
            description="Model-specific video prompting formula for Seedance models.",
            files=["SKILL.md"],
        ),
        VideoMakerSkillSummary(
            slug="veo-prompting",
            title="Veo Prompting",
            description="Model-specific video prompting formula for Veo models.",
            files=["SKILL.md"],
        ),
        VideoMakerSkillSummary(
            slug="generic-prompt",
            title="Generic Prompt",
            description="General-purpose image and video prompt structuring.",
            files=["SKILL.md"],
        ),
    ]
    mcp_tools = [
        VideoMakerMcpToolSummary(
            name="get_video_generation_options",
            module="video",
            cost_tier="readonly",
            display_label="Inspect available video generation models and input modes",
        ),
        VideoMakerMcpToolSummary(
            name="quote_shot_video",
            module="video",
            cost_tier="readonly",
            display_label="Quote credits for a shot video draft",
        ),
        VideoMakerMcpToolSummary(
            name="generate_shot_image",
            module="server",
            cost_tier="billable",
            display_label="Generate keyframe image for a shot",
        ),
        VideoMakerMcpToolSummary(
            name="generate_shot_video",
            module="server",
            cost_tier="billable",
            display_label="Generate video clip for a shot",
        ),
        VideoMakerMcpToolSummary(
            name="blender_validate",
            module="blender",
            cost_tier="readonly",
            display_label="Validate Blender 3D script in dry-run mode",
        ),
        VideoMakerMcpToolSummary(
            name="blender_render",
            module="blender",
            cost_tier="billable",
            display_label="Render Blender 3D previz or CG pass",
        ),
        VideoMakerMcpToolSummary(
            name="get_timeline",
            module="timeline",
            cost_tier="readonly",
            display_label="Read Studio timeline tracks and clips",
        ),
        VideoMakerMcpToolSummary(
            name="insert_audio_clip",
            module="timeline",
            cost_tier="write",
            display_label="Insert BGM or SFX audio clip onto Studio timeline",
        ),
        VideoMakerMcpToolSummary(
            name="create_subtitle",
            module="timeline",
            cost_tier="write",
            display_label="Create subtitle entry on Studio timeline",
        ),
        VideoMakerMcpToolSummary(
            name="export_video",
            module="timeline",
            cost_tier="write",
            display_label="Export rendered multi-track Studio video",
        ),
    ]
    modes = [
        VideoGenerationModeSummary(
            mode=mode_key,
            available=True,
            description=desc,
            evidence=["builtin_snapshot"],
        )
        for mode_key, desc in _VIDEO_MODE_SPECS
    ]
    return CapabilityCatalogSnapshot(
        source="builtin_snapshot",
        repo_path=repo_path,
        repo_available=False,
        scanned_at=datetime.now(UTC).isoformat(),
        skills=skills,
        mcp_tools=mcp_tools,
        video_generation_modes=modes,
        summary={
            "skill_count": len(skills),
            "mcp_tool_count": len(mcp_tools),
            "available_mode_count": sum(1 for m in modes if m.available),
        },
    )


def scan_video_maker_capabilities(
    repo_path: str | Path | None = None,
) -> CapabilityCatalogSnapshot:
    """Perform a strictly read-only scan of ``video_maker`` capabilities.

    Falls back to :func:`build_builtin_capability_snapshot` whenever the target
    path is empty, missing, unreadable, or does not resemble a ``video_maker``
    repository.
    """
    configured = str(repo_path).strip() if repo_path is not None else ""
    if not configured:
        return build_builtin_capability_snapshot(repo_path="")

    root = Path(configured)
    if not root.is_dir():
        return build_builtin_capability_snapshot(repo_path=configured)

    skills = _scan_skills_dir(root)
    mcp_tools = _scan_mcp_server_dir(root)
    schema_modes = _scan_input_modes_from_schemas(root)

    if not skills and not mcp_tools:
        return build_builtin_capability_snapshot(repo_path=configured)

    modes = _build_video_modes(
        skills=skills,
        mcp_tools=mcp_tools,
        schema_modes=schema_modes,
    )
    return CapabilityCatalogSnapshot(
        source="repo_scan",
        repo_path=configured,
        repo_available=True,
        scanned_at=datetime.now(UTC).isoformat(),
        skills=skills,
        mcp_tools=mcp_tools,
        video_generation_modes=modes,
        summary={
            "skill_count": len(skills),
            "mcp_tool_count": len(mcp_tools),
            "available_mode_count": sum(1 for m in modes if m.available),
        },
    )


class VideoMakerCapabilityScanner:
    """Process-local read-only scanner with optional in-memory caching."""

    def __init__(self, repo_path: str | Path | None = DEFAULT_VIDEO_MAKER_REPO_PATH) -> None:
        self.repo_path = str(repo_path) if repo_path is not None else ""
        self._cached: CapabilityCatalogSnapshot | None = None

    def get_snapshot(self, *, refresh: bool = False) -> CapabilityCatalogSnapshot:
        """Return the latest read-only capability snapshot."""
        if self._cached is None or refresh:
            self._cached = scan_video_maker_capabilities(self.repo_path)
        return self._cached


__all__ = [
    "DEFAULT_VIDEO_MAKER_REPO_PATH",
    "CapabilityCatalogSnapshot",
    "VideoGenerationModeSummary",
    "VideoMakerCapabilityScanner",
    "VideoMakerMcpToolSummary",
    "VideoMakerSkillSummary",
    "build_builtin_capability_snapshot",
    "scan_video_maker_capabilities",
]
