"""new taxonomy (primary/updates/review_later), low/high risk, task extraction fields

Revision ID: c9d4e1f7a2b8
Revises: b7a1c3d9e2f4
Create Date: 2026-12-09

* email_category gains primary, updates, review_later, security_quarantine
  (security_quarantine is derived by the app and never stored);
* security_risk values are renamed SUSPICIOUS -> LOW and DANGEROUS -> HIGH
  (a rename keeps every stored row);
* rows are remapped: INFORMATIONAL -> UPDATES, PROMOTIONAL -> REVIEW_LATER,
  WAITING_ON -> PRIMARY (AI and user categories); priority CRITICAL -> HIGH
  (emails and tasks);
* email_analyses.security_warning, emails.is_spam, and
  tasks.is_unread / source_entity / cta_label / cta_url are added. Existing
  tasks are marked already seen.

Postgres cannot drop enum labels, so the old labels (including CRITICAL,
INFORMATIONAL, PROMOTIONAL, WAITING_ON) stay in the types but the application
no longer uses them. downgrade() drops the new columns only.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa

revision: str = 'c9d4e1f7a2b8'
down_revision: Union[str, None] = 'b7a1c3d9e2f4'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    with op.get_context().autocommit_block():
        for label in ('PRIMARY', 'UPDATES', 'REVIEW_LATER', 'SECURITY_QUARANTINE'):
            op.execute(f"ALTER TYPE email_category ADD VALUE IF NOT EXISTS '{label}'")

    op.execute("ALTER TYPE security_risk RENAME VALUE 'SUSPICIOUS' TO 'LOW'")
    op.execute("ALTER TYPE security_risk RENAME VALUE 'DANGEROUS' TO 'HIGH'")

    op.add_column('email_analyses', sa.Column('security_warning', sa.Text(), nullable=True))
    op.add_column('emails', sa.Column('is_spam', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('tasks', sa.Column('is_unread', sa.Boolean(), nullable=False, server_default=sa.false()))
    op.add_column('tasks', sa.Column('source_entity', sa.String(length=200), nullable=True))
    op.add_column('tasks', sa.Column('cta_label', sa.String(length=60), nullable=True))
    op.add_column('tasks', sa.Column('cta_url', sa.String(length=2000), nullable=True))

    for col in ('ai_category', 'user_category'):
        op.execute(f"UPDATE email_analyses SET {col} = 'UPDATES' WHERE {col} = 'INFORMATIONAL'")
        op.execute(f"UPDATE email_analyses SET {col} = 'REVIEW_LATER' WHERE {col} = 'PROMOTIONAL'")
        op.execute(f"UPDATE email_analyses SET {col} = 'PRIMARY' WHERE {col} = 'WAITING_ON'")
    for col in ('ai_priority', 'user_priority'):
        op.execute(f"UPDATE email_analyses SET {col} = 'HIGH' WHERE {col} = 'CRITICAL'")
    op.execute("UPDATE tasks SET priority = 'HIGH' WHERE priority = 'CRITICAL'")


def downgrade() -> None:
    op.drop_column('tasks', 'cta_url')
    op.drop_column('tasks', 'cta_label')
    op.drop_column('tasks', 'source_entity')
    op.drop_column('tasks', 'is_unread')
    op.drop_column('emails', 'is_spam')
    op.drop_column('email_analyses', 'security_warning')
