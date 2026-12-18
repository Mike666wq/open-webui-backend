"""Private, revision-checked reading positions. No selected text is stored."""
import time
from typing import Literal

import sqlalchemy as sa
from fastapi import APIRouter, Depends, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from open_webui.internal.db import Base, get_async_session
from open_webui.models.files import Files
from open_webui.models.notes import NotePageConflict, get_page
from open_webui.routers.notes import check_notes_access
from open_webui.routers.workspace_loop import _load_note
from open_webui.utils.access_control.files import can_access_file_row
from open_webui.utils.auth import get_verified_user
from open_webui.utils.document_library import is_file_blocked

router = APIRouter()
positions = sa.Table(
    'reading_progress', Base.metadata,
    sa.Column('user_id', sa.Text, primary_key=True),
    sa.Column('kind', sa.Text, primary_key=True),
    sa.Column('resource_id', sa.Text, primary_key=True),
    sa.Column('page_id', sa.Text, primary_key=True),
    sa.Column('progress', sa.Float, nullable=False),
    sa.Column('updated_at', sa.BigInteger, nullable=False),
    sa.CheckConstraint('progress >= 0 AND progress <= 1', name='ck_reading_progress_range'),
)


class PositionUpdate(BaseModel):
    model_config = ConfigDict(extra='forbid', strict=True)
    progress: float = Field(ge=0, le=1, allow_inf_nan=False)
    expected_updated_at: int = Field(ge=0, le=9007199254740991)


async def _key(response: Response, kind: Literal['note', 'file'], resource_id: str,
               page_id: str | None = None, user=Depends(get_verified_user),
               db: AsyncSession = Depends(get_async_session)):
    response.headers['Cache-Control'] = 'private, no-store'
    if kind == 'note':
        if not page_id or not page_id.strip():
            raise HTTPException(422, 'page_id required')
        await check_notes_access(user, db=db)
        note = await _load_note(resource_id, user, db)
        try:
            get_page(note.data or {}, page_id)
        except NotePageConflict as exc:
            raise HTTPException(404, 'Page not found') from exc
    else:
        if page_id is not None:
            raise HTTPException(422, 'Files do not have note pages')
        file = await Files.get_file_by_id(resource_id, db=db)
        if not file or await is_file_blocked(db, resource_id) or not await can_access_file_row(file, user, 'read', db=db):
            raise HTTPException(404, 'File not found')
    return dict(user_id=user.id, kind=kind, resource_id=resource_id, page_id=page_id or '')


@router.get('/{kind}/{resource_id}')
async def get_position(key=Depends(_key), db: AsyncSession = Depends(get_async_session)):
    row = (await db.execute(sa.select(positions).filter_by(**key))).mappings().first()
    if row is None:
        return {'progress': None, 'updated_at': 0}
    return {'progress': row['progress'], 'updated_at': row['updated_at']}


@router.put('/{kind}/{resource_id}')
async def save_position(form: PositionUpdate, key=Depends(_key), db: AsyncSession = Depends(get_async_session)):
    expected = form.expected_updated_at
    values = dict(progress=form.progress, updated_at=max(time.time_ns() // 1_000_000, expected + 1))
    if expected:
        statement = positions.update().filter_by(**key, updated_at=expected).values(**values)
        if (await db.execute(statement)).rowcount != 1:
            await db.rollback()
            raise HTTPException(409, 'Reading position changed')
    else:
        try:
            await db.execute(positions.insert().values(**key, **values))
        except IntegrityError as exc:
            await db.rollback()
            raise HTTPException(409, 'Reading position changed') from exc
    await db.commit()
    return values
