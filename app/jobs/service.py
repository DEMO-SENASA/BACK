"""Tareas periódicas idempotentes: alertas de plazo, recordatorios, anonimización y despacho."""

from datetime import UTC, datetime, timedelta

from sqlalchemy import exists, select, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.core.session import purge_expired, purge_login_attempts
from app.domain.enums import RequestStatus as S
from app.domain.enums import Role
from app.domain.timeutils import to_lima
from app.email.dispatcher import dispatch_due
from app.email.models import EmailOutbox
from app.email.sender import EmailSender
from app.maintenance.service import anonymize_expired
from app.requests import emails
from app.requests.emails import format_day
from app.requests.models import ReservationRequest
from app.spaces.models import Space

SLA_WARN = timedelta(minutes=30)
REMINDER_FROM, REMINDER_TO = timedelta(hours=23), timedelta(hours=25)
_LOCK_KEYS = {"sla": 41001, "reminders": 41002}


async def _already_sent(session: AsyncSession, template: str, request_id, stage: str) -> bool:
    return bool(
        await session.scalar(
            select(
                exists().where(
                    EmailOutbox.template == template,
                    EmailOutbox.request_id == request_id,
                    EmailOutbox.payload["stage"].astext == stage,
                )
            )
        )
    )


async def _lock(session: AsyncSession, name: str) -> None:
    """Evita que dos ejecuciones simultáneas dupliquen correos (se libera al confirmar)."""
    await session.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _LOCK_KEYS[name]})


async def _space_of(session: AsyncSession, req: ReservationRequest) -> Space | None:
    return await session.get(Space, req.requested_space_id) if req.requested_space_id else None


async def send_sla_alerts(session: AsyncSession, now: datetime) -> int:
    """Alerta al personal cuando el plazo de respuesta está a ≤30 min o ya venció."""
    await _lock(session, "sla")
    reqs = (
        await session.scalars(
            select(ReservationRequest).where(
                ReservationRequest.status.in_((S.PENDIENTE, S.EN_REVISION, S.DERIVADA)),
                ReservationRequest.response_due_at <= now + SLA_WARN,
            )
        )
    ).all()
    count = 0
    for req in reqs:
        stage = "vencida" if req.response_due_at <= now else "por_vencer"
        if await _already_sent(session, "STAFF_SLA_ALERT", req.id, stage):
            continue
        role = Role.APROBADOR if req.status == S.DERIVADA else Role.REVISOR
        space = await _space_of(session, req)
        due = to_lima(req.response_due_at)
        for to in await emails.active_emails(session, role):
            await emails.queue_mail(
                session,
                to,
                "STAFF_SLA_ALERT",
                req,
                space,
                staff=True,
                stage=stage,
                due_when=f"{format_day(due)}, {due:%H:%M}",
            )
            count += 1
    await session.commit()
    return count


async def send_reminders(session: AsyncSession, now: datetime) -> int:
    """Recordatorio único (≈24 h antes) al solicitante de reservas aprobadas."""
    await _lock(session, "reminders")
    reqs = (
        await session.scalars(
            select(ReservationRequest).where(
                ReservationRequest.status == S.APROBADA,
                ReservationRequest.requester_email.is_not(None),
                ReservationRequest.start_at.between(now + REMINDER_FROM, now + REMINDER_TO),
            )
        )
    ).all()
    count = 0
    for req in reqs:
        # El inicio forma parte del tramo: si se reprograma, corresponde un nuevo recordatorio.
        stage = f"24h@{req.start_at.astimezone(UTC):%Y%m%dT%H%M}"
        if await _already_sent(session, "REQUEST_REMINDER", req.id, stage):
            continue
        await emails.queue_mail(
            session,
            str(req.requester_email),
            "REQUEST_REMINDER",
            req,
            await _space_of(session, req),
            stage=stage,
        )
        count += 1
    await session.commit()
    return count


async def run_all(
    session_factory: async_sessionmaker[AsyncSession],
    sender: EmailSender,
    now: datetime | None = None,
    periodic: bool = True,
) -> dict[str, int]:
    """Ejecuta las tareas (las periódicas solo si `periodic`) y luego el despacho."""
    now = now or datetime.now(UTC)
    summary = {"sla_alerts": 0, "reminders": 0, "anonymized": 0}
    if periodic:
        async with session_factory() as session:
            summary["sla_alerts"] = await send_sla_alerts(session, now)
        async with session_factory() as session:
            summary["reminders"] = await send_reminders(session, now)
        async with session_factory() as session:
            summary["anonymized"] = await anonymize_expired(session)
        async with session_factory() as session:
            await purge_expired(session)  # limpieza sin contador en el resumen
            await purge_login_attempts(session)
    summary["emails_sent"] = await dispatch_due(session_factory, sender)
    return summary
