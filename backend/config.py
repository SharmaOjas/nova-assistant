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
    evening_start_hour: int = 18
    daily_step_target: int = 8000
    calendar_plan_lead_minutes: int = 15

    # Google Calendar & Gmail OAuth2
    google_calendar_script_url: str = ""
    google_client_id: str = ""
    google_client_secret: str = ""
    google_refresh_token: str = ""
    google_refresh_token_second: str = ""
    google_calendar_id: str = "primary"

    # Phase 2 LLM & Gmail/Follow-up tuning
    llm_provider: str = ""
    llm_api_key: str = ""
    groq_api_key: str = ""
    gemini_api_key: str = ""
    llm_model: str = ""
    gmail_sync_interval_minutes: int = 3
    followup_hours: int = 48

    # Phase 3: Stock Watchlist, Traffic Leave-Now, Hyper-Local Rain/Sky
    stock_watchlist: str = ""
    market_tz: str = "Asia/Kolkata"
    market_open_hhmm: str = "09:15"
    market_close_hhmm: str = "15:30"
    stock_move_pct_threshold: float = 2.0
    stock_rsi_low: float = 30.0
    stock_rsi_high: float = 70.0
    stock_baseline_date: str = "2026-12-29"

    home_lat: float = 19.1360
    home_lon: float = 72.8540
    google_maps_api_key: str = ""
    default_travel_minutes: int = 25

    @property
    def effective_llm_key(self) -> str:
        return (self.llm_api_key or self.groq_api_key or self.gemini_api_key).strip()

    @property
    def effective_llm_provider(self) -> str:
        if self.llm_provider:
            return self.llm_provider.lower().strip()
        key = self.effective_llm_key
        if key.startswith("gsk_"):
            return "groq"
        if key.startswith("AIza"):
            return "gemini"
        if self.gemini_api_key and not self.llm_api_key and not self.groq_api_key:
            return "gemini"
        return "openai"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
