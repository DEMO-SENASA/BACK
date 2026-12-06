"""Fase 6: ítems de solicitud (estacionamiento adicional, cocina+comedor), vehículos y correo inmediato."""

import asyncio

from sqlalchemy import text

from tests.factories import booked, make_block, make_request, space_id
from tests.test_auth import make_user, scalar
from tests.test_email import FakeSender
from tests.test_requests import (
    EXTERNAL,
    a_type,
    as_guest,
    as_user,
    at,
    auditorium_body,
    hours_body,
    parking_body,
    post,
    set_status,
)
from tests.test_staff import BASE, act, assignments, code_of, dt, staff

VEHICLES = [
    {"plate": "abc 123", "description": "Camioneta blanca"},
    {"plate": "xyz-987"},
]


async def kitchen_body(db, codes=("COC",), service="COCINA", **over) -> dict:
    ids = [str(await space_id(db, c)) for c in codes]
    return hours_body(service, activity_type=await a_type(db, service), space_ids=ids, **over)


async def items_of(db, rid) -> list[tuple]:
    async with db() as s:
        rows = await s.execute(
            text(
                "SELECT sp.code, i.units FROM request_items i JOIN spaces sp ON sp.id = i.space_id "
                "WHERE i.request_id = :r ORDER BY sp.code"
            ),
            {"r": rid},
        )
        return [tuple(r) for r in rows]


async def plates(db, rid) -> list[str]:
    async with db() as s:
        rows = await s.execute(
            text("SELECT plate FROM request_vehicles WHERE request_id = :r ORDER BY plate"),
            {"r": rid},
        )
        return [r[0] for r in rows]


async def test_auditorium_with_parking_creates_items_and_vehicles(client, db):
    await as_user(client, db)
    body = await auditorium_body(db, parking={"spaces_count": 5, "vehicles": VEHICLES})
    r = await post(client, body)
    assert r.status_code == 201, r.text
    d = r.json()
    assert [(i["space"]["code"], i["space"]["service"], i["units"]) for i in d["items"]] == [
        ("AUD", "AUDITORIO", 1),
        ("EST", "ESTACIONAMIENTO", 5),
    ]
    assert d["space"]["code"] == "AUD" and d["requested_units"] == 1
    assert {(v["plate"], v["description"]) for v in d["vehicles"]} == {
        ("ABC123", "Camioneta blanca"),
        ("XYZ-987", None),
    }
    assert await items_of(db, d["id"]) == [("AUD", 1), ("EST", 5)]
    # Los correos del solicitante y del personal listan espacios y placas.
    body_text = await scalar(
        db, "SELECT body_text FROM email_outbox WHERE template = 'REQUEST_RECEIVED'"
    )
    assert "Estacionamiento: 5 plazas" in body_text and "ABC123" in body_text


async def test_guest_parking_addon_ok_but_parking_alone_forbidden(client, db):
    as_guest(client)
    body = await auditorium_body(db, parking={"spaces_count": 2}) | EXTERNAL
    r = await post(client, body, "/api/guest/requests")
    assert r.status_code == 201, r.text
    assert [i["space"]["code"] for i in r.json()["items"]] == ["AUD", "EST"]
    alone = await parking_body(db) | EXTERNAL
    r = await post(client, alone, "/api/guest/requests")
    assert r.status_code == 403 and code_of(r) == "EXTERNAL_NOT_ALLOWED"


async def test_parking_without_enough_slots_conflicts_with_space_code(client, db):
    uid = await make_user(db, email="otro@senasa.gob.pe")
    await booked(db, uid, "EST", dt(9), dt(12), service="ESTACIONAMIENTO", units=19)
    await as_user(client, db)
    r = await post(client, await auditorium_body(db, parking={"spaces_count": 2}))
    assert r.status_code == 409 and code_of(r) == "SLOT_UNAVAILABLE"
    assert r.json()["error"]["details"]["space_code"] == "EST"
    assert await scalar(db, "SELECT count(*) FROM reservation_requests WHERE code IS NOT NULL") == 1
    r = await post(client, await auditorium_body(db, parking={"spaces_count": 1}))
    assert r.status_code == 201


async def test_kitchen_and_dining_in_one_request(client, db):
    await as_user(client, db)
    r = await post(client, await kitchen_body(db, ("COM", "COC")))
    assert r.status_code == 201, r.text
    d = r.json()
    assert d["service"] == "COCINA" and d["space"]["code"] == "COC"
    assert [i["space"]["code"] for i in d["items"]] == ["COC", "COM"]
    r = await post(
        client, await kitchen_body(db, ("COM",), "COMEDOR", start_at=at(14), end_at=at(16))
    )
    assert r.status_code == 201, r.text
    assert r.json()["service"] == "COMEDOR" and len(r.json()["items"]) == 1


