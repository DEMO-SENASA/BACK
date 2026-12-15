from dataclasses import dataclass
from datetime import datetime
from typing import Annotated

from fastapi import Cookie, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.db import get_session
from app.core.errors import AppError
from app.core.session import authenticate, renew_session


@dataclass
class GuestSession:
    email: str
    expires_at: datetime


def _unauthenticated() -> AppError:
    return AppError("GUEST_UNAUTHENTICATED", "Verifica tu correo para continuar.", 401)


async def get_guest_session(
    request: Request,
    db: Annotated[AsyncSession, Depends(get_session)],
    guest_session: Annotated[str | None, Cookie()] = None,
) -> GuestSession:
    claims = await authenticate(request, db, guest_session, "guest", _unauthenticated)
    info = renew_session(request, "guest", claims)
    return GuestSession(claims["sub"], info.expires_at)


async def get_guest_email(guest: Annotated[GuestSession, Depends(get_guest_session)]) -> str:
    """Correo verificado del invitado."""
    return guest.email
