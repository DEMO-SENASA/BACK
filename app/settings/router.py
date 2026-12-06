from typing import Annotated

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import require_roles
from app.auth.models import User
from app.core.db import get_session
from app.settings.schemas import SettingOut, SettingUpdateIn
from app.settings.service import SettingsService

router = APIRouter(
    prefix="/admin/settings",
    tags=["admin-settings"],
    dependencies=[Depends(require_roles("ADMIN"))],
)

Session = Annotated[AsyncSession, Depends(get_session)]
Admin = Annotated[User, Depends(require_roles("ADMIN"))]


@router.get("", status_code=200, response_model=list[SettingOut])
async def list_settings(session: Session) -> list[SettingOut]:
    return [SettingOut.model_validate(s) for s in await SettingsService(session).list_all()]


@router.put("/{key}", status_code=200, response_model=SettingOut)
async def update_setting(
    key: str, data: SettingUpdateIn, session: Session, admin: Admin, request: Request
) -> SettingOut:
    setting = await SettingsService(session).update(key, data.value, admin.id, request)
    return SettingOut.model_validate(setting)
