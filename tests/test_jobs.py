from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta

import httpx
from sqlalchemy import text

from app.core.config import Settings
from app.jobs.service import run_all, send_reminders, send_sla_alerts
from app.main import create_app
from tests.factories import make_request
from tests.test_auth import make_user, scalar
from tests.test_email import FakeSender
from tests.test_requests import EXTERNAL, as_guest, auditorium_body, post
from tests.test_staff import act, staff

NOW = datetime.now(UTC)


async def rows(db, template):
    async with db() as s:
        res = await s.execute(
            text(
                "SELECT to_email::text, payload->>'stage', payload->>'link', body_html "
                "FROM email_outbox WHERE template = :t ORDER BY to_email"
            ),
            {"t": template},
        )
        return [tuple(r) for r in res]


async def test_sla_alerts_by_stage_and_recipients(db):
    owner = await make_user(db, email="dueno@senasa.gob.pe")
    await make_user(db, email="rev1@senasa.gob.pe", roles=("REVISOR",))
    await make_user(db, email="rev2@senasa.gob.pe", roles=("REVISOR",))
    await make_user(db, email="apr@senasa.gob.pe", roles=("APROBADOR",))
    await make_user(db, email="off@senasa.gob.pe", status="DISABLED", roles=("REVISOR",))
    soon = NOW + timedelta(minutes=20)
    h = timedelta(hours=1)
    await make_request(
        db, owner, "AUD", NOW + 48 * h, NOW + 49 * h, status="PENDIENTE", due_at=soon
    )
    await make_request(db, owner, "COM", NOW + 50 * h, NOW + 51 * h, service="COMEDOR",
                       status="EN_REVISION", due_at=NOW - timedelta(minutes=5))  # fmt: skip
    await make_request(db, owner, "AUD", NOW + 52 * h, NOW + 53 * h, status="DERIVADA", due_at=soon)
    await make_request(db, owner, "AUD", NOW + 54 * h, NOW + 55 * h, status="PENDIENTE",
                       due_at=NOW + 2 * h)  # fmt: skip

    async with db() as s:
        assert await send_sla_alerts(s, NOW) == 5  # 2 solicitudes x 2 revisores + 1 aprobador
    async with db() as s:
        assert await send_sla_alerts(s, NOW) == 0  # deduplicado
    got = await rows(db, "STAFF_SLA_ALERT")
    assert sorted((t, st) for t, st, *_ in got) == sorted(
        [("rev1@senasa.gob.pe", "por_vencer"), ("rev2@senasa.gob.pe", "por_vencer"),
         ("rev1@senasa.gob.pe", "vencida"), ("rev2@senasa.gob.pe", "vencida"),
         ("apr@senasa.gob.pe", "por_vencer")]
    )  # fmt: skip
    assert all("/gestion/solicitudes/" in link for _, _, link, _ in got)

    # 31 min después la "por vencer" pasa a "vencida": un correo nuevo por revisor/aprobador
    async with db() as s:
        assert await send_sla_alerts(s, NOW + timedelta(minutes=31)) == 3
    async with db() as s:
        assert await send_sla_alerts(s, NOW + timedelta(minutes=32)) == 0


async def test_reminder_sent_once(db):
    owner = await make_user(db)
    h = timedelta(hours=1)
    rid, code = await make_request(db, owner, "AUD", NOW + 24 * h, NOW + 27 * h)
    await make_request(db, owner, "AUD", NOW + 30 * h, NOW + 31 * h)  # fuera de ventana
    await make_request(db, owner, "AUD", NOW + 24 * h, NOW + 27 * h, status="PENDIENTE")
    async with db() as s:
        assert await send_reminders(s, NOW) == 1
    async with db() as s:
        assert await send_reminders(s, NOW + timedelta(minutes=10)) == 0
    [(to, _, link, html)] = await rows(db, "REQUEST_REMINDER")
    assert to == "ana@senasa.gob.pe" and f"/app/solicitudes/{rid}" in link and code in html


async def test_run_all_summary_and_dispatch(db):
    owner = await make_user(db)
    await make_request(db, owner, "AUD", NOW + timedelta(hours=24), NOW + timedelta(hours=26))
    sender = FakeSender()
    summary = await run_all(db, sender, NOW)
    assert summary == {"sla_alerts": 0, "reminders": 1, "anonymized": 0, "emails_sent": 1}
    assert sender.sent[0][0] == "ana@senasa.gob.pe"
    assert (await run_all(db, sender, NOW, periodic=False)) == {"emails_sent": 0} | {
        "sla_alerts": 0, "reminders": 0, "anonymized": 0}  # fmt: skip


@asynccontextmanager
async def app_client(**settings):
    app = create_app(Settings(**settings))
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield app, c


async def test_run_jobs_endpoint_auth(db):
    async with app_client() as (_, c):  # sin jobs_token configurado
        assert (
            await c.post("/api/internal/run-jobs", headers={"X-Jobs-Token": "x"})
        ).status_code == 404
    async with app_client(jobs_token="token-de-prueba") as (_, c):
        assert (await c.post("/api/internal/run-jobs")).status_code == 401
        bad = await c.post("/api/internal/run-jobs", headers={"X-Jobs-Token": "otro"})
        assert bad.status_code == 401
        ok = await c.post("/api/internal/run-jobs", headers={"X-Jobs-Token": "token-de-prueba"})
        assert ok.status_code == 200
        assert set(ok.json()) == {"sla_alerts", "reminders", "anonymized", "emails_sent"}


async def test_lifespan_loop_only_when_enabled(db):
    async with app_client() as (app, _):
        assert app.state.jobs_task is None  # en test no arranca
    async with app_client(jobs_in_process=True, jobs_interval_seconds=3600) as (app, _):
        task = app.state.jobs_task
        assert task is not None and not task.done()
    assert task.cancelled() or task.done()


async def test_guest_mails_carry_valid_tracking_link(client, db):
    as_guest(client)
    r = await post(client, await auditorium_body(db) | EXTERNAL, "/api/guest/requests")
    assert r.status_code == 201, r.text
    code, rid = r.json()["code"], r.json()["id"]
    client.cookies.clear()
    await staff(client, db, "rev@senasa.gob.pe", "REVISOR")
    assert (await act(client, rid, "observe", reason="Falta el oficio")).status_code == 200
    [(to, _, link, html)] = await rows(db, "REQUEST_OBSERVED")
    assert to == "externo@gmail.com"
    assert link.startswith(f"http://localhost:5173/seguimiento/{code}?t=") and link in html
    assert "Ley 29733" in html
    client.cookies.clear()
    t = await client.get(f"/api/tracking/{code}", params={"t": link.split("?t=")[1]})
    assert t.status_code == 200 and t.json()["code"] == code
    assert (
        await scalar(db, "SELECT count(*) FROM auth_tokens WHERE purpose = 'GUEST_TRACKING'") == 2
    )
