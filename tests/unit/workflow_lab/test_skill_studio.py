"""Unit tests for Stage 3 video_maker capability scanning, skill validation, and Skill Studio API."""

from __future__ import annotations

import contextlib
import io
import sys
import textwrap
import uuid
import zipfile
from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest

from dtk.api import middleware as api_middleware
from dtk.api.app import create_app
from dtk.api.deps import Principal
from dtk.core.config import BootstrapSettings
from dtk.core.types import Scope, UserRole
from dtk.db.models import WorkflowLabItem
from dtk.workflow_lab.acp.agents import AcpAgentStore
from dtk.workflow_lab.acp.engine import AcpSessionManager
from dtk.workflow_lab.capability_scanner import (
    VideoMakerCapabilityScanner,
    scan_video_maker_capabilities,
)
from dtk.workflow_lab.media import workspace_relative_dir
from dtk.workflow_lab.skill_studio import SkillStudioService
from dtk.workflow_lab.skill_validator import (
    MAX_BUNDLE_BYTES,
    MAX_FILE_BYTES,
    MAX_FILES_PER_SKILL,
    RESERVED_SLUGS,
    SkillFileInput,
    SkillValidationError,
    build_skill_zip_bytes,
    evaluate_skill_files,
    validate_relative_path,
    validate_skill_files,
    validate_slug,
)

MOCK_SKILL_STUDIO_ACP_SCRIPT = textwrap.dedent(
    """\
    import json
    import os
    import pathlib
    import sys

    MODE = os.environ.get("MOCK_SKILL_MODE", "reply_json")


    def send(obj):
        sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\\n")
        sys.stdout.flush()


    def read_msg():
        line = sys.stdin.readline()
        if not line:
            return None
        return json.loads(line)


    def build_output():
        skill_md = (
            "---\\n"
            "name: hook-product-director\\n"
            "title: Hook Product Director\\n"
            "description: Parameterized commercial short-video director skill with 3-second hook pacing.\\n"
            "category: director\\n"
            "---\\n\\n"
            "# Hook Product Director\\n\\n"
            "## Trigger Scenarios\\n"
            "Use when directing high-retention vertical product showcase videos.\\n"
        )
        return {
            "capability_mapping": {
                "summary": "Core shot generation and Studio audio editing are reusable; automated beat-sync cutting is a gap.",
                "reusable_capabilities": [
                    {
                        "stage_or_shot": "Shot 1 (Opening Hook)",
                        "production_requirement": "High-contrast macro product reveal with controlled push-in.",
                        "video_maker_capability": "First-frame anchored video generation with TVC director workflow.",
                        "matched_skills": ["tvc-director"],
                        "matched_mcp_tools": ["get_video_generation_options", "generate_shot_video"],
                        "recommended_input_mode": "first_frame",
                        "notes": "Anchor product geometry via first_frame before motion generation.",
                    }
                ],
                "gaps": [
                    {
                        "gap_id": "gap-beat-sync-cut",
                        "capability_name": "Automated BGM beat-grid cut alignment",
                        "blocked_effect": "Frame-accurate montage cuts locked to 120 BPM drum transients.",
                        "affected_shots": [2, 3],
                        "priority": "high",
                        "minimal_evolution_proposal": "Add a read-only beat detection helper and snap_clips_to_beats timeline MCP tool.",
                        "plane_issue_markdown": (
                            "## Background\\n"
                            "Short-form hooks require beat-synced cuts.\\n\\n"
                            "## Proposed Scope\\n"
                            "- Add beat detection metadata in Studio timeline.\\n"
                        ),
                    }
                ],
            },
            "skill_draft": {
                "slug": "hook-product-director",
                "files": [
                    {"path": "SKILL.md", "content": skill_md},
                    {
                        "path": "references/shot-blueprint.md",
                        "content": "# Shot Blueprint\\n\\n- Slot 1: {{product_hero}} macro reveal (0.0s-3.0s)\\n",
                    },
                    {
                        "path": "references/prompt-templates.md",
                        "content": "# Prompt Templates\\n\\nStudio macro lens, crisp rim lighting, zero plastic skin.\\n",
                    },
                    {
                        "path": "references/audio-pacing.md",
                        "content": "# Audio Pacing\\n\\nDeliver opening hook line within first 2.5 seconds.\\n",
                    },
                ],
            },
        }


    cwd = "."
    while True:
        msg = read_msg()
        if msg is None:
            break
        method = msg.get("method")
        msg_id = msg.get("id")
        if method == "initialize":
            send(
                {
                    "jsonrpc": "2.0",
                    "id": msg_id,
                    "result": {
                        "protocolVersion": 1,
                        "agentInfo": {"name": "mock-skill-agent", "version": "1.0.0"},
                        "agentCapabilities": {
                            "promptCapabilities": {"image": True, "audio": True}
                        },
                    },
                }
            )
        elif method == "session/new":
            cwd = (msg.get("params") or {}).get("cwd", ".")
            send({"jsonrpc": "2.0", "id": msg_id, "result": {"sessionId": "sess-skill-1"}})
        elif method == "session/prompt":
            payload = build_output()
            if MODE == "workspace_file":
                out_path = pathlib.Path(cwd) / "skill_studio_output.json"
                out_path.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
                reply = "Saved Stage 3 skill studio output to skill_studio_output.json."
            else:
                reply = "```json\\n" + json.dumps(payload, ensure_ascii=False) + "\\n```"
            send(
                {
                    "jsonrpc": "2.0",
                    "method": "session/update",
                    "params": {
                        "sessionId": "sess-skill-1",
                        "update": {
                            "sessionUpdate": "agent_message_chunk",
                            "content": {"type": "text", "text": reply},
                        },
                    },
                }
            )
            send({"jsonrpc": "2.0", "id": msg_id, "result": {"stopReason": "end_turn"}})
        elif method == "session/cancel":
            if msg_id is not None:
                send({"jsonrpc": "2.0", "id": msg_id, "result": {}})
    """
)


