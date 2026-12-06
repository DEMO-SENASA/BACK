import hashlib
import hmac
import uuid
from datetime import date, datetime, time
from typing import Any

from fastapi import Request
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit.models import AuditLog
from app.audit.schemas import AuditOut, AuditPageOut
from app.auth.models import User
from app.core.client_ip import get_client_ip
from app.email.outbox import mask_email

SYSTEM_LABEL = "sistema"


def _jsonable(value: Any) -> Any:
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, time):
        return value.strftime("%H:%M")
    if isinstance(value, datetime | date):
        return value.isoformat()
    if isinstance(value, list | tuple | set):
        return [_jsonable(v) for v in value]
    return value


def diff(before: dict[str, Any], after: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """`{campo: {"from": x, "to": y}}` solo de los campos que cambian."""
    return {
        k: {"from": _jsonable(before.get(k)), "to": _jsonable(after[k])}
        for k in after
        if before.get(k) != after[k]
    }


def hash_ip(request: Request | None) -> str | None:
    """HMAC-SHA256 de la IP del cliente; nunca se guarda en claro."""
    if request is None:
        return None
    settings = request.app.state.settings
    key = (settings.audit_ip_salt or settings.jwt_secret).encode()
    return hmac.new(key, get_client_ip(request).encode(), hashlib.sha256).hexdigest()


async def record(
    session: AsyncSession,
    actor: User | uuid.UUID | None,
    action: str,
    entity: str,
    entity_id: uuid.UUID | str | None,
    changes: dict[str, Any],
    request: Request | None = None,
) -> None:
    """Inserta el registro en la misma transacción del cambio (lo confirma quien llama).

    `changes` no debe llevar contraseñas, hashes ni tokens. Sin cambios no se registra nada.
    """
    if not changes:
        return
    if isinstance(actor, uuid.UUID):
        actor = await session.get(User, actor)
    session.add(
        AuditLog(
            actor_user_id=actor.id if actor else None,
            actor_label=mask_email(actor.email) if actor else SYSTEM_LABEL,
            action=action,
            entity=entity,
            entity_id=str(entity_id) if entity_id is not None else None,
            changes=changes,
            ip_hash=hash_ip(request),
        )
    )


async def list_audit(
    session: AsyncSession,
    entity: str | None,
    action: str | None,
    actor: str | None,
    from_: datetime | None,
    to: datetime | None,
    page: int,
    size: int,
) -> AuditPageOut:
    conditions = []
    if entity:
        conditions.append(AuditLog.entity == entity)
    if action:
        conditions.append(AuditLog.action == action)
    if actor and actor.strip():
        conditions.append(AuditLog.actor_label.icontains(actor.strip(), autoescape=True))
    if from_:
        conditions.append(AuditLog.created_at >= from_)
    if to:
        conditions.append(AuditLog.created_at <= to)
    total = await session.scalar(select(func.count()).select_from(AuditLog).where(*conditions))
    rows = await session.scalars(
        select(AuditLog)
        .where(*conditions)
        .order_by(AuditLog.created_at.desc(), AuditLog.id)
        .offset((page - 1) * size)
        .limit(size)
    )
    return AuditPageOut(
        items=[AuditOut.model_validate(r) for r in rows], total=total or 0, page=page, size=size
    )
