import asyncio

from sqlalchemy import text

from app.core.rate_limit import limiter
from app.jobs.service import run_all
from app.maintenance.service import anonymize_expired
from tests.test_auth import scalar
from tests.test_email import FakeSender
from tests.test_guest import EMAIL, age_codes, request_code


def verify(client, code, email=EMAIL):
    return client.post("/api/guest/verify", json={"email": email, "code": code})


def wrong_of(code):
    return "000000" if code != "000000" else "111111"


async def test_concurrent_wrong_codes_count_exactly_five(client, db):
    code = await request_code(client, db)
    res = await asyncio.gather(*[verify(client, wrong_of(code)) for _ in range(10)])
    assert all(r.status_code == 400 for r in res)
    row = await scalar(db, "SELECT attempts FROM auth_tokens")
    assert row == 5
    assert await scalar(db, "SELECT used_at IS NOT NULL FROM auth_tokens") is True
    assert (await verify(client, code)).status_code == 400


async def test_concurrent_correct_codes_open_one_session(client, db):
    code = await request_code(client, db)
    res = await asyncio.gather(verify(client, code), verify(client, code))
    assert sorted(r.status_code for r in res) == [200, 400]


async def test_daily_cap_blocks_send_and_verify(client, db):
    code = await request_code(client, db)
    async with db() as s:
        await s.execute(text("UPDATE auth_tokens SET attempts = 20, used_at = now()"))
        await s.commit()
    await age_codes(db)
    r = await client.post("/api/guest/email-code", json={"email": EMAIL})
    assert r.status_code == 429 and "Intenta nuevamente mañana" in r.json()["error"]["message"]
    assert (await verify(client, code)).status_code == 429


async def test_resend_wait_of_60_seconds(client, db):
    await request_code(client, db)
    r = await client.post("/api/guest/email-code", json={"email": EMAIL})
    assert r.status_code == 429
    assert r.json()["error"]["message"] == "Espera un minuto antes de pedir otro código."
    await age_codes(db)
    assert (await client.post("/api/guest/email-code", json={"email": EMAIL})).status_code == 202


async def test_limiter_key_ignores_plus_tag_and_case(client, db):
    for i in range(3):
        await age_codes(db)
        email = f"Externo+{i}@gmail.com"
        assert (
            await client.post("/api/guest/email-code", json={"email": email})
        ).status_code == 202
    await age_codes(db)
    r = await client.post("/api/guest/email-code", json={"email": "externo+x@gmail.com"})
    assert r.status_code == 429
    limiter.reset()


async def test_login_attempts_purged_by_jobs(db):
    # El trigger fija updated_at en cada UPDATE: se inserta ya con la fecha deseada.
    async with db() as s:
        await s.execute(
            text(
                "INSERT INTO login_attempts (email, ip_hash, failed_count, window_started_at, "
                "updated_at, locked_until) VALUES "
                "('a@x.com','h1',1,now(), now() - interval '25 hours', NULL), "
                "('b@x.com','h2',1,now(), now() - interval '25 hours', now() + interval '1 hour'), "
                "('c@x.com','h3',1,now(), now(), NULL)"
            )
        )
        await s.commit()
    await run_all(db, FakeSender())
    left = await scalar(db, "SELECT string_agg(email, ',' ORDER BY email) FROM login_attempts")
    assert left == "b@x.com,c@x.com"


async def test_old_guest_codes_purged(client, db):
    await request_code(client, db)
    async with db() as s:
        await s.execute(text("UPDATE auth_tokens SET created_at = now() - interval '100 hours'"))
        await s.execute(text("UPDATE email_outbox SET created_at = now() - interval '100 hours'"))
        await s.commit()
    async with db() as s:
        await anonymize_expired(s)
    assert await scalar(db, "SELECT count(*) FROM auth_tokens") == 0
    sql = "SELECT count(*) FROM email_outbox WHERE template='GUEST_CODE' AND purged_at IS NULL"
    assert await scalar(db, sql) == 0