def _create_fake_video_maker_repo(root: Path) -> Path:
    (root / "deploy" / "skills" / "tvc-director" / "references").mkdir(parents=True)
    (root / "deploy" / "skills" / "tvc-director" / "SKILL.md").write_text(
        "---\nname: tvc-director\ndescription: Commercial product TVC director workflow.\n---\n# TVC\n",
        encoding="utf-8",
    )
    (root / "deploy" / "skills" / "tvc-director" / "references" / "camera.md").write_text(
        "# Camera Rules\n",
        encoding="utf-8",
    )
    (root / "deploy" / "skills" / "blender-3d-studio").mkdir(parents=True)
    (root / "deploy" / "skills" / "blender-3d-studio" / "SKILL.md").write_text(
        "---\nname: blender-3d-studio\ndescription: Blender 3D previz and CG rendering.\n---\n# 3D\n",
        encoding="utf-8",
    )
    (root / "deploy" / "skills" / "studio-editing").mkdir(parents=True)
    (root / "deploy" / "skills" / "studio-editing" / "SKILL.md").write_text(
        "---\nname: studio-editing\ndescription: Multi-track timeline editing.\n---\n# Studio\n",
        encoding="utf-8",
    )

    mcp_dir = root / "backend" / "mcp_server"
    mcp_dir.mkdir(parents=True)
    (mcp_dir / "video.py").write_text(
        textwrap.dedent(
            '''\
            def register(mcp):
                @mcp_tool(mcp, cost_tier="readonly")
                async def get_video_generation_options(project_id: str):
                    """Inspect video generation options."""
                    return {}
            '''
        ),
        encoding="utf-8",
    )
    (mcp_dir / "blender.py").write_text(
        textwrap.dedent(
            '''\
            def register(mcp):
                @mcp_tool(mcp, cost_tier="billable")
                async def blender_render(project_id: str):
                    """Render Blender 3D scene."""
                    return {}
            '''
        ),
        encoding="utf-8",
    )
    (mcp_dir / "timeline.py").write_text(
        textwrap.dedent(
            '''\
            def register(mcp):
                @mcp_tool(mcp, cost_tier="write")
                async def export_video(project_id: str):
                    """Export multi-track Studio video."""
                    return {}
            '''
        ),
        encoding="utf-8",
    )

    schemas_dir = root / "backend" / "app" / "models"
    schemas_dir.mkdir(parents=True)
    (schemas_dir / "schemas.py").write_text(
        "from typing import Literal\n"
        "class Draft:\n"
        "    input_mode: Literal['text', 'first_frame', 'first_last', 'tail_frame', 'reference']\n",
        encoding="utf-8",
    )
    return root


