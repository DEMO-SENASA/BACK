import uuid

from pydantic import BaseModel, ConfigDict, Field


class OrgUnitAdminOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str
    active: bool


class OrgUnitCreateIn(BaseModel):
    code: str = Field(min_length=2, max_length=30)
    name: str = Field(min_length=3, max_length=200)


class OrgUnitUpdateIn(BaseModel):
    code: str | None = Field(default=None, min_length=2, max_length=30)
    name: str | None = Field(default=None, min_length=3, max_length=200)
    active: bool | None = None
