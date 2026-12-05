import uuid
from collections import defaultdict
from datetime import date, datetime, timedelta

from sqlalchemy import DateTime, func, literal, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

import app.requests.models  # noqa: F401  (registra reservation_requests para las FK)
from app.core.errors import AppError
from app.domain.enums import BookingMode, CapacityMode, Service
from app.domain.timeutils import LIMA, to_lima
from app.settings.service import SettingsService
from app.spaces.models import RequestAssignment, Space, SpaceBlock
from app.spaces.schemas import AvailabilityOut, BusyIntervalOut, NightOut, PoolSegmentOut

MAX_RANGE_DAYS = 62


def overlaps(model, start: datetime, end: datetime):
    """Condición SQL: el periodo de `model` se cruza con [start, end) (usa el índice GiST)."""
    rng = func.tstzrange(
        literal(start, DateTime(timezone=True)), literal(end, DateTime(timezone=True)), "[)"
    )
    return model.period.op("&&")(rng)


def usage_segments(
    items: list[tuple[datetime, datetime, int]], start: datetime, end: datetime
) -> list[tuple[datetime, datetime, int]]:
    """Barrido de eventos: tramos contiguos de [start, end) con las unidades usadas en cada uno.

    `items` son (inicio, fin, unidades). Los tramos adyacentes con igual uso se fusionan.
    """
    points = {start, end}
    for s, e, _ in items:
        points.update(p for p in (s, e) if start < p < end)
    ordered = sorted(points)
    result: list[tuple[datetime, datetime, int]] = []
    for seg_start, seg_end in zip(ordered, ordered[1:], strict=False):
        used = sum(u for s, e, u in items if s < seg_end and e > seg_start)
        if result and result[-1][2] == used:
            result[-1] = (result[-1][0], seg_end, used)
        else:
            result.append((seg_start, seg_end, used))
    return result


