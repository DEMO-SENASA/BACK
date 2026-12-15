from typing import Annotated

from fastapi import APIRouter, Depends, File, Request, Response, UploadFile
from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from app.auth.deps import get_optional_user
from app.auth.models import User
from app.core.db import get_session
from app.core.errors import AppError
from app.core.rate_limit import rate_limit
from app.guest.deps import get_guest_session
from app.vehicles import service

router = APIRouter(prefix="/vehicles", tags=["vehicles"])


class VehicleRow(BaseModel):
    plate: str
    description: str | None = None


class RowError(BaseModel):
    row: int
    message: str


class VehicleImportOut(BaseModel):
    vehicles: list[VehicleRow]
    errors: list[RowError]


async def require_internal_or_guest(
    request: Request,
    session: Annotated[AsyncSession, Depends(get_session)],
    user: Annotated[User | None, Depends(get_optional_user)],
) -> None:
    """Acepta sesión interna o de invitado verificado."""
    if user is not None:
        return
    try:
        await get_guest_session(request, session, request.cookies.get("guest_session"))
    except AppError:
        raise AppError(
            "UNAUTHENTICATED", "Debes iniciar sesión o verificar tu correo.", 401
        ) from None


@router.get("/template")
def template() -> Response:
    return Response(
        service.build_template(),
        media_type=service.XLSX_MEDIA_TYPE,
        headers={"Content-Disposition": 'attachment; filename="plantilla-vehiculos.xlsx"'},
    )


@router.post(
    "/import",
    response_model=VehicleImportOut,
    dependencies=[
        Depends(require_internal_or_guest),
        Depends(rate_limit("vehicles-import", 10, 60)),
    ],
)
async def import_vehicles(request: Request, file: Annotated[UploadFile, File()]) -> dict:
    # Corte temprano por Content-Length (la lectura también está acotada).
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > service.MAX_BYTES + 16 * 1024:
        raise AppError("FILE_TOO_LARGE", "El archivo supera el máximo de 256 KB.", 413)
    data = await file.read(service.MAX_BYTES + 1)
    return service.parse_vehicles(file.filename or "", data)
