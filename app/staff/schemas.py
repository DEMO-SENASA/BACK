import uuid
from datetime import date, datetime
from typing import Annotated

from pydantic import BaseModel, Field

from app.domain.enums import RequesterType, RequestStatus, Service
from app.requests.schemas import (
    EventOut,
    GuestOut,
    RequestDetailOut,
    RequesterOut,
    RequestItemOut,
    RequestSummaryOut,
    SpaceRefOut,
)

# El motivo se valida en el servicio (422 REASON_REQUIRED) para dar un código estable.
OptionalReason = Annotated[str | None, Field(max_length=500)]


class StaffRequestItemOut(RequestSummaryOut):
    requester_type: RequesterType
    requester_name: str | None
    organization: str | None
    priority: int | None
    is_overdue: bool
    minutes_to_due: int | None


class StaffRequestPageOut(BaseModel):
    items: list[StaffRequestItemOut]
    total: int
    page: int
    page_size: int


class CountersOut(BaseModel):
    by_status: dict[str, int]
    overdue: int
    mine_to_act: int


class StaffRequesterOut(RequesterOut):
    doc_number: str | None


class StaffGuestOut(GuestOut):
    doc_number: str | None


class StaffEventOut(EventOut):
    actor_name: str | None
    meta: dict


class ConflictRequestOut(BaseModel):
    id: uuid.UUID
    code: str
    status: RequestStatus
    priority: int | None
    activity_type_label: str | None
    start_at: datetime
    end_at: datetime
    requested_units: int


class ConflictAssignmentOut(BaseModel):
    request_id: uuid.UUID
    request_code: str
    space_code: str
    units: int
    start_at: datetime
    end_at: datetime


class ConflictBlockOut(BaseModel):
    id: uuid.UUID
    space_code: str | None
    reason: str
    start_at: datetime
    end_at: datetime


class ConflictsOut(BaseModel):
    requests: list[ConflictRequestOut]
    assignments: list[ConflictAssignmentOut]
    blocks: list[ConflictBlockOut]
    free_room_ids: list[uuid.UUID] | None = None  # HOSPEDAJE
    free_units: int | None = None  # ESTACIONAMIENTO


class StaffRequestDetailOut(RequestDetailOut):
    requester: StaffRequesterOut
    guests: list[StaffGuestOut]
    events: list[StaffEventOut]
    allowed_actions: list[str]
    conflicts: ConflictsOut


class ReasonIn(BaseModel):
    reason: OptionalReason = None


class NoteIn(BaseModel):
    note: Annotated[str | None, Field(max_length=500)] = None


class ApproveIn(NoteIn):
    room_ids: list[uuid.UUID] | None = None


class RescheduleIn(BaseModel):
    start_at: datetime | None = None
    end_at: datetime | None = None
    check_in_date: date | None = None
    check_out_date: date | None = None
    room_ids: list[uuid.UUID] | None = None
    reason: OptionalReason = None


class CalendarAssignmentOut(BaseModel):
    request_id: uuid.UUID
    code: str
    service: Service
    space: SpaceRefOut
    units: int
    start_at: datetime
    end_at: datetime
    requester_name: str | None
    activity_name: str
    status: RequestStatus


class CalendarBlockOut(BaseModel):
    id: uuid.UUID
    space: SpaceRefOut | None
    reason: str
    start_at: datetime
    end_at: datetime


class CalendarPendingOut(BaseModel):
    request_id: uuid.UUID
    code: str
    service: Service
    space: SpaceRefOut | None
    units: int
    items: list[RequestItemOut]
    start_at: datetime
    end_at: datetime
    requester_name: str | None
    activity_name: str
    status: RequestStatus


class CalendarOut(BaseModel):
    assignments: list[CalendarAssignmentOut]
    blocks: list[CalendarBlockOut]
    pending: list[CalendarPendingOut]
