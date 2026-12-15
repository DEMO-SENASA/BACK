"""Mantenimiento (§8): anonimización de datos personales vencidos."""

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from app.settings.service import SettingsService

log = logging.getLogger(__name__)


async def anonymize_expired(session: AsyncSession) -> int:
    """Anonimiza solicitudes externas vencidas y purga códigos de invitado; devuelve cuántas."""
    hours = int(await SettingsService(session).get("personal_data_retention_hours"))
    count = await session.scalar(
        text("SELECT anonymize_expired_requests(make_interval(hours => :h))"), {"h": hours}
    )
    purged = await session.scalar(
        text("SELECT purge_guest_codes(make_interval(hours => :h))"), {"h": hours}
    )
    await session.commit()
    log.info("Mantenimiento: %s solicitudes anonimizadas, %s códigos purgados", count, purged)
    return int(count or 0)