class AvailabilityService:
    """Consultas de ocupación reutilizables (disponibilidad pública y validación al crear/aprobar).

    Solo cuentan las asignaciones activas (`released_at IS NULL`); las solicitudes pendientes
    no bloquean. Los bloqueos de un espacio y los globales (`space_id` nulo) se tratan igual.
    """

    def __init__(self, session: AsyncSession, settings: SettingsService | None = None) -> None:
        self.session = session
        self.settings = settings or SettingsService(session)

    async def _space(self, space_id: uuid.UUID) -> Space:
        space = await self.session.get(Space, space_id)
        if space is None:
            raise AppError("SPACE_NOT_FOUND", "El espacio no existe.", 404)
        return space

    async def blocks_overlapping(
        self, space_id: uuid.UUID, start: datetime, end: datetime
    ) -> list[SpaceBlock]:
        rows = await self.session.scalars(
            select(SpaceBlock)
            .where(
                overlaps(SpaceBlock, start, end),
                or_(SpaceBlock.space_id == space_id, SpaceBlock.space_id.is_(None)),
            )
            .order_by(SpaceBlock.start_at)
        )
        return list(rows)

    async def active_assignments(
        self, space_id: uuid.UUID, start: datetime, end: datetime
    ) -> list[RequestAssignment]:
        rows = await self.session.scalars(
            select(RequestAssignment)
            .where(
                RequestAssignment.space_id == space_id,
                RequestAssignment.released_at.is_(None),
                overlaps(RequestAssignment, start, end),
            )
            .order_by(RequestAssignment.start_at)
        )
        return list(rows)

    async def free_pool_units(self, space_id: uuid.UUID, start: datetime, end: datetime) -> int:
        """Unidades libres de un espacio POOL: el mínimo libre en el rango (0 si hay bloqueo)."""
        space = await self._space(space_id)
        capacity = space.capacity or 0
        if await self.blocks_overlapping(space_id, start, end):
            return 0
        assignments = await self.active_assignments(space_id, start, end)
        segments = usage_segments(
            [(a.start_at, a.end_at, a.units) for a in assignments], start, end
        )
        return max(0, capacity - max(used for _, _, used in segments))

    async def is_slot_free(self, space_id: uuid.UUID, start: datetime, end: datetime) -> bool:
        """True si no hay bloqueo ni asignación activa que cruce (POOL: queda al menos 1 unidad)."""
        space = await self._space(space_id)
        if space.capacity_mode == CapacityMode.POOL:
            return await self.free_pool_units(space_id, start, end) >= 1
        if await self.blocks_overlapping(space_id, start, end):
            return False
        return not await self.active_assignments(space_id, start, end)

    async def free_rooms(self, start: datetime, end: datetime) -> list[uuid.UUID]:
        """Ids de habitaciones activas sin asignación activa ni bloqueo que cruce el rango."""
        busy = select(RequestAssignment.id).where(
            RequestAssignment.space_id == Space.id,
            RequestAssignment.released_at.is_(None),
            overlaps(RequestAssignment, start, end),
        )
        blocked = select(SpaceBlock.id).where(
            overlaps(SpaceBlock, start, end),
            or_(SpaceBlock.space_id == Space.id, SpaceBlock.space_id.is_(None)),
        )
        rows = await self.session.scalars(
            select(Space.id)
            .where(
                Space.service == Service.HOSPEDAJE,
                Space.active.is_(True),
                ~busy.exists(),
                ~blocked.exists(),
            )
            .order_by(Space.sort_order, Space.code)
        )
        return list(rows)

    # --- Respuesta pública de /availability ---

    async def query(
        self,
        space_id: uuid.UUID | None,
        service: Service | None,
        start: datetime,
        end: datetime,
        include_room_ids: bool,
    ) -> AvailabilityOut:
        if space_id is None and service is None:
            raise AppError(
                "AVAILABILITY_TARGET_REQUIRED", "Indica el espacio o el servicio a consultar.", 422
            )
        start, end = to_lima(start), to_lima(end)
        if end <= start:
            raise AppError("RANGE_INVALID", "El rango de fechas no es válido.", 422)
        if end - start > timedelta(days=MAX_RANGE_DAYS):
            raise AppError(
                "RANGE_TOO_LONG",
                f"El rango no puede superar {MAX_RANGE_DAYS} días.",
                422,
                {"max_days": MAX_RANGE_DAYS},
            )
        spaces = await self._target_spaces(space_id, service)
        first = spaces[0]
        out = AvailabilityOut(
            service=Service(first.service),
            booking_mode=BookingMode(first.booking_mode),
            capacity_mode=CapacityMode(first.capacity_mode),
            space_id=space_id if space_id else (None if len(spaces) > 1 else first.id),
        )
        if first.booking_mode == BookingMode.NIGHTS:
            out.nights = await self._nights(spaces, start, end, include_room_ids)
        elif first.capacity_mode == CapacityMode.POOL:
            await self._fill_pool(out, first, start, end)
        else:
            await self._fill_exclusive(out, first, start, end)
        return out

    async def _target_spaces(self, space_id: uuid.UUID | None, service: Service | None):
        if space_id is not None:
            space = await self._space(space_id)
            if not space.active:
                raise AppError("SPACE_NOT_FOUND", "El espacio no existe.", 404)
            return [space]
        rows = await self.session.scalars(
            select(Space)
            .where(Space.service == service, Space.active.is_(True))
            .order_by(Space.sort_order, Space.code)
        )
        spaces = list(rows)
        if not spaces:
            raise AppError("SPACE_NOT_FOUND", "No hay espacios activos para ese servicio.", 404)
        return spaces

    async def _fill_exclusive(
        self, out: AvailabilityOut, space: Space, start: datetime, end: datetime
    ) -> None:
        reserved = await self.active_assignments(space.id, start, end)
        blocks = await self.blocks_overlapping(space.id, start, end)
        items = [(a.start_at, a.end_at, "RESERVED") for a in reserved]
        items += [(b.start_at, b.end_at, "BLOCKED") for b in blocks]
        out.intervals = [
            BusyIntervalOut(start_at=s.astimezone(LIMA), end_at=e.astimezone(LIMA), kind=k)
            for s, e, k in sorted(items)
        ]

    async def _fill_pool(
        self, out: AvailabilityOut, space: Space, start: datetime, end: datetime
    ) -> None:
        capacity = space.capacity or 0
        assignments = await self.active_assignments(space.id, start, end)
        segments = usage_segments(
            [(a.start_at, a.end_at, a.units) for a in assignments], start, end
        )
        out.segments = [
            PoolSegmentOut(
                start_at=s.astimezone(LIMA), end_at=e.astimezone(LIMA), used=u, capacity=capacity
            )
            for s, e, u in segments
            if u > 0
        ]
        blocks = await self.blocks_overlapping(space.id, start, end)
        out.intervals = [
            BusyIntervalOut(
                start_at=b.start_at.astimezone(LIMA),
                end_at=b.end_at.astimezone(LIMA),
                kind="BLOCKED",
            )
            for b in blocks
        ]

    async def _nights(
        self, rooms: list[Space], start: datetime, end: datetime, include_room_ids: bool
    ) -> list[NightOut]:
        """Una entrada por noche (fecha de Lima, de `start` a `end` inclusive).

        La noche del día d ocupa [d + check-in, d+1 + check-out).
        """
        checkin = await self.settings.get("lodging_checkin_time")
        checkout = await self.settings.get("lodging_checkout_time")
        first, last = start.date(), end.date()
        days: list[date] = [first + timedelta(days=i) for i in range((last - first).days + 1)]

        def window(d: date) -> tuple[datetime, datetime]:
            return (
                datetime.combine(d, checkin, tzinfo=LIMA),
                datetime.combine(d + timedelta(days=1), checkout, tzinfo=LIMA),
            )

        range_start, range_end = window(days[0])[0], window(days[-1])[1]
        room_ids = [r.id for r in rooms]
        assignments = list(
            await self.session.scalars(
                select(RequestAssignment).where(
                    RequestAssignment.space_id.in_(room_ids),
                    RequestAssignment.released_at.is_(None),
                    overlaps(RequestAssignment, range_start, range_end),
                )
            )
        )
        blocks = list(
            await self.session.scalars(
                select(SpaceBlock).where(
                    overlaps(SpaceBlock, range_start, range_end),
                    or_(SpaceBlock.space_id.in_(room_ids), SpaceBlock.space_id.is_(None)),
                )
            )
        )
        by_room: dict[uuid.UUID, list[tuple[datetime, datetime]]] = defaultdict(list)
        for a in assignments:
            by_room[a.space_id].append((a.start_at, a.end_at))
        for b in blocks:
            for rid in room_ids if b.space_id is None else [b.space_id]:
                by_room[rid].append((b.start_at, b.end_at))

        nights: list[NightOut] = []
        for d in days:
            n_start, n_end = window(d)
            free = [
                r.id
                for r in rooms
                if not any(s < n_end and e > n_start for s, e in by_room.get(r.id, []))
            ]
            nights.append(
                NightOut(
                    date=d,
                    free_rooms=len(free),
                    total_rooms=len(rooms),
                    free_room_ids=free if include_room_ids else None,
                )
            )
        return nights
