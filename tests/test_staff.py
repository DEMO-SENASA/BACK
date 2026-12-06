import uuid
from datetime import UTC, datetime, timedelta

from sqlalchemy import text

from app.domain.timeutils import LIMA
from app.maintenance.service import anonymize_expired
from tests.factories import booked, make_assignment, make_block, make_request, space_id
from tests.test_auth import login, make_user, scalar
from tests.test_requests import (
    as_guest,
    as_user,
    auditorium_body,
    set_status,
)

BASE = "/api/staff/requests"


def dt(h: int, day: int = 15, month: int = 3, year: int = 2030) -> datetime:
    return datetime(year, month, day, h, tzinfo=LIMA)


async def staff(client, db, email, *roles):
    uid = await make_user(db, email=email, roles=roles or ("SOLICITANTE",))
    assert (await login(client, email)).status_code == 200
    return uid


async def owner(db) -> uuid.UUID:
    found = await scalar(db, "SELECT id FROM users WHERE email = 'dueno@senasa.gob.pe'")
    return found or await make_user(db, email="dueno@senasa.gob.pe")


async def derived(db, code="AUD", h1=9, h2=12, status="DERIVADA", **kw):
    return await make_request(db, await owner(db), code, dt(h1), dt(h2), status=status, **kw)


async def act(client, rid, action, **body):
    return await client.post(f"{BASE}/{rid}/{action}", json=body)


def code_of(r) -> str:
    return r.json()["error"]["code"]


async def assignments(db, rid):
    async with db() as s:
        rows = await s.execute(
            text(
                "SELECT sp.code, a.units, a.is_exclusive, a.released_at IS NULL "
                "FROM request_assignments a JOIN spaces sp ON sp.id = a.space_id "
                "WHERE a.request_id = :r ORDER BY sp.code"
            ),
            {"r": rid},
        )
        return [tuple(r) for r in rows]


async def status_of(db, rid) -> str:
    return await scalar(db, "SELECT status FROM reservation_requests WHERE id = :i", i=rid)


async def outbox(db, template):
    async with db() as s:
        rows = await s.execute(
            text("SELECT to_email FROM email_outbox WHERE template = :t ORDER BY to_email"),
            {"t": template},
        )
        return [r[0] for r in rows]


# --- permisos y estados ---


async def test_staff_endpoints_require_staff_role(client, db):
    assert (await client.get(BASE)).status_code == 401
    await staff(client, db, "sol@senasa.gob.pe")
    assert (await client.get(BASE)).status_code == 403
    assert (await client.get(f"{BASE}/counters")).status_code == 403


async def test_start_review_and_invalid_state(client, db):
    rid, _ = await derived(db, status="PENDIENTE")
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR")
    r = await act(client, rid, "start-review")
    assert r.status_code == 200 and r.json()["status"] == "EN_REVISION"
    assert r.json()["events"][-1]["actor_name"] == "Ana Pérez"
    r = await act(client, rid, "start-review")
    assert r.status_code == 409 and code_of(r) == "INVALID_TRANSITION"


async def test_role_required_per_action(client, db):
    pend, _ = await derived(db, status="PENDIENTE")
    der, _ = await derived(db, status="DERIVADA", h1=14, h2=15)
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    r = await act(client, pend, "start-review")
    assert r.status_code == 403 and code_of(r) == "FORBIDDEN"
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR")
    for action, body in (("approve", {}), ("cancel", {"reason": "Causa"})):
        r = await act(client, der, action, **body)
        assert r.status_code == 403, action
    assert (await act(client, der, "reject", reason="No procede")).status_code == 403
    assert await status_of(db, der) == "DERIVADA"


async def test_admin_acts_as_superuser(client, db):
    rid, _ = await derived(db, status="PENDIENTE")
    await staff(client, db, "adm@senasa.gob.pe", "ADMIN")
    assert (await client.get(BASE)).status_code == 200
    assert (await act(client, rid, "start-review")).status_code == 200


async def test_self_review_not_allowed(client, db):
    uid = await staff(client, db, "rev@senasa.gob.pe", "REVISOR", "SOLICITANTE")
    rid, _ = await make_request(db, uid, "AUD", dt(9), dt(12), status="PENDIENTE")
    r = await act(client, rid, "start-review")
    assert r.status_code == 409 and code_of(r) == "SELF_REVIEW_NOT_ALLOWED"
    d = await client.get(f"{BASE}/{rid}")
    assert d.json()["allowed_actions"] == []


