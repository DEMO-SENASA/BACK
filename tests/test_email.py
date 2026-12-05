import asyncio
import uuid

import pytest
from sqlalchemy import text

from app.core.config import Settings
from app.email.dispatcher import dispatch_due
from app.email.render import render
from app.email.sender import ConsoleSender, ResendSender, SmtpSender, build_sender

LINK = "http://localhost:5173/seguimiento/RES-2030-00001?t=abc123"
REQUEST_CTX = {
    "code": "RES-2030-00001",
    "service": "Auditorio",
    "space_label": "Espacio",
    "space": "Auditorio principal",
    "when": "viernes 15 de marzo de 2030, 09:00–12:00",
    "status": "Aprobada",
    "reason": "Falta el oficio",
    "note": "Traer DNI",
    "assigned": "Auditorio principal",
    "old_when": "jueves 14 de marzo de 2030, 09:00–12:00",
    "due_when": "viernes 15 de marzo de 2030, 10:00",
    "stage": "vencida",
    "link": LINK,
    "external": True,
}
REQUEST_TEMPLATES = [
    "REQUEST_RECEIVED",
    "STAFF_NEW_REQUEST",
    "REQUEST_OBSERVED",
    "STAFF_FORWARDED",
    "REQUEST_APPROVED",
    "REQUEST_REJECTED",
    "REQUEST_CANCELLED",
    "REQUEST_RESCHEDULED",
    "REQUEST_REMINDER",
    "STAFF_SLA_ALERT",
]


@pytest.mark.parametrize("template", REQUEST_TEMPLATES)
def test_request_templates_render(template):
    subject, html, text_body = render(template, REQUEST_CTX)
    assert "RES-2030-00001" in subject
    for out in (html, text_body):
        assert "RES-2030-00001" in out
        assert "viernes 15 de marzo de 2030, 09:00–12:00" in out
        assert LINK in out
        assert "{{" not in out and "{%" not in out
    assert "#183763" in html and "Servicio Nacional de Sanidad Agraria" in html
    assert "no respondas a este correo" in html and "Ley 29733" in html


@pytest.mark.parametrize(
    ("template", "ctx", "needle"),
    [
        ("GUEST_CODE", {"verification_code": "654321", "minutes": 10}, "654321"),
        ("ACTIVATION", {"full_name": "Ana", "link": LINK, "hours": 24}, LINK),
        ("PASSWORD_RESET", {"full_name": "Ana", "link": LINK, "hours": 1}, LINK),
    ],
)
def test_auth_templates_render(template, ctx, needle):
    subject, html, text_body = render(template, ctx)
    assert subject and needle in html and needle in text_body
    assert "{{" not in html and "{{" not in text_body


def test_autoescape_in_html_only():
    ctx = REQUEST_CTX | {"reason": "<script>alert(1)</script>"}
    _, html, text_body = render("REQUEST_REJECTED", ctx)
    assert "<script>" not in html and "&lt;script&gt;" in html
    assert "<script>alert(1)</script>" in text_body


def test_staff_mail_has_no_privacy_line():
    _, html, _ = render("STAFF_NEW_REQUEST", REQUEST_CTX | {"external": False})
    assert "Ley 29733" not in html


def test_build_sender_by_provider():
    base = {"database_url": "x", "jwt_secret": "y"}
    assert isinstance(build_sender(Settings(**base)), ConsoleSender)  # ENVIRONMENT=test
    assert isinstance(build_sender(Settings(**base, email_provider="smtp")), SmtpSender)
    assert isinstance(build_sender(Settings(**base, email_provider="resend")), ResendSender)
    assert Settings(**base, environment="local").mail_provider == "smtp"


# --- despachador ---


class FakeSender:
    def __init__(self, error: str | None = None):
        self.sent: list[tuple[str, str]] = []
        self.error = error

    async def send(self, to, subject, html, text):
        await asyncio.sleep(0.01)
        if self.error:
            raise RuntimeError(self.error)
        self.sent.append((to, subject))


