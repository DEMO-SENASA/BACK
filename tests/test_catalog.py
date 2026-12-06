import uuid
from datetime import datetime

from sqlalchemy import text

from app.domain.timeutils import LIMA
from app.settings.service import SettingsService
from app.spaces.availability import AvailabilityService, usage_segments
from tests.factories import booked, make_assignment, make_block, make_request, space_id
from tests.test_auth import login, make_user


def at(day: int, h: int, m: int = 0, month: int = 3) -> datetime:
    return datetime(2027, month, day, h, m, tzinfo=LIMA)


# --- catálogo ---


async def test_spaces_catalog(client, db):
    r = await client.get("/api/spaces")
    assert r.status_code == 200
    items = r.json()
    assert len(items) == 20
    assert items[0]["code"] == "AUD" and items[-1]["code"] == "EST"
    aud = items[0]
    assert aud["open_time"] == "08:00" and aud["close_time"] == "21:00"
    assert aud["min_advance_minutes"] == 1440
    assert not {"created_at", "updated_at", "active"} & aud.keys()
    ext = (await client.get("/api/spaces", params={"for": "external"})).json()
    assert {i["code"] for i in ext} >= {"AUD", "HAB-201"} and "EST" not in {i["code"] for i in ext}
    assert not {"COC", "COM"} & {i["code"] for i in ext}
    internal = (await client.get("/api/spaces", params={"for": "internal"})).json()
    assert len(internal) == 20
    lodging = (await client.get("/api/spaces", params={"service": "HOSPEDAJE"})).json()
    assert len(lodging) == 16 and all(i["booking_mode"] == "NIGHTS" for i in lodging)
    assert (await client.get("/api/spaces", params={"service": "XX"})).status_code == 422
    assert (await client.get("/api/spaces", params={"for": "x"})).status_code == 422


async def test_spaces_hide_inactive_and_use_override(client, db):
    async with db() as s:
        await s.execute(text("UPDATE spaces SET active = false WHERE code = 'COC'"))
        await s.execute(text("UPDATE spaces SET open_time = '09:00' WHERE code = 'AUD'"))
        await s.commit()
    items = {i["code"]: i for i in (await client.get("/api/spaces")).json()}
    assert "COC" not in items and items["AUD"]["open_time"] == "09:00"


async def test_activity_types(client, db):
    r = await client.get("/api/activity-types")
    assert r.status_code == 200 and len(r.json()) == 24
    prios = [i["priority"] for i in r.json()]
    assert prios == sorted(prios)
    aud = (await client.get("/api/activity-types", params={"service": "AUDITORIO"})).json()
    assert aud and {i["service"] for i in aud} == {"AUDITORIO"}
    assert set(aud[0]) == {"code", "service", "label", "priority"}


# --- disponibilidad: validaciones ---


async def test_availability_validations(client, db):
    p = {"from": "2027-03-01T00:00:00-05:00", "to": "2027-03-02T00:00:00-05:00"}
    r = await client.get("/api/availability", params=p)
    assert r.status_code == 422 and r.json()["error"]["code"] == "AVAILABILITY_TARGET_REQUIRED"
    r = await client.get("/api/availability", params={**p, "service": "AUDITORIO", "to": p["from"]})
    assert r.json()["error"]["code"] == "RANGE_INVALID"
    long_ = {"from": "2027-03-01T00:00:00-05:00", "to": "2027-05-03T00:00:00-05:00"}  # 63 días
    r = await client.get("/api/availability", params={**long_, "service": "AUDITORIO"})
    assert r.status_code == 422 and r.json()["error"]["code"] == "RANGE_TOO_LONG"
    ok = {"from": "2027-03-01T00:00:00-05:00", "to": "2027-05-02T00:00:00-05:00"}  # 62 días
    r = await client.get("/api/availability", params={**ok, "service": "AUDITORIO"})
    assert r.status_code == 200
    r = await client.get(
        "/api/availability",
        params={**p, "space_id": str(uuid.uuid4())},
    )
    assert r.status_code == 404


# --- disponibilidad: por horas ---


