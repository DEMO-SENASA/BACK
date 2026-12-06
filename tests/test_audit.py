import json
import uuid

from sqlalchemy import text

from app.audit import service as audit
from app.cli import main as cli_main
from tests.factories import space_id
from tests.test_auth import PASSWORD, login, make_user, scalar
from tests.test_catalog import at

AUDIT = "/api/admin/audit"


async def as_admin(client, db):
    uid = await make_user(db, "boss@senasa.gob.pe", roles=("SOLICITANTE", "ADMIN"))
    await login(client, "boss@senasa.gob.pe")
    return uid


async def rows(db, action: str | None = None) -> list:
    sql = "SELECT * FROM audit_log" + (" WHERE action = :a" if action else "")
    async with db() as s:
        res = await s.execute(text(sql + " ORDER BY created_at"), {"a": action} if action else {})
        return list(res.mappings())


async def one(db, action: str):
    found = await rows(db, action)
    assert len(found) == 1, found
    return found[0]


async def test_setting_updated(client, db):
    uid = await as_admin(client, db)
    r = await client.put("/api/admin/settings/min_advance_minutes", json={"value": 90})
    assert r.status_code == 200
    row = await one(db, "SETTING_UPDATED")
    assert row["entity"] == "setting" and row["entity_id"] == "min_advance_minutes"
    assert row["changes"] == {"value": {"from": 1440, "to": 90}}
    assert row["actor_user_id"] == uid and row["actor_label"] == "b***@senasa.gob.pe"
    # Sin cambio real no se registra otra entrada.
    await client.put("/api/admin/settings/min_advance_minutes", json={"value": 90})
    assert len(await rows(db, "SETTING_UPDATED")) == 1


async def test_ip_is_hashed_never_plain(client, db):
    await as_admin(client, db)
    await client.put("/api/admin/settings/cancel_min_minutes", json={"value": 30})
    row = await one(db, "SETTING_UPDATED")
    assert row["ip_hash"] and len(row["ip_hash"]) == 64
    assert "127.0.0.1" not in json.dumps(dict(row), default=str)
    body = (await client.get(AUDIT)).json()
    assert "ip_hash" not in body["items"][0]


async def test_space_updated(client, db):
    await as_admin(client, db)
    sid = await space_id(db, "AUD")
    await client.patch(
        f"/api/admin/spaces/{sid}", json={"name": "Auditorio Ate", "open_time": "09:00"}
    )
    row = await one(db, "SPACE_UPDATED")
    assert row["entity"] == "space" and row["entity_id"] == str(sid)
    assert row["changes"]["open_time"] == {"from": None, "to": "09:00"}
    assert row["changes"]["name"]["to"] == "Auditorio Ate"
    assert set(row["changes"]) == {"name", "open_time"}


async def test_block_created_updated_deleted(client, db):
    await as_admin(client, db)
    body = {
        "space_id": str(await space_id(db, "AUD")),
        "start_at": at(10, 8).isoformat(),
        "end_at": at(10, 12).isoformat(),
        "reason": "Mantenimiento",
    }
    r = await client.post("/api/staff/blocks", json=body)
    bid = r.json()["id"]
    created = await one(db, "BLOCK_CREATED")
    assert created["entity_id"] == bid and created["changes"]["reason"]["to"] == "Mantenimiento"
    await client.patch(f"/api/staff/blocks/{bid}", json={"reason": "Pintura"})
    updated = await one(db, "BLOCK_UPDATED")
    assert updated["changes"] == {"reason": {"from": "Mantenimiento", "to": "Pintura"}}
    assert (await client.delete(f"/api/staff/blocks/{bid}")).status_code == 204
    deleted = await one(db, "BLOCK_DELETED")
    assert deleted["entity_id"] == bid and deleted["changes"]["reason"] == {
        "from": "Pintura",
        "to": None,
    }


async def test_org_unit_created_updated(client, db):
    await as_admin(client, db)
    r = await client.post("/api/admin/org-units", json={"code": "zz", "name": "Zona Z"})
    uid = r.json()["id"]
    created = await one(db, "ORG_UNIT_CREATED")
    assert created["entity_id"] == uid and created["changes"]["code"] == {"from": None, "to": "ZZ"}
    await client.patch(f"/api/admin/org-units/{uid}", json={"name": "Zona Zeta", "active": False})
    updated = await one(db, "ORG_UNIT_UPDATED")
    assert updated["changes"] == {
        "name": {"from": "Zona Z", "to": "Zona Zeta"},
        "active": {"from": True, "to": False},
    }


