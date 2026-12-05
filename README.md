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
| `CORS_ORIGINS` | Lista JSON de orígenes permitidos (también valida `Origin` en escrituras) | `["http://localhost:5173"]` |
| `JWT_SECRET` | Secreto para firmar los JWT (obligatorio) | — |
| `ACCESS_TOKEN_MINUTES` | Vigencia de la sesión | `480` |
| `FRONTEND_BASE_URL` | Base de los enlaces de los correos | `http://localhost:5173` |
| `COOKIE_SECURE` | Cookie `Secure`; por defecto solo en `production` | auto |

Genera un secreto: `python -c "import secrets;print(secrets.token_urlsafe(48))"`.

La zona horaria de negocio es `America/Lima`.

## Autenticación

Usuarios internos con correo `@senasa.gob.pe` (dominio en `app_settings.allowed_email_domain`).

- Registro (`POST /api/auth/register`) crea la cuenta `PENDING_ACTIVATION` y encola un correo con
  `{FRONTEND_BASE_URL}/activar?token=...` (vale 24 h). Se activa con `POST /api/auth/activate`.
- Login (`POST /api/auth/login`) deja la cookie `access_token` (JWT HS256, httpOnly, SameSite=Lax,
  path `/api`). El front debe enviar `credentials: "include"`. Las escrituras con `Origin` ajeno
  a `CORS_ORIGINS` se rechazan (`CSRF_ORIGIN`). 5 fallos seguidos bloquean 15 minutos.
- Recuperación: `POST /api/auth/password/forgot` y `/password/reset` (enlace de 1 h).
- Los correos solo se encolan en `email_outbox`; el envío real llega en la Fase 4. En entorno
  `local` el asunto y el enlace se imprimen en el log.
- Roles: `require_roles("ADMIN", ...)` en `app/auth/deps.py`.
- Límite de intentos en memoria por IP (una sola instancia).

### Activar al administrador sembrado

```bash
uv run python -m app.cli activation-link admin@senasa.gob.pe
```

Imprime un enlace de activación; al abrirlo se define la contraseña (obligatoria en ese caso).

## Invitados externos

Quien no tiene correo `@senasa.gob.pe` verifica su correo con un código de 6 dígitos (sin cuenta):

- `POST /api/guest/email-code` envía el código (vence en 10 min; límites: 5 por IP y 3 por correo cada 10 min). Con correo institucional responde 422 `USE_INSTITUTIONAL_LOGIN`.
- `POST /api/guest/verify` valida el código (máx. 5 intentos) y crea la cookie `guest_session` (120 min, httpOnly).
- `GET /api/guest/me` y `POST /api/guest/logout`. Para la Fase 3 usa la dependencia `app.guest.deps.get_guest_email`.

El código se guarda como HMAC-SHA256 con `JWT_SECRET`. En local el código aparece en el log de la API.
Detrás de un proxy (Render) define `TRUSTED_PROXY_HOPS` (normalmente 1) para que los límites usen la IP real del cliente.

## Administración de usuarios

Rutas `/api/admin/users` (solo rol ADMIN): listado con `q`, `role`, `status`, `page`, `page_size`; `PATCH /{id}` (estado, unidad, cargo, teléfono); `PUT /{id}/roles` (SOLICITANTE siempre se conserva); `POST /{id}/activation-link` (reenvía la activación a una cuenta pendiente).
Reglas: no puedes deshabilitarte ni quitarte tu rol ADMIN, y siempre debe quedar un ADMIN activo. Un usuario deshabilitado pierde su sesión en la siguiente petición.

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
  auth/          # registro, activación, login, sesión, recuperación, /org-units
  email/         # cola de correos (email_outbox)
  cli.py         # comandos de administración
  <modulo>/      # futuros: router.py, schemas.py, service.py, models.py
tests/
```

Errores: todas las respuestas de error usan `{"error": {"code", "message", "details"}}`.
