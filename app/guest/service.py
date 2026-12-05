import hmac
import secrets
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, update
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
SESSION_MINUTES = 120
GENERIC_CODE_MESSAGE = "Si el correo es válido, te enviamos un código de verificación."


def _now() -> datetime:
    return datetime.now(UTC)


async def send_code(session: AsyncSession, settings: Settings, email: str) -> None:
    domain = await allowed_domain(session)
    if email.endswith(f"@{domain}"):
        raise AppError(
            "USE_INSTITUTIONAL_LOGIN",
            "Si eres personal de SENASA, ingresa con tu cuenta institucional.",
            422,
        )
    if not limiter.hit(f"guest-code-email:{email}", 3, 600):
        raise AppError(
            "RATE_LIMITED", "Demasiados intentos. Intenta nuevamente en unos minutos.", 429
        )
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
        subject="Tu código de verificación de ReservaEspacios",
        body_text=(
            f"Tu código de verificación es {code}. Vence en {CODE_MINUTES} minutos.\n\n"
            "Si no lo solicitaste, ignora este mensaje."
        ),
        payload={"code": code},
    )
    await session.commit()


async def verify_code(session: AsyncSession, settings: Settings, email: str, code: str) -> None:
    """Valida el código; lanza CODE_INVALID si no coincide (y cuenta el intento)."""
    token = await session.scalar(
        select(AuthToken)
        .where(
            AuthToken.purpose == PURPOSE,
            AuthToken.email == email,
            AuthToken.used_at.is_(None),
            AuthToken.expires_at > _now(),
        )
        .order_by(AuthToken.created_at.desc())
        .limit(1)
    )
    invalid = AppError("CODE_INVALID", "El código no es válido o ya venció.", 400)
    if token is None:
        raise invalid
    expected = hash_guest_code(settings.jwt_secret, email, code)
    if hmac.compare_digest(token.token_hash, expected):
        token.used_at = _now()
        await session.commit()
        return
    token.attempts += 1
    if token.attempts >= MAX_ATTEMPTS:
        token.used_at = _now()
    await session.commit()
    raise invalid
