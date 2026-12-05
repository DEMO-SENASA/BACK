import uuid
from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import require_roles
from app.auth.models import User
from app.core.db import get_session
from app.spaces import service
from app.spaces.schemas import (
    BlockIn,
    BlockOut,
    BlockResultOut,
    BlockUpdateIn,
    SpaceAdminOut,
    SpaceUpdateIn,
)

spaces_router = APIRouter(
    prefix="/admin/spaces",
    tags=["admin-spaces"],
    dependencies=[Depends(require_roles("ADMIN"))],
)
blocks_router = APIRouter(
    prefix="/staff/blocks",
    tags=["staff-blocks"],
    dependencies=[Depends(require_roles("REVISOR", "ADMIN"))],
)

Session = Annotated[AsyncSession, Depends(get_session)]
Staff = Annotated[User, Depends(require_roles("REVISOR", "ADMIN"))]


@spaces_router.get("", status_code=200, response_model=list[SpaceAdminOut])
async def list_spaces(session: Session) -> list[SpaceAdminOut]:
    return [SpaceAdminOut.model_validate(s) for s in await service.list_spaces_admin(session)]


@spaces_router.patch("/{space_id}", status_code=200, response_model=SpaceAdminOut)
async def update_space(space_id: uuid.UUID, data: SpaceUpdateIn, session: Session) -> SpaceAdminOut:
    return SpaceAdminOut.model_validate(await service.update_space(session, space_id, data))


@blocks_router.get("", status_code=200, response_model=list[BlockOut])
async def list_blocks(
    session: Session,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
    space_id: uuid.UUID | None = None,
) -> list[BlockOut]:
    rows = await service.list_blocks(session, from_, to, space_id)
    return [BlockOut.model_validate(b) for b in rows]


@blocks_router.post("", status_code=201, response_model=BlockResultOut)
async def create_block(data: BlockIn, session: Session, user: Staff) -> BlockResultOut:
    return await service.create_block(session, data, user)


@blocks_router.patch("/{block_id}", status_code=200, response_model=BlockResultOut)
async def update_block(
    block_id: uuid.UUID, data: BlockUpdateIn, session: Session
) -> BlockResultOut:
    return await service.update_block(session, block_id, data)


@blocks_router.delete("/{block_id}", status_code=204)
async def delete_block(block_id: uuid.UUID, session: Session) -> Response:
    await service.delete_block(session, block_id)
    return Response(status_code=204)
