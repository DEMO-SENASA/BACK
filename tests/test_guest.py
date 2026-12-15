import re
from types import SimpleNamespace

import pytest
from sqlalchemy import text

from app.core.client_ip import get_client_ip
from app.core.security import hash_guest_code
from tests.test_auth import scalar

EMAIL = "externo@gmail.com"


async def age_codes(db) -> None:
    """Simula que pasó la espera entre envíos de código."""
    async with db() as s:
        await s.execute(
            text("UPDATE auth_tokens SET created_at = created_at - interval '2 minutes'")
        )
        await s.commit()


async def request_code(client, db, email=EMAIL) -> str:
    await age_codes(db)
    r = await client.post("/api/guest/email-code", json={"email": email})
    assert r.status_code == 202, r.text
    return await scalar(
        db,
        "SELECT payload->>'code' FROM email_outbox WHERE template='GUEST_CODE' "
        "ORDER BY created_at DESC LIMIT 1",
    )


async def test_institutional_email_rejected(client, db):
    r = await client.post("/api/guest/email-code", json={"email": "ana@senasa.gob.pe"})
    assert r.status_code == 422
    assert r.json()["error"]["code"] == "USE_INSTITUTIONAL_LOGIN"


async def test_verify_ok_sets_cookie_and_me(client, db):
    code = await request_code(client, db)
    body = await scalar(db, "SELECT body_text FROM email_outbox WHERE template='GUEST_CODE'")
    assert f"Tu código de verificación es {code}. Vence en 10 minutos." in body
    r = await client.post("/api/guest/verify", json={"email": EMAIL, "code": code})
    assert r.status_code == 200 and r.json()["email"] == EMAIL
    cookie = r.headers["set-cookie"].lower()
    assert "guest_session=" in cookie and "httponly" in cookie and "path=/api" in cookie
    me = await client.get("/api/guest/me")
    assert me.status_code == 200 and me.json()["email"] == EMAIL
    # el código no se reutiliza
    again = await client.post("/api/guest/verify", json={"email": EMAIL, "code": code})
    assert again.status_code == 400


async def test_me_without_session_and_logout(client, db):
    r = await client.get("/api/guest/me")
    assert r.status_code == 401 and r.json()["error"]["code"] == "GUEST_UNAUTHENTICATED"
    code = await request_code(client, db)
    await client.post("/api/guest/verify", json={"email": EMAIL, "code": code})
    assert (await client.post("/api/guest/logout")).status_code == 204
    client.cookies.clear()
    assert (await client.get("/api/guest/me")).status_code == 401


async def test_access_cookie_is_not_guest_session(client, db):
    client.cookies.set("guest_session", "basura")
    assert (await client.get("/api/guest/me")).status_code == 401


async def test_wrong_code_invalidated_at_fifth_attempt(client, db):
    code = await request_code(client, db)
    wrong = "000000" if code != "000000" else "111111"
    for _ in range(5):
        r = await client.post("/api/guest/verify", json={"email": EMAIL, "code": wrong})
        assert r.status_code == 400 and r.json()["error"]["code"] == "CODE_INVALID"
    ok = await client.post("/api/guest/verify", json={"email": EMAIL, "code": code})
    assert ok.status_code == 400


async def test_bad_code_format(client, db):
    r = await client.post("/api/guest/verify", json={"email": EMAIL, "code": "12ab"})
    assert r.status_code == 422


async def test_expired_code(client, db):
    code = await request_code(client, db)
    async with db() as s:
        await s.execute(text("UPDATE auth_tokens SET expires_at = now() - interval '1 minute'"))
        await s.commit()
    r = await client.post("/api/guest/verify", json={"email": EMAIL, "code": code})
    assert r.status_code == 400


async def test_new_code_invalidates_previous(client, db):
    first = await request_code(client, db)
    second = await request_code(client, db)
    if first != second:
        r = await client.post("/api/guest/verify", json={"email": EMAIL, "code": first})
        assert r.status_code == 400
    ok = await client.post("/api/guest/verify", json={"email": EMAIL, "code": second})
    assert ok.status_code == 200


async def test_rate_limit_by_email(client, db):
    for _ in range(3):
        await age_codes(db)
        assert (
            await client.post("/api/guest/email-code", json={"email": EMAIL})
        ).status_code == 202
    await age_codes(db)
    r = await client.post("/api/guest/email-code", json={"email": EMAIL})
    assert r.status_code == 429


async def test_rate_limit_by_ip(client, db):
    for i in range(5):
        r = await client.post("/api/guest/email-code", json={"email": f"u{i}@gmail.com"})
        assert r.status_code == 202
    r = await client.post("/api/guest/email-code", json={"email": "otro@gmail.com"})
    assert r.status_code == 429


async def test_code_hash_is_hmac(client, db):
    import hashlib

    code = await request_code(client, db)
    stored = await scalar(db, "SELECT token_hash FROM auth_tokens WHERE email = :e", e=EMAIL)
    assert stored != hashlib.sha256(code.encode()).hexdigest()
    assert stored != hashlib.sha256(f"{EMAIL}:{code}".encode()).hexdigest()
    secret = "secreto-solo-para-pruebas-0123456789abcdef"
    assert stored == hash_guest_code(secret, EMAIL, code)
    assert re.fullmatch(r"\d{6}", code)


@pytest.mark.parametrize(
    ("hops", "header", "expected"),
    [
        (0, "9.9.9.9", "1.2.3.4"),
        (1, None, "1.2.3.4"),
        (1, "6.6.6.6, 7.7.7.7", "7.7.7.7"),
        (2, "6.6.6.6, 7.7.7.7", "6.6.6.6"),
        (3, "7.7.7.7", "7.7.7.7"),
    ],
)
def test_get_client_ip(hops, header, expected):
    headers = {"x-forwarded-for": header} if header else {}
    request = SimpleNamespace(
        app=SimpleNamespace(
            state=SimpleNamespace(settings=SimpleNamespace(trusted_proxy_hops=hops))
        ),
        headers=headers,
        client=SimpleNamespace(host="1.2.3.4"),
    )
    assert get_client_ip(request) == expected
