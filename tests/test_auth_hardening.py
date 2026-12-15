"""Endurecimiento de auth: registro sin contraseña, bloqueo por (correo, IP), sesión y JWT."""

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta

import httpx
import jwt
import pytest
from sqlalchemy import text

from app import cli
from tests.test_auth import (
    PASSWORD,
    login,
    make_user,
    register_body,
    scalar,
    token_of,
)
from tests.test_session_expiry import SECRET, cookie_value, user_token


@pytest.fixture
async def proxied(make_app):
    """Cliente con un proxy de confianza: la IP se simula con X-Forwarded-For."""
    app = make_app(trusted_proxy_hops=1)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"Origin": "http://localhost:5173"},
        ) as c:
            yield c


async def login_from(client, ip, email="ana@senasa.gob.pe", password=PASSWORD):
    return await client.post(
        "/api/auth/login",
        json={"email": email, "password": password},
        headers={"X-Forwarded-For": ip},
    )


# --- registro / activación ---


async def test_reregister_pending_changes_nothing(client, db):
    token = token_of(await cli._activation_link("admin@senasa.gob.pe"))
    before = await scalar(
        db,
        "SELECT full_name || coalesce(password_hash, '-') FROM users WHERE email=:e",
        e="admin@senasa.gob.pe",
    )
    body = await register_body(db, email="admin@senasa.gob.pe", full_name="Atacante Total")
    assert (await client.post("/api/auth/register", json=body)).status_code == 202
    after = await scalar(
        db,
        "SELECT full_name || coalesce(password_hash, '-') FROM users WHERE email=:e",
        e="admin@senasa.gob.pe",
    )
    assert before == after
    roles = await scalar(
        db,
        "SELECT string_agg(role, ',' ORDER BY role) FROM user_roles ur "
        "JOIN users u ON u.id = ur.user_id WHERE u.email='admin@senasa.gob.pe'",
    )
    assert roles == "ADMIN,SOLICITANTE"
    # el token anterior sigue válido y el nuevo también
    assert await scalar(db, "SELECT count(*) FROM auth_tokens WHERE used_at IS NULL") == 2
    no_pwd = await client.post("/api/auth/activate", json={"token": token})
    assert no_pwd.status_code == 422
    ok = await client.post("/api/auth/activate", json={"token": token, "password": PASSWORD})
    assert ok.status_code == 204
    assert (await login(client, "admin@senasa.gob.pe")).status_code == 200
    # al activar se invalidan los demás enlaces de activación
    assert await scalar(db, "SELECT count(*) FROM auth_tokens WHERE used_at IS NULL") == 0


async def test_register_disabled_account_does_nothing(client, db):
    await make_user(db, status="DISABLED")
    body = await register_body(db, email="ana@senasa.gob.pe")
    assert (await client.post("/api/auth/register", json=body)).status_code == 202
    assert await scalar(db, "SELECT count(*) FROM email_outbox") == 0


# --- bloqueo por (correo, IP) ---


async def test_lock_is_per_ip(proxied, db):
    await make_user(db)
    for _ in range(5):
        assert (await login_from(proxied, "1.1.1.1", password="mala")).status_code == 401
    locked = await login_from(proxied, "1.1.1.1")
    assert locked.status_code == 423 and locked.json()["error"]["code"] == "ACCOUNT_LOCKED"
    assert "minutes_remaining" in locked.json()["error"]["details"]
    assert (await login_from(proxied, "2.2.2.2")).status_code == 200


async def test_success_clears_pair(proxied, db):
    await make_user(db)
    for _ in range(3):
        await login_from(proxied, "1.1.1.1", password="mala")
    assert (await login_from(proxied, "1.1.1.1")).status_code == 200
    assert await scalar(db, "SELECT count(*) FROM login_attempts") == 0


async def test_unknown_email_locks_like_existing(proxied, db):
    for _ in range(5):
        r = await login_from(proxied, "1.1.1.1", email="nadie@senasa.gob.pe", password="mala")
        assert r.status_code == 401
    r = await login_from(proxied, "1.1.1.1", email="nadie@senasa.gob.pe", password="mala")
    assert r.status_code == 423 and r.json()["error"]["code"] == "ACCOUNT_LOCKED"


async def test_concurrent_failures_are_counted(proxied, db):
    await make_user(db)
    rs = await asyncio.gather(*[login_from(proxied, "1.1.1.1", password="mala") for _ in range(10)])
    assert all(r.status_code in (401, 423) for r in rs)
    count = await scalar(db, "SELECT failed_count FROM login_attempts")
    assert count >= 5
    assert await scalar(db, "SELECT locked_until > now() FROM login_attempts") is True


