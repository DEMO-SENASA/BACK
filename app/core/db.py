from collections.abc import AsyncIterator

from fastapi import Request
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)
from sqlalchemy.orm import DeclarativeBase


class Base(DeclarativeBase):
    """Base de los modelos ORM."""


# Parámetros de libpq que asyncpg no entiende (Neon los incluye en su URL).
_LIBPQ_ONLY_PARAMS = ("channel_binding", "options", "target_session_attrs")


def normalize_database_url(url: str) -> str:
    """Deja la URL lista para asyncpg: esquema `postgresql+asyncpg` y `sslmode` -> `ssl`."""
    parsed = make_url(url)
    if parsed.drivername in ("postgres", "postgresql", "postgresql+psycopg2"):
        parsed = parsed.set(drivername="postgresql+asyncpg")
    query = dict(parsed.query)
    sslmode = query.pop("sslmode", None)
    if sslmode is not None and "ssl" not in query:
        query["ssl"] = sslmode
    for key in _LIBPQ_ONLY_PARAMS:
        query.pop(key, None)
    return parsed.set(query=query).render_as_string(hide_password=False)


def create_engine(
    database_url: str, pool_size: int | None = None, max_overflow: int | None = None
) -> AsyncEngine:
    if pool_size is None or max_overflow is None:
        from app.core.config import get_settings

        settings = get_settings()
        pool_size = settings.db_pool_size if pool_size is None else pool_size
        max_overflow = settings.db_max_overflow if max_overflow is None else max_overflow
    return create_async_engine(
        normalize_database_url(database_url),
        pool_pre_ping=True,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_recycle=300,  # Neon cierra conexiones inactivas
    )


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker(engine, expire_on_commit=False)


async def get_session(request: Request) -> AsyncIterator[AsyncSession]:
    """Sesión por solicitud; el engine vive en `app.state` (facilita los overrides)."""
    async with request.app.state.session_factory() as session:
        yield session
