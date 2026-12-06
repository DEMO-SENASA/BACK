import uuid
from datetime import datetime, time

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import service as audit
from app.auth.models import User
from app.core.dberrors import CHECK_VIOLATION, pg_sqlstate
from app.core.errors import AppError
from app.domain.enums import CapacityMode, Service
from app.requests.models import ReservationRequest
from app.settings.service import SettingsService
from app.spaces.availability import overlaps
from app.spaces.models import ActivityType, RequestAssignment, Space, SpaceBlock
from app.spaces.schemas import (
    BlockIn,
    BlockResultOut,
    BlockUpdateIn,
    SpaceOut,
    SpaceUpdateIn,
)

# --- Catálogo público ---


async def list_spaces(
    session: AsyncSession, service: Service | None, audience: str | None
) -> list[SpaceOut]:
    stmt = select(Space).where(Space.active.is_(True)).order_by(Space.sort_order, Space.code)
    if service is not None:
        stmt = stmt.where(Space.service == service)
    if audience == "external":
        stmt = stmt.where(Space.allow_external.is_(True))
    settings = SettingsService(session)
    result: list[SpaceOut] = []
    for sp in await session.scalars(stmt):
        open_time, close_time = await settings.hours(sp)
        result.append(
            SpaceOut(
                **{
                    f: getattr(sp, f)
                    for f in (
                        "id code name service booking_mode capacity_mode capacity location "
                        "description photo_url allow_external"
                    ).split()
                },
                open_time=open_time,
                close_time=close_time,
                min_advance_minutes=await settings.effective(sp, "min_advance_minutes"),
            )
        )
    return result


async def list_activity_types(session: AsyncSession, service: Service | None):
    stmt = (
        select(ActivityType)
        .where(ActivityType.active.is_(True))
        .order_by(ActivityType.priority, ActivityType.label)
    )
    if service is not None:
        stmt = stmt.where(ActivityType.service == service)
    return list(await session.scalars(stmt))


# --- Administración de espacios ---


async def list_spaces_admin(session: AsyncSession) -> list[Space]:
    return list(await session.scalars(select(Space).order_by(Space.sort_order, Space.code)))


def _space_invalid(code: str, message: str) -> AppError:
    return AppError(code, message, 422)


async def update_space(
    session: AsyncSession,
    space_id: uuid.UUID,
    data: SpaceUpdateIn,
    actor: User | None = None,
    request: Request | None = None,
) -> Space:
    space = await session.get(Space, space_id)
    if space is None:
        raise AppError("SPACE_NOT_FOUND", "El espacio no existe.", 404)
    changes = data.model_dump(exclude_unset=True)
    for field in ("name", "allow_external", "active", "sort_order"):
        if field in changes and changes[field] is None:
            raise _space_invalid("SPACE_INVALID_DATA", f"El campo «{field}» no puede ser nulo.")
    if isinstance(changes.get("name"), str):
        changes["name"] = changes["name"].strip()
        if not changes["name"]:
            raise _space_invalid("SPACE_INVALID_DATA", "El nombre no puede estar vacío.")
    for field in ("description", "location", "photo_url"):
        if isinstance(changes.get(field), str):
            changes[field] = changes[field].strip() or None

    capacity = changes.get("capacity", space.capacity)
    if space.capacity_mode == CapacityMode.POOL and (capacity is None or capacity <= 0):
        raise _space_invalid("SPACE_CAPACITY_INVALID", "La capacidad debe ser mayor a 0.")

    settings = SettingsService(session)
    open_time: time = changes.get("open_time") or await settings.effective(space, "open_time")
    close_time: time = changes.get("close_time") or await settings.effective(space, "close_time")
    if "open_time" in changes and changes["open_time"] is None:
        open_time = await settings.get("default_open_time")
    if "close_time" in changes and changes["close_time"] is None:
        close_time = await settings.get("default_close_time")
    if open_time >= close_time:
        raise _space_invalid(
            "SPACE_HOURS_INVALID", "La hora de apertura debe ser anterior a la de cierre."
        )

    await audit.record(
        session,
        actor,
        "SPACE_UPDATED",
        "space",
        space.id,
        audit.diff({f: getattr(space, f) for f in changes}, changes),
        request,
    )
    for field, value in changes.items():
        setattr(space, field, value)
    try:
        await session.commit()
    except IntegrityError as exc:
        await session.rollback()
        if pg_sqlstate(exc) == CHECK_VIOLATION:
            raise _space_invalid(
                "SPACE_INVALID_DATA", "Los datos del espacio no cumplen las reglas del sistema."
            ) from exc
        raise
    await session.refresh(space)
    return space


# --- Bloqueos ---


