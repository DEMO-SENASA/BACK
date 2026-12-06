import httpx
import pytest
from pydantic import ValidationError

from app.core.config import Settings

PROD = {
    "environment": "production",
    "jwt_secret": "x" * 40,
    "jobs_token": "t" * 40,
    "front_origin": "https://app.example.com",
    "email_provider": "resend",
}


async def _client(make_app, **overrides):
    app = make_app(**overrides)
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return app, httpx.AsyncClient(transport=transport, base_url="http://test")


async def test_body_over_content_length_returns_413(client):
    r = await client.post("/api/auth/login", content=b"x" * 1_100_000)
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


async def test_chunked_body_over_limit_returns_413(client):
    async def chunks():
        for _ in range(20):
            yield b"x" * 100_000

    r = await client.post("/api/auth/login", content=chunks())
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


async def test_import_over_300kb_returns_413_before_handler(client):
    files = {"file": ("v.xlsx", b"x" * 310_000)}
    r = await client.post("/api/vehicles/import", files=files)
    assert r.status_code == 413
    assert r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"


async def test_import_chunked_over_limit_returns_413(client):
    async def chunks():
        yield b"--b\r\nContent-Disposition: form-data; name=file; filename=v.xlsx\r\n\r\n"
        for _ in range(4):
            yield b"x" * 100_000

    r = await client.post(
        "/api/vehicles/import",
        content=chunks(),
        headers={"Content-Type": "multipart/form-data; boundary=b"},
    )
    assert r.status_code == 413


async def test_security_headers(client):
    r = await client.get("/api/spaces")
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    assert r.headers["x-frame-options"] == "DENY"
    assert r.headers["cross-origin-opener-policy"] == "same-origin"
    assert "frame-ancestors 'none'" in r.headers["content-security-policy"]
    assert r.headers["cache-control"] == "no-store"
    assert "strict-transport-security" not in r.headers


async def test_health_and_template_are_cacheable(client):
    for path in ("/api/health", "/api/vehicles/template"):
        r = await client.get(path)
        assert "cache-control" not in r.headers, path
        assert r.headers["x-content-type-options"] == "nosniff"


async def test_hsts_and_no_docs_in_production(make_app):
    app, c = await _client(make_app, **PROD)
    async with c:
        for path in ("/docs", "/redoc", "/openapi.json"):
            assert (await c.get(path)).status_code == 404
        r = await c.get("/docs")
        assert r.headers["strict-transport-security"].startswith("max-age=31536000")


async def test_docs_available_outside_production(client):
    r = await client.get("/docs")
    assert r.status_code == 200
    assert "content-security-policy" not in r.headers


async def test_cors_only_front_origin(make_app):
    app, c = await _client(make_app, **PROD)
    async with c:
        ok = await c.options(
            "/api/health",
            headers={"Origin": "https://app.example.com", "Access-Control-Request-Method": "GET"},
        )
        assert ok.headers["access-control-allow-origin"] == "https://app.example.com"
        assert ok.headers["access-control-allow-credentials"] == "true"
        bad = await c.options(
            "/api/health",
            headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
        )
        assert "access-control-allow-origin" not in bad.headers


def test_production_config_accepts_valid():
    assert Settings(**PROD).secure_cookies is True


@pytest.mark.parametrize(
    "override",
    [
        {"jwt_secret": "corto"},
        {"jwt_secret": "cambia-este-valor-por-uno-aleatorio"},
        {"jobs_token": None},
        {"jobs_token": "corto"},
        {"front_origin": "http://app.example.com"},
        {"front_origin": None, "cors_origins": ["http://localhost:5173"]},
        {"cookie_secure": False},
        {"email_provider": "console"},
    ],
)
def test_production_config_rejects_weak(override):
    with pytest.raises(ValidationError):
        Settings(database_url="postgresql+asyncpg://x/y", **{**PROD, **override})


async def test_run_jobs_rate_limited(make_app):
    app, c = await _client(make_app, jobs_token="t" * 40)
    async with c:
        codes = [
            (await c.post("/api/internal/run-jobs", headers={"X-Jobs-Token": "mal"})).status_code
            for _ in range(31)
        ]
    assert codes[0] == 401
    assert codes[-1] == 429


async def test_csrf_requires_origin_or_referer(client):
    r = await client.post("/api/auth/logout", headers={"Origin": ""})
    assert r.status_code == 403
    assert r.json()["error"]["code"] == "CSRF_ORIGIN_REQUIRED"


async def test_csrf_referer_fallback(client):
    ok = await client.post(
        "/api/auth/logout", headers={"Origin": "", "Referer": "http://localhost:5173/x?y=1"}
    )
    assert ok.status_code != 403
    bad = await client.post(
        "/api/auth/logout", headers={"Origin": "", "Referer": "http://evil.example/x"}
    )
    assert bad.status_code == 403


async def test_csrf_get_without_origin_and_run_jobs_exempt(client):
    assert (await client.get("/api/health", headers={"Origin": ""})).status_code != 403
    r = await client.post("/api/internal/run-jobs", headers={"Origin": ""})
    assert r.status_code != 403
