from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from app.auth.models import User
from app.core.security import issue_session_token
from app.domain.enums import ActorType
from app.domain.timeutils import LIMA, compute_response_due
from app.requests.schemas import AuditoriumRequestIn
from app.requests.service import RequestService
from app.requests.workflow import Actor
from tests.factories import booked, make_block, make_request, space_id
from tests.test_auth import login, make_user, scalar

EMAIL = "externo@gmail.com"
SECRET = "secreto-solo-para-pruebas-0123456789abcdef"


def at(h: int, m: int = 0, day: int = 15, month: int = 3, year: int = 2030) -> str:
    return datetime(year, month, day, h, m, tzinfo=LIMA).isoformat()


def hours_body(service="AUDITORIO", **over) -> dict:
    body = {
        "service": service,
        "activity_name": "Capacitación",
        "purpose": "Taller interno",
        "activity_type": f"{service}_X",
        "start_at": at(9),
        "end_at": at(12),
        "attendees": 30,
        "responsible_name": "Luis Soto",
    }
    if service == "AUDITORIO":
        body["external_participation"] = False
    return body | over


async def a_type(db, service: str) -> str:
    return await scalar(
        db,
        "SELECT code FROM activity_types WHERE service = :s AND active ORDER BY priority LIMIT 1",
        s=service,
    )


async def auditorium_body(db, **over) -> dict:
    return hours_body("AUDITORIO", activity_type=await a_type(db, "AUDITORIO"), **over)


async def lodging_body(db, **over) -> dict:
    body = {
        "service": "HOSPEDAJE",
        "activity_name": "Comisión",
        "purpose": "Visita técnica",
        "activity_type": await a_type(db, "HOSPEDAJE"),
        "check_in_date": "2030-03-14",
        "check_out_date": "2030-03-16",
        "responsible_name": "Luis Soto",
        "guests": [
            {"full_name": "Pedro Ruiz", "doc_type": "DNI", "doc_number": "12345678"},
            {"full_name": "Ana Díaz", "doc_type": "DNI", "doc_number": "87654321"},
        ],
        "rooms": 2,
    }
    return body | over


async def parking_body(db, **over) -> dict:
    body = {
        "service": "ESTACIONAMIENTO",
        "activity_name": "Visita",
        "purpose": "Vehículos de visita",
        "activity_type": await a_type(db, "ESTACIONAMIENTO"),
        "start_at": at(9),
        "end_at": at(12),
        "spaces_count": 3,
    }
    return body | over


EXTERNAL = {
    "requester": {
        "full_name": "Carlos Externo",
        "phone": "987654321",
        "doc_type": "DNI",
        "doc_number": "45678912",
        "organization_name": "Colegio X",
    },
    "privacy_consent": True,
}


async def as_user(client, db, **kw) -> object:
    uid = await make_user(db, **kw)
    assert (await login(client, kw.get("email", "ana@senasa.gob.pe"))).status_code == 200
    return uid


def as_guest(client, email=EMAIL) -> None:
    client.cookies.set(
        "guest_session",
        issue_session_token(email, "guest", SECRET, timedelta(minutes=30), timedelta(minutes=120))[
            0
        ],
    )


async def post(client, body, url="/api/requests"):
    return await client.post(url, json=body)


async def set_status(db, rid, status: str, **cols) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in ("status", *cols))
    async with db() as s:
        await s.execute(
            text(f"UPDATE reservation_requests SET {sets} WHERE id = :id"),
            {"status": status, "id": rid, **cols},
        )
        await s.commit()


# --- creación interna ---


async def test_create_auditorium_ok(client, db):
    await as_user(client, db)
    r = await post(client, await auditorium_body(db))
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["status"] == "PENDIENTE" and d["code"].startswith("RES-")
    assert d["space"]["code"] == "AUD" and d["requester"]["email"] == "ana@senasa.gob.pe"
    assert d["events"][0]["action"] == "CREATED" and d["events"][0]["actor_label"] == "Solicitante"
    assert d["can_cancel"] and not d["can_resubmit"]


