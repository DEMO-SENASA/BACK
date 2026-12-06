import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.email.immediate import register_queued
from app.email.models import EmailOutbox
from app.email.render import render

logger = logging.getLogger(__name__)


def mask_email(email: str) -> str:
    """`ana@dominio.pe` -> `a***@dominio.pe` (para logs)."""
    local, _, domain = email.partition("@")
    return f"{local[:1]}***@{domain}"


def enqueue_email(
    session: AsyncSession,
    to: str,
    template: str,
    context: dict,
    payload: dict | None = None,
    request_id: uuid.UUID | None = None,
) -> None:
    """Renderiza la plantilla (HTML + texto) y encola el correo en `email_outbox`.

    El envío lo hace el despachador (`app.email.dispatcher`) tras confirmar la transacción:
    de inmediato al terminar la petición (`app.email.immediate`) o, si falla, en el bucle.
    """
    subject, html, text = render(template, context)
    payload = payload or {}
    row_id = uuid.uuid4()
    register_queued(row_id)
    session.add(
        EmailOutbox(
            id=row_id,
            request_id=request_id,
            to_email=to,
            template=template,
            subject=subject,
            body_text=text,
            body_html=html,
            payload=payload,
        )
    )
    if get_settings().environment == "local":
        # Solo en local: facilita probar enlaces/códigos sin abrir el buzón.
        logger.info(
            "Correo encolado para %s: %s | enlace/código: %s",
            mask_email(to),
            subject,
            payload.get("link") or payload.get("code"),
        )
