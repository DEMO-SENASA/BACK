from datetime import time

import pytest
from sqlalchemy import text

from app.core.errors import AppError
from app.settings.service import SettingsService
from app.spaces.models import Space
from tests.test_auth import login, make_user, scalar

BASE = "/api/admin/settings"


async def as_admin(client, db):
    uid = await make_user(db, "boss@senasa.gob.pe", roles=("SOLICITANTE", "ADMIN"))
    await login(client, "boss@senasa.gob.pe")
    return uid


# --- SettingsService ---


async def test_get_typed_and_missing(db):
    async with db() as s:
        svc = SettingsService(s)
        assert await svc.get("default_open_time") == time(8, 0)
        assert await svc.get("min_advance_minutes") == 1440
        assert await svc.get("sla_business_hours_only") is True
        assert await svc.get("allowed_email_domain") == "senasa.gob.pe"
        with pytest.raises(AppError) as exc:
            await svc.get("nope")
        assert exc.value.code == "SETTING_NOT_FOUND" and exc.value.status_code == 404


async def test_effective_override_vs_global(db):
    async with db() as s:
        await s.execute(
            text("UPDATE spaces SET open_time='09:00', cancel_min_minutes=0 WHERE code='AUD'")
        )
        await s.commit()
        aud = await s.scalar(text("SELECT id FROM spaces WHERE code='AUD'"))
        com = await s.scalar(text("SELECT id FROM spaces WHERE code='COM'"))
        svc = SettingsService(s)
        a, c = await s.get(Space, aud), await s.get(Space, com)
        assert await svc.effective(a, "open_time") == time(9, 0)
        assert await svc.effective(c, "open_time") == time(8, 0)
        assert await svc.effective(a, "close_time") == time(21, 0)
        assert await svc.effective(a, "cancel_min_minutes") == 0  # override 0 no es "sin override"
        assert await svc.effective(c, "cancel_min_minutes") == 180
        assert await svc.hours(a) == (time(9, 0), time(21, 0))


async def test_cache_per_instance(db):
    async with db() as s:
        svc = SettingsService(s)
        assert await svc.get("response_sla_minutes") == 180
        await s.execute(text("UPDATE app_settings SET value='60' WHERE key='response_sla_minutes'"))
        assert await svc.get("response_sla_minutes") == 180  # cacheado
        assert await SettingsService(s).get("response_sla_minutes") == 60


# --- endpoints ---


async def test_settings_auth(client, db):
    assert (await client.get(BASE)).status_code == 401
    await make_user(db)
    await login(client)
    assert (await client.get(BASE)).status_code == 403
    r = await client.put(f"{BASE}/min_advance_minutes", json={"value": 60})
    assert r.status_code == 403


async def test_settings_list_and_put_valid(client, db):
    admin = await as_admin(client, db)
    items = (await client.get(BASE)).json()
    assert len(items) == 10 and [i["key"] for i in items] == sorted(i["key"] for i in items)
    r = await client.put(f"{BASE}/min_advance_minutes", json={"value": 720})
    assert r.status_code == 200
    assert r.json()["value"] == 720 and r.json()["updated_by"] == str(admin)
    r = await client.put(f"{BASE}/default_close_time", json={"value": "20:30"})
    assert r.status_code == 200 and r.json()["value"] == "20:30"
    r = await client.put(f"{BASE}/sla_business_hours_only", json={"value": False})
    assert r.json()["value"] is False
    assert (
        await scalar(db, "SELECT value::text FROM app_settings WHERE key='min_advance_minutes'")
        == "720"
    )
    async with db() as s:
        assert await SettingsService(s).get("default_close_time") == time(20, 30)


@pytest.mark.parametrize(
    ("key", "value"),
    [
        ("default_open_time", "25:00"),
        ("default_open_time", "8:00"),
        ("default_open_time", 8),
        ("default_open_time", "21:00"),  # no puede igualar al cierre
        ("default_close_time", "07:00"),  # ni quedar antes de la apertura
        ("min_advance_minutes", -1),
        ("min_advance_minutes", "60"),
        ("min_advance_minutes", 1.5),
        ("min_advance_minutes", True),
        ("sla_business_hours_only", "true"),
        ("sla_business_hours_only", 1),
        ("allowed_email_domain", "no es dominio"),
    ],
)
async def test_settings_put_invalid(client, db, key, value):
    await as_admin(client, db)
    before = await scalar(db, "SELECT value::text FROM app_settings WHERE key=:k", k=key)
    r = await client.put(f"{BASE}/{key}", json={"value": value})
    assert r.status_code == 422 and r.json()["error"]["code"] == "SETTING_INVALID"
    assert await scalar(db, "SELECT value::text FROM app_settings WHERE key=:k", k=key) == before


async def test_settings_put_unknown_key_and_missing_value(client, db):
    await as_admin(client, db)
    r = await client.put(f"{BASE}/nope", json={"value": 1})
    assert r.status_code == 404 and r.json()["error"]["code"] == "SETTING_NOT_FOUND"
    r = await client.put(f"{BASE}/min_advance_minutes", json={})
    assert r.status_code == 422
