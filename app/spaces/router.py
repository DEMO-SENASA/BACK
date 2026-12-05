import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_optional_user
from app.auth.models import User
from app.core.db import get_session
from app.domain.enums import STAFF_ROLES, Service
from app.spaces import service
from app.spaces.availability import AvailabilityService
from app.spaces.schemas import ActivityTypeOut, AvailabilityOut, SpaceOut

router = APIRouter(tags=["catalog"])

Session = Annotated[AsyncSession, Depends(get_session)]
OptionalUser = Annotated[User | None, Depends(get_optional_user)]


@router.get("/spaces", status_code=200, response_model=list[SpaceOut])
async def list_spaces(
    session: Session,
    service_: Annotated[Service | None, Query(alias="service")] = None,
    audience: Annotated[Literal["external", "internal"] | None, Query(alias="for")] = None,
) -> list[SpaceOut]:
    return await service.list_spaces(session, service_, audience)


@router.get("/activity-types", status_code=200, response_model=list[ActivityTypeOut])
async def list_activity_types(
    session: Session, service_: Annotated[Service | None, Query(alias="service")] = None
) -> list[ActivityTypeOut]:
    rows = await service.list_activity_types(session, service_)
    return [ActivityTypeOut.model_validate(r) for r in rows]


@router.get("/availability", status_code=200, response_model=AvailabilityOut)
async def availability(
    session: Session,
    user: OptionalUser,
    from_: Annotated[datetime, Query(alias="from")],
    to: Annotated[datetime, Query()],
    space_id: uuid.UUID | None = None,
    service_: Annotated[Service | None, Query(alias="service")] = None,
) -> AvailabilityOut:
    is_staff = user is not None and bool({r.role for r in user.roles} & STAFF_ROLES)
    return await AvailabilityService(session).query(space_id, service_, from_, to, is_staff)
