"""initial crawler schema

Revision ID: 20261207_0001
Revises:
Create Date: 2026-12-07
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = "20261207_0001"
down_revision: Union[str, None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.create_table(
        "crawler_company",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("company_name", sa.String(length=255), nullable=False),
        sa.Column("normalized_name", sa.String(length=255), nullable=False),
        sa.Column("website", sa.String(length=500), nullable=True),
        sa.Column("canonical_domain", sa.String(length=255), nullable=True),
        sa.Column("linkedin_url", sa.String(length=500), nullable=True),
        sa.Column("linkedin_slug", sa.String(length=255), nullable=True),
        sa.Column("ats_provider", sa.String(length=40), nullable=True),
        sa.Column("ats_slug", sa.String(length=128), nullable=True),
        sa.Column("ats_checked_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_crawled_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("last_crawl_status", sa.String(length=30), nullable=True),
        sa.Column("last_crawl_error", sa.Text(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("canonical_domain"),
        sa.UniqueConstraint("linkedin_slug"),
    )
    op.create_index("ix_crawler_company_normalized_name", "crawler_company", ["normalized_name"])

    op.create_table(
        "crawler_company_mapping",
        sa.Column("company_id", sa.String(length=64), nullable=False),
        sa.Column("crawler_company_id", sa.String(length=36), nullable=False),
        sa.Column("apollo_account_id", sa.String(length=64), nullable=True),
        sa.Column("apollo_organization_id", sa.String(length=64), nullable=True),
        sa.Column("talentx_company_name", sa.String(length=255), nullable=False),
        sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["crawler_company_id"], ["crawler_company.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("company_id"),
    )
    op.create_index("ix_crawler_company_mapping_crawler_company_id", "crawler_company_mapping", ["crawler_company_id"])
    op.create_index("ix_crawler_company_mapping_apollo_account_id", "crawler_company_mapping", ["apollo_account_id"])
    op.create_index("ix_crawler_company_mapping_apollo_organization_id", "crawler_company_mapping", ["apollo_organization_id"])

    op.create_table(
        "crawled_job",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("job_id", sa.String(length=64), nullable=False),
        sa.Column("crawler_company_id", sa.String(length=36), nullable=False),
        sa.Column("job_title", sa.String(length=255), nullable=False),
        sa.Column("normalized_title", sa.String(length=255), nullable=False),
        sa.Column("job_url", sa.String(length=1000), nullable=False),
        sa.Column("canonical_url", sa.String(length=1000), nullable=False),
        sa.Column("location", sa.String(length=255), nullable=True),
        sa.Column("work_type", sa.String(length=20), nullable=False, server_default="Unknown"),
        sa.Column("jd_source", sa.String(length=100), nullable=False),
        sa.Column("jd_checked", sa.Date(), nullable=False),
        sa.Column("posted_date", sa.Date(), nullable=True),
        sa.Column("featured", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("job_description", sa.Text(), nullable=False),
        sa.Column("external_native_id", sa.String(length=128), nullable=True),
        sa.Column("crawl_method", sa.String(length=30), nullable=False),
        sa.Column("jd_completeness", sa.String(length=20), nullable=False, server_default="FULL"),
        sa.Column("content_hash", sa.String(length=64), nullable=False),
        sa.Column("is_tech_role", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("company_match_confidence", sa.String(length=16), nullable=False, server_default="HIGH"),
        sa.Column("match_evidence", sa.Text(), nullable=True),
        sa.Column("job_status", sa.String(length=20), nullable=False, server_default="OPEN"),
        sa.Column("missed_crawl_count", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("first_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("last_seen_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["crawler_company_id"], ["crawler_company.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
        sa.UniqueConstraint("job_id"),
    )
    op.create_index("ix_crawled_job_canonical_url", "crawled_job", ["canonical_url"])
    op.create_index("ix_crawled_job_external_native_id", "crawled_job", ["external_native_id"])
    op.create_index("ix_crawled_job_content_hash", "crawled_job", ["content_hash"])
    op.create_index("idx_crawled_job_company_status", "crawled_job", ["crawler_company_id", "job_status"])
    op.create_index("idx_crawled_job_updated_id", "crawled_job", ["updated_at", "job_id"])
    op.create_index("idx_crawled_job_company_norm_title", "crawled_job", ["crawler_company_id", "normalized_title"])

    op.create_table(
        "crawl_batch",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("trigger_type", sa.String(length=30), nullable=False),
        sa.Column("mode", sa.String(length=30), nullable=False, server_default="ATS_FIRST"),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="QUEUED"),
        sa.Column("companies_total", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("companies_done", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("companies_failed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ats_hits", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("ai_search_calls", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("jobs_discovered", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("jobs_imported", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("jobs_updated", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("jobs_skipped_dup", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("jobs_filtered_out", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("jobs_closed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("id"),
    )

    op.create_table(
        "crawl_task",
        sa.Column("id", sa.String(length=36), nullable=False),
        sa.Column("batch_id", sa.String(length=36), nullable=False),
        sa.Column("crawler_company_id", sa.String(length=36), nullable=False),
        sa.Column("status", sa.String(length=20), nullable=False, server_default="QUEUED"),
        sa.Column("used_ats", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("used_ai_search", sa.Boolean(), nullable=False, server_default=sa.text("false")),
        sa.Column("jobs_discovered", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("jobs_imported", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("jobs_updated", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("jobs_skipped_dup", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("jobs_filtered_out", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("jobs_closed", sa.Integer(), nullable=False, server_default="0"),
        sa.Column("error_message", sa.Text(), nullable=True),
        sa.Column("started_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.ForeignKeyConstraint(["batch_id"], ["crawl_batch.id"], ondelete="CASCADE"),
        sa.ForeignKeyConstraint(["crawler_company_id"], ["crawler_company.id"], ondelete="CASCADE"),
        sa.PrimaryKeyConstraint("id"),
    )
    op.create_index("ix_crawl_task_crawler_company_id", "crawl_task", ["crawler_company_id"])
    op.create_index("idx_crawl_task_batch_status", "crawl_task", ["batch_id", "status"])


def downgrade() -> None:
    op.drop_table("crawl_task")
    op.drop_table("crawl_batch")
    op.drop_table("crawled_job")
    op.drop_table("crawler_company_mapping")
    op.drop_table("crawler_company")
