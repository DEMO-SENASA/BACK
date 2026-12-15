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
| `SESSION_IDLE_MINUTES` | Cierre de sesión interna por inactividad (cada petición renueva) | `30` |
| `SESSION_MAX_HOURS` | Duración máxima absoluta de la sesión interna | `8` |
| `GUEST_SESSION_IDLE_MINUTES` | Inactividad de la sesión de invitado | `30` |
| `GUEST_SESSION_MAX_MINUTES` | Duración máxima de la sesión de invitado | `120` |
| `FRONTEND_BASE_URL` | Base de los enlaces de los correos | `http://localhost:5173` |
| `COOKIE_SECURE` | Cookie `Secure`; por defecto solo en `production` | auto |

Genera un secreto: `python -c "import secrets;print(secrets.token_urlsafe(48))"`.

La zona horaria de negocio es `America/Lima`.

## Autenticación

Usuarios internos con correo `@senasa.gob.pe` (dominio en `app_settings.allowed_email_domain`).

- Registro (`POST /api/auth/register`) crea la cuenta `PENDING_ACTIVATION` y encola un correo con
  `{FRONTEND_BASE_URL}/activar?token=...` (vale 24 h). Se activa con `POST /api/auth/activate`.
- Sesión: cada petición autenticada renueva la cookie (inactividad) sin pasar del máximo absoluto; las
  respuestas llevan `X-Session-Expires-At` y `X-Session-Kind`. `X-Session-Renew: 0` consulta sin renovar.
  Vencida: 401 `SESSION_EXPIRED`. El logout revoca el `sid` (tabla `revoked_sessions`, se purga en los jobs)
  y restablecer la contraseña invalida las sesiones previas (`users.sessions_valid_after`).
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

**Ítems y vehículos (fase 6)**: cada solicitud por horas guarda sus espacios en `request_items` (el primero es el principal y se refleja en `requested_space_id`/`requested_units`). Entrada por servicio:

- `AUDITORIO`: `space_id?` y `parking?: {spaces_count, vehicles: [{plate, description?}]}` (estacionamiento adicional, también para invitados; mismo horario).
- `COCINA`/`COMEDOR` (solo internos): `space_ids: uuid[]` (1–2 distintos de cocina/comedor); `service` queda `COCINA` si incluye la cocina, si no `COMEDOR`.
- `ESTACIONAMIENTO` (solo internos): `spaces_count` y `vehicles?`.
- Placas: se normalizan a mayúsculas sin espacios (`^[A-Z0-9-]{5,10}$`, 422 «Placa inválida»); no pueden superar las plazas.
- Cada ítem se valida (horario, capacidad, bloqueos, disponibilidad) y los errores traen `details.space_code`. Salidas: `items[]` en listados y detalle; `vehicles[]` solo con sesión (no en `/api/tracking`). Al aprobar o reprogramar se crea una asignación por ítem en una sola transacción.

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

### Aprobación directa (ADMIN)

ADMIN puede ejecutar toda acción de REVISOR y APROBADOR, y además aprobar desde `PENDIENTE` y
`EN_REVISION` sin derivar. Esa aprobación queda en el historial con `meta.direct = true`
(`"Aprobación directa por administrador"`). Nadie gestiona su propia solicitud.

## Importar vehículos desde Excel

- `GET /api/vehicles/template`: plantilla `.xlsx` (pública).
- `POST /api/vehicles/import` (multipart, campo `file`; sesión interna o de invitado, 10/min por IP):
  devuelve `{vehicles, errors}` sin guardar el archivo. Solo `.xlsx` de hasta 256 KB y 20 filas;
  se inspecciona el ZIP (entradas, tamaño descomprimido, sin macros) antes de leerlo con openpyxl
  (+ defusedxml). Errores: 413 `FILE_TOO_LARGE`, 415 `FILE_TYPE_INVALID`, 422 `FILE_INVALID` /
  `TOO_MANY_ROWS`.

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

**Envío inmediato**: `enqueue_email` anota el id del correo en la petición en curso y, al terminar la
respuesta (ya confirmada la transacción), `ImmediateEmailMiddleware` lo envía en segundo plano
(`dispatch_ids`, que reclama por id solo filas `PENDING` con `SKIP LOCKED`). Si falla, la fila queda
para el bucle. Se desactiva con `EMAIL_DISPATCH_IMMEDIATE=false` (por defecto: activo, salvo en test).
Los correos de solicitudes listan todos los espacios (con plazas) y, para solicitante y personal, las placas.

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

## Endurecimiento y producción