async def test_create_kitchen_and_dining(client, db):
    await as_user(client, db)
    for svc in ("COCINA", "COMEDOR"):
        r = await post(
            client,
            hours_body(
                svc,
                activity_type=await a_type(db, svc),
                space_ids=[str(await space_id(db, "COC" if svc == "COCINA" else "COM"))],
            ),
        )
        assert r.status_code == 201, r.text
        assert r.json()["service"] == svc


async def test_create_parking_and_lodging(client, db):
    await as_user(client, db)
    r = await post(client, await parking_body(db))
    assert r.status_code == 201, r.text
    assert r.json()["requested_units"] == 3 and r.json()["space"]["code"] == "EST"
    r = await post(client, await lodging_body(db))
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["space"] is None and d["requested_units"] == 2
    assert d["check_in_date"] == "2030-03-14" and len(d["guests"]) == 2
    assert d["guests"][0]["doc_number_masked"] == "*****678"
    assert "12345678" not in r.text


async def test_response_due_matches_sla(client, db):
    await as_user(client, db)
    d = (await post(client, await auditorium_body(db))).json()
    submitted = datetime.fromisoformat(d["submitted_at"])
    expected = compute_response_due(
        submitted,
        180,
        datetime.strptime("08:00", "%H:%M").time(),
        datetime.strptime("21:00", "%H:%M").time(),
        True,
    )
    assert datetime.fromisoformat(d["response_due_at"]) == expected


async def test_response_due_across_days_with_injected_now(client, db):
    uid = await make_user(db)
    now = datetime(2030, 3, 1, 20, 30, tzinfo=LIMA)
    async with db() as s:
        user = await s.get(User, uid)
        body = AuditoriumRequestIn(**await auditorium_body(db))
        req = await RequestService(s).create(Actor.of_user(user), body, now=now)
    assert req.response_due_at == datetime(2030, 3, 2, 10, 30, tzinfo=LIMA)


async def test_requires_login(client, db):
    assert (await post(client, await auditorium_body(db))).status_code == 401


async def test_validation_errors(client, db):
    await as_user(client, db)
    base = await auditorium_body(db)
    cases = [
        (dict(start_at=at(7), end_at=at(10)), "SLOT_INVALID"),
        (dict(start_at=at(9, 15), end_at=at(12)), "SLOT_INVALID"),
        (dict(start_at=at(20), end_at=at(22)), "SLOT_INVALID"),
        (dict(start_at=at(20), end_at=at(9, day=16)), "SLOT_INVALID"),
        (
            dict(
                start_at=datetime(2026, 12, 6, 9, tzinfo=LIMA).isoformat(),
                end_at=datetime(2026, 12, 6, 10, tzinfo=LIMA).isoformat(),
            ),
            "ADVANCE_TOO_SHORT",
        ),
        (dict(activity_type=await a_type(db, "COCINA")), "ACTIVITY_TYPE_INVALID"),
        (dict(space_id="00000000-0000-0000-0000-000000000000"), "SPACE_INVALID"),
        (dict(space_id=str(await space_id(db, "COC"))), "SPACE_INVALID"),
    ]
    for over, code in cases:
        r = await post(client, base | over)
        assert r.json()["error"]["code"] == code, (over, r.text)
        assert r.status_code == 422


async def test_capacity_exceeded(client, db):
    await as_user(client, db)
    async with db() as s:
        await s.execute(text("UPDATE spaces SET capacity = 50 WHERE code = 'AUD'"))
        await s.commit()
    r = await post(client, await auditorium_body(db, attendees=51))
    assert r.status_code == 422 and r.json()["error"]["code"] == "CAPACITY_EXCEEDED"
    assert (await post(client, await auditorium_body(db, attendees=50))).status_code == 201


