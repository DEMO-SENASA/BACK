from datetime import datetime

from pydantic import BaseModel, Field

from app.auth.schemas import EmailIn


class EmailCodeIn(EmailIn):
    pass


class VerifyIn(EmailIn):
    code: str = Field(pattern=r"^\d{6}$")


class GuestSessionOut(BaseModel):
    email: str
    expires_at: datetime
