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
MAX_FAILED_PER_ACCOUNT_HOUR = 50  # tope global por correo, sin importar la IP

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


async def _invalidate_tokens(session: AsyncSession, user: User, purpose: str) -> None:
    await session.execute(
        update(AuthToken)
        .where(
            AuthToken.user_id == user.id,
            AuthToken.purpose == purpose,
            AuthToken.used_at.is_(None),
        )
        .values(used_at=_now())
    )


async def issue_token(
    session: AsyncSession, user: User, purpose: str, hours: int, *, invalidate_previous: bool = True
) -> str:
    """Crea un token nuevo (devuelve el crudo); por defecto invalida los vigentes del propósito."""
    if invalidate_previous:
        await _invalidate_tokens(session, user, purpose)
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
    """Registro sin contraseña. Nunca modifica una cuenta existente y responde siempre igual."""
    domain = await allowed_domain(session)
    if not data.email.endswith(f"@{domain}"):
        raise AppError("EMAIL_DOMAIN_NOT_ALLOWED", f"Usa tu correo institucional @{domain}.", 422)
    org_unit = await session.get(OrgUnit, data.org_unit_id)
    if org_unit is None or not org_unit.active:
        raise AppError("ORG_UNIT_INVALID", "Selecciona una unidad orgánica válida.", 422)

    user = await get_user_by_email(session, data.email)
    if user is not None and user.status == "ACTIVE":
        base = settings.frontend_base_url
        enqueue_email(
            session,
            to=user.email,
            template="ACCOUNT_EXISTS",
            context={
                "full_name": user.full_name,
                "link": f"{base}/ingresar",
                "recover_link": f"{base}/recuperar",
            },
            payload={"link": f"{base}/ingresar"},
        )
        await session.commit()
        return
    if user is not None and user.status != "PENDING_ACTIVATION":
        return  # deshabilitada: no se revela ni se escribe nada
    if user is None:
        user = User(
            email=data.email,
            status="PENDING_ACTIVATION",
            full_name=data.full_name.strip(),
            org_unit_id=data.org_unit_id,
            position=data.position,
            phone=data.phone,
        )
        session.add(user)
        user.roles = [UserRole(role="SOLICITANTE")]
        await session.flush()
    # Cuenta pendiente: solo se reenvía la activación; los enlaces anteriores siguen válidos para
    # que un tercero no pueda anular el enlace que recibió el dueño del correo.
    raw = await issue_token(
        session, user, "ACTIVATION", ACTIVATION_HOURS, invalidate_previous=False
    )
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


async def activate(session: AsyncSession, token_raw: str, password: str) -> None:
    token = await _find_valid_token(session, token_raw, "ACTIVATION")
    user = await session.get(User, token.user_id)
    if user is None or user.status != "PENDING_ACTIVATION":
        raise AppError("TOKEN_INVALID", "El enlace no es válido o ya venció.", 400)
    check_password_policy(password)
    user.password_hash = hash_password(password)
    user.status = "ACTIVE"
    await _invalidate_tokens(session, user, "ACTIVATION")  # incluye este y los demás enlaces
    await session.commit()


def _locked_error(minutes: int) -> AppError:
    return AppError(
        "ACCOUNT_LOCKED",
        f"Cuenta bloqueada temporalmente. Intenta nuevamente en {minutes} minutos.",
        423,
        {"minutes_remaining": minutes},
    )


async def _check_lock(session: AsyncSession, email: str, ip_hash: str) -> None:
    """423 si el par (correo, IP) está bloqueado o el correo supera el tope global por hora.

    No consulta `users`: aplica igual a correos inexistentes (no revela si la cuenta existe).
    """
    remaining = await session.scalar(
        text(
            "SELECT EXTRACT(EPOCH FROM locked_until - now()) FROM login_attempts "
            "WHERE email = :email AND ip_hash = :ip AND locked_until > now()"
        ),
        {"email": email, "ip": ip_hash},
    )
    if remaining is not None:
        raise _locked_error(max(1, int(remaining // 60) + 1))
    total = await session.scalar(
        text(
            "SELECT COALESCE(sum(failed_count), 0) FROM login_attempts "
            "WHERE email = :email AND updated_at > now() - interval '1 hour'"
        ),
        {"email": email},
    )
    if total >= MAX_FAILED_PER_ACCOUNT_HOUR:
        raise _locked_error(LOCK_MINUTES)


async def _register_failure(session: AsyncSession, email: str, ip_hash: str) -> None:
    """Upsert atómico del contador: sin carreras entre intentos simultáneos."""
    await session.execute(
        text(
            """
            INSERT INTO login_attempts (email, ip_hash, failed_count, window_started_at)
            VALUES (:email, :ip, 1, now())
            ON CONFLICT (email, ip_hash) DO UPDATE SET
              failed_count = CASE
                WHEN login_attempts.window_started_at < now() - make_interval(mins => :lock)
                THEN 1 ELSE login_attempts.failed_count + 1 END,
              window_started_at = CASE
                WHEN login_attempts.window_started_at < now() - make_interval(mins => :lock)
                THEN now() ELSE login_attempts.window_started_at END,
              locked_until = CASE
                WHEN (CASE
                    WHEN login_attempts.window_started_at < now() - make_interval(mins => :lock)
                    THEN 1 ELSE login_attempts.failed_count + 1 END) >= :max
                THEN now() + make_interval(mins => :lock)
                ELSE login_attempts.locked_until END
            """
        ),
        {"email": email, "ip": ip_hash, "lock": LOCK_MINUTES, "max": MAX_FAILED_LOGINS},
    )


async def clear_login_attempts(session: AsyncSession, email: str) -> None:
    """Borra los intentos de un correo (restablecimiento de contraseña, desbloqueo)."""
    await session.execute(text("DELETE FROM login_attempts WHERE email = :email"), {"email": email})


async def login(session: AsyncSession, email: str, password: str, ip_hash: str) -> User:
    email = email.strip().lower()
    await _check_lock(session, email, ip_hash)
    user = await get_user_by_email(session, email)

    if user is None or not verify_password(password, user.password_hash or _DUMMY_HASH):
        if user is None:
            verify_password(password, _DUMMY_HASH)  # iguala el tiempo con un usuario real
        await _register_failure(session, email, ip_hash)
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

    await session.execute(
        text("DELETE FROM login_attempts WHERE email = :email AND ip_hash = :ip"),
        {"email": email, "ip": ip_hash},
    )
    user.last_login_at = _now()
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
    await clear_login_attempts(session, user.email)
    user.sessions_valid_after = _now()  # invalida las sesiones iniciadas antes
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
