"""Gestión del personal: bandeja, detalle con conflictos, acciones (§4), asignaciones (§5)."""

import math
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import and_, case, func, or_, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import OrgUnit, User
from app.core.dberrors import EXCLUSION_VIOLATION, pg_sqlstate
from app.core.errors import AppError
from app.domain.enums import EventAction, RequesterType, Role, Service
from app.domain.enums import RequestStatus as S
from app.domain.timeutils import lodging_range, to_lima, validate_hourly_slot
from app.requests import emails
from app.requests.models import RequestEvent, RequestGuest, RequestItem, ReservationRequest
from app.requests.service import RequestService
from app.requests.workflow import TRANSITIONS, Actor, role_permits
from app.spaces.availability import MAX_RANGE_DAYS, overlaps
from app.spaces.models import ActivityType, RequestAssignment, Space, SpaceBlock
from app.staff.schemas import (
    CalendarAssignmentOut,
    CalendarBlockOut,
    CalendarOut,
    CalendarPendingOut,
    ConflictAssignmentOut,
    ConflictBlockOut,
    ConflictRequestOut,
    ConflictsOut,
    CountersOut,
    RescheduleIn,
    StaffEventOut,
    StaffGuestOut,
    StaffRequestDetailOut,
    StaffRequesterOut,
    StaffRequestItemOut,
    StaffRequestPageOut,
)


def _has_item(**conds):
    """EXISTS: la solicitud tiene un ítem cuyo espacio cumple las condiciones."""
    where = [RequestItem.request_id == ReservationRequest.id]
    if "space_id" in conds:
        where.append(RequestItem.space_id == conds["space_id"])
    if "service" in conds:
        return (
            select(RequestItem.id)
            .join(Space, Space.id == RequestItem.space_id)
            .where(*where, Space.service == conds["service"])
            .exists()
        )
    return select(RequestItem.id).where(*where).exists()


ACTIONS = ("start-review", "observe", "forward", "approve", "reject", "cancel", "reschedule")
OPEN = (S.PENDIENTE, S.EN_REVISION, S.OBSERVADA, S.DERIVADA)  # no finales y sin asignación
DUE_TRACKED = (S.PENDIENTE, S.EN_REVISION, S.DERIVADA)  # estados que cuentan para vencer
MIN_REASON = 3


def _key(action: str) -> str:
    """Nombre de la transición: la cancelación del personal es `cancel-staff`."""
    return "cancel-staff" if action == "cancel" else action


def user_roles(user: User) -> set[str]:
    return {r.role for r in user.roles}


def check_range(start: datetime, end: datetime) -> None:
    if end <= start:
        raise AppError("RANGE_INVALID", "El rango de fechas no es válido.", 422)
    if end - start > timedelta(days=MAX_RANGE_DAYS):
        raise AppError(
            "RANGE_TOO_LONG",
            f"El rango no puede superar {MAX_RANGE_DAYS} días.",
            422,
            {"max_days": MAX_RANGE_DAYS},
        )


def _overdue_expr(now: datetime):
    return and_(
        ReservationRequest.status.in_([str(s) for s in DUE_TRACKED]),
        ReservationRequest.response_due_at.is_not(None),
        ReservationRequest.response_due_at < now,
    )


