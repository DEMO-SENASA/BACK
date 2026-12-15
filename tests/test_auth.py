import uuid

import httpx
from fastapi import Depends
from sqlalchemy import text

from app import cli
from app.auth.deps import require_roles
from app.core.security import hash_password, hash_token

PASSWORD = "Clave12345"


async def scalar(db, sql: str, **params):
    async with db() as s:
        return await s.scalar(text(sql), params)


async def make_user(db, email="ana@senasa.gob.pe", status="ACTIVE", roles=("SOLICITANTE",)):
    async with db() as s:
        uid = await s.scalar(
            text(
                "INSERT INTO users (email, full_name, password_hash, status) "
                "VALUES (:e, 'Ana Pérez', :h, :st) RETURNING id"
            ),
            {"e": email, "h": hash_password(PASSWORD), "st": status},
        )
        for r in roles:
            await s.execute(text("INSERT INTO user_roles VALUES (:u, :r)"), {"u": uid, "r": r})
        await s.commit()
    return uid


async def org_unit_id(db) -> str:
    return str(await scalar(db, "SELECT id FROM org_units WHERE active LIMIT 1"))


async def register_body(db, **over) -> dict:
    body = {
        "email": "nuevo@senasa.gob.pe",
        "full_name": "Nuevo Usuario",
        "org_unit_id": await org_unit_id(db),
    }
    return body | over


async def last_link(db, template: str) -> str:
    return await scalar(
        db,
        "SELECT payload->>'link' FROM email_outbox WHERE template = :t "
        "ORDER BY created_at DESC LIMIT 1",
        t=template,
    )


def token_of(link: str) -> str:
    return link.split("token=")[1]


async def login(client, email="ana@senasa.gob.pe", password=PASSWORD):
    return await client.post("/api/auth/login", json={"email": email, "password": password})


# --- registro ---


async def test_register_domain_not_allowed(client, db):
    body = await register_body(db, email="x@gmail.com")
    r = await client.post("/api/auth/register", json=body)
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "EMAIL_DOMAIN_NOT_ALLOWED"


async def test_register_ok_and_repeat(client, db):
    body = await register_body(db)
    r = await client.post("/api/auth/register", json=body)
    assert r.status_code == 202
    generic = r.json()
    assert await scalar(db, "SELECT status FROM users WHERE email='nuevo@senasa.gob.pe'") == (
        "PENDING_ACTIVATION"
    )
    assert (
        await scalar(db, "SELECT password_hash FROM users WHERE email='nuevo@senasa.gob.pe'")
        is None
    )
    link = await last_link(db, "ACTIVATION")
    assert link.startswith("http://localhost:5173/activar?token=")

    r2 = await client.post("/api/auth/register", json=body)
    assert r2.status_code == 202 and r2.json() == generic
    assert await scalar(db, "SELECT count(*) FROM users WHERE email='nuevo@senasa.gob.pe'") == 1
    assert await scalar(db, "SELECT count(*) FROM email_outbox") == 2
    # el enlace anterior sigue válido (un tercero no puede anularlo)
    r3 = await client.post(
        "/api/auth/activate", json={"token": token_of(link), "password": PASSWORD}
    )
    assert r3.status_code == 204


async def test_register_existing_active_sends_account_exists(client, db):
    await make_user(db, email="ana@senasa.gob.pe")
    new = await client.post("/api/auth/register", json=await register_body(db))
    body = await register_body(db, email="ana@senasa.gob.pe", full_name="Otra Persona")
    r = await client.post("/api/auth/register", json=body)
    assert r.status_code == 202 and r.json() == new.json()
    assert await scalar(db, "SELECT full_name FROM users WHERE email='ana@senasa.gob.pe'") == (
        "Ana Pérez"
    )
    assert (
        await scalar(db, "SELECT count(*) FROM email_outbox WHERE template='ACCOUNT_EXISTS'") == 1
    )
    assert await scalar(db, "SELECT count(*) FROM email_outbox WHERE template='ACTIVATION'") == 1


# --- activación ---


async def test_activate_flow(client, db):
    await client.post("/api/auth/register", json=await register_body(db))
    token = token_of(await last_link(db, "ACTIVATION"))
    ok = await client.post("/api/auth/activate", json={"token": token, "password": PASSWORD})
    assert ok.status_code == 204
    r = await login(client, "nuevo@senasa.gob.pe")
    assert r.status_code == 200
    # token usado
    again = await client.post("/api/auth/activate", json={"token": token, "password": PASSWORD})
    assert again.status_code == 400 and again.json()["error"]["code"] == "TOKEN_INVALID"


async def test_activate_expired(client, db):
    await client.post("/api/auth/register", json=await register_body(db))
    token = token_of(await last_link(db, "ACTIVATION"))
    async with db() as s:
        await s.execute(text("UPDATE auth_tokens SET expires_at = now() - interval '1 minute'"))
        await s.commit()
    r = await client.post("/api/auth/activate", json={"token": token, "password": PASSWORD})
    assert r.status_code == 400


