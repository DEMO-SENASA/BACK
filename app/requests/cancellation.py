"""Plazo de cancelación del solicitante: una sola regla para el detalle, el 409 y los correos."""

from dataclasses import dataclass
from datetime import datetime, timedelta

from app.requests.models import ReservationRequest
from app.settings.service import SettingsService
from app.spaces.models import Space

GENERIC_CONTACT = "comunícate con el Área de Gestión de SENASA"


@dataclass(frozen=True)
class CancelPolicy:
    minutes: int
    deadline: datetime  # inicio (ingreso en hospedaje) menos los minutos efectivos
    email: str | None  # correo para cancelaciones extraordinarias (None si no está configurado)

    def too_late(self, now: datetime) -> bool:
        return now > self.deadline

    def contact_text(self) -> str:
        return f"escribe a {self.email}" if self.email else GENERIC_CONTACT


async def cancel_policy(
    settings: SettingsService, req: ReservationRequest, space: Space | None
) -> CancelPolicy:
    minutes = (
        await settings.get("cancel_min_minutes")
        if space is None
        else await settings.effective(space, "cancel_min_minutes")
    )
    email = (await settings.get("extraordinary_cancel_email") or "").strip() or None
    return CancelPolicy(minutes, req.start_at - timedelta(minutes=minutes), email)
