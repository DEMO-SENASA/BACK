from typing import Annotated

from fastapi import APIRouter, Cookie, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import MessageOut
from app.core.db import get_session
from app.core.rate_limit import rate_limit
from app.core.session import (
    delete_session_cookie,
    mark_new_session,
    revoke_cookie_session,
    set_session_cookie,
    start_session,
)
from app.guest import service
from app.guest.deps import GuestSession, get_guest_session
from app.guest.schemas import EmailCodeIn, GuestSessionOut, VerifyIn

router = APIRouter(prefix="/guest", tags=["guest"])

Session = Annotated[AsyncSession, Depends(get_session)]


@router.post(
    "/email-code",
    status_code=202,
    response_model=MessageOut,
    dependencies=[Depends(rate_limit("guest-code", 5, 600))],
)
async def email_code(data: EmailCodeIn, session: Session, request: Request) -> MessageOut:
    await service.send_code(session, request.app.state.settings, data.email)
    return MessageOut(message=service.GENERIC_CODE_MESSAGE)


@router.post(
    "/verify",
    status_code=200,
    response_model=GuestSessionOut,
    dependencies=[Depends(rate_limit("guest-verify", 20, 600))],
)
async def verify(
    data: VerifyIn, session: Session, request: Request, response: Response
) -> GuestSessionOut:
    settings = request.app.state.settings
    await service.verify_code(session, settings, data.email, data.code)
    token, expires_at = start_session(settings, "guest", data.email)
    set_session_cookie(response, settings, "guest", token, expires_at)
    mark_new_session(request, "guest", expires_at)
    return GuestSessionOut(email=data.email, expires_at=expires_at)


@router.get("/me", status_code=200, response_model=GuestSessionOut)
async def me(guest: Annotated[GuestSession, Depends(get_guest_session)]) -> GuestSession:
    return guest


@router.post("/logout", status_code=204)
async def logout(
    request: Request, session: Session, guest_session: Annotated[str | None, Cookie()] = None
) -> Response:
    await revoke_cookie_session(request, session, guest_session, "guest")
    response = Response(status_code=204)
    delete_session_cookie(response, request.app.state.settings, "guest")
    return response
