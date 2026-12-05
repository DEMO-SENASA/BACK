# ReservaEspacios SENASA — Backend

API REST (FastAPI + SQLAlchemy async) del sistema de reserva de espacios.

## Requisitos

- Python 3.12 o superior (el repo fija 3.13 en `.python-version`)
- [uv](https://docs.astral.sh/uv/)
- PostgreSQL 17 en local (las migraciones viven en el repo `DB`)

## Puesta en marcha

```bash
uv sync
cp .env.example .env
uv run uvicorn app.main:app --reload
```

Documentación interactiva: http://localhost:8000/docs · Salud: `GET /api/health`.

## Variables de entorno

| Variable | Descripción | Por defecto |
|---|---|---|
| `DATABASE_URL` | URL async, `postgresql+asyncpg://usuario@host:5432/bd` | (obligatoria) |
| `ENVIRONMENT` | `local`, `test` o `production` | `local` |
| `CORS_ORIGINS` | Lista JSON de orígenes permitidos | `["http://localhost:5173"]` |

La zona horaria de negocio es `America/Lima`.

## Pruebas y calidad

Las pruebas usan la base `reservas_test` (PostgreSQL real, debe existir).

```bash
uv run ruff check . && uv run ruff format --check . && uv run pytest -q
```

## Estructura

```
app/
  main.py        # create_app(): routers bajo /api, CORS, errores
  core/          # config, db (engine/sesión/Base), errors (AppError)
  health/        # GET /api/health
  <modulo>/      # futuros: router.py, schemas.py, service.py, models.py
tests/
```

Errores: todas las respuestas de error usan `{"error": {"code", "message", "details"}}`.
