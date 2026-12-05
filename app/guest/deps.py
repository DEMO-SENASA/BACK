from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Annotated

from fastapi import Cookie, Request

from app.core.errors import AppError
from app.core.security import decode_guest_token

COOKIE_NAME = "guest_session"


@dataclass
class GuestSession:
    email: str
    expires_at: datetime


def get_guest_session(
    request: Request, guest_session: Annotated[str | None, Cookie()] = None
) -> GuestSession:
    claims = (
        decode_guest_token(guest_session, request.app.state.settings.jwt_secret)
        if guest_session
        else None
    )
    if claims is None or not claims.get("sub"):
        raise AppError("GUEST_UNAUTHENTICATED", "Verifica tu correo para continuar.", 401)
    return GuestSession(claims["sub"], datetime.fromtimestamp(claims["exp"], UTC))


def get_guest_email(request: Request, guest_session: Annotated[str | None, Cookie()] = None) -> str:
    """Dependencia para la Fase 3: correo verificado del invitado."""
    return get_guest_session(request, guest_session).email
