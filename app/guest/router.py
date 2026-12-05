from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.schemas import MessageOut
from app.core.db import get_session
from app.core.rate_limit import rate_limit
from app.core.security import create_guest_token
from app.guest import service
from app.guest.deps import COOKIE_NAME, GuestSession, get_guest_session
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
    token = create_guest_token(data.email, settings.jwt_secret, service.SESSION_MINUTES)
    response.set_cookie(
        COOKIE_NAME,
        token,
        max_age=service.SESSION_MINUTES * 60,
        path="/api",
        httponly=True,
        samesite="lax",
        secure=settings.secure_cookies,
    )
    expires_at = datetime.now(UTC) + timedelta(minutes=service.SESSION_MINUTES)
    return GuestSessionOut(email=data.email, expires_at=expires_at)


@router.get("/me", status_code=200, response_model=GuestSessionOut)
async def me(guest: Annotated[GuestSession, Depends(get_guest_session)]) -> GuestSession:
    return guest


@router.post("/logout", status_code=204)
async def logout(request: Request) -> Response:
    response = Response(status_code=204)
    response.delete_cookie(
        COOKIE_NAME,
        path="/api",
        httponly=True,
        samesite="lax",
        secure=request.app.state.settings.secure_cookies,
    )
    return response