async def test_slot_unavailable_by_assignment_and_block(client, db):
    uid = await as_user(client, db)
    s9, e12 = datetime(2030, 3, 15, 9, tzinfo=LIMA), datetime(2030, 3, 15, 12, tzinfo=LIMA)
    await booked(db, uid, "AUD", s9, e12)
    r = await post(client, await auditorium_body(db, start_at=at(11), end_at=at(13)))
    assert r.status_code == 409 and r.json()["error"]["code"] == "SLOT_UNAVAILABLE"
    # Adyacente: libre.
    assert (
        await post(client, await auditorium_body(db, start_at=at(12), end_at=at(13)))
    ).status_code == 201
    await make_block(
        db, "AUD", datetime(2030, 3, 20, 8, tzinfo=LIMA), datetime(2030, 3, 20, 21, tzinfo=LIMA)
    )
    r = await post(client, await auditorium_body(db, start_at=at(9, day=20), end_at=at(10, day=20)))
    assert r.status_code == 409 and r.json()["error"]["details"]["reason"] == "BLOCKED"


async def test_pending_requests_do_not_block(client, db):
    uid = await as_user(client, db)
    await make_request(
        db,
        uid,
        "AUD",
        datetime(2030, 3, 15, 9, tzinfo=LIMA),
        datetime(2030, 3, 15, 12, tzinfo=LIMA),
        status="PENDIENTE",
    )
    assert (await post(client, await auditorium_body(db))).status_code == 201


async def test_parking_not_enough_spaces(client, db):
    uid = await as_user(client, db)
    await booked(
        db,
        uid,
        "EST",
        datetime(2030, 3, 15, 9, tzinfo=LIMA),
        datetime(2030, 3, 15, 12, tzinfo=LIMA),
        service="ESTACIONAMIENTO",
        units=19,
    )
    r = await post(client, await parking_body(db, spaces_count=2))
    assert r.status_code == 409 and r.json()["error"]["details"]["free_units"] == 1
    assert (await post(client, await parking_body(db, spaces_count=1))).status_code == 201
    r = await post(client, await parking_body(db, spaces_count=21))
    assert r.json()["error"]["code"] == "CAPACITY_EXCEEDED"


async def test_lodging_not_enough_rooms(client, db):
    uid = await as_user(client, db)
    s, e = datetime(2030, 3, 14, 14, tzinfo=LIMA), datetime(2030, 3, 16, 12, tzinfo=LIMA)
    rooms = await scalar(
        db, "SELECT array_agg(code ORDER BY code) FROM spaces WHERE service='HOSPEDAJE'"
    )
    assert len(rooms) == 16
    for code in rooms[:15]:
        await booked(db, uid, code, s, e, service="HOSPEDAJE")
    r = await post(client, await lodging_body(db))
    assert r.status_code == 409 and r.json()["error"]["code"] == "SLOT_UNAVAILABLE"
    one = await lodging_body(db, rooms=1)
    assert (await post(client, one)).status_code == 201


async def test_lodging_rooms_more_than_guests_and_bad_range(client, db):
    await as_user(client, db)
    assert (await post(client, await lodging_body(db, rooms=3))).status_code == 422
    r = await post(client, await lodging_body(db, check_out_date="2030-03-14"))
    assert r.json()["error"]["code"] == "SLOT_INVALID"


async def test_emails_queued_only_to_active_reviewers(client, db):
    await make_user(db, "rev@senasa.gob.pe", roles=("REVISOR",))
    await make_user(db, "off@senasa.gob.pe", status="DISABLED", roles=("REVISOR",))
    await as_user(client, db)
    assert (await post(client, await auditorium_body(db))).status_code == 201
    rows = await _outbox(db)
    assert ("REQUEST_RECEIVED", "ana@senasa.gob.pe") in rows
    assert ("STAFF_NEW_REQUEST", "rev@senasa.gob.pe") in rows
    assert not [r for r in rows if r[1] == "off@senasa.gob.pe"]


async def _outbox(db):
    async with db() as s:
        res = await s.execute(text("SELECT template, to_email::text FROM email_outbox"))
        return [tuple(r) for r in res]


async def test_received_mail_has_when_in_lima(client, db):
    await as_user(client, db)
    await post(client, await auditorium_body(db))
    body = await scalar(
        db, "SELECT body_text FROM email_outbox WHERE template = 'REQUEST_RECEIVED'"
    )
    assert "viernes 15 de marzo de 2030, 09:00–12:00" in body and "Auditorio" in body


