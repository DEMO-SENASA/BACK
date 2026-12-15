from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

_EXAMPLE_SECRETS = {"cambia-este-valor-por-uno-aleatorio"}


class Settings(BaseSettings):
    """Configuración de la aplicación, leída de variables de entorno / `.env`."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
    environment: Literal["local", "test", "production"] = "local"
    cors_origins: list[str] = ["http://localhost:5173"]
    # Origen(es) del FRONT separados por comas; si se define, reemplaza a `cors_origins`.
    front_origin: str | None = None
    # Tamaños máximos de cuerpo (bytes): global y para la importación de vehículos.
    max_body_bytes: int = 1_048_576
    max_upload_bytes: int = 307_200
    # Documentación (/docs, /redoc, /openapi.json): `None` = visible salvo en producción.
    expose_docs: bool | None = None
    # Pool de conexiones (plan gratuito: pocas conexiones).
    db_pool_size: int = 5
    db_max_overflow: int = 2
    timezone: str = "America/Lima"
    jwt_secret: str
    # Vencimiento de sesión: inactividad (se renueva con cada petición) y máximo absoluto.
    session_idle_minutes: int = Field(30, gt=0)
    session_max_hours: int = Field(8, gt=0)
    guest_session_idle_minutes: int = Field(30, gt=0)
    guest_session_max_minutes: int = Field(120, gt=0)
    frontend_base_url: str = "http://localhost:5173"
    audit_ip_salt: str | None = None  # clave del HMAC de IP en auditoría; por defecto JWT_SECRET
    trusted_proxy_hops: int = 0  # proxies de confianza delante de la API (X-Forwarded-For)
    cookie_secure: bool | None = None  # por defecto: True solo en producción

    # Correo: `None` = automático (console en test, smtp contra Mailpit en el resto).
    email_provider: Literal["console", "smtp", "resend"] | None = None
    email_from: str = "SENASA Reservas <no-reply@localhost>"
    smtp_host: str = "localhost"
    smtp_port: int = 1025
    smtp_user: str | None = None
    smtp_password: str | None = None
    smtp_starttls: bool = False
    resend_api_key: str | None = None
    # Enviar los correos al terminar la petición que los encoló; `None` = sí, salvo en test.
    email_dispatch_immediate: bool | None = None
    # Tareas periódicas: `None` = en proceso solo en local.
    jobs_in_process: bool | None = None
    jobs_interval_seconds: int = 30
    jobs_token: str | None = None  # habilita POST /api/internal/run-jobs (cron externo)

    @property
    def allowed_origins(self) -> list[str]:
        if self.front_origin:
            return [o.strip().rstrip("/") for o in self.front_origin.split(",") if o.strip()]
        return self.cors_origins

    @property
    def docs_enabled(self) -> bool:
        if self.expose_docs is None:
            return self.environment != "production"
        return self.expose_docs

    @model_validator(mode="after")
    def _check_sessions(self) -> "Settings":
        if self.session_idle_minutes > self.session_max_hours * 60:
            raise ValueError("SESSION_IDLE_MINUTES no puede superar SESSION_MAX_HOURS")
        if self.guest_session_idle_minutes > self.guest_session_max_minutes:
            raise ValueError(
                "GUEST_SESSION_IDLE_MINUTES no puede superar GUEST_SESSION_MAX_MINUTES"
            )
        return self

    @model_validator(mode="after")
    def _check_production(self) -> "Settings":
        """En producción falla al arrancar si la configuración es insegura."""
        if self.environment != "production":
            return self
        problems: list[str] = []
        if len(self.jwt_secret) < 32 or self.jwt_secret in _EXAMPLE_SECRETS:
            problems.append("JWT_SECRET debe ser aleatorio y de al menos 32 caracteres")
        if not self.jobs_token or len(self.jobs_token) < 32:
            problems.append("JOBS_TOKEN es obligatorio y debe tener al menos 32 caracteres")
        origins = self.allowed_origins
        if not origins or not all(o.startswith("https://") for o in origins):
            problems.append("FRONT_ORIGIN debe definirse y usar solo https")
        if not self.secure_cookies:
            problems.append("COOKIE_SECURE no puede ser falso en producción")
        if self.mail_provider == "console":
            problems.append("EMAIL_PROVIDER no puede ser console en producción")
        if problems:
            raise ValueError("Configuración insegura para producción: " + "; ".join(problems))
        return self

    @property
    def mail_provider(self) -> str:
        return self.email_provider or ("console" if self.environment == "test" else "smtp")

    @property
    def dispatch_immediate(self) -> bool:
        if self.email_dispatch_immediate is None:
            return self.environment != "test"
        return self.email_dispatch_immediate

    @property
    def run_jobs_in_process(self) -> bool:
        if self.jobs_in_process is None:
            return self.environment == "local"
        return self.jobs_in_process

    @property
    def secure_cookies(self) -> bool:
        if self.cookie_secure is None:
            return self.environment == "production"
        return self.cookie_secure


@lru_cache
def get_settings() -> Settings:
    return Settings()
