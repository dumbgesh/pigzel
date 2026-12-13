"""Harden idempotency hashes, composite approval FK, and execution leases.

Revision ID: 002_workflow_hardening
Revises: 001_initial_workflow
Create Date: 2026-12-13
"""

from collections.abc import Sequence

import sqlalchemy as sa

from alembic import op

revision: str = "002_workflow_hardening"
down_revision: str | Sequence[str] | None = "001_initial_workflow"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    with op.batch_alter_table("project_versions") as batch_op:
        batch_op.add_column(sa.Column("request_hash", sa.String(length=64), nullable=True))
        batch_op.create_unique_constraint(
            "uq_project_version_project_id_id",
            ["project_id", "id"],
        )

    with op.batch_alter_table("approvals") as batch_op:
        batch_op.add_column(sa.Column("request_hash", sa.String(length=64), nullable=True))
        batch_op.create_foreign_key(
            "fk_approvals_project_version_pair",
            "project_versions",
            ["project_id", "project_version_id"],
            ["project_id", "id"],
            ondelete="CASCADE",
        )

    with op.batch_alter_table("workflow_executions") as batch_op:
        batch_op.add_column(sa.Column("worker_id", sa.String(length=64), nullable=True))
        batch_op.add_column(
            sa.Column("lease_expires_at", sa.DateTime(timezone=True), nullable=True)
        )
        batch_op.drop_constraint("ck_execution_status", type_="check")
        batch_op.create_check_constraint(
            "ck_execution_status",
            "status IN ('running', 'succeeded', 'failed', 'abandoned')",
        )


def downgrade() -> None:
    with op.batch_alter_table("workflow_executions") as batch_op:
        batch_op.drop_constraint("ck_execution_status", type_="check")
        batch_op.create_check_constraint(
            "ck_execution_status",
            "status IN ('running', 'succeeded', 'failed')",
        )
        batch_op.drop_column("lease_expires_at")
        batch_op.drop_column("worker_id")

    with op.batch_alter_table("approvals") as batch_op:
        batch_op.drop_constraint("fk_approvals_project_version_pair", type_="foreignkey")
        batch_op.drop_column("request_hash")

    with op.batch_alter_table("project_versions") as batch_op:
        batch_op.drop_constraint("uq_project_version_project_id_id", type_="unique")
        batch_op.drop_column("request_hash")
