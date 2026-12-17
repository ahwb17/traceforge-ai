"""Add immutable GitHub workflow identity fields.

Revision ID: 20261217_workflow_identity
"""

from alembic import op
import sqlalchemy as sa

revision = "20261217_workflow_identity"
down_revision = None
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("workflow_runs", sa.Column("head_sha", sa.String(length=64), nullable=True))
    op.add_column("workflow_runs", sa.Column("head_branch", sa.String(length=300), nullable=True))
    op.add_column("workflow_runs", sa.Column("pull_request_number", sa.Integer(), nullable=True))
    op.create_index("ix_workflow_runs_head_sha", "workflow_runs", ["head_sha"])
    op.create_index("ix_workflow_runs_pull_request_number", "workflow_runs", ["pull_request_number"])


def downgrade() -> None:
    op.drop_index("ix_workflow_runs_pull_request_number", table_name="workflow_runs")
    op.drop_index("ix_workflow_runs_head_sha", table_name="workflow_runs")
    op.drop_column("workflow_runs", "pull_request_number")
    op.drop_column("workflow_runs", "head_branch")
    op.drop_column("workflow_runs", "head_sha")
