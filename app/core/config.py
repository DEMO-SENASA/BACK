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

    @property
    def secure_cookies(self) -> bool:
        if self.cookie_secure is None:
            return self.environment == "production"
        return self.cookie_secure


@lru_cache
def get_settings() -> Settings:
    return Settings()