class StaffService:
    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self.requests = RequestService(session)
        self.workflow = self.requests.workflow
        self.availability = self.requests.availability
        self.settings = self.requests.settings

    # --- Bandeja ---

    async def list_requests(
        self,
        *,
        statuses: list[S] | None,
        service: Service | None,
        space_id: uuid.UUID | None,
        start: datetime | None,
        end: datetime | None,
        q: str | None,
        overdue: bool | None,
        requester_type: RequesterType | None,
        page: int,
        page_size: int,
        sort: str = "recent",
        now: datetime | None = None,
    ) -> StaffRequestPageOut:
        now = now or datetime.now(UTC)
        R = ReservationRequest
        late = _overdue_expr(now)
        where = []
        if statuses:
            where.append(R.status.in_([str(s) for s in statuses]))
        if service:
            where.append(or_(R.service == service, _has_item(service=service)))
        if space_id:
            assigned = select(RequestAssignment.id).where(
                RequestAssignment.request_id == R.id,
                RequestAssignment.space_id == space_id,
                RequestAssignment.released_at.is_(None),
            )
            where.append(
                or_(
                    R.requested_space_id == space_id,
                    _has_item(space_id=space_id),
                    assigned.exists(),
                )
            )
        if start:
            where.append(R.end_at > start)
        if end:
            where.append(R.start_at < end)
        if q and q.strip():
            term = q.strip()
            where.append(
                or_(
                    R.code.icontains(term, autoescape=True),
                    R.activity_name.icontains(term, autoescape=True),
                    R.requester_name.icontains(term, autoescape=True),
                    R.organization_name.icontains(term, autoescape=True),
                )
            )
        if overdue is not None:
            where.append(late if overdue else ~late)
        if requester_type:
            where.append(R.requester_type == requester_type)

        if sort == "due":
            order = (
                case((late, 0), else_=1),
                R.response_due_at.asc().nulls_last(),
                R.submitted_at.asc(),
                R.id,
            )
        else:
            order = (R.created_at.desc(), R.id.desc())

        total = await self.session.scalar(select(func.count()).select_from(R).where(*where))
        rows = (
            await self.session.execute(
                select(R, ActivityType.priority, OrgUnit.name)
                .outerjoin(ActivityType, ActivityType.code == R.activity_type)
                .outerjoin(OrgUnit, OrgUnit.id == R.org_unit_id)
                .where(*where)
                .order_by(*order)
                .offset((page - 1) * page_size)
                .limit(page_size)
            )
        ).all()
        spaces = await self.requests._spaces({r.requested_space_id for r, _, _ in rows} - {None})
        req_items = await self.requests.items_map([r for r, _, _ in rows])
        items = []
        for req, priority, unit_name in rows:
            tracked = S(req.status) in DUE_TRACKED and req.response_due_at is not None
            items.append(
                StaffRequestItemOut(
                    **self.requests._summary_fields(
                        req, spaces.get(req.requested_space_id), req_items[req.id]
                    ),
                    requester_type=req.requester_type,
                    requester_name=req.requester_name,
                    organization=req.organization_name or unit_name,
                    priority=priority,
                    is_overdue=tracked and now > req.response_due_at,
                    minutes_to_due=math.floor((req.response_due_at - now).total_seconds() / 60)
                    if tracked
                    else None,
                )
            )
        return StaffRequestPageOut(items=items, total=total or 0, page=page, page_size=page_size)

    async def counters(self, user: User, now: datetime | None = None) -> CountersOut:
        now = now or datetime.now(UTC)
        R = ReservationRequest
        rows = (await self.session.execute(select(R.status, func.count()).group_by(R.status))).all()
        by_status = {str(s): 0 for s in S} | {st: n for st, n in rows}
        overdue = await self.session.scalar(
            select(func.count()).select_from(R).where(_overdue_expr(now))
        )
        roles = user_roles(user)
        mine = 0
        is_admin = Role.ADMIN in roles
        if is_admin or Role.REVISOR in roles:
            mine += by_status[S.PENDIENTE] + by_status[S.EN_REVISION]
        if is_admin or Role.APROBADOR in roles:
            mine += by_status[S.DERIVADA]
        return CountersOut(by_status=by_status, overdue=overdue or 0, mine_to_act=mine)

    # --- Detalle ---

    def allowed_actions(self, req: ReservationRequest, user: User) -> list[str]:
        if req.anonymized_at is not None or (req.user_id is not None and req.user_id == user.id):
            return []
        roles = user_roles(user)
        result = []
        for action in ACTIONS:
            allowed = TRANSITIONS[_key(action)].allowed
            if S(req.status) in allowed and role_permits(allowed[S(req.status)], roles):
                result.append(action)
        return result

    async def get(self, request_id: uuid.UUID) -> ReservationRequest:
        req = await self.session.get(ReservationRequest, request_id)
        if req is None:
            raise AppError("REQUEST_NOT_FOUND", "La solicitud no existe.", 404)
        return req

    async def detail(
        self, req: ReservationRequest, user: User, now: datetime | None = None
    ) -> StaffRequestDetailOut:
        base = await self.requests.detail(req, sensitive=True, now=now)
        anon = req.anonymized_at is not None
        guests = await self.session.scalars(
            select(RequestGuest)
            .where(RequestGuest.request_id == req.id)
            .order_by(RequestGuest.created_at)
        )
        events = (
            await self.session.execute(
                select(RequestEvent, User.full_name)
                .outerjoin(User, User.id == RequestEvent.actor_user_id)
                .where(RequestEvent.request_id == req.id)
                .order_by(RequestEvent.id)
            )
        ).all()
        data = base.model_dump(exclude={"requester", "guests", "events"})
        return StaffRequestDetailOut(
            **data,
            requester=StaffRequesterOut(
                **base.requester.model_dump(),
                doc_number=None if anon else req.requester_doc_number,
            ),
            guests=[
                StaffGuestOut(**gb.model_dump(), doc_number=None if anon else g.doc_number)
                for g, gb in zip(guests, base.guests, strict=False)
            ],
            events=[
                StaffEventOut(**eb.model_dump(), actor_name=name, meta=e.meta if not anon else {})
                for (e, name), eb in zip(events, base.events, strict=False)
            ],
            allowed_actions=self.allowed_actions(req, user),
            conflicts=await self.conflicts(req),
        )

    async def conflicts(self, req: ReservationRequest) -> ConflictsOut:
        R = ReservationRequest
        service = Service(req.service)
        start, end = req.start_at, req.end_at
        items = await emails.items_rows(self.session, req)
        space_ids = [sp.id for sp, _ in items]
        by_service = service == Service.HOSPEDAJE or not space_ids
        same_scope = (
            R.service == service
            if by_service
            else or_(
                R.requested_space_id.in_(space_ids),
                select(RequestItem.id)
                .where(RequestItem.request_id == R.id, RequestItem.space_id.in_(space_ids))
                .exists(),
            )
        )
        rows = (
            await self.session.execute(
                select(R, ActivityType.priority, ActivityType.label)
                .outerjoin(ActivityType, ActivityType.code == R.activity_type)
                .where(
                    R.id != req.id,
                    R.status.in_([str(s) for s in OPEN]),
                    same_scope,
                    overlaps(R, start, end),
                )
                .order_by(ActivityType.priority.asc().nulls_last(), R.start_at)
            )
        ).all()

        space_scope = (
            Space.service == Service.HOSPEDAJE
            if service == Service.HOSPEDAJE
            else Space.id.in_(space_ids)
        )
        assigned = (
            await self.session.execute(
                select(RequestAssignment, ReservationRequest.code, Space.code)
                .join(Space, Space.id == RequestAssignment.space_id)
                .join(R, R.id == RequestAssignment.request_id)
                .where(
                    RequestAssignment.request_id != req.id,
                    RequestAssignment.released_at.is_(None),
                    overlaps(RequestAssignment, start, end),
                    space_scope,
                )
                .order_by(RequestAssignment.start_at)
            )
        ).all()
        blocks = (
            await self.session.execute(
                select(SpaceBlock, Space.code)
                .outerjoin(Space, Space.id == SpaceBlock.space_id)
                .where(
                    overlaps(SpaceBlock, start, end),
                    or_(SpaceBlock.space_id.is_(None), space_scope),
                )
                .order_by(SpaceBlock.start_at)
            )
        ).all()

        out = ConflictsOut(
            requests=[
                ConflictRequestOut(
                    id=r.id,
                    code=r.code,
                    status=r.status,
                    priority=prio,
                    activity_type_label=label,
                    start_at=r.start_at,
                    end_at=r.end_at,
                    requested_units=r.requested_units,
                )
                for r, prio, label in rows
            ],
            assignments=[
                ConflictAssignmentOut(
                    request_id=a.request_id,
                    request_code=code,
                    space_code=space_code,
                    units=a.units,
                    start_at=a.start_at,
                    end_at=a.end_at,
                )
                for a, code, space_code in assigned
            ],
            blocks=[
                ConflictBlockOut(
                    id=b.id,
                    space_code=space_code,
                    reason=b.reason,
                    start_at=b.start_at,
                    end_at=b.end_at,
                )
                for b, space_code in blocks
            ],
        )
        if S(req.status) in (*OPEN, S.APROBADA):
            if service == Service.HOSPEDAJE:
                out.free_room_ids = await self.availability.free_rooms(start, end)
            else:
                # Plazas libres sobre el ítem de estacionamiento (principal o adicional).
                est = next((sp for sp, _ in items if sp.service == Service.ESTACIONAMIENTO), None)
                if est is not None:
                    out.free_units = await self.availability.free_pool_units(est.id, start, end)
        return out

    # --- Acciones ---

    async def _begin(self, user: User, request_id: uuid.UUID, action: str) -> ReservationRequest:
        """Bloquea la solicitud y verifica estado, rol y que no sea propia."""
        wf = self.workflow
        req = await wf.lock(request_id)
        key = _key(action)
        wf.ensure_allowed(req, key)
        role = wf.required_role(key, req.status)
        if not role_permits(role, user_roles(user)):
            raise AppError("FORBIDDEN", "No tienes permiso para esta acción.", 403)
        wf.ensure_not_own(req, Actor.of_user(user))
        return req

    @staticmethod
    def _reason(value: str | None, required: bool = True) -> str | None:
        clean = (value or "").strip()
        if required and len(clean) < MIN_REASON:
            raise AppError(
                "REASON_REQUIRED", f"Indica el motivo (mínimo {MIN_REASON} caracteres).", 422
            )
        return clean or None

    async def _space_of(self, req: ReservationRequest) -> Space | None:
        return (
            await self.session.get(Space, req.requested_space_id)
            if req.requested_space_id
            else None
        )

    async def _mail_requester(
        self, req, space, template: str, actor: Actor, **extra: object
    ) -> None:
        to = req.requester_email
        if to and str(to).lower() != (actor.email or "").lower():
            await emails.queue_mail(self.session, str(to), template, req, space, **extra)

    async def _finish(self, req: ReservationRequest, user: User) -> StaffRequestDetailOut:
        await self.session.commit()
        return await self.detail(req, user)

    async def start_review(self, user: User, request_id: uuid.UUID) -> StaffRequestDetailOut:
        req = await self._begin(user, request_id, "start-review")
        await self.workflow.transition(req, "start-review", Actor.of_user(user))
        return await self._finish(req, user)

    async def observe(
        self, user: User, request_id: uuid.UUID, reason: str | None
    ) -> StaffRequestDetailOut:
        req = await self._begin(user, request_id, "observe")
        reason = self._reason(reason)
        actor = Actor.of_user(user)
        await self.workflow.transition(req, "observe", actor, reason)
        await self._mail_requester(
            req, await self._space_of(req), "REQUEST_OBSERVED", actor, reason=reason
        )
        return await self._finish(req, user)

    async def forward(
        self, user: User, request_id: uuid.UUID, note: str | None
    ) -> StaffRequestDetailOut:
        req = await self._begin(user, request_id, "forward")
        actor = Actor.of_user(user)
        note = self._reason(note, required=False)
        await self.workflow.transition(req, "forward", actor, note)
        space = await self._space_of(req)
        for to in await emails.active_emails(self.session, Role.APROBADOR):
            if to.lower() != (user.email or "").lower():
                await emails.queue_mail(self.session, to, "STAFF_FORWARDED", req, space, note=note)
        return await self._finish(req, user)

    async def reject(
        self, user: User, request_id: uuid.UUID, reason: str | None
    ) -> StaffRequestDetailOut:
        req = await self._begin(user, request_id, "reject")
        reason = self._reason(reason)
        actor = Actor.of_user(user)
        await self.workflow.transition(req, "reject", actor, reason)
        await self._mail_requester(
            req, await self._space_of(req), "REQUEST_REJECTED", actor, reason=reason
        )
        return await self._finish(req, user)

    async def cancel(
        self, user: User, request_id: uuid.UUID, reason: str | None
    ) -> StaffRequestDetailOut:
        req = await self._begin(user, request_id, "cancel")
        reason = self._reason(reason)
        actor = Actor.of_user(user)
        await self.workflow.transition(req, "cancel-staff", actor, reason)
        await self._mail_requester(
            req, await self._space_of(req), "REQUEST_CANCELLED", actor, reason=reason
        )
        return await self._finish(req, user)

    # --- Asignaciones ---

    @staticmethod
    def _ensure_future(start_at: datetime, now: datetime) -> None:
        if start_at <= now:
            raise AppError("START_IN_PAST", "La fecha de inicio ya pasó.", 422)

    async def _targets(
        self, req: ReservationRequest, room_ids: list[uuid.UUID] | None
    ) -> list[tuple[Space, int]]:
        """Espacios y unidades a asignar según el servicio (§5)."""
        service = Service(req.service)
        if service == Service.HOSPEDAJE:
            ids = room_ids or []
            if not ids:
                raise AppError("ROOMS_REQUIRED", "Indica las habitaciones a asignar.", 422)
            if len(ids) != req.requested_units or len(set(ids)) != len(ids):
                raise AppError(
                    "ROOMS_INVALID",
                    f"Debes asignar exactamente {req.requested_units} habitaciones distintas.",
                    422,
                    {"requested": req.requested_units},
                )
            rooms = list(
                await self.session.scalars(
                    select(Space)
                    .where(
                        Space.id.in_(ids),
                        Space.service == Service.HOSPEDAJE,
                        Space.active.is_(True),
                    )
                    .order_by(Space.sort_order, Space.code)
                )
            )
            if len(rooms) != len(ids):
                raise AppError(
                    "ROOMS_INVALID", "Alguna habitación no existe o no está activa.", 422
                )
            return [(r, 1) for r in rooms]
        items = await emails.items_rows(self.session, req)
        if not items:
            raise AppError("SPACE_INVALID", "La solicitud no tiene espacio asignado.", 422)
        return items

    async def _assign(
        self,
        req: ReservationRequest,
        targets: list[tuple[Space, int]],
        start_at: datetime,
        end_at: datetime,
        actor: Actor,
        now: datetime,
        *,
        release_first: bool = False,
    ) -> None:
        """Crea las asignaciones en un SAVEPOINT; 23P01 de la BD -> 409 SLOT_UNAVAILABLE."""
        for space, _ in targets:
            if await self.availability.blocks_overlapping(space.id, start_at, end_at):
                raise AppError(
                    "SLOT_BLOCKED",
                    f"El espacio {space.name} está bloqueado en ese horario.",
                    409,
                    {"space": space.code, "space_code": space.code},
                )
        failed = targets[0][0]
        try:
            async with self.session.begin_nested():
                if release_first:
                    await self.workflow.release_assignments(req.id, now)
                for space, units in targets:
                    failed = space  # un flush por ítem para saber cuál chocó
                    self.session.add(
                        RequestAssignment(
                            request_id=req.id,
                            space_id=space.id,
                            units=units,
                            start_at=start_at,
                            end_at=end_at,
                            created_by=actor.user_id,
                        )
                    )
                    await self.session.flush()
        except DBAPIError as exc:
            if pg_sqlstate(exc) != EXCLUSION_VIOLATION:
                raise
            raise AppError(
                "SLOT_UNAVAILABLE",
                f"{failed.name} ya no está disponible en ese horario.",
                409,
                {"space_code": failed.code, "spaces": [s.code for s, _ in targets]},
            ) from exc

    @staticmethod
    def _assigned_text(targets: list[tuple[Space, int]], service: Service) -> str:
        if service == Service.HOSPEDAJE:
            return "Habitaciones " + ", ".join(s.name for s, _ in targets)
        return emails.spaces_text(targets)

    @staticmethod
    def _assigned_meta(targets: list[tuple[Space, int]]) -> dict[str, Any]:
        return {"spaces": [{"code": s.code, "units": u} for s, u in targets]}

    async def approve(
        self,
        user: User,
        request_id: uuid.UUID,
        room_ids: list[uuid.UUID] | None,
        note: str | None,
        now: datetime | None = None,
    ) -> StaffRequestDetailOut:
        now = now or datetime.now(UTC)
        req = await self._begin(user, request_id, "approve")
        actor = Actor.of_user(user)
        note = self._reason(note, required=False)
        self._ensure_future(req.start_at, now)
        targets = await self._targets(req, room_ids)
        await self._assign(req, targets, req.start_at, req.end_at, actor, now)
        self.workflow.add_event(
            req,
            EventAction.ASSIGNED,
            actor,
            from_status=req.status,
            to_status=req.status,
            meta=self._assigned_meta(targets),
        )
        direct = req.status != S.DERIVADA
        meta = (
            {"direct": True, "detail": "Aprobación directa por administrador"} if direct else None
        )
        await self.workflow.transition(req, "approve", actor, note, meta=meta, now=now)
        service = Service(req.service)
        await self._mail_requester(
            req,
            await self._space_of(req),
            "REQUEST_APPROVED",
            actor,
            assigned=self._assigned_text(targets, service),
            note=note,
        )
        return await self._finish(req, user)

    async def reschedule(
        self,
        user: User,
        request_id: uuid.UUID,
        data: RescheduleIn,
        now: datetime | None = None,
    ) -> StaffRequestDetailOut:
        now = now or datetime.now(UTC)
        req = await self._begin(user, request_id, "reschedule")
        actor = Actor.of_user(user)
        reason = self._reason(data.reason)
        service = Service(req.service)
        space = await self._space_of(req)
        if service == Service.HOSPEDAJE:
            start_at, end_at = lodging_range(
                data.check_in_date or to_lima(req.start_at).date(),
                data.check_out_date or to_lima(req.end_at).date(),
                await self.settings.get("lodging_checkin_time"),
                await self.settings.get("lodging_checkout_time"),
            )
        else:
            start_at, end_at = data.start_at or req.start_at, data.end_at or req.end_at
            for item_space, _ in await emails.items_rows(self.session, req):
                open_time, close_time = await self.settings.hours(item_space)
                validate_hourly_slot(start_at, end_at, open_time, close_time)
        self._ensure_future(start_at, now)
        targets = await self._targets(req, data.room_ids)
        old_when = emails.format_when(req)
        previous = {"start_at": req.start_at.isoformat(), "end_at": req.end_at.isoformat()}
        await self._assign(req, targets, start_at, end_at, actor, now, release_first=True)
        req.start_at, req.end_at = start_at, end_at
        self.workflow.add_event(
            req,
            EventAction.ASSIGNED,
            actor,
            from_status=req.status,
            to_status=req.status,
            meta=self._assigned_meta(targets),
        )
        await self.workflow.transition(
            req,
            "reschedule",
            actor,
            reason,
            meta={
                "from": previous,
                "to": {"start_at": start_at.isoformat(), "end_at": end_at.isoformat()},
            },
            now=now,
        )
        await self._mail_requester(
            req,
            space,
            "REQUEST_RESCHEDULED",
            actor,
            reason=reason,
            old_when=old_when,
            assigned=self._assigned_text(targets, service),
        )
        return await self._finish(req, user)

    # --- Calendario ---

    async def calendar(
        self,
        start: datetime,
        end: datetime,
        space_id: uuid.UUID | None,
        service: Service | None,
        include_pending: bool,
    ) -> CalendarOut:
        check_range(start, end)
        R = ReservationRequest
        a_where = [
            RequestAssignment.released_at.is_(None),
            overlaps(RequestAssignment, start, end),
        ]
        if space_id:
            a_where.append(RequestAssignment.space_id == space_id)
        if service:
            a_where.append(Space.service == service)
        rows = (
            await self.session.execute(
                select(RequestAssignment, R, Space)
                .join(R, R.id == RequestAssignment.request_id)
                .join(Space, Space.id == RequestAssignment.space_id)
                .where(*a_where)
                .order_by(RequestAssignment.start_at, Space.code)
            )
        ).all()
        b_where = [overlaps(SpaceBlock, start, end)]
        if space_id:
            b_where.append(or_(SpaceBlock.space_id == space_id, SpaceBlock.space_id.is_(None)))
        if service:
            in_service = select(Space.id).where(Space.service == service)
            b_where.append(or_(SpaceBlock.space_id.in_(in_service), SpaceBlock.space_id.is_(None)))
        blocks = (
            await self.session.execute(
                select(SpaceBlock, Space)
                .outerjoin(Space, Space.id == SpaceBlock.space_id)
                .where(*b_where)
                .order_by(SpaceBlock.start_at)
            )
        ).all()
        pending: list[CalendarPendingOut] = []
        if include_pending:
            p_where = [R.status.in_([str(s) for s in OPEN]), overlaps(R, start, end)]
            if space_id:
                p_where.append(or_(R.requested_space_id == space_id, _has_item(space_id=space_id)))
            if service:
                p_where.append(or_(R.service == service, _has_item(service=service)))
            reqs = list(
                await self.session.scalars(select(R).where(*p_where).order_by(R.start_at, R.code))
            )
            spaces = await self.requests._spaces({r.requested_space_id for r in reqs} - {None})
            req_items = await self.requests.items_map(reqs)
            pending = [
                CalendarPendingOut(
                    request_id=r.id,
                    code=r.code,
                    service=r.service,
                    space=self.requests._space_ref(spaces.get(r.requested_space_id)),
                    units=r.requested_units,
                    items=req_items[r.id],
                    start_at=r.start_at,
                    end_at=r.end_at,
                    requester_name=r.requester_name,
                    activity_name=r.activity_name,
                    status=r.status,
                )
                for r in reqs
            ]
        return CalendarOut(
            assignments=[
                CalendarAssignmentOut(
                    request_id=r.id,
                    code=r.code,
                    service=r.service,
                    space=self.requests._space_ref(sp),
                    units=a.units,
                    start_at=a.start_at,
                    end_at=a.end_at,
                    requester_name=r.requester_name,
                    activity_name=r.activity_name,
                    status=r.status,
                )
                for a, r, sp in rows
            ],
            blocks=[
                CalendarBlockOut(
                    id=b.id,
                    space=self.requests._space_ref(sp),
                    reason=b.reason,
                    start_at=b.start_at,
                    end_at=b.end_at,
                )
                for b, sp in blocks
            ],
            pending=pending,
        )
