import os

# Debe fijarse antes de importar la app (que lee la configuración al importarse).
os.environ["DATABASE_URL"] = "postgresql+asyncpg://postgres@localhost:5432/reservas_test"
os.environ["ENVIRONMENT"] = "test"

from collections.abc import AsyncIterator  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402

from app.core.config import Settings  # noqa: E402
from app.main import create_app  # noqa: E402


@pytest.fixture
def make_app():
    """Fábrica de apps con la configuración de pruebas (permite sobreescribir campos)."""

    def _make(**overrides) -> FastAPI:
        return create_app(Settings(**overrides))

    return _make


@pytest.fixture
async def client(make_app) -> AsyncIterator[httpx.AsyncClient]:
    app = make_app()
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c
