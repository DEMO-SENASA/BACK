import uuid
from collections.abc import Callable
from typing import Annotated

from fastapi import Cookie, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import User
from app.core.db import get_session
from app.core.errors import AppError
from app.core.security import decode_token

COOKIE_NAME = "access_token"


def _unauthenticated() -> AppError:
    return AppError("UNAUTHENTICATED", "Debes iniciar sesión.", 401)


async def get_current_user(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    access_token: Annotated[str | None, Cookie()] = None,
) -> User:
    if not access_token:
        raise _unauthenticated()
    claims = decode_token(access_token, request.app.state.settings.jwt_secret)
    if claims is None:
        raise _unauthenticated()
    try:
        user_id = uuid.UUID(claims["sub"])
    except (KeyError, ValueError):
        raise _unauthenticated() from None
    user = await session.get(User, user_id)
    if user is None or user.status != "ACTIVE":
        raise _unauthenticated()
    return user


def require_roles(*roles: str) -> Callable[..., User]:
    """Dependencia: exige que el usuario tenga al menos uno de los roles."""

    def dependency(user: Annotated[User, Depends(get_current_user)]) -> User:
        if not {r.role for r in user.roles} & set(roles):
            raise AppError("FORBIDDEN", "No tienes permiso para esta acción.", 403)
        return user

    return dependency


async def get_optional_user(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    access_token: Annotated[str | None, Cookie()] = None,
) -> User | None:
    """Usuario de la sesión si existe y es válida; None (sin error) si no."""
    try:
        return await get_current_user(request, session, access_token)
    except AppError:
        return None
