"""Solicitudes del solicitante (interno o invitado): creación, reenvío, cancelación y consulta."""

import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import delete, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import AuthToken, OrgUnit
from app.core.errors import AppError
from app.core.security import hash_token
from app.domain.enums import (
    ActorType,
    EventAction,
    RequesterType,
    Role,
    Service,
)
from app.domain.enums import RequestStatus as S
from app.domain.timeutils import (
    check_advance,
    compute_response_due,
    lodging_range,
    to_lima,
    validate_hourly_slot,
)
from app.requests import emails
from app.requests.cancellation import cancel_policy
from app.requests.models import (
    RequestEvent,
    RequestGuest,
    RequestItem,
    RequestVehicle,
    ReservationRequest,
)
from app.requests.schemas import (
    ActivityTypeRefOut,
    AssignmentOut,
    EventOut,
    GuestOut,
    ItemSpaceOut,
    KitchenDiningRequestIn,
    LodgingRequestIn,
    OrgUnitRefOut,
    RequestDetailOut,
    RequesterOut,
    RequestIn,
    RequestItemOut,
    RequestPageOut,
    RequestSummaryOut,
    SpaceRefOut,
    VehicleOut,
)
from app.requests.workflow import Actor, RequestWorkflow
from app.settings.service import SettingsService
from app.spaces.availability import AvailabilityService
from app.spaces.models import ActivityType, RequestAssignment, Space

TRACKING_PURPOSE = "GUEST_TRACKING"
ANONYMIZED = "[anonimizado]"
KITCHEN_DINING = (Service.COCINA, Service.COMEDOR)
EXTERNAL_DENIED = AppError(
    "EXTERNAL_NOT_ALLOWED", "Este servicio no está disponible para solicitantes externos.", 403
)
CANCELLABLE = (S.PENDIENTE, S.EN_REVISION, S.OBSERVADA, S.DERIVADA, S.APROBADA)
NOT_FOUND = AppError("REQUEST_NOT_FOUND", "No encontramos la solicitud.", 404)


def mask_doc(number: str | None) -> str | None:
    """Oculta el documento salvo sus últimos 3 caracteres."""
    if not number:
        return None
    return "*" * max(len(number) - 3, 3) + number[-3:]


@dataclass
class Item:
    space: Space
    units: int


@dataclass
class Draft:
    values: dict[str, Any]
    guests: list[Any]
    items: list[Item]
    vehicles: list[Any]

    @property
    def main_space(self) -> Space | None:
        return self.items[0].space if self.items else None


