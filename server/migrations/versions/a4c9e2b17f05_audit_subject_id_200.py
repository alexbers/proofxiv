"""audit_events.subject_id: 200 characters (problem slugs are up to 120)

Revision ID: a4c9e2b17f05
Revises: 338a70d23a78
Create Date: 2026-12-20 12:00:00.000000

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'a4c9e2b17f05'
down_revision: Union[str, Sequence[str], None] = '338a70d23a78'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    op.alter_column('audit_events', 'subject_id', existing_type=sa.String(length=80), type_=sa.String(length=200))


def downgrade() -> None:
    op.alter_column('audit_events', 'subject_id', existing_type=sa.String(length=200), type_=sa.String(length=80))
