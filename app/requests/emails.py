"""Correos de solicitudes (§7): arma contexto y enlaces; las plantillas viven en `app/email`."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import AuthToken, User, UserRole
from app.core.config import get_settings
from app.core.security import hash_token, new_opaque_token
from app.domain.enums import RequesterType, Role, Service
from app.domain.timeutils import to_lima
from app.email.outbox import enqueue_email
from app.requests.cancellation import cancel_policy
from app.requests.models import RequestItem, RequestVehicle, ReservationRequest
from app.settings.service import SettingsService
from app.spaces.models import Space

TRACKING_PURPOSE = "GUEST_TRACKING"
DAYS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MONTHS = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]  # fmt: skip
# Correos que informan hasta cuándo puede cancelar el solicitante.
CANCEL_NOTICE_TEMPLATES = {"REQUEST_APPROVED", "REQUEST_REMINDER"}
SERVICE_LABELS = {
    Service.AUDITORIO: "Auditorio",
    Service.COCINA: "Cocina",
    Service.COMEDOR: "Comedor",
    Service.HOSPEDAJE: "Hospedaje",
    Service.ESTACIONAMIENTO: "Estacionamiento",
}


def format_day(value: datetime) -> str:
    d = to_lima(value)
    return f"{DAYS[d.weekday()]} {d.day} de {MONTHS[d.month - 1]} de {d.year}"


def format_when(req: ReservationRequest) -> str:
    """Fechas en hora de Lima: "lunes 15 de marzo de 2027, 09:00–12:00" o rango de noches."""
    return format_range(req.service, req.start_at, req.end_at)


def format_range(service: str, start_at: datetime, end_at: datetime) -> str:
    start, end = to_lima(start_at), to_lima(end_at)
    if service == Service.HOSPEDAJE:
        return f"del {format_day(start)} ({start:%H:%M}) al {format_day(end)} ({end:%H:%M})"
    return f"{format_day(start)}, {start:%H:%M}–{end:%H:%M}"


STATUS_LABELS = {
    "PENDIENTE": "Pendiente de revisión",
    "EN_REVISION": "En revisión",
    "OBSERVADA": "Observada",
    "DERIVADA": "Derivada para aprobación",
    "APROBADA": "Aprobada",
    "RECHAZADA": "Rechazada",
    "CANCELADA": "Cancelada",
}


def _frontend(path: str) -> str:
    return f"{get_settings().frontend_base_url.rstrip('/')}{path}"


def staff_link(req: ReservationRequest) -> str:
    return _frontend(f"/gestion/solicitudes/{req.id}")


def internal_link(req: ReservationRequest) -> str:
    return _frontend(f"/app/solicitudes/{req.id}")


def tracking_link(code: str, token: str) -> str:
    return _frontend(f"/seguimiento/{code}?t={token}")


async def create_tracking_link(session: AsyncSession, req: ReservationRequest) -> str:
    """Token de seguimiento nuevo para un solicitante externo (vence en end_at + retención)."""
    hours = await SettingsService(session).get("personal_data_retention_hours")
    token = new_opaque_token()
    session.add(
        AuthToken(
            purpose=TRACKING_PURPOSE,
            token_hash=hash_token(token),
            request_id=req.id,
            email=req.requester_email,
            expires_at=req.end_at + timedelta(hours=hours),
        )
    )
    return tracking_link(req.code, token)


async def _link_for(
    session: AsyncSession, req: ReservationRequest, template: str, staff: bool
) -> str:
    """Enlace: personal -> gestión; interno -> app; externo -> seguimiento (token nuevo)."""
    if staff or template.startswith("STAFF_"):
        return staff_link(req)
    if req.requester_type == RequesterType.EXTERNO:
        return await create_tracking_link(session, req)
    return internal_link(req)


def _space_row(req: ReservationRequest, space_name: str) -> tuple[str, str]:
    if req.service == Service.HOSPEDAJE:
        return "Habitaciones", f"{req.requested_units} solicitada(s)"
    if req.service == Service.ESTACIONAMIENTO:
        return "Plazas", f"{req.requested_units} en {space_name}"
    return "Espacio", space_name


async def items_rows(session: AsyncSession, req: ReservationRequest) -> list[tuple[Space, int]]:
    rows = (
        await session.execute(
            select(Space, RequestItem.units)
            .join(RequestItem, RequestItem.space_id == Space.id)
            .where(RequestItem.request_id == req.id)
            .order_by(Space.sort_order, Space.code)
        )
    ).all()
    # El ítem principal va primero (orden estable).
    return sorted(((sp, n) for sp, n in rows), key=lambda r: r[0].id != req.requested_space_id)


def spaces_text(items: list[tuple[Space, int]]) -> str:
    """ "Auditorio institucional; Estacionamiento: 5 plazas"."""
    parts = []
    for space, units in items:
        if space.service == Service.ESTACIONAMIENTO:
            parts.append(f"{space.name}: {units} {'plaza' if units == 1 else 'plazas'}")
        else:
            parts.append(space.name)
    return "; ".join(parts)


async def _vehicles_text(session: AsyncSession, req: ReservationRequest) -> str:
    rows = await session.execute(
        select(RequestVehicle.plate, RequestVehicle.description)
        .where(RequestVehicle.request_id == req.id, RequestVehicle.plate.is_not(None))
        .order_by(RequestVehicle.created_at, RequestVehicle.id)
    )
    return "; ".join(f"{plate} ({desc})" if desc else plate for plate, desc in rows)


def request_payload(req: ReservationRequest, space: Space | None, **extra: object) -> dict:
    return {
        "code": req.code,
        "service": req.service,
        "space_name": space.name if space else SERVICE_LABELS[Service(req.service)],
        "start_at": req.start_at.isoformat(),
        "end_at": req.end_at.isoformat(),
        "when": format_when(req),
        "requested_units": req.requested_units,
        **extra,
    }


async def queue_mail(
    session: AsyncSession,
    to: str,
    template: str,
    req: ReservationRequest,
    space: Space | None,
    *,
    staff: bool = False,
    **extra: object,
) -> None:
    """Encola el correo de `template`; `staff=True` si el destinatario es personal."""
    link = extra.pop("link", None) or await _link_for(session, req, template, staff)
    payload = request_payload(req, space, link=link, **extra)
    space_label, space_value = _space_row(req, payload["space_name"])
    items = await items_rows(session, req)
    if items and not (len(items) == 1 and req.service == Service.ESTACIONAMIENTO):
        space_label = "Espacios" if len(items) > 1 else "Espacio"
        space_value = spaces_text(items)
    context = {
        **payload,  # incluye los extras (motivo, nota, asignado, etc.)
        "service": SERVICE_LABELS[Service(req.service)],
        "space_label": space_label,
        "space": space_value,
        # Las placas solo van en el contexto del correo (no en `payload` ni en logs).
        "vehicles": await _vehicles_text(session, req),
        "status": STATUS_LABELS.get(req.status, req.status),
        "external": not staff
        and not template.startswith("STAFF_")
        and req.requester_type == RequesterType.EXTERNO,
    }
    if template in CANCEL_NOTICE_TEMPLATES:
        policy = await cancel_policy(SettingsService(session), req, space)
        deadline = to_lima(policy.deadline)
        context["cancel_until"] = (
            f"{format_day(deadline)}, {deadline:%H:%M}"
            if not policy.too_late(datetime.now(UTC))
            else None
        )
        context["cancel_contact"] = policy.contact_text()
    enqueue_email(session, to, template, context, payload=payload, request_id=req.id)


async def active_emails(session: AsyncSession, *roles: Role) -> list[str]:
    """Correos de los usuarios ACTIVOS con alguno de los roles."""
    rows = await session.scalars(
        select(User.email)
        .join(UserRole, UserRole.user_id == User.id)
        .where(User.status == "ACTIVE", UserRole.role.in_([str(r) for r in roles]))
        .distinct()
    )
    return [str(e) for e in rows]
