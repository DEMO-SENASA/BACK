import uuid

from tests.factories import booked, make_block, space_id
from tests.test_auth import login, make_user, scalar
from tests.test_catalog import at

SPACES = "/api/admin/spaces"
BLOCKS = "/api/staff/blocks"
UNITS = "/api/admin/org-units"


async def as_admin(client, db):
    await make_user(db, "boss@senasa.gob.pe", roles=("SOLICITANTE", "ADMIN"))
    await login(client, "boss@senasa.gob.pe")


# --- espacios ---


async def test_spaces_admin_auth(client, db):
    assert (await client.get(SPACES)).status_code == 401
    await make_user(db, roles=("SOLICITANTE", "REVISOR"))
    await login(client)
    assert (await client.get(SPACES)).status_code == 403
    assert (await client.patch(f"{SPACES}/{uuid.uuid4()}", json={})).status_code == 403


async def test_spaces_admin_list_includes_inactive(client, db):
    await as_admin(client, db)
    await client.patch(f"{SPACES}/{await space_id(db, 'COC')}", json={"active": False})
    items = (await client.get(SPACES)).json()
    assert len(items) == 20 and next(i for i in items if i["code"] == "COC")["active"] is False
    assert {"open_time", "response_sla_minutes", "updated_at"} <= items[0].keys()


async def test_space_patch_ok_and_clear_override(client, db):
    await as_admin(client, db)
    sid = await space_id(db, "AUD")
    r = await client.patch(
        f"{SPACES}/{sid}",
        json={
            "name": " Auditorio Ate ",
            "capacity": 120,
            "open_time": "09:00",
            "cancel_min_minutes": 0,
            "sort_order": 5,
        },
    )
    body = r.json()
    assert r.status_code == 200 and body["name"] == "Auditorio Ate" and body["capacity"] == 120
    assert body["open_time"] == "09:00" and body["cancel_min_minutes"] == 0
    r = await client.patch(f"{SPACES}/{sid}", json={"open_time": None, "capacity": None})
    assert r.json()["open_time"] is None and r.json()["capacity"] is None
    assert r.json()["name"] == "Auditorio Ate"  # lo no enviado no cambia
    assert (await client.get("/api/spaces")).json()[0]["code"] == "AUD"


async def test_space_patch_validations(client, db):
    await as_admin(client, db)
    est, aud = await space_id(db, "EST"), await space_id(db, "AUD")
    r = await client.patch(f"{SPACES}/{est}", json={"capacity": None})
    assert r.status_code == 422 and r.json()["error"]["code"] == "SPACE_CAPACITY_INVALID"
    for body in (
        {"capacity": 0},
        {"capacity": -3},
        {"min_advance_minutes": -1},
        {"open_time": "xx"},
        {"name": ""},
    ):
        r = await client.patch(f"{SPACES}/{est}", json=body)
        assert r.status_code == 422, body
    r = await client.patch(f"{SPACES}/{aud}", json={"open_time": "21:00"})
    assert r.json()["error"]["code"] == "SPACE_HOURS_INVALID"
    r = await client.patch(f"{SPACES}/{aud}", json={"open_time": "18:00", "close_time": "10:00"})
    assert r.json()["error"]["code"] == "SPACE_HOURS_INVALID"
    # el cierre del espacio contra la apertura global (08:00)
    r = await client.patch(f"{SPACES}/{aud}", json={"close_time": "07:00"})
    assert r.status_code == 422
    r = await client.patch(f"{SPACES}/{aud}", json={"active": None})
    assert r.json()["error"]["code"] == "SPACE_INVALID_DATA"
    assert (await client.patch(f"{SPACES}/{uuid.uuid4()}", json={})).status_code == 404
    assert await scalar(db, "SELECT open_time FROM spaces WHERE code='AUD'") is None


# --- bloqueos ---


async def staff(client, db, roles=("SOLICITANTE", "REVISOR")):
    await make_user(db, "rev@senasa.gob.pe", roles=roles)
    await login(client, "rev@senasa.gob.pe")


async def test_blocks_auth(client, db):
    assert (await client.get(BLOCKS)).status_code == 401
    await make_user(db)
    await login(client)
    assert (await client.get(BLOCKS)).status_code == 403
    assert (await client.post(BLOCKS, json={})).status_code == 403
    await make_user(db, "apr@senasa.gob.pe", roles=("SOLICITANTE", "APROBADOR"))
    await login(client, "apr@senasa.gob.pe")
    assert (await client.get(BLOCKS)).status_code == 403  # solo REVISOR o ADMIN


async def test_blocks_crud_and_filters(client, db):
    await staff(client, db)
    aud = str(await space_id(db, "AUD"))
    body = {
        "space_id": aud,
        "start_at": "2027-03-10T09:00:00-05:00",
        "end_at": "2027-03-10T12:00:00-05:00",
        "reason": "Mantenimiento",
    }
    r = await client.post(BLOCKS, json=body)
    assert r.status_code == 201
    created = r.json()
    assert created["affected_requests"] == [] and created["space_id"] == aud
    glob = (
        await client.post(
            BLOCKS,
            json={
                **body,
                "space_id": None,
                "reason": "Feriado",
                "start_at": "2027-03-20T00:00:00-05:00",
                "end_at": "2027-03-21T00:00:00-05:00",
            },
        )
    ).json()
    assert glob["space_id"] is None
    assert len((await client.get(BLOCKS)).json()) == 2
    r = await client.get(BLOCKS, params={"from": "2027-03-15T00:00:00-05:00"})
    assert [b["reason"] for b in r.json()] == ["Feriado"]
    r = await client.get(BLOCKS, params={"to": "2027-03-11T00:00:00-05:00", "space_id": aud})
    assert [b["id"] for b in r.json()] == [created["id"]]
    r = await client.get(BLOCKS, params={"space_id": str(await space_id(db, "COC"))})
    assert [b["reason"] for b in r.json()] == ["Feriado"]  # los globales aplican a todos
    r = await client.patch(
        f"{BLOCKS}/{created['id']}",
        json={"reason": "Fumigación", "end_at": "2027-03-10T13:00:00-05:00"},
    )
    assert r.status_code == 200 and r.json()["reason"] == "Fumigación"
    r = await client.patch(f"{BLOCKS}/{created['id']}", json={"space_id": None})
    assert r.json()["space_id"] is None
    assert (await client.delete(f"{BLOCKS}/{created['id']}")).status_code == 204
    assert (await client.delete(f"{BLOCKS}/{created['id']}")).status_code == 404
    assert len((await client.get(BLOCKS)).json()) == 1


