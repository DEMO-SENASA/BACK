from starlette.datastructures import MutableHeaders
from starlette.types import ASGIApp, Message, Receive, Scope, Send

_DOCS_PATHS = ("/docs", "/redoc", "/openapi.json")
# Rutas de /api cuya respuesta sí puede cachearse (no llevan datos personales).
_CACHEABLE = ("/api/vehicles/template", "/api/health")
_HSTS = "max-age=31536000; includeSubDomains"


class SecurityHeadersMiddleware:
    """Añade cabeceras de seguridad a todas las respuestas (es una API JSON)."""

    def __init__(self, app: ASGIApp, hsts: bool = False) -> None:
        self.app = app
        self.hsts = hsts

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path: str = scope["path"]

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                defaults = {
                    "X-Content-Type-Options": "nosniff",
                    "Referrer-Policy": "no-referrer",
                    "X-Frame-Options": "DENY",
                    "Cross-Origin-Opener-Policy": "same-origin",
                }
                # Swagger/ReDoc (solo fuera de producción) cargan recursos externos.
                if not path.startswith(_DOCS_PATHS):
                    defaults["Content-Security-Policy"] = (
                        "default-src 'none'; frame-ancestors 'none'"
                    )
                if path.startswith("/api") and not path.startswith(_CACHEABLE):
                    defaults["Cache-Control"] = "no-store"
                if self.hsts:
                    defaults["Strict-Transport-Security"] = _HSTS
                for name, value in defaults.items():
                    if name not in headers:
                        headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)
