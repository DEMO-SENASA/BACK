import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app.admin_users.router import router as admin_users_router
from app.auth.router import org_units_router
from app.auth.router import router as auth_router
from app.core.config import Settings, get_settings
from app.core.csrf import CsrfOriginMiddleware
from app.core.db import create_engine, create_session_factory
from app.core.errors import register_error_handlers
from app.core.logging import configure_logging
from app.email.sender import build_sender
from app.guest.router import router as guest_router
from app.health.router import router as health_router
from app.jobs.router import router as jobs_router
from app.jobs.runner import run_forever
from app.org_units.router import router as admin_org_units_router
from app.requests.router import guest_router as guest_requests_router
from app.requests.router import router as requests_router
from app.requests.router import tracking_router
from app.settings.router import router as settings_router
from app.spaces.admin_router import blocks_router, spaces_router
from app.spaces.router import router as catalog_router
from app.staff.router import calendar_router as staff_calendar_router
from app.staff.router import router as staff_requests_router


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        engine = create_engine(settings.database_url)
        app.state.engine = engine
        app.state.session_factory = create_session_factory(engine)
        app.state.email_sender = build_sender(settings)
        app.state.jobs_task = None
        if settings.run_jobs_in_process:
            app.state.jobs_task = asyncio.create_task(
                run_forever(
                    app.state.session_factory,
                    app.state.email_sender,
                    settings.jobs_interval_seconds,
                )
            )
        yield
        if app.state.jobs_task is not None:
            app.state.jobs_task.cancel()
            await asyncio.gather(app.state.jobs_task, return_exceptions=True)
        await engine.dispose()

    app = FastAPI(title="ReservaEspacios SENASA API", lifespan=lifespan)
    app.state.settings = settings

    app.add_middleware(CsrfOriginMiddleware, allowed_origins=settings.cors_origins)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    register_error_handlers(app)

    # Módulos futuros: app/<modulo>/{router,schemas,service,models}.py
    app.include_router(health_router, prefix="/api")
    app.include_router(auth_router, prefix="/api")
    app.include_router(org_units_router, prefix="/api")
    app.include_router(guest_router, prefix="/api")
    app.include_router(admin_users_router, prefix="/api")
    app.include_router(catalog_router, prefix="/api")
    app.include_router(settings_router, prefix="/api")
    app.include_router(spaces_router, prefix="/api")
    app.include_router(blocks_router, prefix="/api")
    app.include_router(admin_org_units_router, prefix="/api")
    app.include_router(requests_router, prefix="/api")
    app.include_router(guest_requests_router, prefix="/api")
    app.include_router(tracking_router, prefix="/api")
    app.include_router(staff_requests_router, prefix="/api")
    app.include_router(staff_calendar_router, prefix="/api")
    app.include_router(jobs_router, prefix="/api")
    return app


app = create_app()
