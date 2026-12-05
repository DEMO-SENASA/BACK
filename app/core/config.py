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


@lru_cache
def get_settings() -> Settings:
    return Settings()