- **Cuerpos**: máximo 1 MB por petición y 300 KB en `POST /api/vehicles/import` (`MAX_BODY_BYTES`, `MAX_UPLOAD_BYTES`); también se corta la lectura de cuerpos chunked. Respuesta 413 `PAYLOAD_TOO_LARGE`.
- **Cabeceras**: `nosniff`, `Referrer-Policy: no-referrer`, `X-Frame-Options: DENY`, COOP, CSP `default-src 'none'`, `Cache-Control: no-store` en `/api` (salvo `/api/health` y `/api/vehicles/template`) y HSTS solo con `ENVIRONMENT=production`.
- **Docs** (`/docs`, `/redoc`, `/openapi.json`): desactivadas en producción (`EXPOSE_DOCS` para forzar).
- **CORS/CSRF**: `FRONT_ORIGIN` (lista separada por comas; reemplaza a `CORS_ORIGINS`), con credenciales, métodos y cabeceras explícitos.
- **Validación al arrancar** (`ENVIRONMENT=production`): falla si `JWT_SECRET` <32 o es el de ejemplo, `JOBS_TOKEN` falta o <32, `FRONT_ORIGIN` no es https, `COOKIE_SECURE=false` o `EMAIL_PROVIDER=console`.
- **Logs**: solo correos enmascarados; el enlace/código de invitado se imprime únicamente con `ENVIRONMENT=local`.

### Límites de intentos (por IP, en memoria)

| Ruta | Límite |
|---|---|
| `POST /api/auth/login` | 10 / 60 s (más 5 fallos seguidos bloquean 15 min la cuenta) |
| `POST /api/auth/register` | 10 / 10 min |
| `POST /api/auth/activate` | 20 / 10 min |
| `POST /api/auth/password/forgot` | 5 / 10 min |
| `POST /api/auth/password/reset` | 20 / 10 min |
| `POST /api/guest/email-code` | 5 / 10 min por IP y 3 / 10 min por correo |
| `POST /api/guest/verify` | 20 / 10 min (y 5 intentos por código) |
| `GET /api/tracking/{code}` y cancelar | 30 / 10 min |
| `POST /api/vehicles/import` | 10 / 60 s |
| `POST /api/internal/run-jobs` | 30 / 60 s |

### Uvicorn detrás de un proxy (Render)

```bash
uvicorn app.main:app --host 0.0.0.0 --port $PORT --proxy-headers --forwarded-allow-ips='*'
```

Fija `TRUSTED_PROXY_HOPS` con el número de proxies de confianza entre el cliente y la API (Vercel → Render: mídelo con una petición real; la IP aplicada se toma contando desde la derecha de `X-Forwarded-For`). Con 0 se usa la IP del socket y todos los clientes compartirían el mismo límite.

## Despliegue en Render

Arquitectura: FRONT en Vercel (rewrite `/api/*` → Render, mismo origen), API en Render, BD en Neon, correo por Resend.

1. **BD (Neon)**: crea el proyecto y aplica las migraciones desde tu máquina con `DB/scripts/migrate.sh` apuntando a la URL de Neon. La API acepta la URL tal cual (`postgresql://…?sslmode=require`): la normaliza a `postgresql+asyncpg` con `ssl=require` y descarta `channel_binding`.
2. **Blueprint**: en Render, *New → Blueprint* y elige este repo; lee `render.yaml` (plan free, `ENVIRONMENT=production`, `EMAIL_PROVIDER=resend`, `TRUSTED_PROXY_HOPS=1`, `JWT_SECRET` y `JOBS_TOKEN` generados).
3. **Variables a completar** (marcadas `sync: false`): `DATABASE_URL`, `FRONT_ORIGIN` y `FRONTEND_BASE_URL` (ambas `https://<app>.vercel.app`), `RESEND_API_KEY`, `EMAIL_FROM`. Pool opcional: `DB_POOL_SIZE` (5) y `DB_MAX_OVERFLOW` (2).
4. **Primer administrador** (Render → *Shell*):
   ```bash
   uv run python -m app.cli create-admin --email nombre@senasa.gob.pe --name "Nombre Apellido"
   ```
   Crea el usuario con roles ADMIN y SOLICITANTE, sin contraseña, e imprime el enlace de activación (24 h); ábrelo para definir la contraseña. Si ya hay un admin sembrado pendiente, usa `activation-link <correo>`.
5. **Verificar**: `curl -i https://<app>.vercel.app/api/health` → 200; las respuestas llevan `X-Content-Type-Options`, `Strict-Transport-Security` y `X-Frame-Options`; `https://<render>/docs` responde 404.
6. **Tareas periódicas**: en GitHub → *Settings → Secrets and variables → Actions* crea `JOBS_TOKEN` (el valor generado en Render) y `API_BASE_URL` (el dominio de Vercel, sin barra final). El workflow `.github/workflows/jobs.yml` llama cada 5 min a `POST /api/internal/run-jobs` (y despierta el servicio); pruébalo con *Run workflow*.
7. **`TRUSTED_PROXY_HOPS`**: empieza en 1; mídelo con una petición real (ver sección anterior) y ajústalo.

CI (`.github/workflows/ci.yml`) solo ejecuta `ruff check` y `ruff format --check`; las pruebas corren en local contra Postgres real (requieren las migraciones del repo DB).

## Correo con Resend

1. Crea una cuenta en resend.com y una API key (`RESEND_API_KEY`).
2. `EMAIL_FROM` con formato `SENASA Reservas <reservas@tu-dominio>`. Mientras no haya dominio verificado (pendiente), usa `onboarding@resend.dev` y Resend **solo entrega a la cuenta dueña**: sirve para probar, no para usuarios reales.
3. Con el dominio verificado (registros SPF/DKIM en el DNS), actualiza `EMAIL_FROM` y redespliega.
