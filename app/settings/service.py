import re
import uuid
from datetime import time
from typing import Any

from fastapi import Request
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.audit import service as audit
from app.core.errors import AppError
from app.domain.timeutils import hhmm, parse_hhmm
from app.settings.models import AppSetting
from app.spaces.models import Space

# Tipo de cada parámetro: "time" (HH:MM), "int" (>= 0), "bool", "domain" o "email" (opcional).
SETTING_KINDS: dict[str, str] = {
    "default_open_time": "time",
    "default_close_time": "time",
    "lodging_checkin_time": "time",
    "lodging_checkout_time": "time",
    "min_advance_minutes": "int",
    "response_sla_minutes": "int",
    "cancel_min_minutes": "int",
    "personal_data_retention_hours": "int",
    "sla_business_hours_only": "bool",
    "allowed_email_domain": "domain",
    "extraordinary_cancel_email": "email",
}

# Atributo del espacio (override) -> clave global.
SPACE_OVERRIDES: dict[str, str] = {
    "open_time": "default_open_time",
    "close_time": "default_close_time",
    "min_advance_minutes": "min_advance_minutes",
    "response_sla_minutes": "response_sla_minutes",
    "cancel_min_minutes": "cancel_min_minutes",
}

_DOMAIN_RE = re.compile(r"^[a-z0-9]([a-z0-9-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9-]*[a-z0-9])?)+$")
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def _invalid(key: str, message: str) -> AppError:
    return AppError("SETTING_INVALID", message, 422, {"key": key})


def validate_setting_value(key: str, value: Any) -> Any:
    """Valida y normaliza el valor de un parámetro según su tipo; AppError 422 si no es válido."""
    kind = SETTING_KINDS.get(key)
    if kind == "time":
        try:
            if not isinstance(value, str):
                raise ValueError
            return hhmm(parse_hhmm(value))
        except ValueError:
            raise _invalid(
                key, "La hora debe tener el formato HH:MM (por ejemplo 08:00)."
            ) from None
    if kind == "int":
        if isinstance(value, bool) or not isinstance(value, int) or value < 0:
            raise _invalid(key, "El valor debe ser un número entero mayor o igual a 0.")
        return value
    if kind == "bool":
        if not isinstance(value, bool):
            raise _invalid(key, "El valor debe ser verdadero o falso.")
        return value
    if kind == "domain":
        if not isinstance(value, str) or not _DOMAIN_RE.match(value.strip().lower()):
            raise _invalid(key, "El dominio no es válido (por ejemplo senasa.gob.pe).")
        return value.strip().lower()
    if kind == "email":
        # Vacío = no configurado.
        clean = value.strip() if isinstance(value, str) else None
        if clean is None or (clean and not _EMAIL_RE.match(clean)):
            raise _invalid(key, "El correo no es válido (por ejemplo gestion@senasa.gob.pe).")
        return clean
    return value


class SettingsService:
    """Parámetros globales con cache por instancia (crea una instancia por request)."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session
        self._cache: dict[str, Any] | None = None

    async def _load(self) -> dict[str, Any]:
        if self._cache is None:
            rows = await self.session.scalars(select(AppSetting))
            self._cache = {r.key: r.value for r in rows}
        return self._cache

    def invalidate(self) -> None:
        self._cache = None

    async def get(self, key: str) -> Any:
        """Valor tipado: `time` para horas, `int`, `bool` o `str`."""
        data = await self._load()
        if key not in data:
            raise AppError(
                "SETTING_NOT_FOUND", f"No existe el parámetro «{key}».", 404, {"key": key}
            )
        value = data[key]
        if SETTING_KINDS.get(key) == "time":
            return parse_hhmm(value)
        return value

    async def effective(self, space: Space, attr: str) -> Any:
        """Parámetro efectivo: override del espacio (open_time, close_time, min_advance_minutes,
        response_sla_minutes, cancel_min_minutes) o, si es null, el global."""
        override = getattr(space, attr)
        if override is not None:
            return override
        return await self.get(SPACE_OVERRIDES[attr])

    async def hours(self, space: Space) -> tuple[time, time]:
        return await self.effective(space, "open_time"), await self.effective(space, "close_time")

    async def list_all(self) -> list[AppSetting]:
        rows = await self.session.scalars(select(AppSetting).order_by(AppSetting.key))
        return list(rows)

    async def update(
        self, key: str, value: Any, user_id: uuid.UUID, request: Request | None = None
    ) -> AppSetting:
        setting = await self.session.get(AppSetting, key)
        if setting is None:
            raise AppError(
                "SETTING_NOT_FOUND", f"No existe el parámetro «{key}».", 404, {"key": key}
            )
        clean = validate_setting_value(key, value)
        if key in ("default_open_time", "default_close_time"):
            await self._check_default_hours(key, clean)
        changes = audit.diff({"value": setting.value}, {"value": clean})
        setting.value = clean
        setting.updated_by = user_id
        await audit.record(
            self.session, user_id, "SETTING_UPDATED", "setting", key, changes, request
        )
        await self.session.commit()
        await self.session.refresh(setting)
        self.invalidate()
        return setting

    async def _check_default_hours(self, key: str, clean: str) -> None:
        data = await self._load()
        open_ = parse_hhmm(clean if key == "default_open_time" else data["default_open_time"])
        close = parse_hhmm(clean if key == "default_close_time" else data["default_close_time"])
        if open_ >= close:
            raise _invalid(key, "La hora de apertura debe ser anterior a la de cierre.")
