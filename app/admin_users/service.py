import uuid

from fastapi import Request
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.admin_users.schemas import UserAdminOut, UserAdminUpdateIn, UserPageOut
from app.audit import service as audit
from app.auth import service as auth_service
from app.auth.models import OrgUnit, User, UserRole
from app.auth.schemas import OrgUnitOut
from app.core.config import Settings
from app.core.errors import AppError


def to_out(user: User) -> UserAdminOut:
    return UserAdminOut(
        id=user.id,
        email=user.email,
        full_name=user.full_name,
        org_unit=OrgUnitOut.model_validate(user.org_unit) if user.org_unit else None,
        position=user.position,
        phone=user.phone,
        status=user.status,  # type: ignore[arg-type]
        roles=sorted(r.role for r in user.roles),
        last_login_at=user.last_login_at,
        created_at=user.created_at,
    )


async def list_users(
    session: AsyncSession,
    q: str | None,
    role: str | None,
    status: str | None,
    page: int,
    page_size: int,
) -> UserPageOut:
    conditions = []
    if q and q.strip():
        term = q.strip()
        conditions.append(
            User.email.icontains(term, autoescape=True)
            | User.full_name.icontains(term, autoescape=True)
        )
    if role:
        conditions.append(User.roles.any(UserRole.role == role))
    if status:
        conditions.append(User.status == status)
    total = await session.scalar(select(func.count()).select_from(User).where(*conditions))
    users = await session.scalars(
        select(User)
        .where(*conditions)
        .order_by(User.full_name, User.id)
        .offset((page - 1) * page_size)
        .limit(page_size)
    )
    return UserPageOut(
        items=[to_out(u) for u in users], total=total or 0, page=page, page_size=page_size
    )


async def _get(session: AsyncSession, user_id: uuid.UUID) -> User:
    user = await session.get(User, user_id)
    if user is None:
        raise AppError("USER_NOT_FOUND", "El usuario no existe.", 404)
    return user


async def _ensure_other_active_admin(session: AsyncSession, excluding: uuid.UUID) -> None:
    count = await session.scalar(
        select(func.count())
        .select_from(User)
        .where(
            User.id != excluding,
            User.status == "ACTIVE",
            User.roles.any(UserRole.role == "ADMIN"),
        )
    )
    if not count:
        raise AppError("LAST_ADMIN", "Debe quedar al menos un administrador activo.", 409)


def _has_admin(user: User) -> bool:
    return any(r.role == "ADMIN" for r in user.roles)


async def update_user(
    session: AsyncSession,
    actor_id: uuid.UUID,
    user_id: uuid.UUID,
    data: UserAdminUpdateIn,
    request: Request | None = None,
) -> UserAdminOut:
    user = await _get(session, user_id)
    fields = data.model_fields_set
    old_status = user.status
    old = {"org_unit_id": user.org_unit_id, "position": user.position}
    old_phone = user.phone

    if data.status is not None and data.status != user.status:
        if data.status == "DISABLED":
            if user.id == actor_id:
                raise AppError(
                    "CANNOT_DISABLE_SELF", "No puedes deshabilitar tu propia cuenta.", 409
                )
            if user.status == "ACTIVE" and _has_admin(user):
                await _ensure_other_active_admin(session, user.id)
        elif user.password_hash is None:
            raise AppError("USER_NOT_ACTIVATED", "El usuario aún no activa su cuenta.", 409)
        user.status = data.status

    if "org_unit_id" in fields:
        if data.org_unit_id is not None:
            unit = await session.get(OrgUnit, data.org_unit_id)
            if unit is None or not unit.active:
                raise AppError("ORG_UNIT_INVALID", "Selecciona una unidad orgánica válida.", 422)
        user.org_unit_id = data.org_unit_id
    if "position" in fields:
        user.position = data.position
    if "phone" in fields:
        user.phone = data.phone

    await session.flush()
    await session.refresh(user)
    out = to_out(user)
    if user.status != old_status:
        action = "USER_DEACTIVATED" if user.status == "DISABLED" else "USER_ACTIVATED"
        status_change = audit.diff({"status": old_status}, {"status": user.status})
        await audit.record(session, actor_id, action, "user", user.id, status_change, request)
    # El teléfono es dato personal: solo se registra que cambió, no su valor.
    profile = audit.diff(old, {"org_unit_id": user.org_unit_id, "position": user.position})
    if user.phone != old_phone:
        profile["phone"] = {"changed": True}
    await audit.record(session, actor_id, "USER_UPDATED", "user", user.id, profile, request)
    await session.commit()
    return out


async def set_roles(
    session: AsyncSession,
    actor_id: uuid.UUID,
    user_id: uuid.UUID,
    roles: list[str],
    request: Request | None = None,
) -> UserAdminOut:
    user = await _get(session, user_id)
    wanted = set(roles) | {"SOLICITANTE"}
    current = {r.role for r in user.roles}
    if "ADMIN" in current and "ADMIN" not in wanted:
        if user.id == actor_id:
            raise AppError(
                "CANNOT_REMOVE_OWN_ADMIN", "No puedes quitarte tu propio rol de administrador.", 409
            )
        if user.status == "ACTIVE":
            await _ensure_other_active_admin(session, user.id)

    if current - wanted:
        await session.execute(
            delete(UserRole).where(UserRole.user_id == user.id, UserRole.role.in_(current - wanted))
        )
    session.add_all(
        UserRole(user_id=user.id, role=r, granted_by=actor_id) for r in wanted - current
    )
    await session.flush()
    await session.refresh(user, attribute_names=["roles"])
    out = to_out(user)
    changes = audit.diff({"roles": sorted(current)}, {"roles": sorted(wanted)})
    await audit.record(session, actor_id, "USER_ROLES_CHANGED", "user", user.id, changes, request)
    await session.commit()
    return out


async def send_activation_link(
    session: AsyncSession, settings: Settings, user_id: uuid.UUID
) -> None:
    user = await _get(session, user_id)
    if user.status != "PENDING_ACTIVATION":
        raise AppError("USER_ALREADY_ACTIVE", "La cuenta ya fue activada.", 409)
    raw = await auth_service.issue_token(session, user, "ACTIVATION", auth_service.ACTIVATION_HOURS)
    auth_service.enqueue_activation_email(session, settings, user, raw)
    await session.commit()