# --- externos / invitado ---


async def test_external_auditorium_ok_and_tracking(client, db):
    as_guest(client)
    r = await post(client, await auditorium_body(db) | EXTERNAL, "/api/guest/requests")
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["requester"]["type"] == "EXTERNO" and d["requester"]["doc_number_masked"] == "*****912"
    link = await scalar(
        db, "SELECT payload->>'link' FROM email_outbox WHERE template='REQUEST_RECEIVED'"
    )
    assert link.startswith(f"http://localhost:5173/seguimiento/{d['code']}?t=")
    token = link.split("?t=")[1]
    assert link in await scalar(
        db, "SELECT body_text FROM email_outbox WHERE template='REQUEST_RECEIVED'"
    )

    client.cookies.clear()
    t = await client.get(f"/api/tracking/{d['code']}", params={"t": token})
    assert t.status_code == 200, t.text
    tj = t.json()
    assert tj["requester"]["phone"] is None and tj["requester"]["doc_number_masked"] is None
    assert "45678912" not in t.text
    bad = await client.get(f"/api/tracking/{d['code']}", params={"t": "x" * 30})
    assert bad.status_code == 404 and bad.json()["error"]["code"] == "REQUEST_NOT_FOUND"

    # Token de otra solicitud no sirve.
    as_guest(client)
    other = (
        await post(
            client,
            await auditorium_body(db, start_at=at(14), end_at=at(15)) | EXTERNAL,
            "/api/guest/requests",
        )
    ).json()
    client.cookies.clear()
    assert (
        await client.get(f"/api/tracking/{other['code']}", params={"t": token})
    ).status_code == 404


async def test_tracking_token_expired(client, db):
    as_guest(client)
    d = (await post(client, await auditorium_body(db) | EXTERNAL, "/api/guest/requests")).json()
    token = (
        await scalar(
            db, "SELECT payload->>'link' FROM email_outbox WHERE template='REQUEST_RECEIVED'"
        )
    ).split("?t=")[1]
    async with db() as s:
        await s.execute(
            text(
                "UPDATE auth_tokens SET expires_at = now() - interval '1 hour' WHERE purpose='GUEST_TRACKING'"
            )
        )
        await s.commit()
    client.cookies.clear()
    assert (await client.get(f"/api/tracking/{d['code']}", params={"t": token})).status_code == 404


async def test_external_not_allowed_and_consent(client, db):
    as_guest(client)
    body = (
        hours_body(
            "COCINA",
            activity_type=await a_type(db, "COCINA"),
            space_ids=[str(await space_id(db, "COC"))],
        )
        | EXTERNAL
    )
    r = await post(client, body, "/api/guest/requests")
    assert r.status_code == 403 and r.json()["error"]["code"] == "EXTERNAL_NOT_ALLOWED"
    no_consent = await auditorium_body(db) | {"requester": EXTERNAL["requester"]}
    assert (await post(client, no_consent, "/api/guest/requests")).status_code == 422
    false_consent = no_consent | {"privacy_consent": False}
    assert (await post(client, false_consent, "/api/guest/requests")).status_code == 422
    no_requester = await auditorium_body(db) | {"privacy_consent": True}
    r = await post(client, no_requester, "/api/guest/requests")
    assert r.json()["error"]["code"] == "REQUESTER_REQUIRED"
    assert (
        await post(client, await auditorium_body(db) | EXTERNAL, "/api/guest/requests")
    ).status_code == 201


async def test_guest_requires_session(client, db):
    r = await post(client, await auditorium_body(db) | EXTERNAL, "/api/guest/requests")
    assert r.status_code == 401


async def test_guest_list_and_get_only_own(client, db):
    as_guest(client)
    mine = (await post(client, await auditorium_body(db) | EXTERNAL, "/api/guest/requests")).json()
    as_guest(client, "otro@gmail.com")
    assert (await client.get("/api/guest/requests")).json()["total"] == 0
    assert (await client.get(f"/api/guest/requests/{mine['code']}")).status_code == 404
    as_guest(client)
    assert (await client.get("/api/guest/requests")).json()["total"] == 1
    assert (await client.get(f"/api/guest/requests/{mine['code']}")).status_code == 200


