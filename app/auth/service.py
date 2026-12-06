import json
import logging
from datetime import UTC, datetime, timedelta

from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import service as audit
from app.auth.models import AuthToken, OrgUnit, User, UserRole
from app.auth.schemas import MeOut, OrgUnitOut, RegisterIn
from app.core.config import Settings
from app.core.errors import AppError
from app.core.security import (
    check_password_policy,
    hash_password,
    hash_token,
    new_opaque_token,
    verify_password,
)
from app.email.outbox import enqueue_email, mask_email

logger = logging.getLogger(__name__)

ACTIVATION_HOURS = 24
RESET_HOURS = 1
MAX_FAILED_LOGINS = 5
LOCK_MINUTES = 15

GENERIC_REGISTER_MESSAGE = "Si el correo es válido, te enviamos un enlace para activar tu cuenta."
GENERIC_FORGOT_MESSAGE = (
    "Si el correo está registrado, te enviamos un enlace para restablecer tu contraseña."
)

# Hash de relleno para igualar tiempos cuando el usuario no existe.
_DUMMY_HASH = hash_password("relleno-no-valido-123")


def _now() -> datetime:
    return datetime.now(UTC)


def to_me(user: User) -> MeOut:
    return MeOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        org_unit=OrgUnitOut.model_validate(user.org_unit) if user.org_unit else None,
        position=user.position,
        phone=user.phone,
        roles=sorted(r.role for r in user.roles),
    )


async def list_org_units(session: AsyncSession) -> list[OrgUnit]:
    result = await session.scalars(
        select(OrgUnit).where(OrgUnit.active.is_(True)).order_by(OrgUnit.name)
    )
    return list(result)


async def get_user_by_email(session: AsyncSession, email: str) -> User | None:
    return await session.scalar(select(User).where(User.email == email.strip().lower()))


async def allowed_domain(session: AsyncSession) -> str:
    value = await session.scalar(
        text("SELECT value FROM app_settings WHERE key = 'allowed_email_domain'")
    )
    if isinstance(value, str) and value.startswith('"'):
        value = json.loads(value)
    return str(value or "senasa.gob.pe").lower()


async def issue_token(session: AsyncSession, user: User, purpose: str, hours: int) -> str:
    """Invalida los tokens vigentes del mismo propósito y crea uno nuevo (devuelve el crudo)."""
    await session.execute(
        update(AuthToken)
        .where(
            AuthToken.user_id == user.id,
            AuthToken.purpose == purpose,
            AuthToken.used_at.is_(None),
        )
        .values(used_at=_now())
    )
    raw = new_opaque_token()
    session.add(
        AuthToken(
            purpose=purpose,
            token_hash=hash_token(raw),
            user_id=user.id,
            expires_at=_now() + timedelta(hours=hours),
        )
    )
    return raw


def enqueue_activation_email(session: AsyncSession, settings: Settings, user: User, raw: str):
    link = f"{settings.frontend_base_url}/activar?token={raw}"
    enqueue_email(
        session,
        to=user.email,
        template="ACTIVATION",
        context={"full_name": user.full_name, "link": link, "hours": ACTIVATION_HOURS},
        payload={"link": link},
    )


async def register(session: AsyncSession, settings: Settings, data: RegisterIn) -> None:
    domain = await allowed_domain(session)
    if not data.email.endswith(f"@{domain}"):
        raise AppError("EMAIL_DOMAIN_NOT_ALLOWED", f"Usa tu correo institucional @{domain}.", 422)
    check_password_policy(data.password)
    org_unit = await session.get(OrgUnit, data.org_unit_id)
    if org_unit is None or not org_unit.active:
        raise AppError("ORG_UNIT_INVALID", "Selecciona una unidad orgánica válida.", 422)

    user = await get_user_by_email(session, data.email)
    if user is not None and user.status != "PENDING_ACTIVATION":
        return  # no se revela que la cuenta existe
    if user is None:
        user = User(email=data.email, status="PENDING_ACTIVATION")
        session.add(user)
        user.roles = [UserRole(role="SOLICITANTE")]
    user.full_name = data.full_name.strip()
    user.org_unit_id = data.org_unit_id
    user.position = data.position
    user.phone = data.phone
    user.password_hash = hash_password(data.password)
    await session.flush()
    raw = await issue_token(session, user, "ACTIVATION", ACTIVATION_HOURS)
    enqueue_activation_email(session, settings, user, raw)
    await session.commit()


async def _find_valid_token(session: AsyncSession, raw: str, purpose: str) -> AuthToken:
    token = await session.scalar(
        select(AuthToken).where(
            AuthToken.token_hash == hash_token(raw),
            AuthToken.purpose == purpose,
            AuthToken.used_at.is_(None),
            AuthToken.expires_at > _now(),
        )
    )
    if token is None or token.user_id is None:
        raise AppError("TOKEN_INVALID", "El enlace no es válido o ya venció.", 400)
    return token


