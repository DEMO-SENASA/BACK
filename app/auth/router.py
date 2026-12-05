from typing import Annotated

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth import service
from app.auth.deps import COOKIE_NAME, get_current_user
from app.auth.models import User
from app.auth.schemas import (
    ActivateIn,
    ForgotPasswordIn,
    LoginIn,
    MeOut,
    MessageOut,
    OrgUnitOut,
    RegisterIn,
    ResetPasswordIn,
)
from app.core.db import get_session
from app.core.rate_limit import rate_limit
from app.core.security import create_access_token

router = APIRouter(prefix="/auth", tags=["auth"])
org_units_router = APIRouter(tags=["auth"])

Session = Annotated[AsyncSession, Depends(get_session)]


@router.post(
    "/register",
    status_code=202,
    response_model=MessageOut,
    dependencies=[Depends(rate_limit("register", 10, 600))],
)
async def register(data: RegisterIn, session: Session, request: Request) -> MessageOut:
    await service.register(session, request.app.state.settings, data)
    return MessageOut(message=service.GENERIC_REGISTER_MESSAGE)


@router.post("/activate", status_code=204, dependencies=[Depends(rate_limit("activate", 20, 600))])
async def activate(data: ActivateIn, session: Session) -> Response:
    await service.activate(session, data.token, data.password)
    return Response(status_code=204)


@router.post(
    "/login",
    status_code=200,
    response_model=MeOut,
    dependencies=[Depends(rate_limit("login", 10, 60))],
)
async def login(data: LoginIn, session: Session, request: Request, response: Response) -> MeOut:
    settings = request.app.state.settings
    user = await service.login(session, data.email, data.password)
    response.set_cookie(
        COOKIE_NAME,
        create_access_token(user.id, settings.jwt_secret, settings.access_token_minutes),
        max_age=settings.access_token_minutes * 60,
        path="/api",
        httponly=True,
        samesite="lax",
        secure=settings.secure_cookies,
    )
    return service.to_me(user)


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


@router.get("/me", status_code=200, response_model=MeOut)
async def me(user: Annotated[User, Depends(get_current_user)]) -> MeOut:
    return service.to_me(user)


@router.post(
    "/password/forgot",
    status_code=202,
    response_model=MessageOut,
    dependencies=[Depends(rate_limit("forgot", 5, 600))],
)
async def forgot_password(data: ForgotPasswordIn, session: Session, request: Request) -> MessageOut:
    await service.forgot_password(session, request.app.state.settings, data.email)
    return MessageOut(message=service.GENERIC_FORGOT_MESSAGE)


@router.post(
    "/password/reset",
    status_code=204,
    dependencies=[Depends(rate_limit("reset", 20, 600))],
)
async def reset_password(data: ResetPasswordIn, session: Session) -> Response:
    await service.reset_password(session, data.token, data.password)
    return Response(status_code=204)


@org_units_router.get("/org-units", status_code=200, response_model=list[OrgUnitOut])
async def list_org_units(session: Session) -> list[OrgUnitOut]:
    units = await service.list_org_units(session)
    return [OrgUnitOut.model_validate(u) for u in units]