class RequestService:
    def __init__(self, session: AsyncSession, settings: SettingsService | None = None) -> None:
        self.session = session
        self.settings = settings or SettingsService(session)
        self.availability = AvailabilityService(session, self.settings)
        self.workflow = RequestWorkflow(session)

    # --- Reglas de §2 ---

    async def _single_space(self, space_id: uuid.UUID | None, service: Service) -> Space:
        """Espacio del servicio: el indicado o, si se omite, el único activo."""
        if space_id is not None:
            space = await self.session.get(Space, space_id)
            if space is None or not space.active or space.service != service:
                raise AppError("SPACE_INVALID", "El espacio no está disponible.", 422)
            return space
        rows = list(
            await self.session.scalars(
                select(Space).where(Space.service == service, Space.active.is_(True))
            )
        )
        if len(rows) != 1:
            raise AppError("SPACE_INVALID", "Indica el espacio que deseas reservar.", 422)
        return rows[0]

    async def _resolve_items(self, payload: RequestIn, external: bool) -> list[Item]:
        """Ítems pedidos (el primero es el principal); hospedaje no tiene ítems."""
        if isinstance(payload, LodgingRequestIn):
            return []
        if isinstance(payload, KitchenDiningRequestIn):
            if external:
                raise EXTERNAL_DENIED
            spaces = []
            for sid in payload.space_ids:
                space = await self.session.get(Space, sid)
                if space is None or not space.active or space.service not in KITCHEN_DINING:
                    raise AppError("SPACE_INVALID", "El espacio no está disponible.", 422)
                spaces.append(space)
            spaces.sort(key=lambda sp: sp.service != Service.COCINA)  # la cocina va primero
            return [Item(sp, 1) for sp in spaces]
        service = Service(payload.service)
        if external and service == Service.ESTACIONAMIENTO:
            raise EXTERNAL_DENIED
        main = await self._single_space(payload.space_id, service)
        if external and not main.allow_external:
            raise EXTERNAL_DENIED
        if service == Service.ESTACIONAMIENTO:
            return [Item(main, payload.spaces_count)]
        items = [Item(main, 1)]
        parking = getattr(payload, "parking", None)
        if parking is not None:
            # El adicional lo pueden pedir también los invitados (no depende de allow_external).
            est = await self._single_space(None, Service.ESTACIONAMIENTO)
            items.append(Item(est, parking.spaces_count))
        return items

    async def _active_org_unit(self, org_unit_id: uuid.UUID) -> uuid.UUID:
        unit = await self.session.get(OrgUnit, org_unit_id)
        if unit is None or not unit.active:
            raise AppError("ORG_UNIT_INVALID", "La unidad orgánica no es válida.", 422)
        return unit.id

    def _requester_values(
        self, actor: Actor, payload: RequestIn, existing: ReservationRequest | None, now: datetime
    ) -> dict[str, Any]:
        if actor.type == ActorType.USER:
            user = actor.user
            assert user is not None
            return {
                "requester_type": RequesterType.INTERNO,
                "user_id": user.id,
                "requester_name": user.full_name,
                "requester_email": user.email,
                "requester_phone": user.phone,
            }
        data = payload.requester
        if data is None and existing is None:
            raise AppError("REQUESTER_REQUIRED", "Indica tus datos como solicitante externo.", 422)
        consent = existing.privacy_consent_at if existing else None
        if payload.privacy_consent is True:
            consent = now
        if consent is None:
            raise AppError(
                "PRIVACY_CONSENT_REQUIRED",
                "Debes aceptar el tratamiento de tus datos personales.",
                422,
            )
        values: dict[str, Any] = {
            "requester_type": RequesterType.EXTERNO,
            "user_id": None,
            "requester_email": actor.email,
            "privacy_consent_at": consent,
        }
        if data is not None:
            values |= {
                "requester_name": data.full_name,
                "requester_phone": data.phone,
                "requester_doc_type": data.doc_type,
                "requester_doc_number": data.doc_number,
                "organization_name": data.organization_name,
            }
        return values

    async def _build(
        self,
        actor: Actor,
        payload: RequestIn,
        now: datetime,
        existing: ReservationRequest | None = None,
    ) -> Draft:
        """Valida todas las reglas de §2 y devuelve los valores a persistir."""
        external = actor.type == ActorType.GUEST
        items = await self._resolve_items(payload, external)
        service = Service(payload.service)
        if isinstance(payload, KitchenDiningRequestIn):
            has_kitchen = any(i.space.service == Service.COCINA for i in items)
            service = Service.COCINA if has_kitchen else Service.COMEDOR
        settings = self.settings
        requester = self._requester_values(actor, payload, existing, now)
        attendees = getattr(payload, "attendees", None)

        # Horario / rango y parámetros efectivos.
        if isinstance(payload, LodgingRequestIn):
            start_at, end_at = lodging_range(
                payload.check_in_date,
                payload.check_out_date,
                await settings.get("lodging_checkin_time"),
                await settings.get("lodging_checkout_time"),
            )
            min_advance = await settings.get("min_advance_minutes")
            sla = await settings.get("response_sla_minutes")
            units = payload.rooms
        else:
            start_at, end_at = payload.start_at, payload.end_at
            main = items[0].space
            min_advance = await settings.effective(main, "min_advance_minutes")
            sla = await settings.effective(main, "response_sla_minutes")
            units = items[0].units
        for item in items:
            try:
                await self._validate_item(item, service, attendees, start_at, end_at)
            except AppError as exc:
                exc.details = {**(exc.details or {}), "space_code": item.space.code}
                raise
        check_advance(start_at, now, min_advance)
        if not items:
            await self._check_rooms(start_at, end_at, units)

        # Tipo de actividad del mismo servicio.
        activity = await self.session.get(ActivityType, payload.activity_type)
        if activity is None or not activity.active or activity.service != service:
            raise AppError(
                "ACTIVITY_TYPE_INVALID",
                "El tipo de actividad no es válido para este servicio.",
                422,
            )

        org_unit_id = (
            await self._active_org_unit(payload.org_unit_id) if payload.org_unit_id else None
        )
        if actor.user is not None:
            org_unit_id = org_unit_id or actor.user.org_unit_id

        open_time = await settings.get("default_open_time")
        close_time = await settings.get("default_close_time")
        due = compute_response_due(
            now, sla, open_time, close_time, await settings.get("sla_business_hours_only")
        )
        values: dict[str, Any] = {
            "service": service,
            **requester,
            "org_unit_id": org_unit_id,
            "responsible_name": getattr(payload, "responsible_name", None),
            "activity_name": payload.activity_name.strip(),
            "purpose": payload.purpose.strip(),
            "activity_type": payload.activity_type,
            "attendees": attendees,
            "external_participation": getattr(payload, "external_participation", False),
            "notes": payload.notes,
            "requested_space_id": items[0].space.id if items else None,
            "requested_units": units,
            "start_at": start_at,
            "end_at": end_at,
            "submitted_at": now,
            "response_due_at": due,
        }
        vehicles = getattr(payload, "vehicles", None)
        if vehicles is None and getattr(payload, "parking", None):
            vehicles = payload.parking.vehicles
        return Draft(values, getattr(payload, "guests", []), items, vehicles or [])

    async def _validate_item(
        self,
        item: Item,
        service: Service,
        attendees: int | None,
        start: datetime,
        end: datetime,
    ) -> None:
        """Horario, capacidad y disponibilidad de un ítem (el llamador agrega `space_code`)."""
        space, units = item.space, item.units
        open_time, close_time = await self.settings.hours(space)
        validate_hourly_slot(start, end, open_time, close_time)
        is_pool = space.service == Service.ESTACIONAMIENTO
        requested = units if is_pool else attendees
        if space.capacity and requested is not None and requested > space.capacity:
            raise AppError(
                "CAPACITY_EXCEEDED",
                f"La capacidad máxima es {space.capacity}.",
                422,
                {"capacity": space.capacity},
            )
        av = self.availability
        if await av.blocks_overlapping(space.id, start, end):
            raise AppError(
                "SLOT_UNAVAILABLE",
                "El espacio no está disponible en ese horario (bloqueado).",
                409,
                {"reason": "BLOCKED"},
            )
        if is_pool:
            free_units = await av.free_pool_units(space.id, start, end)
            if free_units < units:
                raise AppError(
                    "SLOT_UNAVAILABLE",
                    f"Solo hay {free_units} plazas libres en ese horario.",
                    409,
                    {"free_units": free_units, "requested": units},
                )
        elif not await av.is_slot_free(space.id, start, end):
            raise AppError(
                "SLOT_UNAVAILABLE",
                "El espacio ya está reservado en ese horario.",
                409,
                {"reason": "RESERVED"},
            )

    async def _check_rooms(self, start: datetime, end: datetime, units: int) -> None:
        free = await self.availability.free_rooms(start, end)
        if len(free) < units:
            raise AppError(
                "SLOT_UNAVAILABLE",
                "No hay suficientes habitaciones libres en esas fechas.",
                409,
                {"free_rooms": len(free), "requested": units},
            )

    # --- Acciones ---

    async def _notify_staff_new(self, req: ReservationRequest, space: Space | None) -> None:
        for to in await emails.active_emails(self.session, Role.REVISOR):
            await emails.queue_mail(self.session, to, "STAFF_NEW_REQUEST", req, space)

    async def _replace_items(self, req_id: uuid.UUID, draft: Draft) -> None:
        """Guarda ítems y vehículos de la solicitud (reemplaza los anteriores)."""
        await self.session.execute(delete(RequestItem).where(RequestItem.request_id == req_id))
        await self.session.execute(
            delete(RequestVehicle).where(RequestVehicle.request_id == req_id)
        )
        for item in draft.items:
            self.session.add(
                RequestItem(request_id=req_id, space_id=item.space.id, units=item.units)
            )
        base = datetime.now(UTC)
        for i, v in enumerate(draft.vehicles):  # created_at distinto: conserva el orden
            self.session.add(
                RequestVehicle(
                    request_id=req_id,
                    plate=v.plate,
                    description=v.description,
                    created_at=base + timedelta(microseconds=i),
                )
            )
        await self.session.flush()

    async def create(
        self, actor: Actor, payload: RequestIn, now: datetime | None = None
    ) -> ReservationRequest:
        now = now or datetime.now(UTC)
        draft = await self._build(actor, payload, now)
        req = ReservationRequest(**draft.values, status=S.PENDIENTE)
        self.session.add(req)
        await self.session.flush()
        self._add_guests(req.id, draft.guests)
        await self._replace_items(req.id, draft)
        self.workflow.add_event(
            req, EventAction.CREATED, actor, from_status=None, to_status=S.PENDIENTE
        )
        link = None
        if actor.type == ActorType.GUEST:
            link = await self._create_tracking_link(req)
        to = req.requester_email
        if to:
            await emails.queue_mail(
                self.session, str(to), "REQUEST_RECEIVED", req, draft.main_space, link=link
            )
        await self._notify_staff_new(req, draft.main_space)
        await self.session.commit()
        return req

    def _add_guests(self, request_id: uuid.UUID, guests: list[Any]) -> None:
        for g in guests:
            self.session.add(
                RequestGuest(
                    request_id=request_id,
                    full_name=g.full_name,
                    doc_type=g.doc_type,
                    doc_number=g.doc_number,
                    organization=g.organization,
                )
            )

    async def _tracking_expiry(self, req: ReservationRequest) -> datetime:
        hours = await self.settings.get("personal_data_retention_hours")
        return req.end_at + timedelta(hours=hours)

    async def _create_tracking_link(self, req: ReservationRequest) -> str:
        return await emails.create_tracking_link(self.session, req)

    async def resubmit(
        self, actor: Actor, req: ReservationRequest, payload: RequestIn, now: datetime | None = None
    ) -> ReservationRequest:
        """Reenvía una solicitud OBSERVADA con los datos corregidos (revalida §2)."""
        now = now or datetime.now(UTC)
        req = await self.workflow.lock(req.id)
        self.workflow.ensure_allowed(req, "resubmit")
        family = KITCHEN_DINING if req.service in KITCHEN_DINING else (req.service,)
        if payload.service not in family:
            raise AppError("SERVICE_MISMATCH", "No se puede cambiar el servicio solicitado.", 422)
        draft = await self._build(actor, payload, now, existing=req)
        for key, value in draft.values.items():
            setattr(req, key, value)
        await self.session.execute(delete(RequestGuest).where(RequestGuest.request_id == req.id))
        self._add_guests(req.id, draft.guests)
        await self._replace_items(req.id, draft)
        await self.workflow.transition(req, "resubmit", actor, now=now)
        await self.session.execute(
            update(AuthToken)
            .where(
                AuthToken.request_id == req.id,
                AuthToken.purpose == TRACKING_PURPOSE,
                AuthToken.used_at.is_(None),
            )
            .values(expires_at=await self._tracking_expiry(req))
        )
        await self._notify_staff_new(req, draft.main_space)
        await self.session.commit()
        return req

    async def cancel(
        self, actor: Actor, req: ReservationRequest, reason: str, now: datetime | None = None
    ) -> ReservationRequest:
        now = now or datetime.now(UTC)
        req = await self.workflow.lock(req.id)
        self.workflow.ensure_allowed(req, "cancel")
        space = (
            await self.session.get(Space, req.requested_space_id)
            if req.requested_space_id
            else None
        )
        was_approved = req.status == S.APROBADA
        policy = await cancel_policy(self.settings, req, space)
        if policy.too_late(now):
            deadline = to_lima(policy.deadline)
            raise AppError(
                "CANCEL_TOO_LATE",
                f"El plazo para cancelar venció el {emails.format_day(deadline)}, "
                f"{deadline:%H:%M}. "
                f"Para una cancelación extraordinaria, {policy.contact_text()}.",
                409,
                {
                    "cancel_min_minutes": policy.minutes,
                    "cancel_deadline": policy.deadline.isoformat(),
                    "extraordinary_cancel_email": policy.email,
                },
            )
        await self.workflow.transition(req, "cancel", actor, reason, now=now)
        extra = {"reason": req.cancel_reason}
        if req.requester_email:
            await emails.queue_mail(
                self.session, str(req.requester_email), "REQUEST_CANCELLED", req, space, **extra
            )
        if was_approved:
            for to in await emails.active_emails(self.session, Role.REVISOR, Role.APROBADOR):
                await emails.queue_mail(
                    self.session, to, "REQUEST_CANCELLED", req, space, staff=True, **extra
                )
        await self.session.commit()
        return req

    # --- Consulta ---

    @staticmethod
    def _owned_where(actor: Actor):
        if actor.type == ActorType.USER:
            return (
                ReservationRequest.requester_type == RequesterType.INTERNO,
                ReservationRequest.user_id == actor.user_id,
            )
        return (
            ReservationRequest.requester_type == RequesterType.EXTERNO,
            ReservationRequest.requester_email == actor.email,
        )

    async def get_owned(self, actor: Actor, key: str) -> ReservationRequest:
        """Solicitud propia por id (interno) o código (invitado); ajena o inexistente: 404."""
        if actor.type == ActorType.USER:
            try:
                cond = ReservationRequest.id == uuid.UUID(key)
            except ValueError:
                raise NOT_FOUND from None
        else:
            cond = ReservationRequest.code == key
        req = await self.session.scalar(
            select(ReservationRequest).where(cond, *self._owned_where(actor))
        )
        if req is None:
            raise NOT_FOUND
        return req

    async def get_by_tracking(
        self, code: str, token: str, now: datetime | None = None
    ) -> tuple[ReservationRequest, Actor]:
        """Acceso por enlace: el token debe ser vigente y de esa solicitud; si no, 404."""
        now = now or datetime.now(UTC)
        req = await self.session.scalar(
            select(ReservationRequest)
            .join(AuthToken, AuthToken.request_id == ReservationRequest.id)
            .where(
                ReservationRequest.code == code,
                AuthToken.purpose == TRACKING_PURPOSE,
                AuthToken.token_hash == hash_token(token),
                AuthToken.used_at.is_(None),
                AuthToken.expires_at > now,
            )
        )
        if req is None or not req.requester_email:
            raise NOT_FOUND
        return req, Actor.of_guest(str(req.requester_email))

    async def list_owned(
        self, actor: Actor, status: S | None, page: int, page_size: int
    ) -> RequestPageOut:
        conds = [*self._owned_where(actor)]
        if status:
            conds.append(ReservationRequest.status == status)
        total = await self.session.scalar(
            select(func.count()).select_from(ReservationRequest).where(*conds)
        )
        rows = list(
            await self.session.scalars(
                select(ReservationRequest)
                .where(*conds)
                .order_by(ReservationRequest.created_at.desc(), ReservationRequest.id.desc())
                .limit(page_size)
                .offset((page - 1) * page_size)
            )
        )
        spaces = await self._spaces({r.requested_space_id for r in rows if r.requested_space_id})
        items = await self.items_map(rows)
        return RequestPageOut(
            items=[self._summary(r, spaces.get(r.requested_space_id), items[r.id]) for r in rows],
            total=total or 0,
            page=page,
            page_size=page_size,
        )

    async def _spaces(self, ids: set[uuid.UUID]) -> dict[uuid.UUID, Space]:
        if not ids:
            return {}
        rows = await self.session.scalars(select(Space).where(Space.id.in_(ids)))
        return {s.id: s for s in rows}

    async def items_map(
        self, reqs: list[ReservationRequest]
    ) -> dict[uuid.UUID, list[RequestItemOut]]:
        """Ítems por solicitud; el principal primero, luego por orden del espacio."""
        out: dict[uuid.UUID, list[RequestItemOut]] = {r.id: [] for r in reqs}
        if not reqs:
            return out
        main = {r.id: r.requested_space_id for r in reqs}
        rows = (
            await self.session.execute(
                select(RequestItem, Space)
                .join(Space, Space.id == RequestItem.space_id)
                .where(RequestItem.request_id.in_(out))
                .order_by(Space.sort_order, Space.code)
            )
        ).all()
        rows.sort(key=lambda row: row[0].space_id != main[row[0].request_id])  # estable
        for item, sp in rows:
            out[item.request_id].append(
                RequestItemOut(
                    space=ItemSpaceOut(id=sp.id, code=sp.code, name=sp.name, service=sp.service),
                    units=item.units,
                )
            )
        return out

    @staticmethod
    def _space_ref(space: Space | None) -> SpaceRefOut | None:
        return SpaceRefOut(id=space.id, code=space.code, name=space.name) if space else None

    def _summary_fields(
        self, req: ReservationRequest, space: Space | None, items: list[RequestItemOut]
    ) -> dict[str, Any]:
        lodging = req.service == Service.HOSPEDAJE
        return {
            "id": req.id,
            "code": req.code,
            "service": req.service,
            "status": req.status,
            "space": self._space_ref(space),
            "start_at": req.start_at,
            "end_at": req.end_at,
            "check_in_date": to_lima(req.start_at).date() if lodging else None,
            "check_out_date": to_lima(req.end_at).date() if lodging else None,
            "requested_units": req.requested_units,
            "items": items,
            "activity_name": req.activity_name,
            "submitted_at": req.submitted_at,
            "response_due_at": req.response_due_at,
            "created_at": req.created_at,
        }

    def _summary(
        self, req: ReservationRequest, space: Space | None, items: list[RequestItemOut]
    ) -> RequestSummaryOut:
        return RequestSummaryOut(**self._summary_fields(req, space, items))

    @staticmethod
    def _actor_label(event: RequestEvent, req: ReservationRequest) -> str:
        if event.actor_type == ActorType.SYSTEM:
            return "Sistema"
        if event.actor_type == ActorType.GUEST or event.actor_user_id == req.user_id:
            return "Solicitante"
        if event.action in (
            EventAction.APPROVED,
            EventAction.ASSIGNED,
            EventAction.RESCHEDULED,
        ) or (
            event.action in (EventAction.REJECTED, EventAction.CANCELLED)
            and event.from_status in (S.DERIVADA, S.APROBADA)
        ):
            return "DELYC"
        return "Área de Gestión"

    async def detail(
        self, req: ReservationRequest, *, sensitive: bool = True, now: datetime | None = None
    ) -> RequestDetailOut:
        """Detalle para el solicitante; `sensitive=False` omite teléfono y documentos."""
        now = now or datetime.now(UTC)
        anon = req.anonymized_at is not None
        hide = (lambda v: ANONYMIZED if v else None) if anon else (lambda v: v)
        space = (
            await self.session.get(Space, req.requested_space_id)
            if req.requested_space_id
            else None
        )
        activity = (
            await self.session.get(ActivityType, req.activity_type) if req.activity_type else None
        )
        unit = await self.session.get(OrgUnit, req.org_unit_id) if req.org_unit_id else None
        guests = await self.session.scalars(
            select(RequestGuest)
            .where(RequestGuest.request_id == req.id)
            .order_by(RequestGuest.created_at)
        )
        assigned = (
            await self.session.execute(
                select(RequestAssignment, Space)
                .join(Space, Space.id == RequestAssignment.space_id)
                .where(
                    RequestAssignment.request_id == req.id, RequestAssignment.released_at.is_(None)
                )
                .order_by(Space.sort_order, Space.code)
            )
        ).all()
        events = await self.session.scalars(
            select(RequestEvent).where(RequestEvent.request_id == req.id).order_by(RequestEvent.id)
        )
        items = (await self.items_map([req]))[req.id]
        # Las placas no se muestran en el seguimiento sin sesión.
        vehicles = (
            list(
                await self.session.scalars(
                    select(RequestVehicle)
                    .where(RequestVehicle.request_id == req.id)
                    .order_by(RequestVehicle.created_at, RequestVehicle.id)
                )
            )
            if sensitive
            else []
        )
        cancellable = not anon and req.status in CANCELLABLE
        policy = await cancel_policy(self.settings, req, space)
        too_late = cancellable and policy.too_late(now)
        can_cancel = cancellable and not too_late
        return RequestDetailOut(
            **self._summary_fields(req, space, items),
            purpose=req.purpose,
            activity_type=ActivityTypeRefOut(
                code=activity.code, label=activity.label, priority=activity.priority
            )
            if activity
            else None,
            attendees=req.attendees,
            external_participation=req.external_participation,
            notes=None if anon else req.notes,
            responsible_name=hide(req.responsible_name),
            org_unit=OrgUnitRefOut(id=unit.id, code=unit.code, name=unit.name) if unit else None,
            organization_name=hide(req.organization_name),
            requester=RequesterOut(
                type=req.requester_type,
                name=ANONYMIZED if anon else req.requester_name,
                email=hide(req.requester_email),
                phone=hide(req.requester_phone) if sensitive else None,
                doc_type=req.requester_doc_type if sensitive and not anon else None,
                doc_number_masked=mask_doc(req.requester_doc_number)
                if sensitive and not anon
                else None,
            ),
            guests=[
                GuestOut(
                    full_name=hide(g.full_name),
                    doc_type=g.doc_type if sensitive and not anon else None,
                    doc_number_masked=mask_doc(g.doc_number) if sensitive and not anon else None,
                    organization=hide(g.organization),
                )
                for g in guests
            ],
            vehicles=[VehicleOut(plate=v.plate, description=v.description) for v in vehicles],
            assignments=[
                AssignmentOut(
                    space=SpaceRefOut(id=sp.id, code=sp.code, name=sp.name),
                    units=a.units,
                    start_at=a.start_at,
                    end_at=a.end_at,
                )
                for a, sp in assigned
            ],
            events=[
                EventOut(
                    action=e.action,
                    from_status=e.from_status,
                    to_status=e.to_status,
                    reason=e.reason,
                    actor_label=self._actor_label(e, req),
                    created_at=e.created_at,
                )
                for e in events
            ],
            decision_reason=req.decision_reason,
            cancel_reason=req.cancel_reason,
            anonymized=anon,
            can_cancel=can_cancel,
            cancel_deadline=policy.deadline if cancellable else None,
            cancel_blocked="TOO_LATE" if too_late else None,
            extraordinary_cancel_email=policy.email,
            can_resubmit=not anon and req.status == S.OBSERVADA,
        )
