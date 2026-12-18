"""add versioned knowledge document library

Revision ID: 9f4c2a7e1b3d
Revises: 0c7e5b1a9d24
Create Date: 2026-12-18 13:20:00.000000

"""

from collections.abc import Sequence

import sqlalchemy as sa
from alembic import context, op

# revision identifiers, used by Alembic.
revision: str = '9f4c2a7e1b3d'
down_revision: str | None = '0c7e5b1a9d24'
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    offline = context.is_offline_mode()
    existing_tables = set()
    if not offline:
        existing_tables = set(sa.inspect(op.get_bind()).get_table_names())

    if offline or 'knowledge_document' not in existing_tables:
        op.create_table(
            'knowledge_document',
            sa.Column('file_id', sa.Text(), nullable=False),
            sa.Column('current_version', sa.Text(), nullable=True),
            sa.Column('source_hash', sa.Text(), nullable=True),
            sa.Column('created_at', sa.BigInteger(), nullable=False),
            sa.Column('updated_at', sa.BigInteger(), nullable=False),
            sa.ForeignKeyConstraint(['file_id'], ['file.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('file_id'),
        )

    if offline or 'knowledge_document_version' not in existing_tables:
        op.create_table(
            'knowledge_document_version',
            sa.Column('id', sa.Text(), nullable=False),
            sa.Column('file_id', sa.Text(), nullable=False),
            sa.Column('version', sa.Text(), nullable=False),
            sa.Column('content', sa.Text(), nullable=False),
            sa.Column('content_sha256', sa.Text(), nullable=False),
            sa.Column('source', sa.Text(), nullable=True),
            sa.Column('created_at', sa.BigInteger(), nullable=False),
            sa.ForeignKeyConstraint(['file_id'], ['file.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('file_id', 'version', name='uq_knowledge_document_version_file_version'),
        )
        op.create_index('ix_knowledge_document_version_file_id', 'knowledge_document_version', ['file_id'])

    if offline or 'knowledge_document_attachment' not in existing_tables:
        op.create_table(
            'knowledge_document_attachment',
            sa.Column('id', sa.Text(), nullable=False),
            sa.Column('file_id', sa.Text(), nullable=False),
            sa.Column('knowledge_id', sa.Text(), nullable=False),
            sa.Column('version', sa.Text(), nullable=False),
            sa.Column('ref', sa.Text(), nullable=False),
            sa.Column('target_file_id', sa.Text(), nullable=True),
            sa.Column('alt', sa.Text(), nullable=True),
            sa.Column('status', sa.Text(), nullable=False),
            sa.Column('ordinal', sa.Integer(), nullable=False),
            sa.Column('created_at', sa.BigInteger(), nullable=False),
            sa.Column('updated_at', sa.BigInteger(), nullable=False),
            sa.ForeignKeyConstraint(['file_id'], ['file.id'], ondelete='CASCADE'),
            sa.ForeignKeyConstraint(['knowledge_id'], ['knowledge.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
        )
        op.create_index(
            'ix_knowledge_document_attachment_file_knowledge',
            'knowledge_document_attachment',
            ['file_id', 'knowledge_id'],
        )
        op.create_index(
            'ix_knowledge_document_attachment_target',
            'knowledge_document_attachment',
            ['target_file_id'],
        )
        op.create_index(
            'ix_knowledge_document_attachment_knowledge',
            'knowledge_document_attachment',
            ['knowledge_id'],
        )

    if offline or 'knowledge_document_index' not in existing_tables:
        op.create_table(
            'knowledge_document_index',
            sa.Column('id', sa.Text(), nullable=False),
            sa.Column('file_id', sa.Text(), nullable=False),
            sa.Column('knowledge_id', sa.Text(), nullable=False),
            sa.Column('version', sa.Text(), nullable=True),
            sa.Column('state', sa.Text(), nullable=False),
            sa.Column('error', sa.Text(), nullable=True),
            sa.Column('created_at', sa.BigInteger(), nullable=False),
            sa.Column('updated_at', sa.BigInteger(), nullable=False),
            sa.ForeignKeyConstraint(['file_id'], ['file.id'], ondelete='CASCADE'),
            sa.ForeignKeyConstraint(['knowledge_id'], ['knowledge.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('file_id', 'knowledge_id', name='uq_knowledge_document_index_file_knowledge'),
        )
        op.create_index('ix_knowledge_document_index_file_id', 'knowledge_document_index', ['file_id'])
        op.create_index('ix_knowledge_document_index_knowledge_id', 'knowledge_document_index', ['knowledge_id'])

    if offline or 'knowledge_document_update' not in existing_tables:
        op.create_table(
            'knowledge_document_update',
            sa.Column('id', sa.Text(), nullable=False),
            sa.Column('file_id', sa.Text(), nullable=False),
            sa.Column('knowledge_id', sa.Text(), nullable=False),
            sa.Column('request_id', sa.Text(), nullable=False),
            sa.Column('expected_version', sa.Text(), nullable=False),
            sa.Column('content_sha256', sa.Text(), nullable=False),
            sa.Column('result_version', sa.Text(), nullable=False),
            sa.Column('created_at', sa.BigInteger(), nullable=False),
            sa.ForeignKeyConstraint(['file_id'], ['file.id'], ondelete='CASCADE'),
            sa.PrimaryKeyConstraint('id'),
            sa.UniqueConstraint('file_id', 'request_id', name='uq_knowledge_document_update_file_request'),
        )
        op.create_index('ix_knowledge_document_update_file_id', 'knowledge_document_update', ['file_id'])


def downgrade() -> None:
    offline = context.is_offline_mode()
    existing_tables = set()
    if not offline:
        existing_tables = set(sa.inspect(op.get_bind()).get_table_names())
    for table in (
        'knowledge_document_update',
        'knowledge_document_index',
        'knowledge_document_attachment',
        'knowledge_document_version',
        'knowledge_document',
    ):
        if offline or table in existing_tables:
            op.drop_table(table)