async def activate(session: AsyncSession, token_raw: str, password: str | None) -> None:
    token = await _find_valid_token(session, token_raw, "ACTIVATION")
    user = await session.get(User, token.user_id)
    if user is None or user.status != "PENDING_ACTIVATION":
        raise AppError("TOKEN_INVALID", "El enlace no es válido o ya venció.", 400)
    if password is None and user.password_hash is None:
        raise AppError("PASSWORD_REQUIRED", "Define una contraseña para activar tu cuenta.", 422)
    if password is not None:
        check_password_policy(password)
        user.password_hash = hash_password(password)
    user.status = "ACTIVE"
    token.used_at = _now()
    await session.commit()


async def login(session: AsyncSession, email: str, password: str) -> User:
    user = await get_user_by_email(session, email)
    if user is None:
        verify_password(password, _DUMMY_HASH)
        raise AppError("INVALID_CREDENTIALS", "Correo o contraseña incorrectos.", 401)

    now = _now()
    if user.locked_until and user.locked_until > now:
        minutes = max(1, int((user.locked_until - now).total_seconds() // 60) + 1)
        raise AppError(
            "ACCOUNT_LOCKED",
            f"Cuenta bloqueada temporalmente. Intenta nuevamente en {minutes} minutos.",
            423,
            {"minutes_remaining": minutes},
        )

    if not verify_password(password, user.password_hash or _DUMMY_HASH):
        user.failed_login_count += 1
        if user.failed_login_count >= MAX_FAILED_LOGINS:
            user.locked_until = now + timedelta(minutes=LOCK_MINUTES)
            user.failed_login_count = 0
        await session.commit()
        raise AppError("INVALID_CREDENTIALS", "Correo o contraseña incorrectos.", 401)

    if user.status == "PENDING_ACTIVATION":
        raise AppError(
            "ACCOUNT_NOT_ACTIVE",
            "Activa tu cuenta con el enlace que enviamos a tu correo.",
            403,
        )
    if user.status != "ACTIVE":
        raise AppError("INVALID_CREDENTIALS", "Correo o contraseña incorrectos.", 401)

    user.failed_login_count = 0
    user.locked_until = None
    user.last_login_at = now
    await session.commit()
    return user


async def forgot_password(session: AsyncSession, settings: Settings, email: str) -> None:
    user = await get_user_by_email(session, email)
    if user is None or user.status != "ACTIVE":
        return
    raw = await issue_token(session, user, "PASSWORD_RESET", RESET_HOURS)
    link = f"{settings.frontend_base_url}/restablecer?token={raw}"
    enqueue_email(
        session,
        to=user.email,
        template="PASSWORD_RESET",
        context={"full_name": user.full_name, "link": link, "hours": RESET_HOURS},
        payload={"link": link},
    )
    await session.commit()


async def reset_password(session: AsyncSession, token_raw: str, password: str) -> None:
    token = await _find_valid_token(session, token_raw, "PASSWORD_RESET")
    check_password_policy(password)
    user = await session.get(User, token.user_id)
    if user is None or user.status != "ACTIVE":
        raise AppError("TOKEN_INVALID", "El enlace no es válido o ya venció.", 400)
    user.password_hash = hash_password(password)
    user.failed_login_count = 0
    user.locked_until = None
    await session.execute(
        update(AuthToken)
        .where(
            AuthToken.user_id == user.id,
            AuthToken.purpose == "PASSWORD_RESET",
            AuthToken.used_at.is_(None),
        )
        .values(used_at=_now())
    )
    await session.commit()


async def create_admin(session: AsyncSession, email: str, full_name: str) -> None:
    """Para la CLI: crea un usuario ADMIN+SOLICITANTE pendiente de activar (sin contraseña)."""
    email = email.strip().lower()
    if await get_user_by_email(session, email) is not None:
        raise AppError("USER_EXISTS", "Ya existe un usuario con ese correo.", 409)
    user = User(email=email, full_name=full_name.strip())
    session.add(user)
    await session.flush()
    session.add_all([UserRole(user_id=user.id, role=r) for r in ("ADMIN", "SOLICITANTE")])
    # Actor «sistema»: la CLI no tiene sesión de usuario.
    await audit.record(
        session,
        None,
        "USER_CREATED",
        "user",
        user.id,
        {
            "email": {"from": None, "to": mask_email(email)},
            "roles": {"from": None, "to": ["ADMIN", "SOLICITANTE"]},
        },
    )
    await session.commit()


async def create_activation_link(session: AsyncSession, settings: Settings, email: str) -> str:
    """Para la CLI: nuevo token de activación de un usuario pendiente."""
    user = await get_user_by_email(session, email)
    if user is None or user.status != "PENDING_ACTIVATION":
        raise AppError("USER_NOT_PENDING", "El usuario no existe o no está pendiente.", 404)
    raw = await issue_token(session, user, "ACTIVATION", ACTIVATION_HOURS)
    await session.commit()
    return f"{settings.frontend_base_url}/activar?token={raw}"
