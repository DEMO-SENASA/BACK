from functools import lru_cache
from typing import Literal

from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Configuración de la aplicación, leída de variables de entorno / `.env`."""

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str
    environment: Literal["local", "test", "production"] = "local"
    cors_origins: list[str] = ["http://localhost:5173"]
    timezone: str = "America/Lima"
    jwt_secret: str
    access_token_minutes: int = 480
    frontend_base_url: str = "http://localhost:5173"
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
    # Tareas periódicas: `None` = en proceso solo en local.
    jobs_in_process: bool | None = None
    jobs_interval_seconds: int = 30
    jobs_token: str | None = None  # habilita POST /api/internal/run-jobs (cron externo)

    @property
    def mail_provider(self) -> str:
        return self.email_provider or ("console" if self.environment == "test" else "smtp")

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
