"""Mantenimiento (§8): anonimización de datos personales vencidos."""

from sqlalchemy import func, select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.models import AuthToken
from app.requests.models import ReservationRequest
from app.settings.service import SettingsService

TRACKING_PURPOSE = "GUEST_TRACKING"


async def anonymize_expired(session: AsyncSession) -> int:
    """Anonimiza solicitudes externas resueltas fuera del plazo de retención; devuelve cuántas."""
    hours = await SettingsService(session).get("personal_data_retention_hours")
    count = await session.scalar(
        text("SELECT anonymize_expired_requests(make_interval(hours => :h))"), {"h": int(hours)}
    )
    anonymized = select(ReservationRequest.id).where(ReservationRequest.anonymized_at.is_not(None))
    await session.execute(
        update(AuthToken)
        .where(
            AuthToken.purpose == TRACKING_PURPOSE,
            AuthToken.used_at.is_(None),
            AuthToken.request_id.in_(anonymized),
        )
        .values(used_at=func.now())
    )
    await session.commit()
    return int(count or 0)