async def test_availability_hours_reserved_and_blocked(client, db):
    uid = await make_user(db)
    await booked(db, uid, "AUD", at(10, 9), at(10, 11))
    rid, _ = await make_request(db, uid, "AUD", at(10, 14), at(10, 15))
    await make_assignment(db, rid, "AUD", at(10, 14), at(10, 15), released=True)  # liberada
    await make_request(db, uid, "AUD", at(10, 16), at(10, 17), status="PENDIENTE")  # no bloquea
    await make_block(db, "AUD", at(10, 18), at(10, 19))
    await make_block(db, None, at(10, 12), at(10, 13))  # global
    await make_block(db, "COC", at(10, 9), at(10, 10))  # otro espacio
    r = await client.get(
        "/api/availability",
        params={
            "service": "AUDITORIO",
            "from": "2027-03-10T00:00:00-05:00",
            "to": "2027-03-11T00:00:00-05:00",
        },
    )
    assert r.status_code == 200
    body = r.json()
    assert body["booking_mode"] == "HOURS" and body["segments"] == [] and body["nights"] == []
    got = [(i["kind"], i["start_at"][11:16], i["end_at"][11:16]) for i in body["intervals"]]
    assert got == [
        ("RESERVED", "09:00", "11:00"),
        ("BLOCKED", "12:00", "13:00"),
        ("BLOCKED", "18:00", "19:00"),
    ]
    assert body["intervals"][0]["start_at"].endswith("-05:00")
    assert "user" not in str(body).lower() and "requester" not in str(body)
    # fuera del rango consultado no aparece
    r = await client.get(
        "/api/availability",
        params={
            "space_id": str(await space_id(db, "AUD")),
            "from": "2027-03-11T00:00:00-05:00",
            "to": "2027-03-12T00:00:00-05:00",
        },
    )
    assert r.json()["intervals"] == []


async def test_availability_naive_dates_are_lima(client, db):
    uid = await make_user(db)
    await booked(db, uid, "AUD", at(10, 9), at(10, 10))
    r = await client.get(
        "/api/availability",
        params={"service": "AUDITORIO", "from": "2027-03-10", "to": "2027-03-11"},
    )
    assert r.status_code == 200 and len(r.json()["intervals"]) == 1


# --- disponibilidad: estacionamiento ---


async def test_availability_parking_segments(client, db):
    uid = await make_user(db)
    await booked(db, uid, "EST", at(10, 9), at(10, 12), service="ESTACIONAMIENTO", units=5)
    await booked(db, uid, "EST", at(10, 10), at(10, 13), service="ESTACIONAMIENTO", units=3)
    r = await client.get(
        "/api/availability",
        params={
            "service": "ESTACIONAMIENTO",
            "from": "2027-03-10T00:00:00-05:00",
            "to": "2027-03-11T00:00:00-05:00",
        },
    )
    body = r.json()
    assert body["capacity_mode"] == "POOL"
    got = [
        (s["start_at"][11:16], s["end_at"][11:16], s["used"], s["capacity"])
        for s in body["segments"]
    ]
    assert got == [("09:00", "10:00", 5, 20), ("10:00", "12:00", 8, 20), ("12:00", "13:00", 3, 20)]


def test_usage_segments_clips_and_merges():
    items = [(at(10, 8), at(10, 12), 2), (at(10, 12), at(10, 14), 2), (at(10, 9), at(10, 10), 1)]
    segs = usage_segments(items, at(10, 9), at(10, 13))
    assert segs == [(at(10, 9), at(10, 10), 3), (at(10, 10), at(10, 13), 2)]
    assert usage_segments([], at(10, 9), at(10, 10)) == [(at(10, 9), at(10, 10), 0)]


# --- disponibilidad: hospedaje ---