def _sample_valid_skill_files(slug: str = "hook-director") -> list[SkillFileInput]:
    return [
        SkillFileInput(
            path="SKILL.md",
            content=(
                f"---\nname: {slug}\ntitle: Hook Director\n"
                "description: Parameterized director skill for vertical short videos.\n"
                "category: director\n---\n\n# Hook Director\n"
            ),
        ),
        SkillFileInput(
            path="references/shot-blueprint.md",
            content="# Shot Blueprint\n\n- Shot 1: Opening hook\n",
        ),
        SkillFileInput(
            path="references/prompt-templates.md",
            content="# Prompt Templates\n\nMacro lighting formula.\n",
        ),
        SkillFileInput(
            path="references/audio-pacing.md",
            content="# Audio Pacing\n\nVoiceover pacing notes.\n",
        ),
    ]


class _FakeDbSession:
    """Minimal async in-memory session supporting get/add/delete/commit/refresh."""

    def __init__(self) -> None:
        self.items: dict[uuid.UUID, WorkflowLabItem] = {}

    async def get(self, model: type[Any], key: Any) -> Any:
        if model is WorkflowLabItem:
            return self.items.get(key)
        return None

    def add(self, obj: Any) -> None:
        if isinstance(obj, WorkflowLabItem):
            self.items[obj.id] = obj

    async def delete(self, obj: Any) -> None:
        if isinstance(obj, WorkflowLabItem):
            self.items.pop(obj.id, None)

    async def commit(self) -> None:
        return None

    async def refresh(self, obj: Any) -> None:
        return None


# ---------------------------------------------------------------------------
# 1. Capability Scanner Tests
# ---------------------------------------------------------------------------


def test_capability_scanner_reads_fake_repo_without_writing(tmp_path: Path) -> None:
    repo = _create_fake_video_maker_repo(tmp_path / "fake_video_maker")
    before_files = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*"))

    snapshot = scan_video_maker_capabilities(repo)

    after_files = sorted(p.relative_to(repo).as_posix() for p in repo.rglob("*"))
    assert before_files == after_files
    assert snapshot.source == "repo_scan"
    assert snapshot.repo_available is True

    skill_slugs = {s.slug for s in snapshot.skills}
    assert {"tvc-director", "blender-3d-studio", "studio-editing"} <= skill_slugs
    tvc = next(s for s in snapshot.skills if s.slug == "tvc-director")
    assert "references/camera.md" in tvc.files

    tool_map = {t.name: t for t in snapshot.mcp_tools}
    assert tool_map["get_video_generation_options"].cost_tier == "readonly"
    assert tool_map["blender_render"].cost_tier == "billable"
    assert tool_map["export_video"].cost_tier == "write"

    mode_map = {m.mode: m for m in snapshot.video_generation_modes}
    for expected_mode in (
        "text",
        "first_frame",
        "first_last",
        "tail_frame",
        "reference",
        "blender_3d",
        "studio_multitrack",
    ):
        assert mode_map[expected_mode].available is True

    prompt_ctx = snapshot.to_prompt_context()
    assert "tvc-director" in prompt_ctx
    assert "blender_render" in prompt_ctx