async def test_activate_requires_password(client, db):
    token = token_of(await cli._activation_link("admin@senasa.gob.pe"))
    r = await client.post("/api/auth/activate", json={"token": token})
    assert r.status_code == 422
    weak = await client.post("/api/auth/activate", json={"token": token, "password": "corta1"})
    assert weak.status_code == 422 and weak.json()["error"]["code"] == "WEAK_PASSWORD"
    r = await client.post("/api/auth/activate", json={"token": token, "password": PASSWORD})
    assert r.status_code == 204
    assert (await login(client, "admin@senasa.gob.pe")).status_code == 200


async def test_cli_activation_link(db):
    link = await cli._activation_link("admin@senasa.gob.pe")
    assert "/activar?token=" in link
    h = hash_token(token_of(link))
    assert await scalar(db, "SELECT purpose FROM auth_tokens WHERE token_hash=:h", h=h) == (
        "ACTIVATION"
    )


# --- login / sesión ---


async def test_login_me_logout(client, db):
    await make_user(db, roles=("SOLICITANTE", "REVISOR"))
    r = await login(client, "Ana@Senasa.gob.pe")
    assert r.status_code == 200
    cookie = r.headers["set-cookie"].lower()
    assert "access_token=" in cookie and "httponly" in cookie
    assert "samesite=lax" in cookie and "path=/api" in cookie
    me = await client.get("/api/auth/me")
    assert me.status_code == 200
    assert me.json()["roles"] == ["REVISOR", "SOLICITANTE"]
    assert me.json()["org_unit"] is None
    out = await client.post("/api/auth/logout")
    assert out.status_code == 204
    client.cookies.clear()
    assert (await client.get("/api/auth/me")).status_code == 401


async def test_me_without_cookie(client, db):
    r = await client.get("/api/auth/me")
    assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHENTICATED"


async def test_login_wrong_password(client, db):
    await make_user(db)
    r = await login(client, password="mala")
    assert r.status_code == 401 and r.json()["error"]["code"] == "INVALID_CREDENTIALS"


async def test_login_lockout(client, db):
    await make_user(db)
    for _ in range(5):
        assert (await login(client, password="mala")).status_code == 401
    r = await login(client)
    assert r.status_code == 423 and r.json()["error"]["code"] == "ACCOUNT_LOCKED"


async def test_login_not_active(client, db):
    await make_user(db, status="PENDING_ACTIVATION")
    r = await login(client)
    assert r.status_code == 403 and r.json()["error"]["code"] == "ACCOUNT_NOT_ACTIVE"
    assert (await login(client, password="mala")).status_code == 401


async def test_disabled_session_rejected(client, db):
    uid = await make_user(db)
    assert (await login(client)).status_code == 200
    async with db() as s:
        await s.execute(text("UPDATE users SET status='DISABLED' WHERE id=:i"), {"i": uid})
        await s.commit()
    assert (await client.get("/api/auth/me")).status_code == 401


# --- recuperación ---


async def test_forgot_and_reset(client, db):
    await make_user(db)
    r = await client.post("/api/auth/password/forgot", json={"email": "ana@senasa.gob.pe"})
    assert r.status_code == 202
    ghost = await client.post("/api/auth/password/forgot", json={"email": "no@senasa.gob.pe"})
    assert ghost.json() == r.json()
    assert await scalar(db, "SELECT count(*) FROM email_outbox") == 1
    token = token_of(await last_link(db, "PASSWORD_RESET"))
    nueva = "OtraClave987"
    ok = await client.post("/api/auth/password/reset", json={"token": token, "password": nueva})
    assert ok.status_code == 204
    again = await client.post("/api/auth/password/reset", json={"token": token, "password": nueva})
    assert again.status_code == 400
    assert (await login(client)).status_code == 401
    assert (await login(client, password=nueva)).status_code == 200


# --- roles, CSRF, rate limit, org units ---


async def test_require_roles(make_app, db):
    app = make_app()
    app.add_api_route(
        "/api/_admin", lambda: {"ok": True}, dependencies=[Depends(require_roles("ADMIN"))]
    )
    await make_user(db, email="ana@senasa.gob.pe")
    await make_user(db, email="root@senasa.gob.pe", roles=("ADMIN",))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers={"Origin": "http://localhost:5173"}
        ) as c:
            await login(c)
            r = await c.get("/api/_admin")
            assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN"
            c.cookies.clear()
            await login(c, "root@senasa.gob.pe")
            assert (await c.get("/api/_admin")).status_code == 200


async def test_csrf_foreign_origin(client, db):
    r = await client.post("/api/auth/logout", headers={"Origin": "http://evil.example"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "CSRF_ORIGIN"
    ok = await client.post("/api/auth/logout", headers={"Origin": "http://localhost:5173"})
    assert ok.status_code == 204


async def test_login_rate_limit(client, db):
    for i in range(10):  # correos distintos: el bloqueo por correo no interviene
        r = await login(client, f"nadie{i}@senasa.gob.pe")
        assert r.status_code == 401
    r = await login(client, "nadie@senasa.gob.pe")
    assert r.status_code == 429 and r.json()["error"]["code"] == "RATE_LIMITED"


async def test_org_units_public(client, db):
    r = await client.get("/api/org-units")
    assert r.status_code == 200
    names = [u["name"] for u in r.json()]
    assert len(names) >= 1 and names == sorted(names)
    uuid.UUID(r.json()[0]["id"])