async def test_kitchen_dining_validation(client, db):
    await as_user(client, db)
    aud = str(await space_id(db, "AUD"))
    r = await post(client, await kitchen_body(db) | {"space_ids": [aud]})
    assert r.status_code == 422 and code_of(r) == "SPACE_INVALID"
    coc = str(await space_id(db, "COC"))
    assert (
        await post(client, await kitchen_body(db) | {"space_ids": [coc, coc]})
    ).status_code == 422
    assert (await post(client, await kitchen_body(db) | {"space_ids": []})).status_code == 422
    # Un ítem bloqueado señala cuál falló.
    await make_block(db, "COM", dt(9), dt(12))
    r = await post(client, await kitchen_body(db, ("COC", "COM"), start_at=at(9), end_at=at(12)))
    assert r.status_code == 409 and r.json()["error"]["details"]["space_code"] == "COM"


async def test_vehicle_validation(client, db):
    await as_user(client, db)
    bad = await auditorium_body(db, parking={"spaces_count": 2, "vehicles": [{"plate": "A!"}]})
    r = await post(client, bad)
    assert r.status_code == 422 and "Placa inválida" in r.text
    too_many = [{"plate": f"AAA-00{i}"} for i in range(3)]
    r = await post(
        client, await auditorium_body(db, parking={"spaces_count": 2, "vehicles": too_many})
    )
    assert r.status_code == 422
    r = await post(client, await auditorium_body(db, parking={"spaces_count": 21}))
    assert r.status_code == 422 and r.json()["error"]["details"]["space_code"] == "EST"
    ok = await parking_body(db, spaces_count=2, vehicles=VEHICLES)
    r = await post(client, ok)
    assert r.status_code == 201 and len(r.json()["vehicles"]) == 2


async def test_resubmit_replaces_items_and_vehicles(client, db):
    await as_user(client, db)
    d = (
        await post(
            client, await auditorium_body(db, parking={"spaces_count": 3, "vehicles": VEHICLES})
        )
    ).json()
    await set_status(db, d["id"], "OBSERVADA")
    new = await auditorium_body(db, parking={"spaces_count": 1, "vehicles": [{"plate": "NEW-111"}]})
    r = await client.put(f"/api/requests/{d['id']}", json=new)
    assert r.status_code == 200, r.text
    assert await items_of(db, d["id"]) == [("AUD", 1), ("EST", 1)]
    assert await plates(db, d["id"]) == ["NEW-111"]
    await set_status(db, d["id"], "OBSERVADA")
    r = await client.put(f"/api/requests/{d['id']}", json=await auditorium_body(db))
    assert r.status_code == 200
    assert await items_of(db, d["id"]) == [("AUD", 1)] and await plates(db, d["id"]) == []


async def test_tracking_hides_vehicles(client, db):
    as_guest(client)
    body = await auditorium_body(db, parking={"spaces_count": 2, "vehicles": VEHICLES}) | EXTERNAL
    d = (await post(client, body, "/api/guest/requests")).json()
    assert len(d["vehicles"]) == 2
    assert len((await client.get(f"/api/guest/requests/{d['code']}")).json()["vehicles"]) == 2
    link = await scalar(
        db, "SELECT payload->>'link' FROM email_outbox WHERE template = 'REQUEST_RECEIVED'"
    )
    token = link.split("t=")[1]
    client.cookies.clear()
    t = await client.get(f"/api/tracking/{d['code']}", params={"t": token})
    assert t.status_code == 200 and t.json()["vehicles"] == [] and "ABC123" not in t.text
    assert [i["space"]["code"] for i in t.json()["items"]] == ["AUD", "EST"]


async def derive(db, rid):
    await set_status(db, rid, "DERIVADA")


async def test_approve_assigns_each_item_and_conflict_changes_nothing(client, db):
    uid = await as_user(client, db)
    rid = (await post(client, await auditorium_body(db, parking={"spaces_count": 4}))).json()["id"]
    await derive(db, rid)
    other = await make_user(db, email="otro@senasa.gob.pe")
    await booked(db, other, "EST", dt(9), dt(12), service="ESTACIONAMIENTO", units=18)
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    d = (await client.get(f"{BASE}/{rid}")).json()
    assert d["conflicts"]["free_units"] == 2 and len(d["items"]) == 2
    r = await act(client, rid, "approve")
    assert r.status_code == 409 and code_of(r) == "SLOT_UNAVAILABLE"
    assert r.json()["error"]["details"]["space_code"] == "EST"
    assert await assignments(db, rid) == []
    assert (
        await scalar(db, "SELECT status FROM reservation_requests WHERE id = :i", i=rid)
        == "DERIVADA"
    )
    async with db() as s:  # libera plazas y reintenta
        await s.execute(text("UPDATE request_assignments SET units = 10 WHERE units = 18"))
        await s.commit()
    r = await act(client, rid, "approve")
    assert r.status_code == 200, r.text
    assert [(a[0], a[1]) for a in await assignments(db, rid)] == [("AUD", 1), ("EST", 4)]
    approved = await scalar(
        db, "SELECT body_text FROM email_outbox WHERE template = 'REQUEST_APPROVED'"
    )
    assert "Estacionamiento: 4 plazas" in approved
    del uid


