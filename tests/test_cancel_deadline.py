"""Plazo de cancelación del solicitante y cancelación extraordinaria por correo."""

from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text

from app.jobs.service import send_reminders
from app.requests.emails import queue_mail
from app.requests.models import ReservationRequest
from tests.factories import make_request
from tests.test_auth import make_user, scalar
from tests.test_requests import EXTERNAL, as_guest, as_user, auditorium_body, post
from tests.test_settings import as_admin

MAIL = "cancelaciones@senasa.gob.pe"


def soon(hours: float = 2) -> tuple[datetime, datetime]:
    start = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(hours=hours)
    return start, start + timedelta(hours=1)


async def set_mail(db, value: str) -> None:
    async with db() as s:
        await s.execute(
            text("UPDATE app_settings SET value = to_jsonb(CAST(:v AS text)) WHERE key = :k"),
            {"v": value, "k": "extraordinary_cancel_email"},
        )
        await s.commit()


async def cancel(client, rid):
    return await client.post(f"/api/requests/{rid}/cancel", json={"reason": "cambio de planes"})


@pytest.mark.parametrize("status", ["PENDIENTE", "APROBADA"])
async def test_cancel_in_time_ok(client, db, status):
    uid = await as_user(client, db)
    start, end = soon(5)  # plazo = inicio - 3 h: aún faltan ~2 h
    rid, _ = await make_request(db, uid, "AUD", start, end, status=status)
    d = (await client.get(f"/api/requests/{rid}")).json()
    assert d["can_cancel"] is True and d["cancel_blocked"] is None
    assert datetime.fromisoformat(d["cancel_deadline"]) == start - timedelta(hours=3)
    r = await cancel(client, rid)
    assert r.status_code == 200 and r.json()["status"] == "CANCELADA"
    assert r.json()["cancel_deadline"] is None


@pytest.mark.parametrize("status", ["PENDIENTE", "APROBADA"])
@pytest.mark.parametrize("configured", [True, False])
async def test_cancel_too_late_409(client, db, status, configured):
    uid = await as_user(client, db)
    if configured:
        await set_mail(db, MAIL)
    start, end = soon(2)
    rid, _ = await make_request(db, uid, "AUD", start, end, status=status)
    d = (await client.get(f"/api/requests/{rid}")).json()
    assert d["can_cancel"] is False and d["cancel_blocked"] == "TOO_LATE"
    assert d["extraordinary_cancel_email"] == (MAIL if configured else None)
    r = await cancel(client, rid)
    err = r.json()["error"]
    assert r.status_code == 409 and err["code"] == "CANCEL_TOO_LATE"
    assert "El plazo para cancelar venció el" in err["message"]
    assert (f"escribe a {MAIL}." in err["message"]) == configured
    assert configured or err["message"].endswith("comunícate con el Área de Gestión de SENASA.")
    assert err["details"]["cancel_min_minutes"] == 180
    assert datetime.fromisoformat(err["details"]["cancel_deadline"]) == start - timedelta(hours=3)
    assert err["details"]["extraordinary_cancel_email"] == (MAIL if configured else None)
    assert await scalar(db, "SELECT status FROM reservation_requests WHERE id=:i", i=rid) == status


async def test_space_override(client, db):
    uid = await as_user(client, db)
    async with db() as s:
        await s.execute(text("UPDATE spaces SET cancel_min_minutes = 30 WHERE code='AUD'"))
        await s.commit()
    start, end = soon(2)  # con 30 min de plazo aún se puede
    rid, _ = await make_request(db, uid, "AUD", start, end, status="PENDIENTE")
    d = (await client.get(f"/api/requests/{rid}")).json()
    assert d["can_cancel"] is True
    assert datetime.fromisoformat(d["cancel_deadline"]) == start - timedelta(minutes=30)


async def test_tracking_includes_deadline_fields(client, db):
    as_guest(client)
    a = (await post(client, await auditorium_body(db) | EXTERNAL, "/api/guest/requests")).json()
    token = (
        await scalar(
            db,
            "SELECT payload->>'link' FROM email_outbox WHERE payload->>'code'=:c AND template='REQUEST_RECEIVED'",
            c=a["code"],
        )
    ).split("?t=")[1]
    assert a["can_cancel"] is True and a["cancel_deadline"] is not None
    start, end = soon(1)
    async with db() as s:
        await s.execute(
            text("UPDATE reservation_requests SET start_at=:s, end_at=:e WHERE code=:c"),
            {"s": start, "e": end, "c": a["code"]},
        )
        await s.commit()
    await set_mail(db, MAIL)
    client.cookies.clear()
    d = (await client.get(f"/api/tracking/{a['code']}", params={"t": token})).json()
    assert d["can_cancel"] is False and d["cancel_blocked"] == "TOO_LATE"
    assert d["extraordinary_cancel_email"] == MAIL
    r = await client.post(
        f"/api/tracking/{a['code']}/cancel", json={"t": token, "reason": "ya no se necesita"}
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "CANCEL_TOO_LATE"


async def test_setting_accepts_empty_and_rejects_invalid(client, db):
    await as_admin(client, db)
    url = "/api/admin/settings/extraordinary_cancel_email"
    assert (await client.put(url, json={"value": MAIL})).status_code == 200
    assert (await client.put(url, json={"value": ""})).status_code == 200
    bad = await client.put(url, json={"value": "no-es-correo"})
    assert bad.status_code == 422 and bad.json()["error"]["code"] == "SETTING_INVALID"
    assert (await client.put(url, json={"value": 5})).status_code == 422


@pytest.mark.parametrize("configured", [True, False])
async def test_approval_and_reminder_mails_have_cancel_line(db, configured):
    uid = await make_user(db)
    if configured:
        await set_mail(db, MAIL)
    start, end = soon(24)
    rid, _ = await make_request(db, uid, "AUD", start, end)
    async with db() as s:
        req = await s.get(ReservationRequest, rid)
        await queue_mail(s, "ana@senasa.gob.pe", "REQUEST_APPROVED", req, None)
        await s.commit()
        assert await send_reminders(s, datetime.now(UTC)) == 1
    contact = f"escribe a {MAIL}." if configured else "comunícate con el Área de Gestión de SENASA."
    async with db() as s:
        res = await s.execute(
            text(
                "SELECT template, body_text, body_html FROM email_outbox "
                "WHERE template IN ('REQUEST_APPROVED','REQUEST_REMINDER')"
            )
        )
        found = res.all()
    assert {r[0] for r in found} == {"REQUEST_APPROVED", "REQUEST_REMINDER"}
    for _, body_text, body_html in found:
        for body in (body_text, body_html):
            assert "Puedes cancelar hasta el" in body and "cancelación es extraordinaria" in body
            assert contact in body