async def test_global_cap_per_account(proxied, db):
    await make_user(db)
    async with db() as s:
        for i in range(10):
            await s.execute(
                text(
                    "INSERT INTO login_attempts (email, ip_hash, failed_count) "
                    "VALUES ('ana@senasa.gob.pe', :ip, 5)"
                ),
                {"ip": f"h{i}"},
            )
        await s.commit()
    r = await login_from(proxied, "9.9.9.9")
    assert r.status_code == 423 and r.json()["error"]["code"] == "ACCOUNT_LOCKED"


async def test_window_resets_after_expiry(proxied, db):
    await make_user(db)
    for _ in range(4):
        await login_from(proxied, "1.1.1.1", password="mala")
    async with db() as s:
        await s.execute(
            text("UPDATE login_attempts SET window_started_at = now() - interval '16 minutes'")
        )
        await s.commit()
    await login_from(proxied, "1.1.1.1", password="mala")
    assert await scalar(db, "SELECT failed_count FROM login_attempts") == 1


# --- sesión y JWT ---


async def test_no_renewal_for_disabled_user(client, db):
    uid = await make_user(db)
    client.cookies.set("access_token", user_token(uid, ago=timedelta(minutes=20)), path="/api")
    async with db() as s:
        await s.execute(text("UPDATE users SET status='DISABLED' WHERE id=:i"), {"i": uid})
        await s.commit()
    r = await client.get("/api/auth/me")
    assert r.status_code == 401
    assert cookie_value(r, "access_token") is None and "x-session-kind" not in r.headers


async def test_no_renewal_after_sessions_valid_after(client, db):
    uid = await make_user(db)
    client.cookies.set("access_token", user_token(uid, ago=timedelta(minutes=20)), path="/api")
    async with db() as s:
        await s.execute(
            text("UPDATE users SET sessions_valid_after = now() WHERE id=:i"), {"i": uid}
        )
        await s.commit()
    r = await client.get("/api/auth/me")
    assert r.status_code == 401
    assert cookie_value(r, "access_token") is None and "x-session-kind" not in r.headers
    # el usuario opcional (200 sin usuario) tampoco renueva
    assert "x-session-kind" not in (await client.get("/api/spaces")).headers


@pytest.mark.parametrize("missing", ["sid", "auth_time", "iat", "sub", "typ"])
async def test_token_missing_claims_rejected(client, db, missing):
    uid = await make_user(db)
    now = int(time.time())
    claims = {
        "sub": str(uid),
        "typ": "access",
        "sid": str(uuid.uuid4()),
        "auth_time": float(now),
        "iat": now,
        "exp": now + 600,
    }
    del claims[missing]
    client.cookies.set("access_token", jwt.encode(claims, SECRET, algorithm="HS256"), path="/api")
    r = await client.get("/api/auth/me")
    assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHENTICATED"


async def test_revocation_uses_max_of_auth_time_and_exp(client, db):
    uid = await make_user(db)
    now = datetime.now(UTC)
    sid = str(uuid.uuid4())
    # exp posterior a auth_time + máximo (8 h): la revocación debe cubrir hasta exp
    claims = {
        "sub": str(uid),
        "typ": "access",
        "sid": sid,
        "auth_time": (now - timedelta(hours=9)).timestamp(),
        "iat": int(now.timestamp()),
        "exp": int((now + timedelta(hours=3)).timestamp()),
    }
    token = jwt.encode(claims, SECRET, algorithm="HS256")
    client.cookies.set("access_token", token, path="/api")
    assert (await client.post("/api/auth/logout")).status_code == 204
    exp = await scalar(db, "SELECT expires_at FROM revoked_sessions WHERE sid=:s", s=uuid.UUID(sid))
    assert exp > now + timedelta(hours=2)
    client.cookies.set("access_token", token, path="/api")
    assert (await client.get("/api/auth/me")).status_code == 401


# --- correos ASCII ---


@pytest.mark.parametrize(
    ("path", "extra"),
    [("/api/auth/login", {"password": "x"}), ("/api/auth/password/forgot", {})],
)
async def test_non_ascii_local_part_rejected(client, db, path, extra):
    r = await client.post(path, json={"email": "anа@senasa.gob.pe", **extra})  # «а» cirílica
    assert r.status_code == 422


async def test_non_ascii_local_part_rejected_in_register(client, db):
    body = await register_body(db, email="anа@senasa.gob.pe")
    assert (await client.post("/api/auth/register", json=body)).status_code == 422
