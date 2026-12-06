from collections.abc import Awaitable, Callable
from urllib.parse import urlsplit

from fastapi import Request, Response
from fastapi.responses import JSONResponse
from starlette.middleware.base import BaseHTTPMiddleware
from starlette.types import ASGIApp

_UNSAFE_METHODS = {"POST", "PUT", "PATCH", "DELETE"}
# Endpoints servidor-a-servidor (sin navegador); se autentican con token propio.
_EXEMPT = {("POST", "/api/internal/run-jobs")}


def _forbidden(code: str, message: str) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={"error": {"code": code, "message": message, "details": None}},
    )


class CsrfOriginMiddleware(BaseHTTPMiddleware):
    """Exige `Origin` (o `Referer`) permitido en métodos de escritura bajo `/api`."""

    def __init__(self, app: ASGIApp, allowed_origins: list[str]) -> None:
        super().__init__(app)
        self.allowed_origins = set(allowed_origins)

    async def dispatch(
        self, request: Request, call_next: Callable[[Request], Awaitable[Response]]
    ) -> Response:
        path = request.url.path
        if (
            request.method not in _UNSAFE_METHODS
            or not path.startswith("/api")
            or (request.method, path.rstrip("/")) in _EXEMPT
        ):
            return await call_next(request)
        origin = request.headers.get("origin")
        if not origin:
            referer = request.headers.get("referer")
            if not referer:
                return _forbidden("CSRF_ORIGIN_REQUIRED", "Falta el encabezado Origin o Referer.")
            parts = urlsplit(referer)
            origin = f"{parts.scheme}://{parts.netloc}"
        if origin not in self.allowed_origins:
            return _forbidden("CSRF_ORIGIN", "Origen no permitido.")
        return await call_next(request)
