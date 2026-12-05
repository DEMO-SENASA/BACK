"""Despacho del outbox: toma lotes con SKIP LOCKED, envía fuera de la transacción y reintenta."""

import logging
from datetime import timedelta

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.email.models import EmailOutbox
from app.email.sender import EmailSender

logger = logging.getLogger(__name__)

BACKOFF_MINUTES = (1, 5, 15, 60, 360)
MAX_ATTEMPTS = 6
STUCK_AFTER = timedelta(minutes=10)
ERROR_MAX = 500


async def _claim(session: AsyncSession, batch: int) -> list[tuple]:
    """Marca como SENDING un lote vencido (y rescata los SENDING atascados)."""
    await session.execute(
        update(EmailOutbox)
        .where(EmailOutbox.status == "SENDING", EmailOutbox.updated_at < func.now() - STUCK_AFTER)
        .values(status="PENDING")
    )
    rows = (
        await session.scalars(
            select(EmailOutbox)
            .where(
                EmailOutbox.status.in_(("PENDING", "FAILED")),
                EmailOutbox.next_attempt_at <= func.now(),
                EmailOutbox.purged_at.is_(None),
            )
            .order_by(EmailOutbox.next_attempt_at)
            .limit(batch)
            .with_for_update(skip_locked=True)
        )
    ).all()
    claimed = []
    for row in rows:
        row.status = "SENDING"
        claimed.append(
            (row.id, str(row.to_email), row.subject, row.body_html or "", row.body_text or "")
        )
    await session.commit()
    return claimed


async def _mark_sent(session: AsyncSession, row_id) -> None:
    await session.execute(
        update(EmailOutbox)
        .where(EmailOutbox.id == row_id)
        .values(status="SENT", sent_at=func.now(), last_error=None)
    )


async def _mark_failed(session: AsyncSession, row_id, error: str) -> None:
    attempts = await session.scalar(select(EmailOutbox.attempts).where(EmailOutbox.id == row_id))
    attempts = (attempts or 0) + 1
    if attempts >= MAX_ATTEMPTS:
        next_at = text("'infinity'::timestamptz")
    else:
        next_at = func.now() + timedelta(minutes=BACKOFF_MINUTES[attempts - 1])
    await session.execute(
        update(EmailOutbox)
        .where(EmailOutbox.id == row_id)
        .values(
            status="FAILED",
            attempts=attempts,
            last_error=error[:ERROR_MAX],
            next_attempt_at=next_at,
        )
    )


async def dispatch_due(
    session_factory: async_sessionmaker[AsyncSession], sender: EmailSender, batch: int = 20
) -> int:
    """Envía los correos vencidos; devuelve cuántos se enviaron con éxito."""
    async with session_factory() as session:
        claimed = await _claim(session, batch)
    sent = 0
    for row_id, to, subject, html, body in claimed:
        try:
            await sender.send(to, subject, html, body)
            error = None
        except Exception as exc:  # el fallo de un correo no detiene el lote
            error = f"{type(exc).__name__}: {exc}"
        async with session_factory() as session:
            if error is None:
                await _mark_sent(session, row_id)
                sent += 1
            else:
                await _mark_failed(session, row_id, error)
                logger.warning("Falló un envío de correo (%s)", error.split(":")[0])
            await session.commit()
    return sent
