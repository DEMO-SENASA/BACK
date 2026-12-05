"""Bucle de tareas periódicas (en proceso o como worker)."""

import asyncio
import logging
import time

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from app.email.sender import EmailSender
from app.jobs.service import run_all

logger = logging.getLogger(__name__)

PERIODIC_EVERY_SECONDS = 300


async def run_forever(
    session_factory: async_sessionmaker[AsyncSession],
    sender: EmailSender,
    interval: int,
    periodic_every: int = PERIODIC_EVERY_SECONDS,
) -> None:
    """Despacha el outbox cada `interval` s; las tareas periódicas, cada `periodic_every` s."""
    last_periodic = float("-inf")
    while True:
        try:
            periodic = time.monotonic() - last_periodic >= periodic_every
            summary = await run_all(session_factory, sender, periodic=periodic)
            if periodic:
                last_periodic = time.monotonic()
            if any(summary.values()):
                logger.info("Tareas periódicas: %s", summary)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Solo el tipo: el mensaje de la BD puede traer parámetros con datos personales.
            logger.error("Fallo en las tareas periódicas (%s); se reintenta", type(exc).__name__)
        await asyncio.sleep(interval)
