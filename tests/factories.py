"""Fábricas de datos para pruebas de reservas (reutilizables). Reciben el `db` (session factory)."""

import uuid
from datetime import datetime

from sqlalchemy import text

from app.requests.models import RequestItem, ReservationRequest
from app.spaces.models import RequestAssignment, Space, SpaceBlock
from tests.test_auth import make_user  # noqa: F401  (reexport: usuario interno con roles)


async def space_id(db, code: str) -> uuid.UUID:
    async with db() as s:
        return await s.scalar(text("SELECT id FROM spaces WHERE code = :c"), {"c": code})


async def get_space(db, code: str) -> Space:
    async with db() as s:
        return await s.get(Space, await space_id(db, code))


async def make_request(
    db,
    user_id: uuid.UUID,
    code_space: str | None,
    start_at: datetime,
    end_at: datetime,
    *,
    service: str = "AUDITORIO",
    status: str = "APROBADA",
    units: int = 1,
    due_at: datetime | None = None,
) -> tuple[uuid.UUID, str]:
    """Inserta una solicitud interna mínima válida; devuelve (id, código)."""
    sid = await space_id(db, code_space) if code_space else None
    async with db() as s:
        req = ReservationRequest(
            service=service,
            requester_type="INTERNO",
            user_id=user_id,
            requester_name="Ana Pérez",
            requester_email="ana@senasa.gob.pe",
            activity_name="Actividad de prueba",
            purpose="Prueba",
            requested_space_id=sid,
            requested_units=units,
            start_at=start_at,
            end_at=end_at,
            status=status,
            response_due_at=due_at,
        )
        s.add(req)
        await s.flush()
        if sid:  # ítem principal, como al crear por la API
            s.add(RequestItem(request_id=req.id, space_id=sid, units=units))
        await s.commit()
        return req.id, req.code


async def make_assignment(
    db,
    request_id: uuid.UUID,
    code_space: str,
    start_at: datetime,
    end_at: datetime,
    *,
    units: int = 1,
    released: bool = False,
) -> uuid.UUID:
    async with db() as s:
        a = RequestAssignment(
            request_id=request_id,
            space_id=await space_id(db, code_space),
            units=units,
            start_at=start_at,
            end_at=end_at,
            released_at=datetime.now().astimezone() if released else None,
        )
        s.add(a)
        await s.commit()
        return a.id


async def make_block(
    db,
    code_space: str | None,
    start_at: datetime,
    end_at: datetime,
    reason: str = "Mantenimiento",
) -> uuid.UUID:
    async with db() as s:
        b = SpaceBlock(
            space_id=await space_id(db, code_space) if code_space else None,
            start_at=start_at,
            end_at=end_at,
            reason=reason,
        )
        s.add(b)
        await s.commit()
        return b.id


async def booked(
    db,
    user_id: uuid.UUID,
    code_space: str,
    start_at: datetime,
    end_at: datetime,
    *,
    service: str = "AUDITORIO",
    units: int = 1,
) -> tuple[uuid.UUID, str]:
    """Solicitud APROBADA con su asignación activa (atajo para pruebas de ocupación)."""
    rid, code = await make_request(
        db,
        user_id,
        None if service == "HOSPEDAJE" else code_space,
        start_at,
        end_at,
        service=service,
        units=units,
    )
    await make_assignment(db, rid, code_space, start_at, end_at, units=units)
    return rid, code
