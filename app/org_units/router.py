import uuid
from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import require_roles
from app.auth.models import User
from app.core.db import get_session
from app.org_units import service
from app.org_units.schemas import OrgUnitAdminOut, OrgUnitCreateIn, OrgUnitUpdateIn

router = APIRouter(
    prefix="/admin/org-units",
    tags=["admin-org-units"],
    dependencies=[Depends(require_roles("ADMIN"))],
)

Session = Annotated[AsyncSession, Depends(get_session)]
Admin = Annotated[User, Depends(require_roles("ADMIN"))]


@router.get("", status_code=200, response_model=list[OrgUnitAdminOut])
async def list_org_units(session: Session) -> list[OrgUnitAdminOut]:
    return [OrgUnitAdminOut.model_validate(u) for u in await service.list_all(session)]


@router.post("", status_code=201, response_model=OrgUnitAdminOut)
async def create_org_unit(
    data: OrgUnitCreateIn, session: Session, admin: Admin, request: Request
) -> OrgUnitAdminOut:
    return OrgUnitAdminOut.model_validate(await service.create(session, data, admin, request))


@router.patch("/{unit_id}", status_code=200, response_model=OrgUnitAdminOut)
async def update_org_unit(
    unit_id: uuid.UUID, data: OrgUnitUpdateIn, session: Session, admin: Admin, request: Request
) -> OrgUnitAdminOut:
    unit = await service.update(session, unit_id, data, admin, request)
    return OrgUnitAdminOut.model_validate(unit)