def test_capability_scanner_falls_back_when_repo_missing_or_empty(tmp_path: Path) -> None:
    missing_path = tmp_path / "does_not_exist"
    snapshot = scan_video_maker_capabilities(missing_path)
    assert snapshot.source == "builtin_snapshot"
    assert snapshot.repo_available is False
    assert snapshot.summary["skill_count"] >= 5
    assert snapshot.summary["mcp_tool_count"] >= 5

    empty_dir = tmp_path / "empty_dir"
    empty_dir.mkdir()
    scanner = VideoMakerCapabilityScanner(empty_dir)
    fallback = scanner.get_snapshot()
    assert fallback.source == "builtin_snapshot"
    assert fallback.repo_available is False

    # Populate repo and verify refresh=True picks up live repo scan.
    _create_fake_video_maker_repo(empty_dir)
    assert scanner.get_snapshot(refresh=False).source == "builtin_snapshot"
    refreshed = scanner.get_snapshot(refresh=True)
    assert refreshed.source == "repo_scan"
    assert refreshed.repo_available is True


# ---------------------------------------------------------------------------
# 2. Skill Static Validator & ZIP Builder Tests
# ---------------------------------------------------------------------------


def test_validate_slug_accepts_valid_and_rejects_invalid_or_reserved() -> None:
    assert validate_slug("hook-director-v2") == "hook-director-v2"
    assert validate_slug("a" * 64) == "a" * 64

    for bad in ("", "UpperCase", "bad_underscore", "-leading", "trailing-", "a--b", "a" * 65):
        with pytest.raises(SkillValidationError) as exc_info:
            validate_slug(bad)
        assert exc_info.value.code == "invalid_slug"

    for reserved in RESERVED_SLUGS:
        with pytest.raises(SkillValidationError) as exc_info:
            validate_slug(reserved)
        assert exc_info.value.code == "invalid_slug"


@pytest.mark.parametrize(
    ("bad_path", "expected_code"),
    [
        ("", "invalid_file_path"),
        ("references/file\x00.md", "invalid_file_path"),
        ("references\\shot.md", "invalid_file_path"),
        ("/etc/passwd", "invalid_file_path"),
        ("C:SKILL.md", "invalid_file_path"),
        ("../SKILL.md", "path_traversal"),
        ("references/../SKILL.md", "path_traversal"),
        ("references//shot.md", "path_traversal"),
        (".env", "invalid_file_path"),
        ("references/.hidden.md", "invalid_file_path"),
        ("references/a/b/c.md", "invalid_file_path"),
        ("script.py", "disallowed_file_type"),
        ("assets/shot.md", "disallowed_directory"),
        ("references/malware.exe", "disallowed_file_type"),
    ],
)
def test_validate_relative_path_rejects_unsafe_paths(bad_path: str, expected_code: str) -> None:
    with pytest.raises(SkillValidationError) as exc_info:
        validate_relative_path(bad_path)
    assert exc_info.value.code == expected_code


