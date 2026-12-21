"""Persist knowledge reindex work and atomic vector publication records."""

import sqlalchemy as sa
from alembic import op

revision = 'e21ab971dc32'
down_revision = 'c750191c3382'
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        'knowledge_index_job',
        sa.Column('job_id', sa.Text(), primary_key=True),
        sa.Column('knowledge_id', sa.Text(), nullable=False),
        sa.Column('user_id', sa.Text(), nullable=False),
        sa.Column('active_key', sa.Text(), unique=True),
        sa.Column('created', sa.BigInteger(), nullable=False),
        sa.Column('status', sa.Text(), nullable=False),
        *[sa.Column(name, sa.Integer(), nullable=False) for name in ('total', 'completed', 'failed')],
    )
    op.create_table(
        'knowledge_index_item',
        sa.Column(
            'job_id', sa.Text(), sa.ForeignKey('knowledge_index_job.job_id', ondelete='CASCADE'), primary_key=True
        ),
        sa.Column('file_id', sa.Text(), primary_key=True),
        sa.Column('version', sa.Text(), nullable=False),
        sa.Column('attempts', sa.Integer(), nullable=False),
        sa.Column('available', sa.BigInteger(), nullable=False),
    )
    lease = op.create_table(
        'knowledge_index_lease',
        sa.Column('id', sa.Integer(), primary_key=True),
        sa.Column('token', sa.Text()),
        sa.Column('until', sa.BigInteger(), nullable=False),
    )
    op.bulk_insert(lease, [{'id': 1, 'until': 0}])
    op.create_table(
        'knowledge_index_generation',
        sa.Column('collection', sa.Text(), primary_key=True),
        sa.Column('file_id', sa.Text(), primary_key=True),
        sa.Column('token', sa.Text(), nullable=False),
    )


def downgrade():
    for suffix in ('generation', 'lease', 'item', 'job'):
        op.drop_table('knowledge_index_' + suffix)
