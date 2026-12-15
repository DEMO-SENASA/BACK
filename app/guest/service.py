import hmac
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import AuthToken
from app.auth.service import allowed_domain
from app.core.config import Settings
from app.core.errors import AppError
from app.core.rate_limit import limiter
from app.core.security import hash_guest_code
from app.email.outbox import enqueue_email

PURPOSE = "GUEST_EMAIL_CODE"
CODE_MINUTES = 10
MAX_ATTEMPTS = 5
DAILY_MAX_ATTEMPTS = 20
RESEND_SECONDS = 60
GENERIC_CODE_MESSAGE = "Si el correo es válido, te enviamos un código de verificación."


def _now() -> datetime:
    return datetime.now(UTC)


def _limiter_key(email: str) -> str:
    """Correo normalizado (minúsculas, sin '+etiqueta') para que los alias no evadan el límite."""
    local, _, domain = email.lower().partition("@")
    return f"guest-code-email:{local.split('+', 1)[0]}@{domain}"


async def _ensure_not_blocked(session: AsyncSession, email: str) -> None:
    """Tope diario de intentos fallidos por correo, calculado desde la BD."""
    total = await session.scalar(
        select(func.coalesce(func.sum(AuthToken.attempts), 0)).where(
            AuthToken.purpose == PURPOSE,
            AuthToken.email == email,
            AuthToken.created_at > func.now() - timedelta(hours=24),
        )
    )
    if int(total or 0) >= DAILY_MAX_ATTEMPTS:
        raise AppError(
            "RATE_LIMITED",
            "Por seguridad, se bloqueó temporalmente la verificación de este correo. "
            "Intenta nuevamente mañana o usa el enlace de seguimiento que recibiste por correo.",
            429,
        )


async def send_code(session: AsyncSession, settings: Settings, email: str) -> None:
    domain = await allowed_domain(session)
    if email.endswith(f"@{domain}"):
        raise AppError(
            "USE_INSTITUTIONAL_LOGIN",
            "Si eres personal de SENASA, ingresa con tu cuenta institucional.",
            422,
        )
    if not limiter.hit(_limiter_key(email), 3, 600):
        raise AppError(
            "RATE_LIMITED", "Demasiados intentos. Intenta nuevamente en unos minutos.", 429
        )
    await _ensure_not_blocked(session, email)
    too_soon = await session.scalar(
        select(
            func.max(AuthToken.created_at) > func.now() - timedelta(seconds=RESEND_SECONDS)
        ).where(AuthToken.purpose == PURPOSE, AuthToken.email == email)
    )
    if too_soon:
        raise AppError("RATE_LIMITED", "Espera un minuto antes de pedir otro código.", 429)
    await session.execute(
        update(AuthToken)
        .where(AuthToken.purpose == PURPOSE, AuthToken.email == email, AuthToken.used_at.is_(None))
        .values(used_at=_now())
    )
    code = f"{secrets.randbelow(1_000_000):06d}"
    session.add(
        AuthToken(
            purpose=PURPOSE,
            token_hash=hash_guest_code(settings.jwt_secret, email, code),
            email=email,
            expires_at=_now() + timedelta(minutes=CODE_MINUTES),
        )
    )
    enqueue_email(
        session,
        to=email,
        template="GUEST_CODE",
        context={"verification_code": code, "minutes": CODE_MINUTES, "external": True},
        payload={"code": code},
    )
    await session.commit()


async def verify_code(session: AsyncSession, settings: Settings, email: str, code: str) -> None:
    """Valida el código; el intento se cuenta de forma atómica antes de comparar."""
    await _ensure_not_blocked(session, email)
    invalid = AppError("CODE_INVALID", "El código no es válido o ya venció.", 400)
    token = await session.scalar(
        select(AuthToken)
        .where(
            AuthToken.purpose == PURPOSE,
            AuthToken.email == email,
            AuthToken.used_at.is_(None),
            AuthToken.expires_at > func.now(),
        )
        .order_by(AuthToken.created_at.desc())
        .limit(1)
    )
    if token is None:
        raise invalid
    token_id, token_hash = token.id, token.token_hash
    attempts = await session.scalar(
        text(
            "UPDATE auth_tokens SET attempts = attempts + 1 WHERE id = :id AND used_at IS NULL "
            "AND attempts < :max AND expires_at > now() RETURNING attempts"
        ),
        {"id": token_id, "max": MAX_ATTEMPTS},
    )
    await session.commit()
    if attempts is None:
        raise invalid
    expected = hash_guest_code(settings.jwt_secret, email, code)
    if hmac.compare_digest(token_hash, expected):
        # Solo una verificación concurrente puede consumir el código.
        used = await session.scalar(
            text(
                "UPDATE auth_tokens SET used_at = now() WHERE id = :id AND used_at IS NULL "
                "RETURNING id"
            ),
            {"id": token_id},
        )
        await session.commit()
        if used is None:
            raise invalid
        return
    if attempts >= MAX_ATTEMPTS:
        await session.execute(
            text("UPDATE auth_tokens SET used_at = now() WHERE id = :id AND used_at IS NULL"),
            {"id": token_id},
        )
        await session.commit()
    raise invalid
