"""Correos de solicitudes (§7): texto simple; las plantillas finales llegan en la Fase 4."""

from datetime import datetime

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import User, UserRole
from app.domain.enums import Role, Service
from app.domain.timeutils import to_lima
from app.email.outbox import enqueue_email
from app.requests.models import ReservationRequest
from app.spaces.models import Space

DAYS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
MONTHS = [
    "enero", "febrero", "marzo", "abril", "mayo", "junio",
    "julio", "agosto", "septiembre", "octubre", "noviembre", "diciembre",
]  # fmt: skip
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


_TEXTS: dict[str, tuple[str, str]] = {
    "REQUEST_RECEIVED": (
        "Recibimos tu solicitud {code}",
        "Hola,\n\nRecibimos tu solicitud {code} de {service} ({space}) para {when}.\n"
        "El Área de Gestión la revisará y te responderá por este medio.\n{link_line}",
    ),
    "STAFF_NEW_REQUEST": (
        "Nueva solicitud {code} pendiente de revisión",
        "Hay una solicitud {code} de {service} ({space}) para {when} pendiente de revisión.",
    ),
    "REQUEST_CANCELLED": (
        "Solicitud {code} cancelada",
        "La solicitud {code} de {service} ({space}) para {when} fue cancelada.\nMotivo: {reason}",
    ),
    "REQUEST_OBSERVED": (
        "Solicitud {code} observada: requiere correcciones",
        "Tu solicitud {code} de {service} ({space}) para {when} fue observada.\n"
        "Motivo: {reason}\n\nCorrige los datos indicados y vuelve a enviarla aquí: {link}",
    ),
    "STAFF_FORWARDED": (
        "Solicitud {code} derivada para aprobación",
        "La solicitud {code} de {service} ({space}) para {when} fue derivada para su "
        "aprobación.{note_line}",
    ),
    "REQUEST_APPROVED": (
        "Solicitud {code} aprobada",
        "Tu solicitud {code} de {service} fue aprobada.\nAsignado: {assigned}\n"
        "Fechas: {when}.{note_line}",
    ),
    "REQUEST_REJECTED": (
        "Solicitud {code} rechazada",
        "Tu solicitud {code} de {service} ({space}) para {when} fue rechazada.\nMotivo: {reason}",
    ),
    "REQUEST_RESCHEDULED": (
        "Solicitud {code} reprogramada",
        "Tu solicitud {code} de {service} fue reprogramada.\nFechas anteriores: {old_when}\n"
        "Nuevas fechas: {when}\nAsignado: {assigned}\nMotivo: {reason}",
    ),
}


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


def queue_mail(
    session: AsyncSession,
    to: str,
    template: str,
    req: ReservationRequest,
    space: Space | None,
    **extra: object,
) -> None:
    payload = request_payload(req, space, **extra)
    subject_fmt, body_fmt = _TEXTS[template]
    link = payload.get("link")
    fields = {
        "code": req.code,
        "service": SERVICE_LABELS[Service(req.service)],
        "space": payload["space_name"],
        "when": payload["when"],
        "reason": payload.get("reason", ""),
        "link_line": f"\nSigue el estado de tu solicitud aquí: {link}\n" if link else "",
        "link": link or "",
        "assigned": payload.get("assigned", ""),
        "old_when": payload.get("old_when", ""),
        "note_line": f"\nNota: {payload['note']}" if payload.get("note") else "",
    }
    enqueue_email(
        session,
        to,
        template,
        subject_fmt.format(**fields),
        body_fmt.format(**fields),
        payload=payload,
        request_id=req.id,
    )


async def active_emails(session: AsyncSession, *roles: Role) -> list[str]:
    """Correos de los usuarios ACTIVOS con alguno de los roles."""
    rows = await session.scalars(
        select(User.email)
        .join(UserRole, UserRole.user_id == User.id)
        .where(User.status == "ACTIVE", UserRole.role.in_([str(r) for r in roles]))
        .distinct()
    )
    return [str(e) for e in rows]