async def add_mail(db, to="a@b.pe", **cols) -> uuid.UUID:
    async with db() as s:
        rid = await s.scalar(
            text(
                "INSERT INTO email_outbox (to_email, template, subject, body_html, body_text, "
                "payload) VALUES (:to, 'T', 'Asunto', '<p>x</p>', 'x', '{}') RETURNING id"
            ),
            {"to": to},
        )
        for col, expr in cols.items():
            await s.execute(
                text(f"UPDATE email_outbox SET {col} = {expr} WHERE id = :i"), {"i": rid}
            )
        await s.commit()
    return rid


async def row(db, rid):
    async with db() as s:
        res = await s.execute(
            text(
                "SELECT status, attempts, last_error, sent_at IS NOT NULL AS sent, "
                "next_attempt_at = 'infinity' AS inf, "
                "EXTRACT(EPOCH FROM next_attempt_at - now()) AS wait "
                "FROM email_outbox WHERE id = :i"
            ),
            {"i": rid},
        )
        return res.mappings().one()


async def test_dispatch_success_marks_sent_and_never_resends(db):
    rid = await add_mail(db)
    sender = FakeSender()
    assert await dispatch_due(db, sender) == 1
    r = await row(db, rid)
    assert r["status"] == "SENT" and r["sent"] and r["attempts"] == 0
    assert await dispatch_due(db, sender) == 0
    assert sender.sent == [("a@b.pe", "Asunto")]


async def test_dispatch_failure_backoff_and_error_truncated(db):
    rid = await add_mail(db)
    assert await dispatch_due(db, FakeSender("x" * 900)) == 0
    r = await row(db, rid)
    assert r["status"] == "FAILED" and r["attempts"] == 1 and 0 < r["wait"] <= 60
    assert len(r["last_error"]) == 500
    # aún no vence el reintento
    sender = FakeSender()
    assert await dispatch_due(db, sender) == 0 and sender.sent == []


async def test_dispatch_gives_up_after_six_failures(db):
    rid = await add_mail(db)
    for i in range(6):
        async with db() as s:
            await s.execute(text("UPDATE email_outbox SET next_attempt_at = now()"))
            await s.commit()
        await dispatch_due(db, FakeSender("caído"))
        r = await row(db, rid)
        assert r["attempts"] == i + 1
    assert r["status"] == "FAILED" and r["inf"]
    sender = FakeSender()
    assert await dispatch_due(db, sender) == 0 and sender.sent == []


async def test_dispatch_recovers_stuck_sending(db):
    stuck = await add_mail(db, status="'SENDING'")
    fresh = await add_mail(db, status="'SENDING'")
    async with db() as s:  # el trigger de updated_at se salta para simular un SENDING viejo
        await s.execute(text("SET LOCAL session_replication_role = replica"))
        await s.execute(
            text(
                "UPDATE email_outbox SET updated_at = now() - interval '11 minutes' WHERE id = :i"
            ),
            {"i": stuck},
        )
        await s.commit()
    sender = FakeSender()
    assert await dispatch_due(db, sender) == 1
    assert (await row(db, stuck))["status"] == "SENT"
    assert (await row(db, fresh))["status"] == "SENDING"


async def test_dispatch_skips_purged(db):
    await add_mail(db, purged_at="now()")
    sender = FakeSender()
    assert await dispatch_due(db, sender) == 0


async def test_concurrent_dispatch_sends_each_row_once(db):
    for i in range(12):
        await add_mail(db, to=f"u{i}@b.pe")
    sender = FakeSender()
    results = await asyncio.gather(*(dispatch_due(db, sender, batch=5) for _ in range(4)))
    assert sum(results) == len(sender.sent) == len({t for t, _ in sender.sent})
    assert sum(results) <= 12
    await dispatch_due(db, sender)
    await dispatch_due(db, sender)
    assert sorted(t for t, _ in sender.sent) == sorted(f"u{i}@b.pe" for i in range(12))
