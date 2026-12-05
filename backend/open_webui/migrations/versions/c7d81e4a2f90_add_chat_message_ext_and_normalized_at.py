"""add chat_message.ext and chat.messages_normalized_at

Revision ID: c7d81e4a2f90
Revises: b4e91d2c7a30
Create Date: 2026-12-04

Two nullable columns, no data rewrite:

- ``chat_message.ext`` keeps message keys that have no dedicated column
  (fork-specific fields such as ``modelIdx``, ``usage`` mirrors, vote
  metadata). Normalized columns stay authoritative; ``ext`` only carries what
  the row schema cannot express, so a message round-trips without loss.
- ``chat.messages_normalized_at`` marks a chat whose ``chat_message`` rows are
  known complete for its branch graph. Only a marked chat may drop its legacy
  embedded history. Until then both sources stay and reads merge them with
  row values winning.

No table is rewritten here: backfill is per chat, in its own transaction, by
``Chats.normalize_chat_messages`` so a large instance never takes one long
migration lock.
"""

from typing import Sequence, Union

import sqlalchemy as sa
from alembic import op

revision: str = 'c7d81e4a2f90'
down_revision: Union[str, None] = 'b4e91d2c7a30'
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)

    message_columns = {column['name'] for column in inspector.get_columns('chat_message')}
    if 'ext' not in message_columns:
        op.add_column('chat_message', sa.Column('ext', sa.JSON(), nullable=True))

    chat_columns = {column['name'] for column in inspector.get_columns('chat')}
    if 'messages_normalized_at' not in chat_columns:
        op.add_column('chat', sa.Column('messages_normalized_at', sa.BigInteger(), nullable=True))


def downgrade() -> None:
    conn = op.get_bind()
    inspector = sa.inspect(conn)

    chat_columns = {column['name'] for column in inspector.get_columns('chat')}
    if 'messages_normalized_at' in chat_columns:
        op.drop_column('chat', 'messages_normalized_at')

    message_columns = {column['name'] for column in inspector.get_columns('chat_message')}
    if 'ext' in message_columns:
        op.drop_column('chat_message', 'ext')
