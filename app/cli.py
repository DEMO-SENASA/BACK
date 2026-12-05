"""CLI de administración: `activation-link <correo>` y `anonymize` (uv run python -m app.cli)."""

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


async def _anonymize() -> int:
    from app.maintenance.service import anonymize_expired

    engine = create_engine(get_settings().database_url)
    try:
        async with create_session_factory(engine)() as session:
            return await anonymize_expired(session)
    finally:
        await engine.dispose()


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="app.cli")
    sub = parser.add_subparsers(dest="command", required=True)
    link = sub.add_parser("activation-link", help="Genera un enlace de activación (24 h).")
    link.add_argument("email")
    sub.add_parser("anonymize", help="Anonimiza datos personales vencidos (retención).")
    args = parser.parse_args(argv)
    try:
        if args.command == "anonymize":
            print(f"Solicitudes anonimizadas: {asyncio.run(_anonymize())}")
        else:
            print(asyncio.run(_activation_link(args.email)))
    except AppError as exc:
        print(exc.message, file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
