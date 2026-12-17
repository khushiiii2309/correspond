"""split security risk from category and priority

Revision ID: b7a1c3d9e2f4
Revises: e4d60e518b94
Create Date: 2026-12-09

Category used to mix three different things: urgency ("important"), workflow
("requires_action") and threat ("potentially_suspicious"). This migration:

* adds `waiting_on` to email_category and `critical` to priority_level;
* adds `ai_security_risk` (none/suspicious/dangerous) and `security_cleared`;
* remaps existing rows so nothing is lost or silently mislabelled:
    - any email whose AI or user category was POTENTIALLY_SUSPICIOUS is now
      flagged ai_security_risk = SUSPICIOUS (re-analyzing can raise it to
      DANGEROUS), and its category becomes NULL (AI) / INFORMATIONAL (user);
    - AI category IMPORTANT is set to NULL: it was a model guess that mixed
      urgency into category, so the honest state is "re-analyze me". The
      priority and summary are kept;
    - USER category IMPORTANT becomes REQUIRES_ACTION, because a person who
      marked mail "important" wanted to act on or watch it, and a human's
      decision is not thrown away.

NOTE: this revision has already been applied to development databases, so it
must not be edited again. The follow-up taxonomy (primary/updates/review_later,
low/high risk, task fields) lives in the next revision.

Postgres cannot drop enum labels, so the old IMPORTANT and
POTENTIALLY_SUSPICIOUS labels remain in the database type but are no longer
used by the application. downgrade() drops the new columns only; it does not
undo the remapping above.
"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

revision: str = 'b7a1c3d9e2f4'
down_revision: Union[str, None] = 'e4d60e518b94'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # ADD VALUE cannot run inside the migration's transaction on older
    # Postgres versions, so it gets its own autocommit block.
    with op.get_context().autocommit_block():
        op.execute("ALTER TYPE email_category ADD VALUE IF NOT EXISTS 'WAITING_ON'")
        op.execute("ALTER TYPE priority_level ADD VALUE IF NOT EXISTS 'CRITICAL'")

    security_risk = postgresql.ENUM('NONE', 'SUSPICIOUS', 'DANGEROUS', name='security_risk')
    security_risk.create(op.get_bind(), checkfirst=True)

    op.add_column(
        'email_analyses',
        sa.Column(
            'ai_security_risk',
            postgresql.ENUM('NONE', 'SUSPICIOUS', 'DANGEROUS', name='security_risk', create_type=False),
            nullable=False,
            server_default='NONE',
        ),
    )
    op.add_column(
        'email_analyses',
        sa.Column('security_cleared', sa.Boolean(), nullable=False, server_default=sa.false()),
    )

    op.execute(
        "UPDATE email_analyses SET ai_security_risk = 'SUSPICIOUS' "
        "WHERE ai_category = 'POTENTIALLY_SUSPICIOUS' OR user_category = 'POTENTIALLY_SUSPICIOUS'"
    )
    op.execute("UPDATE email_analyses SET ai_category = NULL WHERE ai_category IN ('IMPORTANT', 'POTENTIALLY_SUSPICIOUS')")
    op.execute("UPDATE email_analyses SET user_category = 'REQUIRES_ACTION' WHERE user_category = 'IMPORTANT'")
    op.execute("UPDATE email_analyses SET user_category = 'INFORMATIONAL' WHERE user_category = 'POTENTIALLY_SUSPICIOUS'")


def downgrade() -> None:
    op.drop_column('email_analyses', 'security_cleared')
    op.drop_column('email_analyses', 'ai_security_risk')
    op.execute("DROP TYPE IF EXISTS security_risk")
