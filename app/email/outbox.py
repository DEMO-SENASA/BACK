import logging
import uuid

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.config import get_settings
from app.email.models import EmailOutbox

logger = logging.getLogger(__name__)


def enqueue_email(
    session: AsyncSession,
    to: str,
    template: str,
    subject: str,
    body_text: str,
    body_html: str | None = None,
    payload: dict | None = None,
    request_id: uuid.UUID | None = None,
) -> None:
    """Encola un correo en `email_outbox` (el envío real llega en la Fase 4)."""
    payload = payload or {}
    session.add(
        EmailOutbox(
            request_id=request_id,
            to_email=to,
            template=template,
            subject=subject,
            body_text=body_text,
            body_html=body_html,
            payload=payload,
        )
    )
    if get_settings().environment == "local":
        logger.info(
            "Correo encolado: %s | enlace/código: %s",
            subject,
            payload.get("link") or payload.get("code"),
        )