async def test_guest_list_most_recent_first(client, db):
    as_guest(client)
    first = (await post(client, await auditorium_body(db) | EXTERNAL, "/api/guest/requests")).json()
    body = await auditorium_body(db, start_at=at(14), end_at=at(15)) | EXTERNAL
    second = (await post(client, body, "/api/guest/requests")).json()
    items = (await client.get("/api/guest/requests")).json()["items"]
    assert [i["id"] for i in items] == [second["id"], first["id"]]


async def test_external_lodging_ok(client, db):
    as_guest(client)
    r = await post(client, await lodging_body(db) | EXTERNAL, "/api/guest/requests")
    assert r.status_code == 201, r.text


# --- consulta interna ---


async def test_mine_only_own_and_foreign_404(client, db):
    other = await make_user(db, "otro@senasa.gob.pe")
    rid, _ = await make_request(
        db,
        other,
        "AUD",
        datetime(2030, 4, 1, 9, tzinfo=LIMA),
        datetime(2030, 4, 1, 10, tzinfo=LIMA),
        status="PENDIENTE",
    )
    await as_user(client, db)
    first = (await post(client, await auditorium_body(db))).json()
    second = (await post(client, await auditorium_body(db, start_at=at(14), end_at=at(15)))).json()
    page = (await client.get("/api/requests/mine")).json()
    assert page["total"] == 2 and [i["id"] for i in page["items"]] == [second["id"], first["id"]]
    assert (await client.get("/api/requests/mine", params={"status": "APROBADA"})).json()[
        "total"
    ] == 0
    r = await client.get(f"/api/requests/{rid}")
    assert r.status_code == 404 and r.json()["error"]["code"] == "REQUEST_NOT_FOUND"
    assert (await client.get("/api/requests/no-es-uuid")).status_code == 404
    assert (
        await client.post(f"/api/requests/{rid}/cancel", json={"reason": "no mío"})
    ).status_code == 404


# --- reenvío ---


async def test_resubmit_only_from_observed(client, db):
    uid = await as_user(client, db)
    d = (await post(client, await auditorium_body(db))).json()
    new = await auditorium_body(db, activity_name="Corregida", start_at=at(14), end_at=at(15))
    r = await client.put(f"/api/requests/{d['id']}", json=new)
    assert r.status_code == 409 and r.json()["error"]["code"] == "INVALID_TRANSITION"

    await set_status(db, d["id"], "OBSERVADA", response_due_at=datetime(2020, 1, 1, tzinfo=UTC))
    async with db() as s:
        await s.execute(text("DELETE FROM email_outbox"))
        await s.commit()
    await make_user(db, "rev@senasa.gob.pe", roles=("REVISOR",))
    r = await client.put(f"/api/requests/{d['id']}", json=new)
    assert r.status_code == 200, r.text
    j = r.json()
    assert j["status"] == "PENDIENTE" and j["activity_name"] == "Corregida"
    assert datetime.fromisoformat(j["response_due_at"]) > datetime.now(UTC)
    assert j["events"][-1]["action"] == "RESUBMITTED"
    assert ("STAFF_NEW_REQUEST", "rev@senasa.gob.pe") in await _outbox(db)
    assert uid
    # Cambiar de servicio no se permite.
    await set_status(db, d["id"], "OBSERVADA")
    bad = await client.put(f"/api/requests/{d['id']}", json=await parking_body(db))
    assert bad.json()["error"]["code"] == "SERVICE_MISMATCH"


async def test_resubmit_lodging_replaces_guests(client, db):
    await as_user(client, db)
    d = (await post(client, await lodging_body(db))).json()
    await set_status(db, d["id"], "OBSERVADA")
    new = await lodging_body(
        db, rooms=1, guests=[{"full_name": "Solo Uno", "doc_type": "DNI", "doc_number": "11112222"}]
    )
    r = await client.put(f"/api/requests/{d['id']}", json=new)
    assert r.status_code == 200, r.text
    assert [g["full_name"] for g in r.json()["guests"]] == ["Solo Uno"]
    assert r.json()["can_cancel"]


