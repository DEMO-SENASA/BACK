import uuid
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from app.auth.schemas import OrgUnitOut

Role = Literal["SOLICITANTE", "REVISOR", "APROBADOR", "ADMIN"]


class UserAdminOut(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    org_unit: OrgUnitOut | None
    position: str | None
    phone: str | None
    status: Literal["PENDING_ACTIVATION", "ACTIVE", "DISABLED"]
    roles: list[str]
    last_login_at: datetime | None
    created_at: datetime


class UserPageOut(BaseModel):
    items: list[UserAdminOut]
    total: int
    page: int
    page_size: int


class UserAdminUpdateIn(BaseModel):
    status: Literal["ACTIVE", "DISABLED"] | None = None
    org_unit_id: uuid.UUID | None = None
    position: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=30)


class UserRolesIn(BaseModel):
    roles: list[Role]
