import pytest

from app import cli
from app.core.db import create_engine, normalize_database_url


def test_normalize_neon_url():
    url = "postgresql://u:p%40ss@ep-x.neon.tech/db?sslmode=require&channel_binding=require"
    assert normalize_database_url(url) == (
        "postgresql+asyncpg://u:p%40ss@ep-x.neon.tech/db?ssl=require"
    )


def test_normalize_keeps_asyncpg_url():
    url = "postgresql+asyncpg://postgres@localhost:5432/reservas_dev"
    assert normalize_database_url(url) == url


def test_normalize_postgres_scheme_and_explicit_ssl():
    out = normalize_database_url("postgres://u:p@h/db?sslmode=require&ssl=verify-full")
    assert out == "postgresql+asyncpg://u:p@h/db?ssl=verify-full"


def test_engine_pool_settings():
    engine = create_engine("postgresql://u:p@h/db?sslmode=require", pool_size=3, max_overflow=1)
    assert engine.pool.size() == 3
    assert engine.url.query == {"ssl": "require"}


@pytest.fixture
def cli_env(monkeypatch):
    from tests.conftest import DB_URL

    monkeypatch.setenv("DATABASE_URL", DB_URL)
    monkeypatch.setenv("JWT_SECRET", "x" * 40)
    from app.core.config import get_settings

    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_create_admin_cli(db, cli_env, capsys):
    assert cli.main(["create-admin", "--email", "Nuevo@senasa.gob.pe", "--name", "Nuevo"]) == 0
    assert "/activar?token=" in capsys.readouterr().out
    # Repetir falla: ya existe.
    assert cli.main(["create-admin", "--email", "nuevo@senasa.gob.pe", "--name", "Nuevo"]) == 1
