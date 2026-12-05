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
- Los correos se encolan en `email_outbox` y los envía el despachador (ver «Correo y tareas
  periódicas»). En entorno `local` el asunto, el enlace/código y el destinatario enmascarado se
  imprimen en el log.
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

## Reservas: catálogo, disponibilidad y configuración

Fase 3a (la especificación completa está en `docs/fase-3-reservas.md`). Todo parámetro de negocio sale de `app_settings` (clave global) o del override del espacio (`SettingsService.effective`); no hay constantes en el código. La zona de negocio es `America/Lima` y la BD guarda `timestamptz`; una fecha sin zona en un filtro se interpreta como hora de Lima.

Públicos (sin sesión):
- `GET /api/spaces?service&for=external|internal`: espacios activos con horario y anticipación efectivos.
- `GET /api/activity-types?service`: tipos de actividad activos por prioridad.
- `GET /api/availability?space_id|service&from&to` (máx. 62 días): por horas, `intervals` RESERVED/BLOCKED; estacionamiento, `segments` con `used`/`capacity` (más los bloqueos en `intervals`); hospedaje, `nights` con `free_rooms`/`total_rooms` y `free_room_ids` solo para REVISOR, APROBADOR o ADMIN con sesión. Nunca devuelve datos del solicitante.

Administración:
- ADMIN: `GET /api/admin/settings`, `PUT /api/admin/settings/{key}`; `GET /api/admin/spaces`, `PATCH /api/admin/spaces/{id}`; `GET/POST /api/admin/org-units`, `PATCH /api/admin/org-units/{id}`.
- REVISOR o ADMIN: `GET/POST /api/staff/blocks`, `PATCH/DELETE /api/staff/blocks/{id}`. Un bloqueo que choca con reservas aprobadas se crea igual y responde `affected_requests` (códigos) para reprogramarlas.

Piezas reutilizables: `app/domain/timeutils.py` (validación de horarios, rango de hospedaje, anticipación y plazo de respuesta), `app/spaces/availability.py` (`AvailabilityService`) y `tests/factories.py`. Las pruebas restauran el catálogo en cada test re-ejecutando los seeds de `DB/seed` (el repo DB debe estar junto a BACK).

## Solicitudes (solicitante e invitado)

Módulo `app/requests/`: `schemas.py` (entrada discriminada por `service`), `service.py` (reglas de la especificación §2, reenvío, cancelación, consulta), `workflow.py` (máquina de estados y registro de eventos, reutilizable por el personal) y `emails.py` (correos encolados en la misma transacción).

- Interno: `POST /api/requests`, `GET /api/requests/mine`, `GET|PUT /api/requests/{id}`, `POST /api/requests/{id}/cancel`.
- Invitado (sesión por correo): `POST|GET /api/guest/requests`, `GET|PUT /api/guest/requests/{code}`, `POST /api/guest/requests/{code}/cancel`.
- Seguimiento sin sesión: `GET /api/tracking/{code}?t=` y `POST /api/tracking/{code}/cancel` (token `GUEST_TRACKING` enviado por correo; límite de 30 intentos por 10 minutos y por IP).
- Documentos siempre enmascarados salvo los últimos 3 caracteres; el seguimiento por enlace no devuelve teléfono ni documentos. Las solicitudes anonimizadas muestran `[anonimizado]` y no admiten acciones.

## Flujo del personal, calendario y mantenimiento

Endpoints bajo `/api/staff` (REVISOR, APROBADOR o ADMIN para leer; cada acción exige su rol, ver `docs/fase-3-reservas.md` §4):

- `GET /api/staff/requests` (bandeja: filtros `status`, `service`, `space_id`, `from`, `to`, `q`, `overdue`, `requester_type`; vencidas primero), `GET /api/staff/requests/counters`, `GET /api/staff/requests/{id}` (detalle con `allowed_actions` y `conflicts`).
- Acciones `POST /api/staff/requests/{id}/{start-review|observe|forward|approve|reject|cancel|reschedule}`. Aprobar y reprogramar crean las asignaciones en un SAVEPOINT: si la BD rechaza el cruce o el cupo (23P01) responde 409 `SLOT_UNAVAILABLE` y no cambia nada; un bloqueo da 409 `SLOT_BLOCKED`. En hospedaje se envían `room_ids`.
- `GET /api/staff/calendar?from&to&space_id&service&include_pending` (máx. 62 días).
- Cada acción encola el correo correspondiente en `email_outbox` (nunca al propio actor).

