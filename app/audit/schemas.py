import uuid
from datetime import datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

AuditAction = Literal[
    "SETTING_UPDATED",
    "SPACE_UPDATED",
    "BLOCK_CREATED",
    "BLOCK_UPDATED",
    "BLOCK_DELETED",
    "ORG_UNIT_CREATED",
    "ORG_UNIT_UPDATED",
    "USER_CREATED",
    "USER_UPDATED",
    "USER_ROLES_CHANGED",
    "USER_DEACTIVATED",
    "USER_ACTIVATED",
]


class AuditOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: uuid.UUID
    created_at: datetime
    actor_label: str
    action: AuditAction
    entity: str
    entity_id: str | None
    changes: dict[str, Any]


class AuditPageOut(BaseModel):
    items: list[AuditOut]
    total: int
    page: int
    size: int
