"""Add internal Workflow Lab items table for ACP video analysis stages.

Stores per-video references, isolated workspace identifiers, ffprobe metadata,
and structured JSONB outputs across Stage 1 (ACP multimodal transcript),
Stage 2 (frame breakdown), and Stage 3 (capability gap and director skill draft).

Revision ID: 0018
Revises: 0017
"""

from __future__ import annotations

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision: str = "0018"
down_revision: str | Sequence[str] | None = "0017"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "workflow_lab_items",
        sa.Column("id", sa.Uuid(), server_default=sa.text("gen_random_uuid()"), nullable=False),
        sa.Column("download_id", sa.Uuid(), nullable=True),
        sa.Column("platform", sa.Text(), nullable=False),
        sa.Column("content_id", sa.Text(), nullable=False),
        sa.Column("source_url", sa.Text(), nullable=True),
        sa.Column("title", sa.Text(), server_default=sa.text("''"), nullable=False),
        sa.Column("author", sa.Text(), nullable=True),
        sa.Column("post_metadata", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("media_path", sa.Text(), nullable=True),
        sa.Column("workspace_dir", sa.Text(), nullable=False),
        sa.Column("media_probe_json", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("acp_agent_id", sa.Text(), nullable=True),
        sa.Column("active_acp_session_id", sa.Text(), nullable=True),
        sa.Column("transcript_status", sa.Text(), server_default=sa.text("'idle'"), nullable=False),
        sa.Column("breakdown_status", sa.Text(), server_default=sa.text("'idle'"), nullable=False),
        sa.Column("skill_status", sa.Text(), server_default=sa.text("'idle'"), nullable=False),
        sa.Column("transcript_error", sa.Text(), nullable=True),
        sa.Column("transcript_json", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("breakdown_json", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("capability_gap_json", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("skill_draft_json", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("created_by", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False
        ),
        sa.CheckConstraint(
            "platform IN ('douyin','tiktok','local')",
            name="ck_workflow_lab_items_platform",
        ),
        sa.CheckConstraint(
            "transcript_status IN ('idle','pending','running','done','failed','cancelled')",
            name="ck_workflow_lab_items_transcript_status",
        ),
        sa.CheckConstraint(
            "breakdown_status IN ('idle','pending','running','done','failed','cancelled')",
            name="ck_workflow_lab_items_breakdown_status",
        ),
        sa.CheckConstraint(
            "skill_status IN ('idle','pending','running','done','failed','cancelled')",
            name="ck_workflow_lab_items_skill_status",
        ),
        sa.ForeignKeyConstraint(["download_id"], ["media_downloads.id"], ondelete="SET NULL"),
        sa.ForeignKeyConstraint(["created_by"], ["users.id"], ondelete="SET NULL"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index(
        "ix_workflow_lab_items_created_at",
        "workflow_lab_items",
        [sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_workflow_lab_items_platform_content",
        "workflow_lab_items",
        ["platform", "content_id"],
    )
    op.create_index(
        "ix_workflow_lab_items_download_id",
        "workflow_lab_items",
        ["download_id"],
    )


def downgrade() -> None:
    op.drop_table("workflow_lab_items")