async def test_blocks_validation(client, db):
    await staff(client, db, roles=("SOLICITANTE", "ADMIN"))
    ok = {
        "start_at": "2027-03-10T09:00:00-05:00",
        "end_at": "2027-03-10T12:00:00-05:00",
        "reason": "Mantenimiento",
    }
    r = await client.post(BLOCKS, json={**ok, "end_at": ok["start_at"]})
    assert r.status_code == 422 and r.json()["error"]["code"] == "BLOCK_RANGE_INVALID"
    assert (
        await client.post(BLOCKS, json={**ok, "start_at": "2027-03-10T09:00:00"})
    ).status_code == 422
    assert (await client.post(BLOCKS, json={**ok, "reason": "x"})).status_code == 422
    r = await client.post(BLOCKS, json={**ok, "space_id": str(uuid.uuid4())})
    assert r.status_code == 404 and r.json()["error"]["code"] == "SPACE_NOT_FOUND"
    created = (await client.post(BLOCKS, json=ok)).json()
    r = await client.patch(
        f"{BLOCKS}/{created['id']}", json={"end_at": "2027-03-10T08:00:00-05:00"}
    )
    assert r.json()["error"]["code"] == "BLOCK_RANGE_INVALID"
    r = await client.patch(f"{BLOCKS}/{uuid.uuid4()}", json={"reason": "abc"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "BLOCK_NOT_FOUND"


async def test_blocks_affected_requests(client, db):
    await staff(client, db)
    uid = await make_user(db)
    _, code1 = await booked(db, uid, "AUD", at(10, 9), at(10, 11))
    _, code2 = await booked(db, uid, "AUD", at(10, 15), at(10, 16))
    await booked(db, uid, "COC", at(10, 9), at(10, 11), service="COCINA")
    block = {
        "start_at": "2027-03-10T10:00:00-05:00",
        "end_at": "2027-03-10T15:30:00-05:00",
        "reason": "Fumigación",
    }
    r = await client.post(BLOCKS, json={**block, "space_id": str(await space_id(db, "AUD"))})
    assert r.json()["affected_requests"] == sorted([code1, code2])
    # global: afecta también a la cocina
    r = await client.post(BLOCKS, json=block)
    assert len(r.json()["affected_requests"]) == 3
    bid = await make_block(db, "AUD", at(10, 12), at(10, 13))
    r = await client.patch(
        f"{BLOCKS}/{bid}",
        json={"start_at": "2027-03-10T09:30:00-05:00", "end_at": "2027-03-10T10:00:00-05:00"},
    )
    assert r.json()["affected_requests"] == [code1]
    r = await client.patch(
        f"{BLOCKS}/{bid}",
        json={"start_at": "2027-03-10T11:00:00-05:00", "end_at": "2027-03-10T15:00:00-05:00"},
    )
    assert r.json()["affected_requests"] == []  # 11:00 y 15:00 son bordes: no cruza


# --- unidades orgánicas ---


async def test_org_units_admin(client, db):
    assert (await client.get(UNITS)).status_code == 401
    await make_user(db)
    await login(client)
    assert (await client.get(UNITS)).status_code == 403
    await as_admin(client, db)
    items = (await client.get(UNITS)).json()
    assert len(items) == 8 and set(items[0]) == {"id", "code", "name", "active"}
    r = await client.post(UNITS, json={"code": "nueva", "name": "Unidad Nueva"})
    assert r.status_code == 201 and r.json()["code"] == "NUEVA" and r.json()["active"] is True
    r = await client.post(UNITS, json={"code": "DSV", "name": "Otra"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "ORG_UNIT_CODE_TAKEN"
    new_id = (await client.get(UNITS)).json()
    new_id = next(i["id"] for i in new_id if i["code"] == "NUEVA")
    r = await client.patch(f"{UNITS}/{new_id}", json={"code": "dsa"})
    assert r.status_code == 409
    r = await client.patch(f"{UNITS}/{new_id}", json={"name": "Renombrada", "active": False})
    assert r.status_code == 200 and r.json()["active"] is False and r.json()["name"] == "Renombrada"
    r = await client.patch(f"{UNITS}/{new_id}", json={"code": "NUEVA"})  # su propio código
    assert r.status_code == 200
    assert (await client.patch(f"{UNITS}/{new_id}", json={"name": None})).status_code == 422
    assert (await client.patch(f"{UNITS}/{uuid.uuid4()}", json={"name": "Xyz"})).status_code == 404
    # una unidad inactiva deja de aparecer en el listado público
    assert "NUEVA" not in {u["code"] for u in (await client.get("/api/org-units")).json()}
