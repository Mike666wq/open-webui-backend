"""Merge the upstream chat_message migration with the fork provider registry

Revision ID: 0c7e5b1a9d24
Revises: 5e7a2c9d4b13, b4e91d2c7a30
Create Date: 2026-12-05

Upstream 0.13.5 adds ``5e7a2c9d4b13`` (messages live in ``chat_message`` rows)
on top of the shared 0.12.2 chain, while this fork's provider registry work
adds ``b4e91d2c7a30`` on the same chain. They touch different tables, so a
merge revision is enough to give the graph a single head; neither branch's
schema is reordered by it.
"""

from typing import Sequence, Union

revision: str = '0c7e5b1a9d24'
down_revision: Union[str, Sequence[str], None] = ('5e7a2c9d4b13', 'b4e91d2c7a30')
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    pass


def downgrade() -> None:
    pass
