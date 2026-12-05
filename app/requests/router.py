from typing import Annotated

from fastapi import APIRouter, Depends, Query, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_current_user
from app.auth.models import User
from app.core.db import get_session
from app.core.rate_limit import rate_limit
from app.domain.enums import RequestStatus
from app.guest.deps import get_guest_email
from app.requests.schemas import (
    CancelIn,
    RequestDetailOut,
    RequestIn,
    RequestPageOut,
    TrackingCancelIn,
)
from app.requests.service import RequestService
from app.requests.workflow import Actor

Session = Annotated[AsyncSession, Depends(get_session)]
CurrentUser = Annotated[User, Depends(get_current_user)]
GuestEmail = Annotated[str, Depends(get_guest_email)]
Status = Annotated[RequestStatus | None, Query()]
Page = Annotated[int, Query(ge=1)]
PageSize = Annotated[int, Query(ge=1, le=100)]

router = APIRouter(prefix="/requests", tags=["requests"])
guest_router = APIRouter(prefix="/guest/requests", tags=["guest-requests"])
tracking_router = APIRouter(
    prefix="/tracking",
    tags=["tracking"],
    dependencies=[Depends(rate_limit("tracking", 30, 600))],
)


async def _create(session: AsyncSession, actor: Actor, payload: RequestIn) -> RequestDetailOut:
    svc = RequestService(session)
    req = await svc.create(actor, payload)
    return await svc.detail(req)


async def _get(session: AsyncSession, actor: Actor, key: str) -> RequestDetailOut:
    svc = RequestService(session)
    return await svc.detail(await svc.get_owned(actor, key))


async def _put(
    session: AsyncSession, actor: Actor, key: str, payload: RequestIn
) -> RequestDetailOut:
    svc = RequestService(session)
    req = await svc.resubmit(actor, await svc.get_owned(actor, key), payload)
    return await svc.detail(req)


async def _cancel(session: AsyncSession, actor: Actor, key: str, data: CancelIn):
    svc = RequestService(session)
    req = await svc.cancel(actor, await svc.get_owned(actor, key), data.reason)
    return await svc.detail(req)


# --- Solicitante interno ---


@router.post("", status_code=201, response_model=RequestDetailOut)
async def create_request(payload: RequestIn, user: CurrentUser, session: Session):
    return await _create(session, Actor.of_user(user), payload)


@router.get("/mine", status_code=200, response_model=RequestPageOut)
async def my_requests(
    user: CurrentUser,
    session: Session,
    status: Status = None,
    page: Page = 1,
    page_size: PageSize = 20,
):
    return await RequestService(session).list_owned(Actor.of_user(user), status, page, page_size)


@router.get("/{request_id}", status_code=200, response_model=RequestDetailOut)
async def get_request(request_id: str, user: CurrentUser, session: Session):
    return await _get(session, Actor.of_user(user), request_id)


@router.put("/{request_id}", status_code=200, response_model=RequestDetailOut)
async def resubmit_request(
    request_id: str, payload: RequestIn, user: CurrentUser, session: Session
):
    return await _put(session, Actor.of_user(user), request_id, payload)


@router.post("/{request_id}/cancel", status_code=200, response_model=RequestDetailOut)
async def cancel_request(request_id: str, data: CancelIn, user: CurrentUser, session: Session):
    return await _cancel(session, Actor.of_user(user), request_id, data)


# --- Invitado ---


@guest_router.post("", status_code=201, response_model=RequestDetailOut)
async def guest_create(payload: RequestIn, email: GuestEmail, session: Session):
    return await _create(session, Actor.of_guest(email), payload)


@guest_router.get("", status_code=200, response_model=RequestPageOut)
async def guest_list(
    email: GuestEmail,
    session: Session,
    status: Status = None,
    page: Page = 1,
    page_size: PageSize = 20,
):
    return await RequestService(session).list_owned(Actor.of_guest(email), status, page, page_size)


@guest_router.get("/{code}", status_code=200, response_model=RequestDetailOut)
async def guest_get(code: str, email: GuestEmail, session: Session):
    return await _get(session, Actor.of_guest(email), code)


@guest_router.put("/{code}", status_code=200, response_model=RequestDetailOut)
async def guest_resubmit(code: str, payload: RequestIn, email: GuestEmail, session: Session):
    return await _put(session, Actor.of_guest(email), code, payload)


@guest_router.post("/{code}/cancel", status_code=200, response_model=RequestDetailOut)
async def guest_cancel(code: str, data: CancelIn, email: GuestEmail, session: Session):
    return await _cancel(session, Actor.of_guest(email), code, data)


# --- Seguimiento por enlace (sin sesión) ---


@tracking_router.get("/{code}", status_code=200, response_model=RequestDetailOut)
async def tracking_get(code: str, t: Annotated[str, Query(min_length=10)], session: Session):
    svc = RequestService(session)
    req, _ = await svc.get_by_tracking(code, t)
    return await svc.detail(req, sensitive=False)


@tracking_router.post("/{code}/cancel", status_code=200, response_model=RequestDetailOut)
async def tracking_cancel(code: str, data: TrackingCancelIn, request: Request, session: Session):
    svc = RequestService(session)
    req, actor = await svc.get_by_tracking(code, data.t)
    req = await svc.cancel(actor, req, data.reason)
    return await svc.detail(req, sensitive=False)
