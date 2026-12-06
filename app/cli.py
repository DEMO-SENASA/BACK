"""CLI de operación: `activation-link`, `create-admin`, `anonymize`, `run-jobs`, `worker`."""

import argparse
import asyncio
import sys

from app.auth import service
from app.core.config import get_settings
from app.core.db import create_engine, create_session_factory
from app.core.errors import AppError


async def _activation_link(email: str) -> str:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    try:
        async with create_session_factory(engine)() as session:
            return await service.create_activation_link(session, settings, email)
    finally:
        await engine.dispose()


async def _create_admin(email: str, name: str) -> str:
    settings = get_settings()
    engine = create_engine(settings.database_url)
    try:
        async with create_session_factory(engine)() as session:
            await service.create_admin(session, email, name)
            return await service.create_activation_link(session, settings, email)
    finally:
        await engine.dispose()


async def _anonymize() -> int:
    from app.maintenance.service import anonymize_expired

    engine = create_engine(get_settings().database_url)
    try:
        async with create_session_factory(engine)() as session:
            return await anonymize_expired(session)
    finally:
        await engine.dispose()


async def _run_jobs() -> dict[str, int]:
    from app.email.sender import build_sender
    from app.jobs.service import run_all

    settings = get_settings()
    engine = create_engine(settings.database_url)
    try:
        return await run_all(create_session_factory(engine), build_sender(settings))
    finally:
        await engine.dispose()


async def _worker() -> None:
    from app.core.logging import configure_logging
    from app.email.sender import build_sender
    from app.jobs.runner import run_forever

    settings = get_settings()
    configure_logging(settings)
    engine = create_engine(settings.database_url)
    try:
        await run_forever(
            create_session_factory(engine), build_sender(settings), settings.jobs_interval_seconds
        )
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    link = sub.add_parser("activation-link", help="Genera un enlace de activación (24 h).")
    link.add_argument("email")
    admin = sub.add_parser("create-admin", help="Crea el primer ADMIN (pendiente de activar).")
    admin.add_argument("--email", required=True)
    admin.add_argument("--name", required=True)
    sub.add_parser("anonymize", help="Anonimiza datos personales vencidos (retención).")
    sub.add_parser("run-jobs", help="Ejecuta una vez las tareas periódicas y el envío de correos.")
    sub.add_parser("worker", help="Bucle de tareas periódicas (proceso aparte).")
    args = parser.parse_args(argv)
    try:
        if args.command == "anonymize":
            print(f"Solicitudes anonimizadas: {asyncio.run(_anonymize())}")
        elif args.command == "run-jobs":
            print(asyncio.run(_run_jobs()))
        elif args.command == "worker":
            try:
                asyncio.run(_worker())
            except KeyboardInterrupt:
                pass
        elif args.command == "create-admin":
            print(asyncio.run(_create_admin(args.email, args.name)))
        else:
            print(asyncio.run(_activation_link(args.email)))
    except AppError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
