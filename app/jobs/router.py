import hmac
from typing import Annotated

from fastapi import APIRouter, Depends, Header, Request

from app.core.errors import AppError
from app.core.rate_limit import rate_limit
from app.jobs.service import run_all

router = APIRouter(prefix="/internal", tags=["internal"])


@router.post("/run-jobs", dependencies=[Depends(rate_limit("run-jobs", 30, 60))])
async def run_jobs(
    request: Request, x_jobs_token: Annotated[str | None, Header()] = None
) -> dict[str, int]:
    """Ejecuta las tareas una vez; pensado para un cron externo (el servicio puede dormirse)."""
    expected = request.app.state.settings.jobs_token
    if not expected:
        raise AppError("NOT_FOUND", "No encontrado.", 404)
    if not x_jobs_token or not hmac.compare_digest(x_jobs_token.encode(), expected.encode()):
        raise AppError("UNAUTHORIZED", "Token inválido.", 401)
    state = request.app.state
    return await run_all(state.session_factory, state.email_sender)
