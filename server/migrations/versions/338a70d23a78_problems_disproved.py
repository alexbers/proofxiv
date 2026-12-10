"""problems: disproved (settled with the answer no)

Revision ID: 338a70d23a78
Revises: bfe13622d0c0
Create Date: 2026-12-10 23:32:55.534814

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = '338a70d23a78'
down_revision: Union[str, Sequence[str], None] = 'bfe13622d0c0'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # existing rows: unknown, so not marked; confirmed disproofs so far are marked by hand
    op.add_column('problems', sa.Column('disproved', sa.Boolean(), nullable=False, server_default=sa.false()))


def downgrade() -> None:
    op.drop_column('problems', 'disproved')
