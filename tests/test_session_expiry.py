import time
import uuid
from datetime import UTC, datetime, timedelta

import jwt
import pytest
from sqlalchemy import text

from app.core.config import Settings
from app.core.security import issue_session_token
from app.core.session import purge_expired
from tests.test_auth import PASSWORD, last_link, login, make_user, scalar, token_of
from tests.test_guest import EMAIL, request_code

SECRET = "secreto-solo-para-pruebas-0123456789abcdef"
IDLE, MAX = timedelta(minutes=30), timedelta(hours=8)
GIDLE, GMAX = timedelta(minutes=30), timedelta(minutes=120)


def claims_of(token: str) -> dict:
    return jwt.decode(token, SECRET, algorithms=["HS256"], options={"verify_exp": False})


def user_token(uid, *, ago: timedelta = timedelta(0), sid=None, auth_ago=None):
    """Token interno emitido hace `ago` (la sesión empezó hace `auth_ago`, por defecto `ago`)."""
    now = datetime.now(UTC) - ago
    auth = (datetime.now(UTC) - (auth_ago or ago)).timestamp()
    return issue_session_token(
        str(uid), "access", SECRET, IDLE, MAX, sid=sid, auth_time=auth, now=now
    )[0]


def guest_token(*, ago: timedelta = timedelta(0)):
    now = datetime.now(UTC) - ago
    return issue_session_token(
        EMAIL, "guest", SECRET, GIDLE, GMAX, auth_time=now.timestamp(), now=now
    )[0]


async def guest_login(client, db):
    code = await request_code(client, db)
    r = await client.post("/api/guest/verify", json={"email": EMAIL, "code": code})
    assert r.status_code == 200
    return r


def cookie_value(response, name):
    for h in response.headers.get_list("set-cookie"):
        if h.startswith(f"{name}="):
            return h.split(";")[0].split("=", 1)[1]
    return None


async def test_login_sets_claims_and_headers(client, db):
    await make_user(db)
    r = await login(client)
    claims = claims_of(cookie_value(r, "access_token"))
    assert claims["typ"] == "access" and uuid.UUID(claims["sid"])
    assert 29 * 60 < claims["exp"] - time.time() <= 30 * 60
    assert r.headers["x-session-kind"] == "user"
    assert r.headers["x-session-expires-at"].endswith("Z")


async def test_renewal_slides_and_keeps_sid(client, db):
    uid = await make_user(db)
    client.cookies.set("access_token", user_token(uid, ago=timedelta(minutes=20)), path="/api")
    old = claims_of(client.cookies["access_token"])
    r = await client.get("/api/auth/me")
    assert r.status_code == 200
    new = claims_of(cookie_value(r, "access_token"))
    assert new["sid"] == old["sid"] and new["auth_time"] == old["auth_time"]
    assert new["exp"] > old["exp"]
    assert r.headers["x-session-kind"] == "user"


async def test_renewal_capped_at_absolute_max(client, db):
    uid = await make_user(db)
    token = user_token(uid, ago=timedelta(minutes=10), auth_ago=MAX - timedelta(minutes=5))
    client.cookies.set("access_token", token, path="/api")
    r = await client.get("/api/auth/me")
    assert r.status_code == 200
    claims = claims_of(cookie_value(r, "access_token"))
    assert claims["exp"] == int(claims["auth_time"] + MAX.total_seconds())
    assert claims["exp"] - time.time() < 5 * 60 + 2


async def test_no_renew_header(client, db):
    uid = await make_user(db)
    client.cookies.set("access_token", user_token(uid, ago=timedelta(minutes=5)), path="/api")
    r = await client.get("/api/auth/me", headers={"X-Session-Renew": "0"})
    assert r.status_code == 200
    assert "set-cookie" not in r.headers
    assert r.headers["x-session-expires-at"] and r.headers["x-session-kind"] == "user"


async def test_expired_user_token(client, db):
    uid = await make_user(db)
    client.cookies.set("access_token", user_token(uid, ago=timedelta(minutes=31)), path="/api")
    r = await client.get("/api/auth/me")
    assert r.status_code == 401 and r.json()["error"]["code"] == "SESSION_EXPIRED"
    assert "x-session-expires-at" not in r.headers


async def test_legacy_token_is_plain_invalid(client, db):
    uid = await make_user(db)
    now = datetime.now(UTC)
    legacy = jwt.encode(
        {"sub": str(uid), "typ": "access", "iat": now, "exp": now + timedelta(hours=1)},
        SECRET,
        algorithm="HS256",
    )
    client.cookies.set("access_token", legacy, path="/api")
    r = await client.get("/api/auth/me")
    assert r.status_code == 401 and r.json()["error"]["code"] == "UNAUTHENTICATED"