def test_skill_validator_frontmatter_and_size_limits() -> None:
    valid_files = _sample_valid_skill_files("hook-director")
    bundle = validate_skill_files(valid_files, expected_slug="hook-director")
    assert bundle.slug == "hook-director"
    assert len(bundle.files) == 4

    # Missing SKILL.md
    report, parsed = evaluate_skill_files([SkillFileInput(path="references/a.md", content="hi")])
    assert report.valid is False
    assert parsed is None
    assert any(i.code == "missing_skill_md" for i in report.issues)

    # Missing frontmatter delimiter
    report, _ = evaluate_skill_files([SkillFileInput(path="SKILL.md", content="# No Frontmatter")])
    assert report.valid is False
    assert any(i.code == "invalid_frontmatter" for i in report.issues)

    # Missing required name / description
    report, _ = evaluate_skill_files(
        [SkillFileInput(path="SKILL.md", content="---\ntitle: Only Title\n---\nBody")]
    )
    assert report.valid is False
    fields = {i.field for i in report.issues}
    assert {"name", "description"} <= fields

    # Slug mismatch against expected_slug
    report, _ = evaluate_skill_files(valid_files, expected_slug="different-slug")
    assert report.valid is False
    assert any(i.code == "slug_mismatch" for i in report.issues)

    # NUL byte in content
    report, _ = evaluate_skill_files(
        [
            valid_files[0],
            SkillFileInput(path="references/shot-blueprint.md", content="bad\x00bytes"),
        ]
    )
    assert report.valid is False
    assert any(i.code == "binary_content_rejected" for i in report.issues)

    # Single file exceeds MAX_FILE_BYTES
    report, _ = evaluate_skill_files(
        [
            valid_files[0],
            SkillFileInput(
                path="references/huge.md",
                content="x" * (MAX_FILE_BYTES + 1),
            ),
        ]
    )
    assert report.valid is False
    assert any(i.code == "file_too_large" for i in report.issues)

    # Total bundle exceeds MAX_BUNDLE_BYTES
    big_chunk = "y" * (MAX_FILE_BYTES - 10)
    many_big = [valid_files[0]] + [
        SkillFileInput(path=f"references/part-{idx}.md", content=big_chunk)
        for idx in range((MAX_BUNDLE_BYTES // len(big_chunk)) + 2)
    ]
    report, _ = evaluate_skill_files(many_big)
    assert report.valid is False
    assert any(i.code == "skill_bundle_too_large" for i in report.issues)

    # Too many files (> MAX_FILES_PER_SKILL)
    too_many = [valid_files[0]] + [
        SkillFileInput(path=f"references/f{idx}.md", content="ok")
        for idx in range(MAX_FILES_PER_SKILL)
    ]
    report, _ = evaluate_skill_files(too_many)
    assert report.valid is False
    assert any(i.code == "too_many_files" for i in report.issues)


def test_build_skill_zip_bytes_structure() -> None:
    files = _sample_valid_skill_files("hook-director")
    bundle, zip_bytes = build_skill_zip_bytes(files)
    assert bundle.slug == "hook-director"

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = sorted(zf.namelist())
        assert names == [
            "hook-director/SKILL.md",
            "hook-director/references/audio-pacing.md",
            "hook-director/references/prompt-templates.md",
            "hook-director/references/shot-blueprint.md",
        ]
        assert "name: hook-director" in zf.read("hook-director/SKILL.md").decode("utf-8")


# ---------------------------------------------------------------------------
# 3. Stage 3 Skill Studio Service & REST API End-to-End Tests
# ---------------------------------------------------------------------------


def _build_test_app(
    tmp_path: Path,
    fake_db: _FakeDbSession,
    monkeypatch: pytest.MonkeyPatch,
    *,
    repo_path: Path,
) -> tuple[Any, AcpSessionManager, SkillStudioService]:
    settings = BootstrapSettings(
        secret_key="s" * 48,
        workflow_lab_data_dir=str(tmp_path / "lab_data"),
        video_maker_repo_path=str(repo_path),
    )
    app = create_app(settings)

    @contextlib.asynccontextmanager
    async def fake_session_scope() -> AsyncIterator[Any]:
        yield fake_db

    monkeypatch.setattr(api_middleware, "session_scope", fake_session_scope)

    acp_manager = AcpSessionManager(AcpAgentStore(tmp_path / "lab_data"))
    scanner = VideoMakerCapabilityScanner(repo_path)
    skill_studio = SkillStudioService(
        acp_manager,
        scanner,
        data_dir=tmp_path / "lab_data",
        skill_timeout_seconds=30.0,
        session_factory=fake_session_scope,
    )
    app.state.acp_manager = acp_manager
    app.state.workflow_lab_capability_scanner = scanner
    app.state.workflow_lab_skill_studio = skill_studio

    from dtk.api.routes.support import manage_pool

    app.dependency_overrides[manage_pool] = lambda: Principal(
        user_id=uuid.uuid4(),
        role=UserRole.OPERATOR,
        scopes=frozenset({Scope.ADMIN}),
        api_key_id=None,
        rate_limit_per_min=None,
    )
    return app, acp_manager, skill_studio


@pytest.mark.asyncio
async def test_skill_studio_rest_endpoints_end_to_end(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    fake_repo = _create_fake_video_maker_repo(tmp_path / "fake_vm")
    fake_db = _FakeDbSession()
    app, acp_manager, skill_studio = _build_test_app(
        tmp_path, fake_db, monkeypatch, repo_path=fake_repo
    )

    script_path = tmp_path / "mock_skill_acp.py"
    script_path.write_text(MOCK_SKILL_STUDIO_ACP_SCRIPT, encoding="utf-8")
    await acp_manager.agent_store.upsert_custom_agent(
        agent_id="mock-skill-acp",
        name="Mock Skill Studio ACP",
        command=sys.executable,
        args=[str(script_path)],
        env={"MOCK_SKILL_MODE": "workspace_file"},
    )

    item_id = uuid.uuid4()
    now = datetime.now(UTC)
    item = WorkflowLabItem(
        id=item_id,
        platform="douyin",
        content_id="7400000000000000001",
        title="Product Hook Sample",
        workspace_dir=workspace_relative_dir(item_id),
        transcript_status="done",
        transcript_json={
            "has_speech": True,
            "language": "en",
            "full_text": "Watch this macro reveal.",
            "hook_opening_line": "Watch this macro reveal.",
            "bgm_and_sfx_notes": "120 BPM electronic beat",
            "segments": [{"start_ms": 0, "end_ms": 2500, "text": "Watch this macro reveal."}],
        },
        breakdown_status="idle",
        breakdown_json=None,
        skill_status="idle",
        created_at=now,
        updated_at=now,
    )
    fake_db.add(item)

    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as client:
        # 1. GET /capabilities
        cap_resp = await client.get("/api/v1/workflow-lab/capabilities")
        assert cap_resp.status_code == 200
        cap_data = cap_resp.json()["data"]
        assert cap_data["source"] == "repo_scan"
        assert cap_data["repo_available"] is True
        assert cap_data["summary"]["skill_count"] == 3

        # 2. POST /generate-skill rejects when Stage 2 breakdown is not complete
        early_resp = await client.post(
            f"/api/v1/workflow-lab/items/{item_id}/generate-skill",
            json={"agent_id": "mock-skill-acp"},
        )
        assert early_resp.status_code == 400

        # Mark Stage 2 breakdown done
        item.breakdown_status = "done"
        item.breakdown_json = {
            "breakdown": {
                "hook_analysis": {
                    "duration_ms": 3000,
                    "visual_hook": "Macro product reveal",
                    "audio_or_speech_hook": "Watch this macro reveal.",
                    "retention_mechanism": "Immediate tactile detail",
                },
                "narrative_structure": "Hook -> Demo -> CTA",
                "pacing_rhythm": {"rhythm_pattern": "Fast 120 BPM cuts"},
                "visual_style_recipe": "High-contrast studio rim lighting",
                "audio_editing_recipe": "Punchy VO over drum transients",
                "shots": [
                    {
                        "shot_index": 1,
                        "start_ms": 0,
                        "end_ms": 3000,
                        "shot_scale": "macro close-up",
                        "camera_movement": "slow push-in",
                        "lighting_and_composition": "rim lit center frame",
                        "subject_action": "product rotation",
                        "production_method": "t2i_i2v",
                    }
                ],
            }
        }

        # 3. POST /generate-skill rejects reserved target_slug
        bad_slug_resp = await client.post(
            f"/api/v1/workflow-lab/items/{item_id}/generate-skill",
            json={"agent_id": "mock-skill-acp", "target_slug": "system"},
        )
        assert bad_slug_resp.status_code == 400

        # 4. POST /generate-skill succeeds asynchronously
        gen_resp = await client.post(
            f"/api/v1/workflow-lab/items/{item_id}/generate-skill",
            json={"agent_id": "mock-skill-acp"},
        )
        assert gen_resp.status_code == 202
        assert gen_resp.json()["data"]["skill_status"] == "pending"

        await skill_studio.wait_for_item(item_id, timeout=15.0)
        assert item.skill_status == "done"
        assert item.capability_gap_json is not None
        assert len(item.capability_gap_json["gaps"]) == 1
        assert "## Background" in item.capability_gap_json["gaps"][0]["plane_issue_markdown"]
        assert item.skill_draft_json is not None
        assert item.skill_draft_json["slug"] == "hook-product-director"
        assert item.skill_draft_json["validation"]["valid"] is True

        # 5. GET /skill-draft.zip exports valid <slug>/... ZIP
        zip_resp = await client.get(f"/api/v1/workflow-lab/items/{item_id}/skill-draft.zip")
        assert zip_resp.status_code == 200
        assert zip_resp.headers["content-type"] == "application/zip"
        assert 'filename="hook-product-director.zip"' in zip_resp.headers["content-disposition"]
        with zipfile.ZipFile(io.BytesIO(zip_resp.content), "r") as zf:
            assert sorted(zf.namelist()) == [
                "hook-product-director/SKILL.md",
                "hook-product-director/references/audio-pacing.md",
                "hook-product-director/references/prompt-templates.md",
                "hook-product-director/references/shot-blueprint.md",
            ]

        # 6. PUT /skill-draft with invalid file returns live validation failure
        bad_edit_resp = await client.put(
            f"/api/v1/workflow-lab/items/{item_id}/skill-draft",
            json={
                "slug": "hook-product-director",
                "files": [
                    {"path": "SKILL.md", "content": "# Missing frontmatter"},
                    {"path": "../escape.md", "content": "nope"},
                ],
            },
        )
        assert bad_edit_resp.status_code == 200
        bad_validation = bad_edit_resp.json()["data"]["skill_draft"]["validation"]
        assert bad_validation["valid"] is False
        issue_codes = {i["code"] for i in bad_validation["issues"]}
        assert "path_traversal" in issue_codes
        assert "invalid_frontmatter" in issue_codes

        # 7. GET /skill-draft.zip refuses invalid draft with 400
        bad_zip_resp = await client.get(f"/api/v1/workflow-lab/items/{item_id}/skill-draft.zip")
        assert bad_zip_resp.status_code == 400

        # 8. PUT /skill-draft with fixed valid content restores exportability
        fixed_files = [
            {"path": f.path, "content": f.content}
            for f in _sample_valid_skill_files("hook-product-director")
        ]
        good_edit_resp = await client.put(
            f"/api/v1/workflow-lab/items/{item_id}/skill-draft",
            json={"slug": "hook-product-director", "files": fixed_files},
        )
        assert good_edit_resp.status_code == 200
        assert good_edit_resp.json()["data"]["skill_draft"]["validation"]["valid"] is True

        ok_zip_resp = await client.get(f"/api/v1/workflow-lab/items/{item_id}/skill-draft.zip")
        assert ok_zip_resp.status_code == 200

        # 9. PUT /skill-draft recovers skill_status from failed/cancelled to done
        for prior_status in ("failed", "cancelled"):
            item.skill_status = prior_status
            item.skill_draft_json = {"error": "previous Stage 3 failure"}
            recover_resp = await client.put(
                f"/api/v1/workflow-lab/items/{item_id}/skill-draft",
                json={"slug": "hook-product-director", "files": fixed_files},
            )
            assert recover_resp.status_code == 200
            recover_data = recover_resp.json()["data"]
            assert recover_data["skill_status"] == "done"
            assert recover_data["skill_error"] is None
            assert recover_data["skill_draft"]["validation"]["valid"] is True

    await skill_studio.shutdown()
    await acp_manager.shutdown()
