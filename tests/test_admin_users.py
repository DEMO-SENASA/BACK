import uuid

import httpx

from app.admin_users import service
from app.admin_users.schemas import UserAdminUpdateIn
from tests.test_auth import PASSWORD, login, make_user, scalar

BASE = "/api/admin/users"


async def admin_client(client, db) -> uuid.UUID:
    uid = await make_user(db, "boss@senasa.gob.pe", roles=("SOLICITANTE", "ADMIN"))
    assert (await login(client, "boss@senasa.gob.pe")).status_code == 200
    return uid


async def test_auth_required_and_forbidden(client, db):
    assert (await client.get(BASE)).status_code == 401
    await make_user(db)
    await login(client)
    assert (await client.get(BASE)).status_code == 403


async def test_list_filters_and_pagination(client, db):
    await admin_client(client, db)
    for i in range(4):
        await make_user(
            db,
            f"u{i}@senasa.gob.pe",
            roles=("SOLICITANTE", "REVISOR") if i == 0 else ("SOLICITANTE",),
        )
    r = await client.get(BASE, params={"page_size": 2})
    body = r.json()
    assert r.status_code == 200 and body["total"] == 6 and len(body["items"]) == 2
    assert body["page"] == 1 and body["page_size"] == 2
    page3 = (await client.get(BASE, params={"page_size": 2, "page": 3})).json()
    assert len(page3["items"]) == 2
    assert [
        u["email"] for u in (await client.get(BASE, params={"role": "REVISOR"})).json()["items"]
    ] == ["u0@senasa.gob.pe"]
    assert (await client.get(BASE, params={"status": "PENDING_ACTIVATION"})).json()["total"] == 1
    assert (await client.get(BASE, params={"q": "U2@"})).json()["total"] == 1
    assert (await client.get(BASE, params={"q": "administrador"})).json()["total"] == 1
    assert (await client.get(BASE, params={"q": "%"})).json()["total"] == 0
    assert (await client.get(BASE, params={"page_size": 101})).status_code == 422
    item = body["items"][0]
    assert {"id", "org_unit", "last_login_at", "created_at", "roles", "status"} <= item.keys()


async def test_patch_rules(client, db):
    me = await admin_client(client, db)
    other = await make_user(db, "o@senasa.gob.pe")
    pending = str(await scalar(db, "SELECT id FROM users WHERE email='admin@senasa.gob.pe'"))
    r = await client.patch(f"{BASE}/{me}", json={"status": "DISABLED"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "CANNOT_DISABLE_SELF"
    r = await client.patch(f"{BASE}/{pending}", json={"status": "ACTIVE"})
    assert r.status_code == 409 and r.json()["error"]["code"] == "USER_NOT_ACTIVATED"
    r = await client.patch(f"{BASE}/{uuid.uuid4()}", json={"position": "x"})
    assert r.status_code == 404 and r.json()["error"]["code"] == "USER_NOT_FOUND"
    r = await client.patch(f"{BASE}/{other}", json={"position": "Analista", "phone": "999"})
    assert r.status_code == 200 and r.json()["position"] == "Analista"
    r = await client.patch(f"{BASE}/{other}", json={"status": "DISABLED"})
    assert r.status_code == 200 and r.json()["status"] == "DISABLED"
    r = await client.patch(f"{BASE}/{other}", json={"status": "ACTIVE"})
    assert r.json()["status"] == "ACTIVE"
    r = await client.patch(f"{BASE}/{other}", json={"org_unit_id": str(uuid.uuid4())})
    assert r.status_code == 422


async def test_disabled_user_loses_session(client, db, make_app):
    other = await make_user(db, "o@senasa.gob.pe")
    assert (await login(client, "o@senasa.gob.pe")).status_code == 200
    assert (await client.get("/api/auth/me")).status_code == 200
    app = make_app()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers={"Origin": "http://localhost:5173"}
        ) as admin:
            await make_user(db, "boss@senasa.gob.pe", roles=("SOLICITANTE", "ADMIN"))
            await login(admin, "boss@senasa.gob.pe")
            r = await admin.patch(f"{BASE}/{other}", json={"status": "DISABLED"})
            assert r.status_code == 200
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_last_admin_guards(client, db):
    await admin_client(client, db)
    only = await make_user(db, "solo@senasa.gob.pe", roles=("SOLICITANTE", "ADMIN"))
    # Desactivamos al otro admin activo para que `solo` sea el último.
    async with db() as s:
        from sqlalchemy import text

        await s.execute(text("UPDATE users SET status='DISABLED' WHERE email='boss@senasa.gob.pe'"))
        await s.commit()
    actor = uuid.uuid4()
    async with db() as s:
        try:
            await service.update_user(s, actor, only, UserAdminUpdateIn(status="DISABLED"))
        except Exception as e:
            assert e.code == "LAST_ADMIN"  # type: ignore[attr-defined]
        else:
            raise AssertionError("debía fallar")
    async with db() as s:
        try:
            await service.set_roles(s, actor, only, ["REVISOR"])
        except Exception as e:
            assert e.code == "LAST_ADMIN"  # type: ignore[attr-defined]
        else:
            raise AssertionError("debía fallar")


async def test_put_roles(client, db):
    me = await admin_client(client, db)
    other = await make_user(db, "o@senasa.gob.pe")
    r = await client.put(f"{BASE}/{other}/roles", json={"roles": ["REVISOR"]})
    assert r.status_code == 200 and r.json()["roles"] == ["REVISOR", "SOLICITANTE"]
    assert (
        await scalar(
            db, "SELECT granted_by FROM user_roles WHERE user_id=:u AND role='REVISOR'", u=other
        )
        == me
    )
    r = await client.put(f"{BASE}/{other}/roles", json={"roles": ["APROBADOR"]})
    assert r.json()["roles"] == ["APROBADOR", "SOLICITANTE"]
    assert (await client.put(f"{BASE}/{other}/roles", json={"roles": ["JEFE"]})).status_code == 422
    r = await client.put(f"{BASE}/{me}/roles", json={"roles": ["REVISOR"]})
    assert r.status_code == 409 and r.json()["error"]["code"] == "CANNOT_REMOVE_OWN_ADMIN"
    r = await client.put(f"{BASE}/{uuid.uuid4()}/roles", json={"roles": []})
    assert r.status_code == 404


async def test_activation_link(client, db):
    await admin_client(client, db)
    pending = await scalar(db, "SELECT id FROM users WHERE email='admin@senasa.gob.pe'")
    for _ in range(2):
        assert (await client.post(f"{BASE}/{pending}/activation-link")).status_code == 204
    assert await scalar(db, "SELECT count(*) FROM email_outbox WHERE template='ACTIVATION'") == 2
    assert (
        await scalar(
            db, "SELECT count(*) FROM auth_tokens WHERE purpose='ACTIVATION' AND used_at IS NULL"
        )
        == 1
    )
    active = await make_user(db, "o@senasa.gob.pe")
    r = await client.post(f"{BASE}/{active}/activation-link")
    assert r.status_code == 409 and r.json()["error"]["code"] == "USER_ALREADY_ACTIVE"
    assert PASSWORD