async def test_user_changes(client, db):
    await as_admin(client, db)
    target = await make_user(db, "t@senasa.gob.pe")
    base = f"/api/admin/users/{target}"
    await client.put(f"{base}/roles", json={"roles": ["REVISOR"]})
    roles = await one(db, "USER_ROLES_CHANGED")
    assert roles["entity"] == "user" and roles["entity_id"] == str(target)
    assert roles["changes"] == {
        "roles": {"from": ["SOLICITANTE"], "to": ["REVISOR", "SOLICITANTE"]}
    }
    await client.patch(base, json={"position": "Analista", "phone": "999888777"})
    upd = await one(db, "USER_UPDATED")
    assert upd["changes"] == {
        "position": {"from": None, "to": "Analista"},
        "phone": {"changed": True},
    }
    assert "999888777" not in json.dumps(upd["changes"])
    await client.patch(base, json={"status": "DISABLED"})
    off = await one(db, "USER_DEACTIVATED")
    assert off["changes"] == {"status": {"from": "ACTIVE", "to": "DISABLED"}}
    await client.patch(base, json={"status": "ACTIVE"})
    assert (await one(db, "USER_ACTIVATED"))["changes"]["status"]["to"] == "ACTIVE"
    assert len(await rows(db, "USER_UPDATED")) == 1  # el cambio de estado no genera otro


async def test_no_secrets_in_audit(client, db):
    await as_admin(client, db)
    target = await make_user(db, "t@senasa.gob.pe")
    await client.patch(
        f"/api/admin/users/{target}", json={"position": "Jefe", "status": "DISABLED"}
    )
    await client.put(f"/api/admin/users/{target}/roles", json={"roles": ["REVISOR"]})
    dump = json.dumps([dict(r) for r in await rows(db)], default=str)
    assert PASSWORD not in dump and "password" not in dump and "token" not in dump


async def test_cli_create_admin_records_system_actor(client, db, monkeypatch):
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://postgres@localhost:5432/reservas_test")
    import asyncio

    await asyncio.to_thread(
        cli_main, ["create-admin", "--email", "nuevo@senasa.gob.pe", "--name", "N"]
    )
    row = await one(db, "USER_CREATED")
    assert row["actor_label"] == "sistema" and row["actor_user_id"] is None
    assert row["changes"]["email"]["to"] == "n***@senasa.gob.pe"
    assert row["changes"]["roles"]["to"] == ["ADMIN", "SOLICITANTE"]


async def test_failed_operation_leaves_no_record(client, db):
    await as_admin(client, db)
    sid = await space_id(db, "AUD")
    r = await client.patch(
        f"/api/admin/spaces/{sid}", json={"open_time": "20:00", "close_time": "09:00"}
    )
    assert r.status_code == 422
    r = await client.post("/api/admin/org-units", json={"code": "AUD1", "name": "Unidad X"})
    await client.post(
        "/api/admin/org-units", json={"code": "AUD1", "name": "Unidad X"}
    )  # duplicado
    assert len(await rows(db, "ORG_UNIT_CREATED")) == 1
    assert await rows(db, "SPACE_UPDATED") == []


async def test_record_rolls_back_with_transaction(db):
    async with db() as s:
        await audit.record(s, None, "SPACE_UPDATED", "space", uuid.uuid4(), {"a": {"from": 1}})
        await s.rollback()
    assert await rows(db) == []


async def test_audit_log_is_append_only(client, db):
    await as_admin(client, db)
    await client.put("/api/admin/settings/cancel_min_minutes", json={"value": 30})
    async with db() as s:
        try:
            await s.execute(text("DELETE FROM audit_log"))
        except Exception as e:
            assert "solo inserción" in str(e)
        else:
            raise AssertionError("debía fallar")


async def test_audit_endpoint_requires_admin(client, db):
    assert (await client.get(AUDIT)).status_code == 401
    await make_user(db, roles=("SOLICITANTE", "REVISOR"))
    await login(client)
    assert (await client.get(AUDIT)).status_code == 403


async def test_audit_endpoint_filters_and_paginates(client, db):
    await as_admin(client, db)
    for v in (10, 20, 30):
        await client.put("/api/admin/settings/cancel_min_minutes", json={"value": v})
    await client.post("/api/admin/org-units", json={"code": "QQ", "name": "Unidad Q"})
    body = (await client.get(AUDIT)).json()
    assert body["total"] == 4 and body["page"] == 1 and body["size"] == 20
    assert body["items"][0]["action"] == "ORG_UNIT_CREATED"  # más reciente primero
    assert set(body["items"][0]) == {
        "id", "created_at", "actor_label", "action", "entity", "entity_id", "changes"
    }  # fmt: skip
    r = (await client.get(AUDIT, params={"action": "SETTING_UPDATED", "page_size": 2})).json()
    assert r["total"] == 3 and len(r["items"]) == 2 and r["size"] == 2
    r = (
        await client.get(AUDIT, params={"action": "SETTING_UPDATED", "page_size": 2, "page": 2})
    ).json()
    assert len(r["items"]) == 1
    assert (await client.get(AUDIT, params={"entity": "org_unit"})).json()["total"] == 1
    assert (await client.get(AUDIT, params={"actor": "B***"})).json()["total"] == 4
    assert (await client.get(AUDIT, params={"actor": "zzz"})).json()["total"] == 0
    assert (await client.get(AUDIT, params={"from": "2999-01-01T00:00:00-05:00"})).json()[
        "total"
    ] == 0
    assert (await client.get(AUDIT, params={"to": "2000-01-01T00:00:00-05:00"})).json()[
        "total"
    ] == 0
    assert (await client.get(AUDIT, params={"action": "NOPE"})).status_code == 422
    assert await scalar(db, "SELECT count(*) FROM audit_log") == 4