async def test_guest_resubmit(client, db):
    as_guest(client)
    d = (await post(client, await auditorium_body(db) | EXTERNAL, "/api/guest/requests")).json()
    await set_status(db, d["id"], "OBSERVADA")
    new = await auditorium_body(db, activity_name="Nueva")
    r = await client.put(
        f"/api/guest/requests/{d['code']}", json=new
    )  # sin requester: conserva datos
    assert r.status_code == 200, r.text
    assert r.json()["requester"]["name"] == "Carlos Externo"


# --- cancelación ---


async def test_cancel_pending_ok_and_twice_conflicts(client, db):
    await as_user(client, db)
    d = (await post(client, await auditorium_body(db))).json()
    r = await client.post(f"/api/requests/{d['id']}/cancel", json={"reason": "ya no se necesita"})
    assert r.status_code == 200 and r.json()["status"] == "CANCELADA"
    assert r.json()["cancel_reason"] == "ya no se necesita" and not r.json()["can_cancel"]
    again = await client.post(f"/api/requests/{d['id']}/cancel", json={"reason": "otra vez"})
    assert again.status_code == 409 and again.json()["error"]["code"] == "INVALID_TRANSITION"
    assert ("REQUEST_CANCELLED", "ana@senasa.gob.pe") in await _outbox(db)
    short = await client.post(f"/api/requests/{d['id']}/cancel", json={"reason": "no"})
    assert short.status_code == 422


