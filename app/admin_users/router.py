import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_users import service
from app.admin_users.schemas import (
    Role,
    UserAdminOut,
    UserAdminUpdateIn,
    UserPageOut,
    UserRolesIn,
)
from app.auth.deps import require_roles
from app.auth.models import User
from app.core.db import get_session

router = APIRouter(
    prefix="/admin/users", tags=["admin-users"], dependencies=[Depends(require_roles("ADMIN"))]
)

Session = Annotated[AsyncSession, Depends(get_session)]
Admin = Annotated[User, Depends(require_roles("ADMIN"))]


@router.get("", status_code=200, response_model=UserPageOut)
async def list_users(
    session: Session,
    q: str | None = Query(default=None, max_length=100),
    role: Role | None = None,
    status: Literal["PENDING_ACTIVATION", "ACTIVE", "DISABLED"] | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> UserPageOut:
    return await service.list_users(session, q, role, status, page, page_size)


@router.patch("/{user_id}", status_code=200, response_model=UserAdminOut)
async def update_user(
    user_id: uuid.UUID, data: UserAdminUpdateIn, session: Session, admin: Admin, request: Request
) -> UserAdminOut:
    return await service.update_user(session, admin.id, user_id, data, request)


@router.put("/{user_id}/roles", status_code=200, response_model=UserAdminOut)
async def set_roles(
    user_id: uuid.UUID, data: UserRolesIn, session: Session, admin: Admin, request: Request
) -> UserAdminOut:
    return await service.set_roles(session, admin.id, user_id, list(data.roles), request)


@router.post("/{user_id}/activation-link", status_code=204)
async def activation_link(user_id: uuid.UUID, session: Session, request: Request) -> Response:
    await service.send_activation_link(session, request.app.state.settings, user_id)
    return Response(status_code=204)