async def test_observe_resubmit_and_review_again(client, db):
    await as_user(client, db)
    body = await auditorium_body(db)
    created = (await client.post("/api/requests", json=body)).json()
    rid = created["id"]
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR")
    r = await act(client, rid, "observe")
    assert r.status_code == 422 and code_of(r) == "REASON_REQUIRED"
    r = await act(client, rid, "observe", reason="Falta el programa")
    assert r.status_code == 200 and r.json()["status"] == "OBSERVADA"
    await login(client)  # solicitante
    r = await client.put(f"/api/requests/{rid}", json=body)
    assert r.status_code == 200 and r.json()["status"] == "PENDIENTE"
    await login(client, "rev@senasa.gob.pe")
    r = await act(client, rid, "start-review")
    assert r.json()["status"] == "EN_REVISION"
    # Correo de observación al solicitante, con enlace interno y sin avisar al actor.
    assert await outbox(db, "REQUEST_OBSERVED") == ["ana@senasa.gob.pe"]
    link = await scalar(
        db, "SELECT payload->>'link' FROM email_outbox WHERE template = 'REQUEST_OBSERVED'"
    )
    assert link.endswith(f"/app/solicitudes/{rid}")


async def test_forward_and_mails(client, db):
    rid, _ = await derived(db, status="EN_REVISION")
    await make_user(db, email="apr1@senasa.gob.pe", roles=("APROBADOR",))
    await make_user(db, email="apr2@senasa.gob.pe", roles=("APROBADOR",), status="DISABLED")
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR", "APROBADOR")
    r = await act(client, rid, "forward", note="Todo en orden")
    assert r.status_code == 200 and r.json()["status"] == "DERIVADA"
    assert await outbox(db, "STAFF_FORWARDED") == ["apr1@senasa.gob.pe"]


async def test_reject_by_role_and_state(client, db):
    pend, _ = await derived(db, status="PENDIENTE")
    der, _ = await derived(db, status="DERIVADA", h1=14, h2=15)
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR")
    r = await act(client, pend, "reject", reason="No cumple")
    assert r.status_code == 200 and r.json()["decision_reason"] == "No cumple"
    assert (await act(client, pend, "reject", reason="otra vez")).status_code == 409
    assert (await act(client, der, "reject", reason="No cumple")).status_code == 403
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    assert (await act(client, der, "reject", reason="no")).status_code == 422
    assert (await act(client, der, "reject", reason="Sin presupuesto")).status_code == 200
    assert await outbox(db, "REQUEST_REJECTED") == ["ana@senasa.gob.pe"] * 2


# --- aprobación y asignaciones ---


async def test_approve_creates_exclusive_assignment(client, db):
    rid, _ = await derived(db)
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    r = await act(client, rid, "approve", note="Aprobado")
    assert r.status_code == 200, r.text
    d = r.json()
    assert d["status"] == "APROBADA" and d["allowed_actions"] == ["cancel", "reschedule"]
    assert await assignments(db, rid) == [("AUD", 1, True, True)]
    actions = [e["action"] for e in d["events"]]
    assert actions[-2:] == ["ASSIGNED", "APPROVED"]
    assert await outbox(db, "REQUEST_APPROVED") == ["ana@senasa.gob.pe"]


async def test_approve_in_the_past_is_rejected(client, db):
    rid, _ = await make_request(
        db, await owner(db), "AUD", dt(9, year=2020), dt(10, year=2020), status="DERIVADA"
    )
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    r = await act(client, rid, "approve")
    assert r.status_code == 422 and code_of(r) == "START_IN_PAST"


async def test_second_approval_same_slot_conflicts(client, db):
    first, _ = await derived(db)
    second, _ = await derived(db, h1=10, h2=11)
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    assert (await act(client, first, "approve")).status_code == 200
    r = await act(client, second, "approve")
    assert r.status_code == 409 and code_of(r) == "SLOT_UNAVAILABLE"
    assert await status_of(db, second) == "DERIVADA"
    assert await assignments(db, second) == []
    assert await scalar(db, "SELECT count(*) FROM request_assignments") == 1
    assert (
        await scalar(db, "SELECT count(*) FROM request_events WHERE request_id = :i", i=second) == 0
    )
    # Sigue siendo aprobable tras liberar el horario.
    assert (await act(client, first, "cancel", reason="Cambio de agenda")).status_code == 200
    assert (await act(client, second, "approve")).status_code == 200


