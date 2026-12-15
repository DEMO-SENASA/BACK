import os

# Debe fijarse antes de importar la app (que lee la configuración al importarse).
os.environ["DATABASE_URL"] = "postgresql+asyncpg://postgres@localhost:5432/reservas_test"
os.environ["ENVIRONMENT"] = "test"
os.environ["JWT_SECRET"] = "secreto-solo-para-pruebas-0123456789abcdef"

from collections.abc import AsyncIterator  # noqa: E402
from pathlib import Path  # noqa: E402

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
        async with httpx.AsyncClient(
            transport=transport,
            base_url="http://test",
            headers={"Origin": "http://localhost:5173"},
        ) as c:
            yield c


@pytest.fixture(autouse=True)
def _reset_rate_limiter():
    from app.core.rate_limit import limiter

    limiter.reset()
    yield
    limiter.reset()


DB_URL = "postgresql+asyncpg://postgres@localhost:5432/reservas_test"

# Catálogo (parámetros, unidades, espacios, tipos de actividad): se restaura en cada prueba
# re-ejecutando los seeds del repo DB, así ninguna prueba que lo modifique contamina a otra.
SEED_DIR = Path(__file__).resolve().parents[2] / "DB" / "seed"
CATALOG_SEEDS = (
    "001_settings.sql",
    "002_org_units.sql",
    "003_spaces.sql",
    "004_activity_types.sql",
)
_seed_sql: str | None = None


def _catalog_sql() -> str:
    global _seed_sql
    if _seed_sql is None:
        _seed_sql = "\n".join((SEED_DIR / name).read_text() for name in CATALOG_SEEDS)
    return _seed_sql


@pytest.fixture
async def db():
    engine = create_async_engine(DB_URL)
    factory = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.connect() as conn:
        await conn.execute(
            text(
                "TRUNCATE auth_tokens, login_attempts, revoked_sessions, email_outbox, request_assignments, request_events, "
                "request_guests, reservation_requests, space_blocks, app_settings, "
                "user_roles, users, spaces, org_units, activity_types CASCADE"
            )
        )
        raw = await conn.get_raw_connection()
        await raw.driver_connection.execute(_catalog_sql())  # varias sentencias
        # Admin sembrado (pendiente de activar, sin contraseña).
        await conn.execute(
            text(
                "WITH u AS (INSERT INTO users (email, full_name) "
                "VALUES ('admin@senasa.gob.pe', 'Administrador') RETURNING id) "
                "INSERT INTO user_roles (user_id, role) "
                "SELECT id, r FROM u, unnest(ARRAY['ADMIN','SOLICITANTE']) r"
            )
        )
        await conn.commit()
    yield factory
    await engine.dispose()
