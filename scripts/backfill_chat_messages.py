#!/usr/bin/env python3
"""Backfill ``chat_message`` rows and mark complete chats.

Repeatable, resumable and safe to interrupt: every chat is handled in its own
transaction, so stopping the process leaves earlier chats marked and later ones
untouched.

Pagination is a bounded cursor over a stable key order ``(updated_at, id)``.
That matters because a chat that cannot be marked (an ambiguous or broken
history) stays unmarked forever; ordering by a stable key and resuming *after*
the last attempted chat means such a record cannot block the chats behind it
run after run. The cursor can be persisted with ``--cursor-file`` and re-read
with ``--resume``.

Switch policy (see ``Chats.normalize_chat_messages``): a chat is marked only
when the final message set is a valid graph with a resolvable current pointer.
A blob-only message that no row references is ambiguous — it may be deleted or
a live branch — so it is never written back and the chat stays unmarked. The
conflict is reported, not silently resolved.

Usage:
    python scripts/backfill_chat_messages.py --limit 200 --batch 50
    python scripts/backfill_chat_messages.py --cursor-file /tmp/bf.json --limit 50
    python scripts/backfill_chat_messages.py --resume --cursor-file /tmp/bf.json
    python scripts/backfill_chat_messages.py --dry-run
    python scripts/backfill_chat_messages.py --chat <id> [--chat <id> ...]

Exit code 0 when every attempted chat was processed, 2 when any failed.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO_ROOT / 'backend'))


def _load_cursor(path: Path) -> tuple[int, str] | None:
    """Read the saved cursor, tolerating a file truncated by an interruption."""
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text())
        return int(data['updated_at']), str(data['id'])
    except (ValueError, KeyError, TypeError):
        # A half-written file is not a reason to fail: start from the beginning
        # and let the idempotent pass re-scan.
        print(f'ignoring unreadable cursor file {path}', file=sys.stderr)
        return None


def _save_cursor(path: Path, updated_at: int, chat_id: str) -> None:
    """Replace the cursor atomically so an interruption cannot truncate it.

    A temp file in the same directory is fsynced and then renamed over the
    target, so a reader sees either the old cursor or the new one.
    """
    payload = json.dumps({'updated_at': updated_at, 'id': chat_id})
    tmp = path.with_name(f'.{path.name}.{os.getpid()}.tmp')
    with open(tmp, 'w') as handle:
        handle.write(payload)
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(tmp, path)


async def _select_batch(after: tuple[int, str] | None, limit: int) -> list[tuple[str, int]]:
    """Next unmarked chats after the cursor, in stable (updated_at, id) order."""
    from open_webui.internal.db import get_async_db
    from open_webui.models.chats import Chat
    from sqlalchemy import and_, or_, select

    stmt = select(Chat.id, Chat.updated_at).where(Chat.messages_normalized_at.is_(None))
    if after is not None:
        updated_at, chat_id = after
        # Strictly after the cursor in the same key order: a record that keeps
        # failing is not selected again, so it cannot starve later chats.
        stmt = stmt.where(
            or_(
                Chat.updated_at > updated_at,
                and_(Chat.updated_at == updated_at, Chat.id > chat_id),
            )
        )
    stmt = stmt.order_by(Chat.updated_at.asc(), Chat.id.asc()).limit(limit)

    async with get_async_db() as session:
        return [(chat_id, updated_at) for chat_id, updated_at in (await session.execute(stmt)).all()]


async def run(args) -> dict:  # noqa: C901
    # Importing config runs the Alembic chain when migrations are enabled, so a
    # fresh database is usable; an existing one is untouched.
    import open_webui.config  # noqa: F401
    from open_webui.models.chats import Chats

    stats = {'normalized': 0, 'partial': 0, 'legacy': 0, 'missing': 0, 'failed': 0, 'scanned': 0}
    cursor_path = Path(args.cursor_file) if args.cursor_file else None
    page_size = args.batch

    async def process(chat_id: str, updated_at: int) -> tuple[int, str]:
        stats['scanned'] += 1
        try:
            state = await Chats.normalize_chat_messages(chat_id)
        except Exception as exc:  # one chat must not stop the batch
            stats['failed'] += 1
            print(f'failed {chat_id}: {exc}', file=sys.stderr)
            return updated_at, chat_id
        if state is None:
            stats['missing'] += 1
        else:
            stats[state] = stats.get(state, 0) + 1
        return updated_at, chat_id

    if args.chat:
        # Explicit ids are a manual repair: they must not move the batch cursor.
        if args.dry_run:
            return {**stats, 'scanned': len(args.chat), 'dry_run': True, 'cursor': None}
        for chat_id in args.chat:
            await process(chat_id, 0)
        return {**stats, 'cursor': None}

    after = _load_cursor(cursor_path) if (cursor_path and not args.no_resume) else None
    # None means "walk to the end of the table" (--limit 0); otherwise it is a
    # hard cap on how many chats this run may touch.
    remaining = args.limit or None
    cursor = after
    page = 0

    while True:
        take = page_size if remaining is None else min(page_size, remaining)
        if take <= 0:
            break
        batch = await _select_batch(cursor, take)
        if not batch:
            break
        page += 1

        if args.dry_run:
            stats['scanned'] += len(batch)
            cursor = (batch[-1][1], batch[-1][0])
            if remaining is not None:
                remaining -= len(batch)
            print(f'page {page}: {stats}', file=sys.stderr)
            continue

        for chat_id, updated_at in batch:
            cursor = await process(chat_id, updated_at)
        if cursor_path:
            _save_cursor(cursor_path, *cursor)
        if remaining is not None:
            remaining -= len(batch)
        print(f'page {page}: {stats}', file=sys.stderr)

    return {**stats, 'dry_run': args.dry_run, 'cursor': cursor}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--batch', type=int, default=100, help='chats per progress report')
    parser.add_argument('--limit', type=int, default=1000, help='max chats per run (0 = no limit)')
    parser.add_argument('--chat', action='append', default=None, help='specific chat id (repeatable)')
    parser.add_argument('--dry-run', action='store_true', help='only list what would be processed')
    parser.add_argument('--cursor-file', default=None, help='persist/read the pagination cursor here')
    parser.add_argument('--resume', action='store_true', help='continue after the saved cursor')
    parser.add_argument('--no-resume', action='store_true', help='ignore a saved cursor and start over')
    args = parser.parse_args()
    if args.batch < 1:
        parser.error('--batch must be at least 1')
    if args.limit < 0:
        parser.error('--limit must be 0 (until the end of the table) or a positive number')
    if args.resume and args.no_resume:
        parser.error('--resume and --no-resume are mutually exclusive')
    if (args.resume or args.no_resume) and not args.cursor_file:
        parser.error('--resume/--no-resume need --cursor-file')

    stats = asyncio.run(run(args))
    print(json.dumps(stats, sort_keys=True))
    return 2 if stats['failed'] else 0


if __name__ == '__main__':
    raise SystemExit(main())