async def test_parking_peak_capacity(client, db):
    uid = await owner(db)

    async def parking(h1, h2, units):
        return (
            await make_request(
                db,
                uid,
                "EST",
                dt(h1),
                dt(h2),
                service="ESTACIONAMIENTO",
                status="DERIVADA",
                units=units,
            )
        )[0]

    a, b, c, d = (
        await parking(8, 10, 15),
        await parking(11, 13, 15),
        await parking(9, 12, 5),
        await parking(9, 10, 1),
    )
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    for rid in (a, b, c):
        r = await act(client, rid, "approve")
        assert r.status_code == 200, r.text
    r = await act(client, d, "approve")
    assert r.status_code == 409 and code_of(r) == "SLOT_UNAVAILABLE"
    assert await status_of(db, d) == "DERIVADA"
    # Una asignación POOL no es exclusiva (la fija el trigger).
    assert await assignments(db, a) == [("EST", 15, False, True)]


async def test_lodging_rooms(client, db):
    uid = await owner(db)
    start, end = dt(14, 14), dt(12, 16)
    rid, _ = await make_request(
        db, uid, None, start, end, service="HOSPEDAJE", status="DERIVADA", units=2
    )
    other, _ = await make_request(
        db, uid, None, start, end, service="HOSPEDAJE", status="DERIVADA", units=1
    )
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    r = await act(client, rid, "approve")
    assert r.status_code == 422 and code_of(r) == "ROOMS_REQUIRED"
    det = (await client.get(f"{BASE}/{rid}")).json()
    free = det["conflicts"]["free_room_ids"]
    assert len(free) >= 3
    r = await act(client, rid, "approve", room_ids=free[:1])
    assert r.status_code == 422 and code_of(r) == "ROOMS_INVALID"
    r = await act(client, rid, "approve", room_ids=[free[0], free[0]])
    assert code_of(r) == "ROOMS_INVALID"
    r = await act(client, rid, "approve", room_ids=[free[0], str(await space_id(db, "AUD"))])
    assert code_of(r) == "ROOMS_INVALID"
    r = await act(client, rid, "approve", room_ids=free[:2])
    assert r.status_code == 200, r.text
    rows = await assignments(db, rid)
    assert len(rows) == 2 and all(x[1] == 1 and x[2] is True for x in rows)
    # Habitación ocupada -> 409 y sin cambios.
    r = await act(client, other, "approve", room_ids=[free[0]])
    assert r.status_code == 409 and code_of(r) == "SLOT_UNAVAILABLE"
    assert await status_of(db, other) == "DERIVADA"
    assert (await act(client, other, "approve", room_ids=[free[2]])).status_code == 200


async def test_approve_with_block_conflicts(client, db):
    rid, _ = await derived(db)
    await make_block(db, "AUD", dt(11), dt(13))
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    r = await act(client, rid, "approve")
    assert r.status_code == 409 and code_of(r) == "SLOT_BLOCKED"
    assert await status_of(db, rid) == "DERIVADA" and await assignments(db, rid) == []


# --- reprogramar y cancelar ---


async def test_reschedule_releases_and_recreates(client, db):
    rid, _ = await booked(db, await owner(db), "AUD", dt(9), dt(12))
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    r = await act(
        client,
        rid,
        "reschedule",
        reason="Cambio",
        start_at=dt(14).isoformat(),
        end_at=dt(16).isoformat(),
    )
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "APROBADA"
    ev = r.json()["events"][-1]
    assert ev["action"] == "RESCHEDULED" and ev["meta"]["to"]["start_at"].startswith(
        "2030-03-15T14:00"
    )
    async with db() as s:
        rows = (
            await s.execute(
                text(
                    "SELECT released_at IS NULL, start_at FROM request_assignments ORDER BY created_at"
                )
            )
        ).all()
    assert [x[0] for x in rows] == [False, True] and rows[1][1] == dt(14)
    assert await outbox(db, "REQUEST_RESCHEDULED") == ["ana@senasa.gob.pe"]