async def _affected_requests(session: AsyncSession, block: SpaceBlock) -> list[str]:
    stmt = (
        select(ReservationRequest.code)
        .join(RequestAssignment, RequestAssignment.request_id == ReservationRequest.id)
        .where(
            RequestAssignment.released_at.is_(None),
            overlaps(RequestAssignment, block.start_at, block.end_at),
        )
        .distinct()
        .order_by(ReservationRequest.code)
    )
    if block.space_id is not None:
        stmt = stmt.where(RequestAssignment.space_id == block.space_id)
    return list(await session.scalars(stmt))


async def _result(session: AsyncSession, block: SpaceBlock) -> BlockResultOut:
    return BlockResultOut(
        **{
            f: getattr(block, f)
            for f in "id space_id start_at end_at reason created_by created_at".split()
        },
        affected_requests=await _affected_requests(session, block),
    )


async def _ensure_space(session: AsyncSession, space_id: uuid.UUID | None) -> None:
    if space_id is not None and await session.get(Space, space_id) is None:
        raise AppError("SPACE_NOT_FOUND", "El espacio no existe.", 404)


def _check_block_range(start: datetime, end: datetime) -> None:
    if end <= start:
        raise AppError(
            "BLOCK_RANGE_INVALID", "La fecha de fin debe ser posterior a la de inicio.", 422
        )


async def list_blocks(
    session: AsyncSession,
    start: datetime | None,
    end: datetime | None,
    space_id: uuid.UUID | None,
) -> list[SpaceBlock]:
    stmt = select(SpaceBlock).order_by(SpaceBlock.start_at, SpaceBlock.id)
    if start is not None:
        stmt = stmt.where(SpaceBlock.end_at > start)
    if end is not None:
        stmt = stmt.where(SpaceBlock.start_at < end)
    if space_id is not None:
        stmt = stmt.where((SpaceBlock.space_id == space_id) | SpaceBlock.space_id.is_(None))
    return list(await session.scalars(stmt))


_BLOCK_FIELDS = ("space_id", "start_at", "end_at", "reason")


def _block_snapshot(block: SpaceBlock | None) -> dict:
    return {f: getattr(block, f) for f in _BLOCK_FIELDS} if block else {}


def _block_changes(before: SpaceBlock | None, after: SpaceBlock | None) -> dict:
    """Alta: todo `from: null`; baja: todo `to: null`; edición: solo lo que cambia."""
    old, new = _block_snapshot(before), _block_snapshot(after)
    return audit.diff(old, new) if after else audit.diff(old, dict.fromkeys(old))


async def create_block(
    session: AsyncSession, data: BlockIn, user: User, request: Request | None = None
) -> BlockResultOut:
    _check_block_range(data.start_at, data.end_at)
    await _ensure_space(session, data.space_id)
    block = SpaceBlock(
        id=uuid.uuid4(),
        space_id=data.space_id,
        start_at=data.start_at,
        end_at=data.end_at,
        reason=data.reason.strip(),
        created_by=user.id,
    )
    session.add(block)
    await audit.record(
        session, user, "BLOCK_CREATED", "block", block.id, _block_changes(None, block), request
    )
    await session.commit()
    await session.refresh(block)
    return await _result(session, block)


async def _get_block(session: AsyncSession, block_id: uuid.UUID) -> SpaceBlock:
    block = await session.get(SpaceBlock, block_id)
    if block is None:
        raise AppError("BLOCK_NOT_FOUND", "El bloqueo no existe.", 404)
    return block


async def update_block(
    session: AsyncSession,
    block_id: uuid.UUID,
    data: BlockUpdateIn,
    actor: User | None = None,
    request: Request | None = None,
) -> BlockResultOut:
    block = await _get_block(session, block_id)
    changes = data.model_dump(exclude_unset=True)
    for field in ("start_at", "end_at", "reason"):
        if field in changes and changes[field] is None:
            raise AppError("BLOCK_INVALID", f"El campo «{field}» no puede ser nulo.", 422)
    _check_block_range(changes.get("start_at", block.start_at), changes.get("end_at", block.end_at))
    if "space_id" in changes:
        await _ensure_space(session, changes["space_id"])
    before = _block_snapshot(block)
    for field, value in changes.items():
        setattr(block, field, value.strip() if field == "reason" else value)
    await audit.record(
        session,
        actor,
        "BLOCK_UPDATED",
        "block",
        block.id,
        audit.diff(before, _block_snapshot(block)),
        request,
    )
    await session.commit()
    await session.refresh(block)
    return await _result(session, block)


async def delete_block(
    session: AsyncSession,
    block_id: uuid.UUID,
    actor: User | None = None,
    request: Request | None = None,
) -> None:
    block = await _get_block(session, block_id)
    await audit.record(
        session, actor, "BLOCK_DELETED", "block", block.id, _block_changes(block, None), request
    )
    await session.delete(block)
    await session.commit()
