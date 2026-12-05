import os

# Debe fijarse antes de importar la app (que lee la configuración al importarse).
os.environ["DATABASE_URL"] = "postgresql+asyncpg://postgres@localhost:5432/reservas_test"
os.environ["ENVIRONMENT"] = "test"
os.environ["JWT_SECRET"] = "secreto-solo-para-pruebas-0123456789abcdef"

from collections.abc import AsyncIterator  # noqa: E402

import httpx  # noqa: E402
import pytest  # noqa: E402
from fastapi import FastAPI  # noqa: E402
from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine  # noqa: E402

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


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    from app.core.rate_limit import limiter

    limiter.reset()
    yield
    limiter.reset()


DB_URL = "postgresql+asyncpg://postgres@localhost:5432/reservas_test"


@pytest.fixture
async def db():
    engine = create_async_engine(DB_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with factory() as s:
        await s.execute(text("TRUNCATE auth_tokens, email_outbox, user_roles, users CASCADE"))
        # Admin sembrado (pendiente de activar, sin contraseña).
        await s.execute(
            text(
                "WITH u AS (INSERT INTO users (email, full_name) "
                "VALUES ('admin@senasa.gob.pe', 'Administrador') RETURNING id) "
                "INSERT INTO user_roles (user_id, role) "
                "SELECT id, r FROM u, unnest(ARRAY['ADMIN','SOLICITANTE']) r"
            )
        )
        await s.commit()
    yield factory
    await engine.dispose()
