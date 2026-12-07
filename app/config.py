from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Service & Auth
    app_env: str = "development"
    app_host: str = "0.0.0.0"
    app_port: int = 8090
    log_level: str = "INFO"
    crawler_api_key: str = "tx-crawler-dev-local-key-change-in-prod"

    # Database & Redis
    database_url: str = "postgresql+asyncpg://crawler:crawler@localhost:5433/talentx_crawler"
    redis_url: str = "redis://localhost:6380/0"

    # AI Provider (supports OpenAI Responses API AND VCodex / OpenAI-compatible /v1/chat/completions)
    openai_api_key: str = ""
    openai_base_url: str = "https://api.vcodex.ai/v1"
    openai_model: str = "qwen/deepseek-v4.1-flash"
    # auto | responses_web_search | chat_completions
    ai_api_mode: str = "auto"
    openai_timeout_seconds: int = Field(default=90, ge=10, le=300)

    # Optional sanctioned web search APIs (for multi-platform LinkedIn/Indeed/Wellfound search with VCodex)
    tavily_api_key: str = ""
    serper_api_key: str = ""
    max_career_job_pages: int = Field(default=8, ge=1, le=25)

    # Crawler behavior & guardrails
    allowed_work_types: str = "Remote,Hybrid"
    include_unknown_work_type: bool = False
    only_tech_roles: bool = True
    max_jobs_per_company: int = Field(default=15, ge=1, le=100)
    max_job_age_days: int = Field(default=45, ge=1, le=365)
    daily_ai_search_cap: int = Field(default=50, ge=0, le=10000)
    company_crawl_cooldown_hours: int = Field(default=24, ge=1, le=720)
    stale_miss_threshold: int = Field(default=2, ge=1, le=10)
    scheduled_crawl_enabled: bool = False
    scheduled_crawl_batch_size: int = Field(default=20, ge=1, le=200)
    ai_web_search_enabled: bool = True

    # Safe HTTP fetcher
    fetch_connect_timeout_seconds: float = Field(default=5.0, gt=0)
    fetch_read_timeout_seconds: float = Field(default=10.0, gt=0)
    fetch_max_bytes: int = Field(default=1_048_576, ge=16_384, le=10_485_760)
    fetch_max_json_bytes: int = Field(default=10_485_760, ge=65_536, le=31_457_280)

    @property
    def allowed_work_type_set(self) -> set[str]:
        parsed = {w.strip().capitalize() for w in self.allowed_work_types.split(",") if w.strip()}
        return parsed or {"Remote", "Hybrid"}

    @property
    def resolved_ai_mode(self) -> str:
        mode = self.ai_api_mode.strip().lower()
        if mode in {"responses_web_search", "chat_completions"}:
            return mode
        if "api.openai.com" in self.openai_base_url.lower():
            return "responses_web_search"
        return "chat_completions"

    @property
    def active_search_provider(self) -> str:
        if self.resolved_ai_mode == "responses_web_search":
            return "openai_web_search"
        if self.tavily_api_key.strip():
            return "tavily+careers"
        if self.serper_api_key.strip():
            return "serper+careers"
        return "careers_crawler_only"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
