import uuid
from datetime import date, datetime, time
from typing import Annotated, Literal

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, PlainSerializer

from app.domain.enums import BookingMode, CapacityMode, Service
from app.domain.timeutils import hhmm

# Hora del día: se recibe "HH:MM" y se devuelve "HH:MM".
HHMM = Annotated[time, PlainSerializer(hhmm, return_type=str, when_used="json")]


class SpaceOut(BaseModel):
    """Espacio del catálogo público; open_time/close_time/min_advance_minutes son los efectivos."""

    id: uuid.UUID
    code: str
    name: str
    service: Service
    booking_mode: BookingMode
    capacity_mode: CapacityMode
    capacity: int | None
    location: str | None
    description: str | None
    photo_url: str | None
    allow_external: bool
    open_time: HHMM
    close_time: HHMM
    min_advance_minutes: int


class ActivityTypeOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    code: str
    service: Service
    label: str
    priority: int


class BusyIntervalOut(BaseModel):
    start_at: datetime
    end_at: datetime
    kind: Literal["RESERVED", "BLOCKED"]


class PoolSegmentOut(BaseModel):
    start_at: datetime
    end_at: datetime
    used: int
    capacity: int


class NightOut(BaseModel):
    date: date
    free_rooms: int
    total_rooms: int
    # Solo para REVISOR/APROBADOR/ADMIN con sesión; null para el público.
    free_room_ids: list[uuid.UUID] | None = None


class AvailabilityOut(BaseModel):
    service: Service
    booking_mode: BookingMode
    capacity_mode: CapacityMode
    space_id: uuid.UUID | None
    # Por horas: intervalos ocupados (en estacionamiento, solo bloqueos).
    intervals: list[BusyIntervalOut] = []
    # Estacionamiento: tramos con uso > 0.
    segments: list[PoolSegmentOut] = []
    # Hospedaje: una entrada por noche.
    nights: list[NightOut] = []


class SpaceAdminOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    service: Service
    booking_mode: BookingMode
    capacity_mode: CapacityMode
    capacity: int | None
    location: str | None
    description: str | None
    photo_url: str | None
    allow_external: bool
    active: bool
    open_time: HHMM | None
    close_time: HHMM | None
    min_advance_minutes: int | None
    response_sla_minutes: int | None
    cancel_min_minutes: int | None
    sort_order: int
    updated_at: datetime


class SpaceUpdateIn(BaseModel):
    """Campos opcionales; en los overrides (horas y minutos) `null` borra el override."""

    name: str | None = Field(default=None, min_length=1, max_length=200)
    description: str | None = Field(default=None, max_length=2000)
    location: str | None = Field(default=None, max_length=200)
    photo_url: str | None = Field(default=None, max_length=500)
    capacity: int | None = Field(default=None, gt=0)
    allow_external: bool | None = None
    active: bool | None = None
    open_time: HHMM | None = None
    close_time: HHMM | None = None
    min_advance_minutes: int | None = Field(default=None, ge=0)
    response_sla_minutes: int | None = Field(default=None, ge=0)
    cancel_min_minutes: int | None = Field(default=None, ge=0)
    sort_order: int | None = None


class BlockIn(BaseModel):
    space_id: uuid.UUID | None = None
    start_at: AwareDatetime
    end_at: AwareDatetime
    reason: str = Field(min_length=3, max_length=500)


class BlockUpdateIn(BaseModel):
    space_id: uuid.UUID | None = None
    start_at: AwareDatetime | None = None
    end_at: AwareDatetime | None = None
    reason: str | None = Field(default=None, min_length=3, max_length=500)


class BlockOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    space_id: uuid.UUID | None
    start_at: datetime
    end_at: datetime
    reason: str
    created_by: uuid.UUID | None
    created_at: datetime


class BlockResultOut(BlockOut):
    """Respuesta de crear/editar: incluye las solicitudes aprobadas que el bloqueo afecta."""

    affected_requests: list[str]