async def test_reschedule_conflict_changes_nothing(client, db):
    rid, _ = await booked(db, await owner(db), "AUD", dt(9), dt(12))
    await booked(db, await owner(db), "AUD", dt(14), dt(16))
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    r = await act(
        client,
        rid,
        "reschedule",
        reason="Cambio",
        start_at=dt(15).isoformat(),
        end_at=dt(17).isoformat(),
    )
    assert r.status_code == 409 and code_of(r) == "SLOT_UNAVAILABLE"
    assert await assignments(db, rid) == [("AUD", 1, True, True)]
    start = await scalar(db, "SELECT start_at FROM reservation_requests WHERE id = :i", i=rid)
    assert start == dt(9)
    assert await outbox(db, "REQUEST_RESCHEDULED") == []
    r = await act(
        client,
        rid,
        "reschedule",
        reason="x",
        start_at=dt(15).isoformat(),
        end_at=dt(17).isoformat(),
    )
    assert code_of(r) == "REASON_REQUIRED"
    r = await act(
        client,
        rid,
        "reschedule",
        reason="Cambio",
        start_at=dt(15, 16).isoformat(),
        end_at=dt(9, 17).isoformat(),
    )
    assert code_of(r) == "SLOT_INVALID"
    r = await act(
        client,
        rid,
        "reschedule",
        reason="Cambio",
        start_at=dt(7).isoformat(),
        end_at=dt(9).isoformat(),
    )
    assert code_of(r) == "SLOT_INVALID"


async def test_reschedule_lodging_requires_rooms(client, db):
    uid = await owner(db)
    rid, _ = await make_request(db, uid, None, dt(14, 14), dt(12, 16), service="HOSPEDAJE", units=1)
    await make_assignment(db, rid, "HAB-201", dt(14, 14), dt(12, 16))
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    body = {"reason": "Cambio", "check_in_date": "2030-03-20", "check_out_date": "2030-03-22"}
    r = await act(client, rid, "reschedule", **body)
    assert code_of(r) == "ROOMS_REQUIRED"
    room = str(await space_id(db, "HAB-202"))
    r = await act(client, rid, "reschedule", **body, room_ids=[room])
    assert r.status_code == 200, r.text
    assert r.json()["check_in_date"] == "2030-03-20"
    assert await assignments(db, rid) == [("HAB-201", 1, True, False), ("HAB-202", 1, True, True)]


async def test_staff_cancel_releases(client, db):
    rid, _ = await booked(db, await owner(db), "AUD", dt(9), dt(12))
    der, _ = await derived(db, h1=14, h2=15)
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    r = await act(client, rid, "cancel", reason="Emergencia institucional")
    assert r.status_code == 200 and r.json()["status"] == "CANCELADA"
    assert r.json()["cancel_reason"] == "Emergencia institucional"
    assert (await assignments(db, rid))[0][3] is False
    assert (await act(client, der, "cancel", reason="Cierre")).status_code == 200
    assert await outbox(db, "REQUEST_CANCELLED") == ["ana@senasa.gob.pe"] * 2
    assert (await act(client, rid, "cancel", reason="otra")).status_code == 409


# --- bandeja, contadores, detalle ---


async def test_list_order_filters_and_overdue(client, db):
    uid = await owner(db)
    now = datetime.now(UTC)
    late, c_late = await make_request(
        db, uid, "AUD", dt(9), dt(10), status="PENDIENTE", due_at=now - timedelta(hours=2)
    )
    soon, c_soon = await make_request(
        db, uid, "AUD", dt(10), dt(11), status="EN_REVISION", due_at=now + timedelta(hours=1)
    )
    far, _ = await make_request(
        db,
        uid,
        "COC",
        dt(9),
        dt(10),
        service="COCINA",
        status="PENDIENTE",
        due_at=now + timedelta(hours=5),
    )
    nodue, _ = await make_request(db, uid, "AUD", dt(12), dt(13), status="OBSERVADA")
    old, _ = await make_request(
        db, uid, "AUD", dt(13), dt(14), status="APROBADA", due_at=now - timedelta(days=1)
    )
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR")
    # por defecto: la más reciente primero (orden de creación inverso)
    r = await client.get(BASE)
    assert [i["id"] for i in r.json()["items"]] == [str(x) for x in (old, nodue, far, soon, late)]
    r = await client.get(BASE, params={"sort": "due"})
    items = r.json()["items"]
    ids = [i["id"] for i in items]
    assert ids == [str(x) for x in (late, old, soon, far, nodue)]
    first = items[0]
    assert first["is_overdue"] is True and first["minutes_to_due"] < 0
    by_id = {i["id"]: i for i in items}
    assert by_id[str(soon)]["is_overdue"] is False
    assert 55 <= by_id[str(soon)]["minutes_to_due"] <= 60
    assert by_id[str(old)]["minutes_to_due"] is None
    assert first["requester_type"] == "INTERNO" and first["space"]["code"] == "AUD"
    assert [i["id"] for i in items if i["is_overdue"]] == [str(late)]  # la APROBADA no vence
    r = await client.get(BASE, params={"overdue": True})
    assert [i["id"] for i in r.json()["items"]] == [str(late)]
    r = await client.get(BASE, params=[("status", "EN_REVISION"), ("status", "OBSERVADA")])
    assert {i["id"] for i in r.json()["items"]} == {str(soon), str(nodue)}
    r = await client.get(BASE, params={"service": "COCINA"})
    assert [i["id"] for i in r.json()["items"]] == [str(far)]
    r = await client.get(BASE, params={"space_id": str(await space_id(db, "COC"))})
    assert [i["id"] for i in r.json()["items"]] == [str(far)]
    r = await client.get(BASE, params={"q": c_soon.lower()})
    assert [i["id"] for i in r.json()["items"]] == [str(soon)]
    r = await client.get(BASE, params={"q": "100%"})
    assert r.json()["total"] == 0
    r = await client.get(BASE, params={"q": "ana"})  # solicitante
    assert r.json()["total"] == 5
    r = await client.get(BASE, params={"from": dt(12).isoformat(), "to": dt(13).isoformat()})
    assert [i["id"] for i in r.json()["items"]] == [str(nodue)]
    r = await client.get(BASE, params={"requester_type": "EXTERNO"})
    assert r.json()["total"] == 0
    r = await client.get(BASE, params={"page_size": 2, "page": 2})
    assert len(r.json()["items"]) == 2 and r.json()["total"] == 5
    assert (await client.get(BASE, params={"page_size": 101})).status_code == 422