async def test_approve_block_on_any_item(client, db):
    await as_user(client, db)
    rid = (await post(client, await auditorium_body(db, parking={"spaces_count": 2}))).json()["id"]
    await derive(db, rid)
    await make_block(db, "EST", dt(10), dt(11))
    await staff(client, db, "apr@senasa.gob.pe", "APROBADOR")
    r = await act(client, rid, "approve")
    assert r.status_code == 409 and code_of(r) == "SLOT_BLOCKED"
    assert await assignments(db, rid) == []


async def test_staff_filters_and_calendar_consider_all_items(client, db):
    await as_user(client, db)
    rid = (await post(client, await kitchen_body(db, ("COC", "COM")))).json()["id"]
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR")
    for params in (
        {"service": "COMEDOR"},
        {"service": "COCINA"},
        {"space_id": str(await space_id(db, "COM"))},
    ):
        items = (await client.get(BASE, params=params)).json()["items"]
        assert [i["id"] for i in items] == [rid], params
        assert [x["space"]["code"] for x in items[0]["items"]] == ["COC", "COM"]
    assert (await client.get(BASE, params={"service": "AUDITORIO"})).json()["items"] == []
    cal = await client.get(
        "/api/staff/calendar",
        params={
            "from": dt(0).isoformat(),
            "to": dt(23).isoformat(),
            "include_pending": True,
            "space_id": str(await space_id(db, "COM")),
        },
    )
    pending = cal.json()["pending"]
    assert [p["request_id"] for p in pending] == [rid]
    assert [i["space"]["code"] for i in pending[0]["items"]] == ["COC", "COM"]


async def test_conflicts_include_other_item_requests(client, db):
    uid = await make_user(db, email="otro@senasa.gob.pe")
    rid, _ = await make_request(db, uid, "AUD", dt(9), dt(12), status="EN_REVISION")
    est, _ = await make_request(
        db, uid, "EST", dt(10), dt(11), service="ESTACIONAMIENTO", status="PENDIENTE", units=2
    )
    async with db() as s:  # el ítem EST adicional del auditorio
        await s.execute(
            text(
                "INSERT INTO request_items (request_id, space_id, units) "
                "SELECT :r, id, 2 FROM spaces WHERE code = 'EST'"
            ),
            {"r": rid},
        )
        await s.commit()
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR")
    d = (await client.get(f"{BASE}/{rid}")).json()
    assert [c["id"] for c in d["conflicts"]["requests"]] == [str(est)]
    assert d["conflicts"]["free_units"] == 20


# --- correo inmediato ---


async def wait_for(db, status: str, tries: int = 100) -> bool:
    for _ in range(tries):
        if await scalar(db, "SELECT count(*) FROM email_outbox WHERE status = :s", s=status):
            return True
        await asyncio.sleep(0.05)
    return False


async def test_immediate_dispatch_sends_after_response(make_app, db):
    import httpx

    app = make_app(email_dispatch_immediate=True)
    async with app.router.lifespan_context(app):
        sender = FakeSender()
        app.state.email_sender = sender
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers={"Origin": "http://localhost:5173"}
        ) as c:
            r = await c.post("/api/guest/email-code", json={"email": "ext@gmail.com"})
            assert r.status_code in (200, 202, 204), r.text
            assert await wait_for(db, "SENT")
    assert [to for to, _ in sender.sent] == ["ext@gmail.com"]


async def test_immediate_dispatch_disabled_leaves_pending(make_app, db):
    import httpx

    app = make_app(email_dispatch_immediate=False)
    async with app.router.lifespan_context(app):
        sender = FakeSender()
        app.state.email_sender = sender
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers={"Origin": "http://localhost:5173"}
        ) as c:
            await c.post("/api/guest/email-code", json={"email": "ext@gmail.com"})
            await asyncio.sleep(0.2)
    assert sender.sent == []
    assert await scalar(db, "SELECT status FROM email_outbox") == "PENDING"


async def test_immediate_dispatch_failure_stays_for_the_loop(make_app, db):
    import httpx

    app = make_app(email_dispatch_immediate=True)
    async with app.router.lifespan_context(app):
        app.state.email_sender = FakeSender("caído")
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers={"Origin": "http://localhost:5173"}
        ) as c:
            await c.post("/api/guest/email-code", json={"email": "ext@gmail.com"})
            assert await wait_for(db, "FAILED")
