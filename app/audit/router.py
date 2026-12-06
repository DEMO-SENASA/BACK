from datetime import datetime
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import service
from app.audit.schemas import AuditAction, AuditPageOut
from app.auth.deps import require_roles
from app.core.db import get_session

router = APIRouter(
    prefix="/admin/audit", tags=["admin-audit"], dependencies=[Depends(require_roles("ADMIN"))]
)

Session = Annotated[AsyncSession, Depends(get_session)]


@router.get("", status_code=200, response_model=AuditPageOut)
async def list_audit(
    session: Session,
    entity: str | None = Query(default=None, max_length=50),
    action: AuditAction | None = None,
    actor: str | None = Query(default=None, max_length=100),
    from_: Annotated[datetime | None, Query(alias="from")] = None,
    to: datetime | None = None,
    page: int = Query(default=1, ge=1),
    page_size: int = Query(default=20, ge=1, le=100),
) -> AuditPageOut:
    return await service.list_audit(session, entity, action, actor, from_, to, page, page_size)
