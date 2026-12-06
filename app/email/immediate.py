"""Envío inmediato: los correos encolados durante una petición se intentan al terminar esta."""

import asyncio
import logging
import uuid
from contextvars import ContextVar

from starlette.types import ASGIApp, Receive, Scope, Send

logger = logging.getLogger(__name__)

_queued: ContextVar[list[uuid.UUID] | None] = ContextVar("queued_email_ids", default=None)
_tasks: set[asyncio.Task] = set()  # referencias fuertes hasta que terminen


def register_queued(email_id: uuid.UUID) -> None:
    """Anota un correo encolado en la petición en curso (sin efecto fuera de una petición)."""
    ids = _queued.get()
    if ids is not None:
        ids.append(email_id)


async def _dispatch(app, ids: list[uuid.UUID]) -> None:
    from app.email.dispatcher import dispatch_ids  # import tardío: evita un ciclo con outbox

    try:
        await dispatch_ids(app.state.session_factory, app.state.email_sender, ids)
    except Exception as exc:
        # Solo el tipo: el mensaje puede traer datos personales. El bucle reintenta.
        logger.warning("Falló el envío inmediato de correos (%s)", type(exc).__name__)


async def wait_pending() -> None:
    """Espera los envíos en curso (cierre ordenado de la app)."""
    if _tasks:
        await asyncio.gather(*_tasks, return_exceptions=True)


class ImmediateEmailMiddleware:
    """Tras responder (y confirmar la transacción) lanza el envío de los correos encolados."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        app = scope.get("app")
        if scope["type"] != "http" or not app.state.settings.dispatch_immediate:
            await self.app(scope, receive, send)
            return
        ids: list[uuid.UUID] = []
        token = _queued.set(ids)
        try:
            await self.app(scope, receive, send)
        finally:
            _queued.reset(token)
            if ids:
                task = asyncio.create_task(_dispatch(app, ids))
                _tasks.add(task)
                task.add_done_callback(_tasks.discard)
