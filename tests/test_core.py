import httpx
from fastapi import FastAPI
from pydantic import BaseModel

from app.core.errors import AppError


async def test_health_ok(client):
    r = await client.get("/api/health")
    assert r.status_code == 200
    assert r.json() == {"status": "ok", "database": "ok"}


async def test_health_db_caida(make_app):
    app = make_app(database_url="postgresql+asyncpg://postgres@localhost:1/inexistente")
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://test", headers={"Origin": "http://localhost:5173"}
        ) as c:
            r = await c.get("/api/health")
    assert r.status_code == 503
    assert r.json() == {"status": "degraded", "database": "error"}


class _Body(BaseModel):
    nombre: str


def _app_con_rutas(make_app) -> FastAPI:
    app = make_app()

    @app.get("/api/_error")
    async def _error():
        raise AppError("CASO_X", "Mensaje de prueba.", status_code=409, details={"a": 1})

    @app.post("/api/_validar")
    async def _validar(body: _Body):
        return body

    @app.get("/api/_boom")
    async def _boom():
        raise RuntimeError("secreto interno")

    return app


async def _cliente(app):
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    return httpx.AsyncClient(
        transport=transport, base_url="http://test", headers={"Origin": "http://localhost:5173"}
    )


async def test_app_error(make_app):
    async with await _cliente(_app_con_rutas(make_app)) as c:
        r = await c.get("/api/_error")
    assert r.status_code == 409
    assert r.json() == {
        "error": {"code": "CASO_X", "message": "Mensaje de prueba.", "details": {"a": 1}}
    }


async def test_validacion_422(make_app):
    async with await _cliente(_app_con_rutas(make_app)) as c:
        r = await c.post("/api/_validar", json={})
    assert r.status_code == 422
    err = r.json()["error"]
    assert err["code"] == "VALIDATION_ERROR"
    assert err["message"] == "Hay datos inválidos en la solicitud."
    assert err["details"][0]["campo"] == "body.nombre"
    assert "mensaje" in err["details"][0]


async def test_error_no_controlado_500(make_app):
    async with await _cliente(_app_con_rutas(make_app)) as c:
        r = await c.get("/api/_boom")
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "INTERNAL_ERROR"
    assert "secreto" not in r.text
