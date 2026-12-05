"""Proveedores de envío de correo (consola, SMTP, Resend)."""

import asyncio
import logging
import smtplib
from email.message import EmailMessage
from typing import Protocol

import httpx

from app.core.config import Settings
from app.email.outbox import mask_email

logger = logging.getLogger(__name__)


class EmailSender(Protocol):
    async def send(self, to: str, subject: str, html: str, text: str) -> None:
        """Envía el correo; lanza una excepción si falla."""
        ...


class ConsoleSender:
    """No envía: solo registra el destinatario enmascarado y el asunto (nunca el cuerpo)."""

    async def send(self, to: str, subject: str, html: str, text: str) -> None:
        logger.info("Correo (consola) para %s: %s", mask_email(to), subject)


class SmtpSender:
    def __init__(self, settings: Settings) -> None:
        self.s = settings

    def _send_sync(self, to: str, subject: str, html: str, text: str) -> None:
        msg = EmailMessage()
        msg["From"] = self.s.email_from
        msg["To"] = to
        msg["Subject"] = subject
        msg.set_content(text)
        msg.add_alternative(html, subtype="html")
        with smtplib.SMTP(self.s.smtp_host, self.s.smtp_port, timeout=20) as smtp:
            if self.s.smtp_starttls:
                smtp.starttls()
            if self.s.smtp_user:
                smtp.login(self.s.smtp_user, self.s.smtp_password or "")
            smtp.send_message(msg)

    async def send(self, to: str, subject: str, html: str, text: str) -> None:
        await asyncio.to_thread(self._send_sync, to, subject, html, text)


class ResendSender:
    URL = "https://api.resend.com/emails"

    def __init__(self, settings: Settings) -> None:
        self.s = settings

    async def send(self, to: str, subject: str, html: str, text: str) -> None:
        async with httpx.AsyncClient(timeout=20) as client:
            resp = await client.post(
                self.URL,
                headers={"Authorization": f"Bearer {self.s.resend_api_key}"},
                json={
                    "from": self.s.email_from,
                    "to": [to],
                    "subject": subject,
                    "html": html,
                    "text": text,
                },
            )
        if resp.status_code >= 300:
            # Sin cabeceras ni cuerpo de la petición: no se filtra la clave.
            raise RuntimeError(f"Resend respondió {resp.status_code}: {resp.text[:200]}")


def build_sender(settings: Settings) -> EmailSender:
    match settings.mail_provider:
        case "smtp":
            return SmtpSender(settings)
        case "resend":
            return ResendSender(settings)
        case _:
            return ConsoleSender()
