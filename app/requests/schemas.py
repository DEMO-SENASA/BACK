import uuid
from datetime import date, datetime
from typing import Annotated, Literal

from pydantic import BaseModel, EmailStr, Field, model_validator

from app.domain.enums import DocType, RequesterType, RequestStatus, Service

Text200 = Annotated[str, Field(min_length=1, max_length=200)]
Reason = Annotated[str, Field(min_length=3, max_length=500)]


class GuestIn(BaseModel):
    """Huésped declarado en una solicitud de hospedaje."""

    full_name: Annotated[str, Field(min_length=3, max_length=200)]
    doc_type: DocType
    doc_number: Annotated[str, Field(min_length=3, max_length=20)]
    organization: Annotated[str | None, Field(max_length=200)] = None


class ExternalRequesterIn(BaseModel):
    """Datos del solicitante externo (invitado)."""

    full_name: Annotated[str, Field(min_length=3, max_length=200)]
    phone: Annotated[str, Field(min_length=6, max_length=30)]
    doc_type: DocType
    doc_number: Annotated[str, Field(min_length=3, max_length=20)]
    organization_name: Annotated[str, Field(min_length=2, max_length=200)]


class _RequestBase(BaseModel):
    activity_name: Text200
    purpose: Annotated[str, Field(min_length=1, max_length=2000)]
    activity_type: Annotated[str, Field(min_length=1, max_length=50)]
    notes: Annotated[str | None, Field(max_length=2000)] = None
    # Interno: unidad distinta a la propia. Externo: unidad que lo respalda.
    org_unit_id: uuid.UUID | None = None
    # Solo externos (endpoints de invitado).
    requester: ExternalRequesterIn | None = None
    privacy_consent: Literal[True] | None = None


class _HoursBase(_RequestBase):
    # Si el servicio tiene un único espacio activo se puede omitir.
    space_id: uuid.UUID | None = None
    start_at: datetime
    end_at: datetime


class AuditoriumRequestIn(_HoursBase):
    service: Literal[Service.AUDITORIO]
    attendees: Annotated[int, Field(gt=0)]
    responsible_name: Text200
    external_participation: bool


class KitchenDiningRequestIn(_HoursBase):
    service: Literal[Service.COCINA, Service.COMEDOR]
    attendees: Annotated[int, Field(gt=0)]
    responsible_name: Text200


class ParkingRequestIn(_HoursBase):
    service: Literal[Service.ESTACIONAMIENTO]
    spaces_count: Annotated[int, Field(gt=0)]


class LodgingRequestIn(_RequestBase):
    service: Literal[Service.HOSPEDAJE]
    check_in_date: date
    check_out_date: date
    responsible_name: Text200
    guests: Annotated[list[GuestIn], Field(min_length=1, max_length=40)]
    rooms: Annotated[int, Field(gt=0)]

    @model_validator(mode="after")
    def _rooms_vs_guests(self) -> "LodgingRequestIn":
        if self.rooms > len(self.guests):
            raise ValueError("No puede haber más habitaciones que huéspedes.")
        return self


RequestIn = Annotated[
    AuditoriumRequestIn | KitchenDiningRequestIn | ParkingRequestIn | LodgingRequestIn,
    Field(discriminator="service"),
]


class CancelIn(BaseModel):
    reason: Reason


class TrackingCancelIn(CancelIn):
    t: Annotated[str, Field(min_length=10, max_length=200)]


class SpaceRefOut(BaseModel):
    id: uuid.UUID
    code: str
    name: str


class ActivityTypeRefOut(BaseModel):
    code: str
    label: str
    priority: int


class OrgUnitRefOut(BaseModel):
    id: uuid.UUID
    code: str
    name: str


class RequesterOut(BaseModel):
    type: RequesterType
    name: str | None
    email: EmailStr | str | None
    phone: str | None
    doc_type: str | None
    doc_number_masked: str | None


class GuestOut(BaseModel):
    full_name: str | None
    doc_type: str | None
    doc_number_masked: str | None
    organization: str | None


class AssignmentOut(BaseModel):
    space: SpaceRefOut
    units: int
    start_at: datetime
    end_at: datetime


class EventOut(BaseModel):
    action: str
    from_status: str | None
    to_status: str | None
    reason: str | None
    actor_label: str
    created_at: datetime


class RequestSummaryOut(BaseModel):
    id: uuid.UUID
    code: str
    service: Service
    status: RequestStatus
    space: SpaceRefOut | None
    start_at: datetime
    end_at: datetime
    check_in_date: date | None
    check_out_date: date | None
    requested_units: int
    activity_name: str
    submitted_at: datetime
    response_due_at: datetime | None
    created_at: datetime


class RequestDetailOut(RequestSummaryOut):
    purpose: str
    activity_type: ActivityTypeRefOut | None
    attendees: int | None
    external_participation: bool
    notes: str | None
    responsible_name: str | None
    org_unit: OrgUnitRefOut | None
    organization_name: str | None
    requester: RequesterOut
    guests: list[GuestOut]
    assignments: list[AssignmentOut]
    events: list[EventOut]
    decision_reason: str | None
    cancel_reason: str | None
    anonymized: bool
    can_cancel: bool
    can_resubmit: bool


class RequestPageOut(BaseModel):
    items: list[RequestSummaryOut]
    total: int
    page: int
    page_size: int
