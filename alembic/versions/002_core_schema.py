"""core schema — applications, test_cases, runs, run_steps, audit_log, consumption_log

Revision ID: 002
Revises: 001
Create Date: 2026-03-18
"""
from alembic import op
import sqlalchemy as sa

revision = "002"
down_revision = "001"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "applications",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("name", sa.String(255), nullable=False),
        sa.Column("url", sa.String(2048)),
        sa.Column("description", sa.Text()),
        sa.Column("compiled_context", sa.Text()),
        sa.Column("grounding_cache_gcs_uri", sa.String(2048)),
        sa.Column("settings", sa.JSON()),
        sa.Column("is_active", sa.Boolean(), server_default="1"),
        sa.Column("created_at", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime()),
    )

    op.create_table(
        "application_documents",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("app_id", sa.String(36), sa.ForeignKey("applications.id"), nullable=False),
        sa.Column("doc_type", sa.String(50), nullable=False),
        sa.Column("filename", sa.String(255), nullable=False),
        sa.Column("gcs_uri", sa.String(2048)),
        sa.Column("file_size_bytes", sa.Integer()),
        sa.Column("content_hash", sa.String(64)),
        sa.Column("created_at", sa.DateTime()),
    )

    op.create_table(
        "test_cases",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("app_id", sa.String(36), sa.ForeignKey("applications.id")),
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("title", sa.String(500), nullable=False),
        sa.Column("steps", sa.JSON()),
        sa.Column("compiled_actions", sa.JSON()),
        sa.Column("source", sa.String(50), server_default="upload"),
        sa.Column("status", sa.String(50), server_default="draft"),
        sa.Column("version", sa.Integer(), server_default="1"),
        sa.Column("created_at", sa.DateTime()),
        sa.Column("updated_at", sa.DateTime()),
    )

    op.create_table(
        "runs",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("app_id", sa.String(36), sa.ForeignKey("applications.id")),
        sa.Column("test_case_id", sa.String(36), sa.ForeignKey("test_cases.id")),
        sa.Column("triggered_by", sa.String(36), sa.ForeignKey("users.id")),
        sa.Column("trigger_type", sa.String(50), server_default="manual"),
        sa.Column("status", sa.String(50), server_default="pending"),
        sa.Column("result_summary", sa.JSON()),
        sa.Column("evidence_gcs_prefix", sa.String(2048)),
        sa.Column("tokens_consumed", sa.Integer(), server_default="0"),
        sa.Column("created_at", sa.DateTime()),
        sa.Column("finished_at", sa.DateTime()),
    )

    op.create_table(
        "run_steps",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("runs.id"), nullable=False),
        sa.Column("step_order", sa.Integer(), nullable=False),
        sa.Column("action_type", sa.String(50), nullable=False),
        sa.Column("action_detail", sa.JSON()),
        sa.Column("status", sa.String(50), server_default="pending"),
        sa.Column("result", sa.JSON()),
        sa.Column("screenshot_gcs", sa.String(2048)),
        sa.Column("hitl_requested", sa.Boolean(), server_default="0"),
        sa.Column("hitl_response", sa.JSON()),
        sa.Column("created_at", sa.DateTime()),
    )

    op.create_table(
        "audit_log",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id")),
        sa.Column("action", sa.String(100), nullable=False),
        sa.Column("resource_type", sa.String(100)),
        sa.Column("resource_id", sa.String(36)),
        sa.Column("detail", sa.JSON()),
        sa.Column("ip_address", sa.String(45)),
        sa.Column("created_at", sa.DateTime()),
    )

    op.create_table(
        "consumption_log",
        sa.Column("id", sa.String(36), primary_key=True),
        sa.Column("org_id", sa.String(36), sa.ForeignKey("organizations.id"), nullable=False),
        sa.Column("user_id", sa.String(36), sa.ForeignKey("users.id")),
        sa.Column("event_type", sa.String(100), nullable=False),
        sa.Column("tokens_used", sa.Integer(), server_default="0"),
        sa.Column("model", sa.String(100)),
        sa.Column("cost_usd", sa.Float()),
        sa.Column("run_id", sa.String(36), sa.ForeignKey("runs.id")),
        sa.Column("created_at", sa.DateTime()),
    )


def downgrade():
    op.drop_table("consumption_log")
    op.drop_table("audit_log")
    op.drop_table("run_steps")
    op.drop_table("runs")
    op.drop_table("test_cases")
    op.drop_table("application_documents")
    op.drop_table("applications")