async def test_logout_revokes_user_session(client, db):
    await make_user(db)
    r = await login(client)
    token = cookie_value(r, "access_token")
    assert (await client.post("/api/auth/logout")).status_code == 204
    assert await scalar(db, "SELECT count(*) FROM revoked_sessions") >= 1
    client.cookies.set("access_token", token, path="/api")  # cookie copiada antes del logout
    me = await client.get("/api/auth/me")
    assert me.status_code == 401 and me.json()["error"]["code"] == "UNAUTHENTICATED"
    # idempotente, también sin cookie o con basura
    client.cookies.clear()
    assert (await client.post("/api/auth/logout")).status_code == 204
    client.cookies.set("access_token", "basura", path="/api")
    assert (await client.post("/api/auth/logout")).status_code == 204


async def test_logout_with_expired_token_still_revokes(client, db):
    uid = await make_user(db)
    sid = str(uuid.uuid4())
    client.cookies.set(
        "access_token", user_token(uid, ago=timedelta(hours=1), sid=sid), path="/api"
    )
    assert (await client.post("/api/auth/logout")).status_code == 204
    assert (
        await scalar(db, "SELECT count(*) FROM revoked_sessions WHERE sid=:s", s=uuid.UUID(sid))
        == 1
    )


async def test_password_reset_invalidates_previous_sessions(client, db):
    await make_user(db)
    await login(client)
    assert (await client.get("/api/auth/me")).status_code == 200
    await client.post("/api/auth/password/forgot", json={"email": "ana@senasa.gob.pe"})
    token = token_of(await last_link(db, "PASSWORD_RESET"))
    nueva = "OtraClave987"
    r = await client.post("/api/auth/password/reset", json={"token": token, "password": nueva})
    assert r.status_code == 204
    me = await client.get("/api/auth/me")
    assert me.status_code == 401
    assert (await login(client, password=nueva)).status_code == 200
    assert (await client.get("/api/auth/me")).status_code == 200
    assert PASSWORD != nueva


async def test_guest_verify_headers_and_renewal(client, db):
    r = await guest_login(client, db)
    assert r.headers["x-session-kind"] == "guest"
    claims = claims_of(cookie_value(r, "guest_session"))
    assert 29 * 60 < claims["exp"] - time.time() <= 30 * 60
    me = await client.get("/api/guest/me")
    assert me.status_code == 200 and me.headers["x-session-kind"] == "guest"
    assert claims_of(cookie_value(me, "guest_session"))["sid"] == claims["sid"]
    quiet = await client.get("/api/guest/me", headers={"X-Session-Renew": "0"})
    assert "set-cookie" not in quiet.headers and quiet.headers["x-session-expires-at"]


async def test_expired_guest_token(client, db):
    client.cookies.set("guest_session", guest_token(ago=timedelta(minutes=31)), path="/api")
    r = await client.get("/api/guest/me")
    assert r.status_code == 401 and r.json()["error"]["code"] == "SESSION_EXPIRED"


async def test_guest_logout_revokes(client, db):
    r = await guest_login(client, db)
    token = cookie_value(r, "guest_session")
    assert (await client.post("/api/guest/logout")).status_code == 204
    client.cookies.set("guest_session", token, path="/api")
    me = await client.get("/api/guest/me")
    assert me.status_code == 401 and me.json()["error"]["code"] == "GUEST_UNAUTHENTICATED"


async def test_user_token_is_not_guest_token(client, db):
    uid = await make_user(db)
    client.cookies.set("guest_session", user_token(uid), path="/api")
    assert (await client.get("/api/guest/me")).status_code == 401


async def test_purge_deletes_only_expired(db):
    past, future = datetime.now(UTC) - timedelta(hours=1), datetime.now(UTC) + timedelta(hours=1)
    old, new = uuid.uuid4(), uuid.uuid4()
    async with db() as s:
        await s.execute(
            text("INSERT INTO revoked_sessions (sid, expires_at) VALUES (:a, :p), (:b, :f)"),
            {"a": old, "p": past, "b": new, "f": future},
        )
        await s.commit()
        assert await purge_expired(s) >= 1
    assert await scalar(db, "SELECT count(*) FROM revoked_sessions WHERE sid=:s", s=old) == 0
    assert await scalar(db, "SELECT count(*) FROM revoked_sessions WHERE sid=:s", s=new) == 1
    async with db() as s:
        await s.execute(text("DELETE FROM revoked_sessions WHERE sid=:s"), {"s": new})
        await s.commit()


def test_config_rejects_idle_above_max():
    with pytest.raises(ValueError):
        Settings(session_idle_minutes=500, session_max_hours=8)
    with pytest.raises(ValueError):
        Settings(guest_session_idle_minutes=121)
    with pytest.raises(ValueError):
        Settings(session_idle_minutes=0)
