"""Store per-reader positions independently of document versions."""
import sqlalchemy as sa
from alembic import op

revision = 'c750191c3382'
down_revision = '9f4c2a7e1b3d'
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        'reading_progress',
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('kind', sa.Text(), nullable=False),
        sa.Column('resource_id', sa.Text(), nullable=False),
        sa.Column('page_id', sa.Text(), nullable=False),
        sa.Column('progress', sa.Float(), nullable=False),
        sa.Column('updated_at', sa.BigInteger(), nullable=False),
        sa.PrimaryKeyConstraint('user_id', 'kind', 'resource_id', 'page_id'),
        sa.CheckConstraint('progress >= 0 AND progress <= 1', name='ck_reading_progress_range'),
    )


def downgrade() -> None:
    op.drop_table('reading_progress')