async def test_cancel_approved_too_late_and_in_time(client, db):
    uid = await as_user(client, db)
    await make_user(db, "rev@senasa.gob.pe", roles=("REVISOR",))
    await make_user(db, "apr@senasa.gob.pe", roles=("APROBADOR",))
    soon = datetime.now(LIMA).replace(minute=0, second=0, microsecond=0) + timedelta(hours=2)
    rid, _ = await booked(db, uid, "AUD", soon, soon + timedelta(hours=1))
    r = await client.post(f"/api/requests/{rid}/cancel", json={"reason": "cambio de planes"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "CANCEL_TOO_LATE"
    assert "El plazo para cancelar venció" in r.json()["error"]["message"]
    assert (await client.get(f"/api/requests/{rid}")).json()["can_cancel"] is False

    later = datetime(2030, 5, 10, 9, tzinfo=LIMA)
    rid2, _ = await booked(db, uid, "AUD", later, later + timedelta(hours=2))
    r = await client.post(f"/api/requests/{rid2}/cancel", json={"reason": "cambio de planes"})
    assert r.status_code == 200, r.text
    assert r.json()["assignments"] == []
    assert (
        await scalar(
            db,
            "SELECT count(*) FROM request_assignments WHERE request_id = :r AND released_at IS NULL",
            r=rid2,
        )
        == 0
    )
    assert (
        await scalar(db, "SELECT count(*) FROM request_assignments WHERE request_id = :r", r=rid2)
        == 1
    )
    out = await _outbox(db)
    assert {
        ("REQUEST_CANCELLED", e)
        for e in ("ana@senasa.gob.pe", "rev@senasa.gob.pe", "apr@senasa.gob.pe")
    } <= set(out)
    # Liberado: el horario vuelve a estar libre.
    assert (
        await post(
            client,
            await auditorium_body(
                db, start_at=at(9, day=10, month=5), end_at=at(10, day=10, month=5)
            ),
        )
    ).status_code == 201


async def test_guest_cancel_and_tracking_cancel(client, db):
    as_guest(client)
    a = (await post(client, await auditorium_body(db) | EXTERNAL, "/api/guest/requests")).json()
    r = await client.post(
        f"/api/guest/requests/{a['code']}/cancel", json={"reason": "ya no se necesita"}
    )
    assert r.status_code == 200 and r.json()["status"] == "CANCELADA"
    assert r.json()["events"][-1]["actor_label"] == "Solicitante"

    b = (
        await post(
            client,
            await auditorium_body(db, start_at=at(14), end_at=at(15)) | EXTERNAL,
            "/api/guest/requests",
        )
    ).json()
    token = (
        await scalar(
            db,
            "SELECT payload->>'link' FROM email_outbox WHERE payload->>'code' = :c AND template='REQUEST_RECEIVED'",
            c=b["code"],
        )
    ).split("?t=")[1]
    client.cookies.clear()
    bad = await client.post(
        f"/api/tracking/{b['code']}/cancel", json={"t": "y" * 30, "reason": "ya no se necesita"}
    )
    assert bad.status_code == 404
    ok = await client.post(
        f"/api/tracking/{b['code']}/cancel", json={"t": token, "reason": "ya no se necesita"}
    )
    assert ok.status_code == 200 and ok.json()["status"] == "CANCELADA"
    assert ok.json()["requester"]["phone"] is None
    ev = await scalar(
        db,
        "SELECT actor_type FROM request_events e JOIN reservation_requests r ON r.id=e.request_id WHERE r.code=:c AND action='CANCELLED'",
        c=b["code"],
    )
    assert ev == "GUEST"


async def test_tracking_rate_limit(client, db):
    for _ in range(30):
        await client.get("/api/tracking/RES-2030-00001", params={"t": "z" * 30})
    r = await client.get("/api/tracking/RES-2030-00001", params={"t": "z" * 30})
    assert r.status_code == 429


# --- anonimizadas ---


async def test_anonymized_request_hidden_and_blocked(client, db):
    as_guest(client)
    d = (await post(client, await auditorium_body(db) | EXTERNAL, "/api/guest/requests")).json()
    async with db() as s:
        await s.execute(
            text(
                "UPDATE reservation_requests SET anonymized_at = now(), requester_name = NULL, "
                "requester_phone = NULL, requester_doc_type = NULL, requester_doc_number = NULL, "
                "notes = NULL WHERE id = :i"
            ),
            {"i": d["id"]},
        )
        await s.commit()
    g = (await client.get(f"/api/guest/requests/{d['code']}")).json()
    assert g["anonymized"] and g["requester"]["name"] == "[anonimizado]"
    assert g["requester"]["doc_number_masked"] is None and not g["can_cancel"]
    r = await client.post(
        f"/api/guest/requests/{d['code']}/cancel", json={"reason": "ya no se necesita"}
    )
    assert r.status_code == 409 and r.json()["error"]["code"] == "REQUEST_ANONYMIZED"
    await set_status(db, d["id"], "OBSERVADA")
    r = await client.put(f"/api/guest/requests/{d['code']}", json=await auditorium_body(db))
    assert r.status_code == 409 and r.json()["error"]["code"] == "REQUEST_ANONYMIZED"


# --- workflow ---


async def test_workflow_table_and_self_review(db):
    from app.domain.enums import Role
    from app.requests.workflow import TRANSITIONS, RequestWorkflow

    assert set(TRANSITIONS) >= {
        "start-review",
        "observe",
        "resubmit",
        "forward",
        "approve",
        "reject",
        "cancel",
        "cancel-staff",
        "reschedule",
    }
    assert RequestWorkflow.required_role("reject", "DERIVADA") == Role.APROBADOR
    assert RequestWorkflow.required_role("reject", "PENDIENTE") == Role.REVISOR
    assert RequestWorkflow.required_role("cancel", "APROBADA") is None
    uid = await make_user(db)
    rid, _ = await make_request(
        db,
        uid,
        "AUD",
        datetime(2030, 4, 1, 9, tzinfo=LIMA),
        datetime(2030, 4, 1, 10, tzinfo=LIMA),
        status="PENDIENTE",
    )
    async with db() as s:
        wf = RequestWorkflow(s)
        req = await wf.lock(rid)
        user = await s.get(User, uid)
        try:
            wf.ensure_not_own(req, Actor.of_user(user))
        except Exception as e:  # noqa: BLE001
            assert e.code == "SELF_REVIEW_NOT_ALLOWED"
        else:
            raise AssertionError("debió fallar")
        assert Actor.of_guest("a@b.c").type == ActorType.GUEST
