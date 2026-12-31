"""Application configuration loaded from environment variables."""

from functools import lru_cache
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", env_file_encoding="utf-8", extra="ignore")

    turso_database_url: str = ":memory:"
    turso_auth_token: str = ""
    nova_api_key: str = ""

    timezone: str = "Asia/Kolkata"
    night_start_hour: int = 0
    night_end_hour: int = 7
    calendar_plan_lead_minutes: int = 15

    # Phase 1 Calendar integration (Apps Script URL OR OAuth2 refresh token)
    google_calendar_script_url: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    google_refresh_token: str = ""
    google_calendar_id: str = "primary"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