async def test_counters_mine_to_act(client, db):
    uid = await owner(db)
    for status in ("PENDIENTE", "PENDIENTE", "EN_REVISION", "DERIVADA", "APROBADA"):
        await make_request(
            db,
            uid,
            "AUD",
            dt(9),
            dt(10),
            status=status,
            due_at=datetime.now(UTC) - timedelta(minutes=5),
        )
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR")
    c = (await client.get(f"{BASE}/counters")).json()
    assert c["by_status"]["PENDIENTE"] == 2 and c["by_status"]["CANCELADA"] == 0
    assert c["overdue"] == 4 and c["mine_to_act"] == 3
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    assert (await client.get(f"{BASE}/counters")).json()["mine_to_act"] == 1
    await staff(client, db, "ambos@senasa.gob.pe", "REVISOR", "APROBADOR")
    assert (await client.get(f"{BASE}/counters")).json()["mine_to_act"] == 4


async def test_detail_conflicts_and_allowed_actions(client, db):
    uid = await owner(db)
    rid, _ = await make_request(db, uid, "AUD", dt(9), dt(12), status="EN_REVISION")
    other, ocode = await make_request(db, uid, "AUD", dt(10), dt(11), status="PENDIENTE")
    rej, _ = await make_request(db, uid, "AUD", dt(10), dt(11), status="PENDIENTE")
    await set_status(db, rej, "RECHAZADA", decision_reason="No procede")
    await make_request(db, uid, "COC", dt(10), dt(11), service="COCINA", status="PENDIENTE")
    _, acode = await booked(db, uid, "AUD", dt(11), dt(13))
    await make_block(db, "AUD", dt(8), dt(10), "Limpieza")
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR", "APROBADOR")
    d = (await client.get(f"{BASE}/{rid}")).json()
    assert d["allowed_actions"] == ["observe", "forward", "reject"]
    assert d["requester"]["doc_number"] is None and d["requester"]["email"] == "ana@senasa.gob.pe"
    c = d["conflicts"]
    assert [x["id"] for x in c["requests"]] == [str(other)] and c["requests"][0]["code"] == ocode
    assert c["requests"][0]["priority"] is None
    assert [x["request_code"] for x in c["assignments"]] == [acode]
    assert [x["reason"] for x in c["blocks"]] == ["Limpieza"]
    assert (await client.get(f"{BASE}/{uuid.uuid4()}")).status_code == 404


async def test_detail_shows_full_documents(client, db):
    as_guest(client)
    from tests.test_requests import EXTERNAL

    body = await auditorium_body(db, external_participation=True, **EXTERNAL)
    r = await client.post("/api/guest/requests", json=body)
    assert r.status_code == 201, r.text
    rid = r.json()["id"]
    assert r.json()["requester"]["doc_number_masked"] == "*****912"
    client.cookies.clear()
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR")
    d = (await client.get(f"{BASE}/{rid}")).json()
    assert d["requester"]["doc_number"] == "45678912" and d["requester"]["phone"] == "987654321"
    assert d["allowed_actions"] == ["start-review", "observe", "reject"]
    obs = await act(client, rid, "observe", reason="Falta documento")
    assert obs.status_code == 200
    link = await scalar(
        db, "SELECT payload->>'link' FROM email_outbox WHERE template = 'REQUEST_OBSERVED'"
    )
    assert "/seguimiento/RES-" in link and "?t=" in link
    assert await outbox(db, "REQUEST_OBSERVED") == ["externo@gmail.com"]


