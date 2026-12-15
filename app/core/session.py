"""Sesiones con vencimiento por inactividad, máximo absoluto y revocación en BD."""

from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from fastapi import Request, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.middleware.base import BaseHTTPMiddleware

from app.core.config import Settings
from app.core.errors import AppError
from app.core.security import decode_session_token, issue_session_token

USER_COOKIE = "access_token"
GUEST_COOKIE = "guest_session"
_COOKIES = {"user": USER_COOKIE, "guest": GUEST_COOKIE}
_TYP = {"user": "access", "guest": "guest"}
EXPIRES_HEADER = "X-Session-Expires-At"
KIND_HEADER = "X-Session-Kind"
RENEW_HEADER = "X-Session-Renew"


@dataclass
class SessionInfo:
    kind: str  # "user" | "guest"
    token: str | None  # token renovado a enviar como cookie (None = no renovar)
    expires_at: datetime


def _limits(settings: Settings, kind: str) -> tuple[timedelta, timedelta]:
    if kind == "user":
        return (
            timedelta(minutes=settings.session_idle_minutes),
            timedelta(hours=settings.session_max_hours),
        )
    return (
        timedelta(minutes=settings.guest_session_idle_minutes),
        timedelta(minutes=settings.guest_session_max_minutes),
    )


def start_session(settings: Settings, kind: str, sub: str) -> tuple[str, datetime]:
    """Sesión nueva (login / verificación): devuelve (token, vencimiento)."""
    idle, max_age = _limits(settings, kind)
    return issue_session_token(sub, _TYP[kind], settings.jwt_secret, idle, max_age)


def set_session_cookie(
    response: Response, settings: Settings, kind: str, token: str, expires_at: datetime
) -> None:
    max_age = max(0, int((expires_at - datetime.now(UTC)).total_seconds()))
    response.set_cookie(
        _COOKIES[kind],
        token,
        max_age=max_age,
        path="/api",
        httponly=True,
        samesite="lax",
        secure=settings.secure_cookies,
    )


def delete_session_cookie(response: Response, settings: Settings, kind: str) -> None:
    response.delete_cookie(
        _COOKIES[kind], path="/api", httponly=True, samesite="lax", secure=settings.secure_cookies
    )


def mark_new_session(request: Request, kind: str, expires_at: datetime) -> None:
    """Login/verify ya pusieron la cookie: solo se añaden las cabeceras informativas."""
    request.state.session = SessionInfo(kind, None, expires_at)


async def authenticate(
    request: Request,
    db: AsyncSession,
    token: str | None,
    kind: str,
    unauthenticated: Callable[[], AppError],
) -> dict:
    """Valida el token (firma, vencimiento, revocación) y devuelve los claims.

    No renueva: quien llama valida lo demás (p. ej. el usuario) y luego usa `renew_session`.
    """
    settings: Settings = request.app.state.settings
    claims = decode_session_token(token, settings.jwt_secret, _TYP[kind]) if token else None
    if claims is None or not claims.get("sub"):
        raise unauthenticated()
    if await is_revoked(db, claims["sid"]):
        raise unauthenticated()
    return claims


def renew_session(request: Request, kind: str, claims: dict) -> SessionInfo:
    """Fija la renovación de la cookie; solo tras validar por completo la sesión."""
    settings: Settings = request.app.state.settings
    expires_at = datetime.fromtimestamp(claims["exp"], UTC)
    new_token = None
    if request.headers.get(RENEW_HEADER) != "0":
        idle, max_age = _limits(settings, kind)
        new_token, expires_at = issue_session_token(
            claims["sub"],
            _TYP[kind],
            settings.jwt_secret,
            idle,
            max_age,
            sid=claims["sid"],
            auth_time=claims["auth_time"],
        )
    info = SessionInfo(kind, new_token, expires_at)
    request.state.session = info
    return info


async def revoke(db: AsyncSession, sid: str, expires_at: datetime) -> None:
    await db.execute(
        text(
            "INSERT INTO revoked_sessions (sid, expires_at) VALUES (:sid, :exp) "
            "ON CONFLICT (sid) DO NOTHING"
        ),
        {"sid": sid, "exp": expires_at},
    )
    await db.commit()


async def is_revoked(db: AsyncSession, sid: str) -> bool:
    # El sid viene de un token firmado por nosotros (siempre uuid); un error de BD debe ser 500.
    found = await db.scalar(text("SELECT 1 FROM revoked_sessions WHERE sid = :sid"), {"sid": sid})
    return found is not None


async def purge_expired(db: AsyncSession) -> int:
    """Borra revocaciones cuyo token ya no podría usarse de todos modos."""
    result = await db.execute(text("DELETE FROM revoked_sessions WHERE expires_at < now()"))
    await db.commit()
    return result.rowcount or 0


async def revoke_cookie_session(
    request: Request, db: AsyncSession, token: str | None, kind: str
) -> None:
    """Logout: revoca la sesión del token aunque ya haya vencido (idempotente, sin errores)."""
    if not token:
        return
    claims = decode_session_token(
        token, request.app.state.settings.jwt_secret, _TYP[kind], verify_exp=False
    )
    if claims is None:
        return
    max_age = _limits(request.app.state.settings, kind)[1]
    try:
        absolute = datetime.fromtimestamp(claims["auth_time"], UTC) + max_age
        exp = datetime.fromtimestamp(claims["exp"], UTC)
        await revoke(db, claims["sid"], max(absolute, exp))
    except Exception:  # sid inválido: nada que revocar
        await db.rollback()


class SessionHeadersMiddleware(BaseHTTPMiddleware):
    """Renueva la cookie de sesión y publica el vencimiento en cabeceras."""

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        response = await call_next(request)
        info: SessionInfo | None = getattr(request.state, "session", None)
        if info is None or response.status_code == 401:
            return response
        if info.token is not None:
            cookie = _COOKIES[info.kind]
            already = any(
                h.startswith(f"{cookie}=") for h in response.headers.getlist("set-cookie")
            )
            if not already:
                set_session_cookie(
                    response, request.app.state.settings, info.kind, info.token, info.expires_at
                )
        response.headers[EXPIRES_HEADER] = info.expires_at.isoformat().replace("+00:00", "Z")
        response.headers[KIND_HEADER] = info.kind
        return response


async def purge_login_attempts(db: AsyncSession) -> int:
    """Borra contadores de inicio de sesión inactivos (>24 h) y sin bloqueo vigente."""
    result = await db.execute(
        text(
            "DELETE FROM login_attempts WHERE updated_at < now() - interval '24 hours' "
            "AND (locked_until IS NULL OR locked_until < now())"
        )
    )
    await db.commit()
    return result.rowcount or 0
