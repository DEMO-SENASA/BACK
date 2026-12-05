import uuid
from datetime import datetime
from typing import Any

from pydantic import BaseModel, ConfigDict


class SettingOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    key: str
    value: Any
    description: str
    updated_by: uuid.UUID | None
    updated_at: datetime


class SettingUpdateIn(BaseModel):
    value: Any