Mantenimiento: `uv run python -m app.cli anonymize` anonimiza los datos personales de solicitudes externas resueltas tras `personal_data_retention_hours` e invalida sus tokens de seguimiento. El programador periódico llega en la Fase 4.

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
  domain/        # enums y reglas de tiempo (timeutils)
  settings/      # app_settings: SettingsService y /admin/settings
  spaces/        # catálogo, disponibilidad, bloqueos y administración de espacios
  requests/      # solicitudes: API del solicitante/invitado, workflow y correos
  org_units/     # administración de unidades orgánicas
  cli.py         # comandos de administración
  <modulo>/      # futuros: router.py, schemas.py, service.py, models.py
tests/
```

Errores: todas las respuestas de error usan `{"error": {"code", "message", "details"}}`.

## Correo y tareas periódicas

Cada correo se renderiza al encolarse (HTML + texto, plantillas Jinja2 en `app/email/templates/`,
una por evento) y se guarda en `email_outbox`. El despachador (`app/email/dispatcher.py`) toma los
pendientes con `FOR UPDATE SKIP LOCKED`, los envía y reintenta con espera de 1, 5, 15, 60 y 360 min;
tras 6 fallos queda `FAILED` sin más reintentos. Un fallo de envío nunca revierte la acción.

| Variable | Descripción | Por defecto |
|---|---|---|
| `EMAIL_PROVIDER` | `console` (solo log), `smtp` o `resend` | `console` en test, `smtp` en el resto |
| `EMAIL_FROM` | Remitente | `SENASA Reservas <no-reply@localhost>` |
| `SMTP_HOST` / `SMTP_PORT` | Servidor SMTP | `localhost` / `1025` (Mailpit) |
| `SMTP_USER` / `SMTP_PASSWORD` | Credenciales (opcionales) | — |
| `SMTP_STARTTLS` | Activa STARTTLS | `false` |
| `RESEND_API_KEY` | Clave de Resend (si `EMAIL_PROVIDER=resend`) | — |
| `JOBS_IN_PROCESS` | Bucle de tareas dentro de la API | `true` solo en local |
| `JOBS_INTERVAL_SECONDS` | Cada cuánto despacha el bucle | `30` |
| `JOBS_TOKEN` | Habilita `POST /api/internal/run-jobs` | — (sin valor: 404) |

**Local con Mailpit**: `mailpit --smtp 127.0.0.1:1025 --listen 127.0.0.1:8025` y abre
http://localhost:8025. Con `ENVIRONMENT=local` la API despacha sola cada 30 s.

**Tareas** (idempotentes): alertas de plazo al personal (`STAFF_SLA_ALERT`, a ≤30 min y vencido),
recordatorio 24 h antes de la reserva (`REQUEST_REMINDER`) y anonimización por retención. Las
alertas, recordatorios y anonimización corren cada 5 min; el despacho, en cada vuelta.

**Hosting gratuito (el servicio se duerme)**: define `JOBS_TOKEN`, pon `JOBS_IN_PROCESS=false` y
programa un cron externo cada 5 min:

```bash
curl -X POST https://<api>/api/internal/run-jobs -H "X-Jobs-Token: $JOBS_TOKEN"
```

Responde un resumen (`sla_alerts`, `reminders`, `anonymized`, `emails_sent`). También hay CLI:
`uv run python -m app.cli run-jobs` (una vez) y `uv run python -m app.cli worker` (bucle).

**Enlaces**: personal `…/gestion/solicitudes/{id}`; internos `…/app/solicitudes/{id}`; externos
`…/seguimiento/{código}?t={token}` (token de seguimiento nuevo en cada correo; vence en
`end_at` + retención).