async def test_availability_lodging_nights_and_room_ids(client, db):
    uid = await make_user(db, "boss@senasa.gob.pe", roles=("SOLICITANTE", "REVISOR"))
    # HAB-201: noches 10 y 11 (ingreso 10 14:00, salida 12 12:00)
    await booked(db, uid, "HAB-201", at(10, 14), at(12, 12), service="HOSPEDAJE")
    await make_block(db, "HAB-202", at(11, 0), at(11, 23))
    params = {"service": "HOSPEDAJE", "from": "2027-03-09", "to": "2027-03-13"}
    r = await client.get("/api/availability", params=params)
    body = r.json()
    assert r.status_code == 200 and body["booking_mode"] == "NIGHTS" and body["space_id"] is None
    nights = {n["date"]: n for n in body["nights"]}
    assert list(nights) == ["2027-03-09", "2027-03-10", "2027-03-11", "2027-03-12", "2027-03-13"]
    assert [nights[d]["free_rooms"] for d in nights] == [16, 14, 14, 16, 16]
    assert all(n["total_rooms"] == 16 and n["free_room_ids"] is None for n in nights.values())
    # con sesión de staff aparecen los ids
    await login(client, "boss@senasa.gob.pe")
    nights = {
        n["date"]: n
        for n in (await client.get("/api/availability", params=params)).json()["nights"]
    }
    ids = nights["2027-03-11"]["free_room_ids"]
    assert len(ids) == 14 and str(await space_id(db, "HAB-201")) not in ids
    assert str(await space_id(db, "HAB-201")) in nights["2027-03-12"]["free_room_ids"]


async def test_availability_room_ids_hidden_for_plain_user(client, db):
    await make_user(db)
    await login(client)
    r = await client.get(
        "/api/availability",
        params={"service": "HOSPEDAJE", "from": "2027-03-09", "to": "2027-03-10"},
    )
    assert r.json()["nights"][0]["free_room_ids"] is None


async def test_availability_lodging_back_to_back_stays(client, db):
    uid = await make_user(db)
    await booked(db, uid, "HAB-201", at(10, 14), at(12, 12), service="HOSPEDAJE")
    await booked(db, uid, "HAB-201", at(12, 14), at(13, 12), service="HOSPEDAJE")
    r = await client.get(
        "/api/availability",
        params={
            "space_id": str(await space_id(db, "HAB-201")),
            "from": "2027-03-10",
            "to": "2027-03-13",
        },
    )
    assert [n["free_rooms"] for n in r.json()["nights"]] == [0, 0, 0, 1]


# --- AvailabilityService ---


async def test_service_methods(db):
    uid = await make_user(db)
    aud, est, hab = [await space_id(db, c) for c in ("AUD", "EST", "HAB-201")]
    await booked(db, uid, "AUD", at(10, 9), at(10, 11))
    await booked(db, uid, "EST", at(10, 9), at(10, 12), service="ESTACIONAMIENTO", units=15)
    await booked(db, uid, "EST", at(10, 11), at(10, 13), service="ESTACIONAMIENTO", units=2)
    await booked(db, uid, "HAB-201", at(10, 14), at(11, 12), service="HOSPEDAJE")
    await make_block(db, "COM", at(10, 9), at(10, 10))
    async with db() as s:
        svc = AvailabilityService(s, SettingsService(s))
        assert not await svc.is_slot_free(aud, at(10, 10), at(10, 12))
        assert await svc.is_slot_free(aud, at(10, 11), at(10, 12))  # adyacente: libre
        assert await svc.is_slot_free(aud, at(11, 9), at(11, 10))
        assert await svc.free_pool_units(est, at(10, 8), at(10, 9)) == 20
        assert await svc.free_pool_units(est, at(10, 9), at(10, 10)) == 5
        assert await svc.free_pool_units(est, at(10, 8), at(10, 14)) == 3  # mínimo: 15+2 en 11-12
        assert await svc.is_slot_free(est, at(10, 9), at(10, 10))
        assert [
            b.reason
            for b in await svc.blocks_overlapping(await space_id(db, "COM"), at(10, 9), at(10, 10))
        ] == ["Mantenimiento"]
        assert await svc.blocks_overlapping(aud, at(10, 9), at(10, 10)) == []
        rooms = await svc.free_rooms(at(10, 14), at(11, 12))
        assert len(rooms) == 15 and hab not in rooms
        assert len(await svc.free_rooms(at(11, 12), at(12, 12))) == 16
        await make_block(db, None, at(20, 0), at(21, 0))
        assert await svc.free_rooms(at(20, 14), at(21, 12)) == []
        assert not await svc.is_slot_free(aud, at(20, 9), at(20, 10))
        assert await svc.free_pool_units(est, at(20, 9), at(20, 10)) == 0
