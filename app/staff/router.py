import uuid
from datetime import datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import require_roles
from app.auth.models import User
from app.core.db import get_session
from app.domain.enums import RequesterType, Role, Service
from app.domain.enums import RequestStatus as S
from app.staff.schemas import (
    ApproveIn,
    CalendarOut,
    CountersOut,
    NoteIn,
    ReasonIn,
    RescheduleIn,
    StaffRequestDetailOut,
    StaffRequestPageOut,
)
from app.staff.service import StaffService

Session = Annotated[AsyncSession, Depends(get_session)]
Staff = Annotated[User, Depends(require_roles(Role.REVISOR, Role.APROBADOR, Role.ADMIN))]
RequestId = uuid.UUID

router = APIRouter(prefix="/staff/requests", tags=["staff"])
calendar_router = APIRouter(prefix="/staff/calendar", tags=["staff"])


@router.get("", response_model=StaffRequestPageOut)
async def list_requests(
    _: Staff,
    session: Session,
    status: Annotated[list[S] | None, Query()] = None,
    service: Service | None = None,
    space_id: uuid.UUID | None = None,
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
    q: Annotated[str | None, Query(max_length=100)] = None,
    overdue: bool | None = None,
    requester_type: RequesterType | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
    sort: Literal["recent", "due"] = "recent",
):
    return await StaffService(session).list_requests(
        statuses=status,
        service=service,
        space_id=space_id,
        start=from_,
        end=to,
        q=q,
        overdue=overdue,
        requester_type=requester_type,
        page=page,
        page_size=page_size,
        sort=sort,
    )


@router.get("/counters", response_model=CountersOut)
async def counters(user: Staff, session: Session):
    return await StaffService(session).counters(user)


@router.get("/{request_id}", response_model=StaffRequestDetailOut)
async def get_request(request_id: RequestId, user: Staff, session: Session):
    svc = StaffService(session)
    return await svc.detail(await svc.get(request_id), user)


@router.post("/{request_id}/start-review", response_model=StaffRequestDetailOut)
async def start_review(request_id: RequestId, user: Staff, session: Session):
    return await StaffService(session).start_review(user, request_id)


@router.post("/{request_id}/observe", response_model=StaffRequestDetailOut)
async def observe(request_id: RequestId, data: ReasonIn, user: Staff, session: Session):
    return await StaffService(session).observe(user, request_id, data.reason)


@router.post("/{request_id}/forward", response_model=StaffRequestDetailOut)
async def forward(request_id: RequestId, user: Staff, session: Session, data: NoteIn | None = None):
    return await StaffService(session).forward(user, request_id, data.note if data else None)


@router.post("/{request_id}/approve", response_model=StaffRequestDetailOut)
async def approve(
    request_id: RequestId, user: Staff, session: Session, data: ApproveIn | None = None
):
    data = data or ApproveIn()
    return await StaffService(session).approve(user, request_id, data.room_ids, data.note)


@router.post("/{request_id}/reject", response_model=StaffRequestDetailOut)
async def reject(request_id: RequestId, data: ReasonIn, user: Staff, session: Session):
    return await StaffService(session).reject(user, request_id, data.reason)


@router.post("/{request_id}/cancel", response_model=StaffRequestDetailOut)
async def cancel(request_id: RequestId, data: ReasonIn, user: Staff, session: Session):
    return await StaffService(session).cancel(user, request_id, data.reason)


@router.post("/{request_id}/reschedule", response_model=StaffRequestDetailOut)
async def reschedule(request_id: RequestId, data: RescheduleIn, user: Staff, session: Session):
    return await StaffService(session).reschedule(user, request_id, data)


@calendar_router.get("", response_model=CalendarOut)
async def calendar(
    _: Staff,
    session: Session,
    from_: Annotated[datetime, Query(alias="from")],
    to: datetime,
    space_id: uuid.UUID | None = None,
    service: Service | None = None,
    include_pending: bool = False,
):
    return await StaffService(session).calendar(from_, to, space_id, service, include_pending)
