import uuid

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import OrgUnit
from app.core.dberrors import UNIQUE_VIOLATION, pg_sqlstate
from app.core.errors import AppError
from app.org_units.schemas import OrgUnitCreateIn, OrgUnitUpdateIn


def _code_taken() -> AppError:
    return AppError("ORG_UNIT_CODE_TAKEN", "Ya existe una unidad con ese código.", 409)


async def list_all(session: AsyncSession) -> list[OrgUnit]:
    return list(await session.scalars(select(OrgUnit).order_by(OrgUnit.name)))


async def _code_exists(session: AsyncSession, code: str, exclude: uuid.UUID | None) -> bool:
    stmt = select(OrgUnit.id).where(OrgUnit.code == code)
    if exclude is not None:
        stmt = stmt.where(OrgUnit.id != exclude)
    return await session.scalar(stmt) is not None


async def _commit(session: AsyncSession) -> None:
    try:
        await session.commit()
    except IntegrityError as exc:  # carrera con otra creación del mismo código
        await session.rollback()
        if pg_sqlstate(exc) == UNIQUE_VIOLATION:
            raise _code_taken() from exc
        raise


async def create(session: AsyncSession, data: OrgUnitCreateIn) -> OrgUnit:
    code = data.code.strip().upper()
    if await _code_exists(session, code, None):
        raise _code_taken()
    unit = OrgUnit(code=code, name=data.name.strip(), active=True)
    session.add(unit)
    await _commit(session)
    return unit


async def update(session: AsyncSession, unit_id: uuid.UUID, data: OrgUnitUpdateIn) -> OrgUnit:
    unit = await session.get(OrgUnit, unit_id)
    if unit is None:
        raise AppError("ORG_UNIT_NOT_FOUND", "La unidad no existe.", 404)
    changes = data.model_dump(exclude_unset=True)
    if any(v is None for v in changes.values()):
        raise AppError("ORG_UNIT_INVALID", "Los campos enviados no pueden ser nulos.", 422)
    if "code" in changes:
        changes["code"] = changes["code"].strip().upper()
        if await _code_exists(session, changes["code"], unit.id):
            raise _code_taken()
    if "name" in changes:
        changes["name"] = changes["name"].strip()
    for field, value in changes.items():
        setattr(unit, field, value)
    await _commit(session)
    return unit
