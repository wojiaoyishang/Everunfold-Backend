"""Durable repository rules and ownership of Markdown drafts imported by Git Blog Sync."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0072_git_blog_sync"
down_revision = "0071_media_upload_workflow"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "git_blog_sync_rules",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("provider", sa.String(16), nullable=False),
        sa.Column("repository", sa.String(255), nullable=False),
        sa.Column("branch", sa.String(255), nullable=False),
        sa.Column("paths", postgresql.JSONB(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False),
        sa.Column("actor_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="SET NULL")),
        sa.Column("secret_ciphertext", sa.Text()),
        sa.Column("token_ciphertext", sa.Text()),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("generation", sa.Integer(), nullable=False),
        sa.Column("deliveries", postgresql.JSONB(), nullable=False),
        sa.Column("status", sa.String(16), nullable=False),
        sa.Column("attempts", sa.Integer(), nullable=False),
        sa.Column("next_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_error", sa.String(250)),
        sa.Column("last_synced_commit", sa.String(64)),
        sa.UniqueConstraint("provider", "repository", "branch"),
    )
    op.create_index("ix_git_blog_sync_rules_next_at", "git_blog_sync_rules", ["next_at"])
    op.create_table(
        "git_blog_sync_bindings",
        sa.Column("provider", sa.String(16), primary_key=True),
        sa.Column("repository", sa.String(255), primary_key=True),
        sa.Column("branch", sa.String(255), primary_key=True),
        sa.Column("path", sa.Text(), primary_key=True),
        sa.Column(
            "draft_id",
            sa.Uuid(),
            sa.ForeignKey("content_drafts.id", ondelete="CASCADE"),
            nullable=False,
            unique=True,
        ),
        sa.Column("revision", sa.Integer(), nullable=False),
        sa.Column("digest", sa.String(64), nullable=False),
    )


def downgrade() -> None:
    op.drop_table("git_blog_sync_bindings")
    op.drop_table("git_blog_sync_rules")