# --- calendario ---


async def test_calendar(client, db):
    uid = await owner(db)
    _, code = await booked(db, uid, "AUD", dt(9), dt(12))
    await booked(db, uid, "COC", dt(9), dt(12), service="COCINA")
    await make_request(db, uid, "AUD", dt(14), dt(15), status="PENDIENTE")
    rej, _ = await make_request(db, uid, "AUD", dt(16), dt(17), status="PENDIENTE")
    await set_status(db, rej, "RECHAZADA", decision_reason="No procede")
    await make_block(db, None, dt(18), dt(19), "Feriado")
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR")
    p = {"from": dt(0).isoformat(), "to": dt(23).isoformat()}
    d = (await client.get("/api/staff/calendar", params=p)).json()
    assert len(d["assignments"]) == 2 and d["pending"] == []
    assert d["blocks"][0]["space"] is None and d["blocks"][0]["reason"] == "Feriado"
    d = (
        await client.get(
            "/api/staff/calendar", params={**p, "service": "AUDITORIO", "include_pending": True}
        )
    ).json()
    assert [a["code"] for a in d["assignments"]] == [code]
    assert d["assignments"][0]["space"]["code"] == "AUD" and d["assignments"][0]["requester_name"]
    assert [x["status"] for x in d["pending"]] == ["PENDIENTE"]
    d = (
        await client.get(
            "/api/staff/calendar", params={**p, "space_id": str(await space_id(db, "COC"))}
        )
    ).json()
    assert [a["service"] for a in d["assignments"]] == ["COCINA"]
    r = await client.get(
        "/api/staff/calendar", params={"from": dt(0).isoformat(), "to": dt(0, 15, 6).isoformat()}
    )
    assert code_of(r) == "RANGE_TOO_LONG"


# --- mantenimiento ---


async def test_anonymize_expired(db):
    uid = await owner(db)
    old = datetime.now(UTC) - timedelta(days=10)
    async with db() as s:
        ids = []
        for status in ("APROBADA", "PENDIENTE"):
            rid = await s.scalar(
                text(
                    "INSERT INTO reservation_requests (service, requester_type, requester_name, "
                    "requester_email, requester_doc_type, requester_doc_number, privacy_consent_at, "
                    "requested_space_id, activity_name, purpose, start_at, end_at, status) VALUES "
                    "('AUDITORIO','EXTERNO','Carlos','c@x.com','DNI','12345678', now(), "
                    "(SELECT id FROM spaces WHERE code = 'AUD'), 'A','P', :s, :e, :st) RETURNING id"
                ),
                {"s": old, "e": old + timedelta(hours=2), "st": status},
            )
            await s.execute(
                text(
                    "INSERT INTO auth_tokens (purpose, token_hash, request_id, email, expires_at) "
                    "VALUES ('GUEST_TRACKING', :h, :r, 'c@x.com', now() + interval '1 day')"
                ),
                {"h": f"h{rid}", "r": rid},
            )
            ids.append(rid)
        await s.commit()
    del uid
    async with db() as s:
        assert await anonymize_expired(s) == 1
    done = await scalar(
        db,
        "SELECT requester_name || coalesce(requester_email, '') FROM reservation_requests WHERE id = :i",
        i=ids[0],
    )
    assert done == "[anonimizado]"
    assert (
        await scalar(db, "SELECT requester_email FROM reservation_requests WHERE id = :i", i=ids[1])
        == "c@x.com"
    )
    used = await scalar(
        db, "SELECT used_at IS NOT NULL FROM auth_tokens WHERE request_id = :i", i=ids[0]
    )
    pending_used = await scalar(
        db, "SELECT used_at IS NOT NULL FROM auth_tokens WHERE request_id = :i", i=ids[1]
    )
    assert used is True and pending_used is False
    async with db() as s:
        assert await anonymize_expired(s) == 0


async def test_cli_anonymize_prints_count(db, capsys):
    import asyncio

    from app import cli

    code = await asyncio.to_thread(cli.main, ["anonymize"])
    assert code == 0 and "Solicitudes anonimizadas: 0" in capsys.readouterr().out
