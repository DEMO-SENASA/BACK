import uuid

from pydantic import BaseModel, ConfigDict, EmailStr, Field, field_validator


class EmailIn(BaseModel):
    email: EmailStr

    @field_validator("email", mode="after")
    @classmethod
    def _lower(cls, v: str) -> str:
        return v.strip().lower()


class RegisterIn(EmailIn):
    full_name: str = Field(min_length=3, max_length=200)
    org_unit_id: uuid.UUID
    position: str | None = Field(default=None, max_length=200)
    phone: str | None = Field(default=None, max_length=30)
    password: str = Field(max_length=128)


class ActivateIn(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    password: str | None = Field(default=None, max_length=128)


class LoginIn(EmailIn):
    password: str = Field(max_length=128)


class ForgotPasswordIn(EmailIn):
    pass


class ResetPasswordIn(BaseModel):
    token: str = Field(min_length=10, max_length=200)
    password: str = Field(max_length=128)


class MessageOut(BaseModel):
    message: str


class OrgUnitOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    code: str
    name: str


class MeOut(BaseModel):
    id: uuid.UUID
    email: str
    full_name: str
    org_unit: OrgUnitOut | None
    position: str | None
    phone: str | None
    roles: list[str]
