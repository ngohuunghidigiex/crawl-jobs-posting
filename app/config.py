from datetime import UTC, datetime, timedelta, timezone, tzinfo
from functools import lru_cache
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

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
    llm_max_retries: int = Field(default=2, ge=0, le=5)

    # Optional sanctioned web search APIs (for multi-platform LinkedIn/Indeed/Wellfound search with VCodex)
    tavily_api_key: str = ""
    serper_api_key: str = ""
    exa_api_key: str = ""
    searxng_base_url: str = ""
    multi_search_providers: bool = True
    max_career_job_pages: int = Field(default=8, ge=1, le=25)

    # Layer 2D-5: VCodex native `/v1/responses` with `web_search` + `web_extractor` (`X-VCodex-Cache: no-store`)
    vcodex_web_search_enabled: bool = True
    vcodex_web_search_model: str = "qwen/qwen3.8-flash"
    vcodex_web_search_timeout_seconds: float = Field(default=75.0, ge=15.0, le=180.0)
    vcodex_web_search_max_urls: int = Field(default=4, ge=1, le=8)

    # Layer 2B: Headless Chromium SPA renderer via `vercel-labs/agent-browser` CLI
    agent_browser_enabled: bool = True
    agent_browser_bin: str = "agent-browser"
    agent_browser_executable_path: str = ""
    agent_browser_args: str = "--no-sandbox,--disable-dev-shm-usage"
    agent_browser_timeout_seconds: float = Field(default=25.0, ge=5.0, le=90.0)
    agent_browser_concurrency: int = Field(default=2, ge=1, le=6)
    agent_browser_max_pages_per_company: int = Field(default=4, ge=1, le=15)

    # Layer 2C: Optional Jina Reader (`r.jina.ai`) markdown fallback for JS/anti-bot career pages
    jina_reader_enabled: bool = True
    jina_reader_timeout_seconds: float = Field(default=15.0, ge=3.0, le=60.0)
    jina_api_key: str = ""

    # Crawler behavior, concurrency & cost guardrails
    allowed_work_types: str = "Remote,Hybrid"
    include_unknown_work_type: bool = False
    only_tech_roles: bool = True
    max_jobs_per_company: int = Field(default=15, ge=1, le=100)
    max_job_age_days: int = Field(default=45, ge=1, le=365)
    crawl_concurrency: int = Field(default=5, ge=1, le=20)
    per_company_timeout_seconds: int = Field(default=120, ge=15, le=600)
    daily_ai_search_cap: int = Field(default=400, ge=0, le=10000)
    company_crawl_cooldown_hours: int = Field(default=24, ge=1, le=720)
    stale_miss_threshold: int = Field(default=2, ge=1, le=10)
    stale_job_max_unseen_days: int = Field(default=14, ge=1, le=180)
    auto_feature_remote_tech: bool = False

    # Nightly automation (GMT+7 default: 01:00-06:00 Asia/Ho_Chi_Minh)
    scheduled_crawl_enabled: bool = True
    scheduled_crawl_mode: str = "ATS_FIRST"  # ATS_FIRST | ALL_PLATFORMS
    scheduled_crawl_batch_size: int = Field(default=50, ge=1, le=500)
    scheduled_crawl_timezone: str = "Asia/Ho_Chi_Minh"
    scheduled_crawl_start_hour: int = Field(default=1, ge=0, le=23)
    scheduled_crawl_end_hour: int = Field(default=6, ge=0, le=23)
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
    def is_vcodex_web_search_active(self) -> bool:
        return bool(
            self.vcodex_web_search_enabled
            and self.ai_web_search_enabled
            and self.openai_api_key.strip()
            and "vcodex.ai" in self.openai_base_url.lower()
            and self.resolved_ai_mode == "chat_completions"
        )

    @property
    def configured_search_providers(self) -> list[str]:
        providers: list[str] = []
        if self.tavily_api_key.strip():
            providers.append("tavily")
        if self.serper_api_key.strip():
            providers.append("serper")
        if self.exa_api_key.strip():
            providers.append("exa")
        if self.searxng_base_url.strip():
            providers.append("searxng")
        if self.is_vcodex_web_search_active:
            providers.append("vcodex_native")
        return providers

    @property
    def active_search_provider(self) -> str:
        if self.resolved_ai_mode == "responses_web_search":
            return "openai_web_search"
        providers = self.configured_search_providers
        if providers:
            active = providers if self.multi_search_providers else [providers[0]]
            return "+".join([*active, "careers"])
        return "careers_crawler_only"

    @property
    def resolved_schedule_mode(self) -> str:
        mode = self.scheduled_crawl_mode.strip().upper()
        return mode if mode in {"ATS_FIRST", "ALL_PLATFORMS"} else "ATS_FIRST"

    def schedule_tzinfo(self) -> tzinfo:
        tz_name = (self.scheduled_crawl_timezone or "Asia/Ho_Chi_Minh").strip()
        try:
            return ZoneInfo(tz_name)
        except ZoneInfoNotFoundError:
            if tz_name in {"Asia/Ho_Chi_Minh", "Asia/Saigon", "ICT", "GMT+7", "UTC+7"}:
                return timezone(timedelta(hours=7))
            return UTC

    def is_within_schedule_window(self, now: datetime | None = None) -> bool:
        """Check whether current local time in scheduled_crawl_timezone falls within [start_hour, end_hour)."""
        start = self.scheduled_crawl_start_hour
        end = self.scheduled_crawl_end_hour
        if start == end:
            # Equal start/end means 24/7 window
            return True
        ref = now or datetime.now(UTC)
        if ref.tzinfo is None:
            ref = ref.replace(tzinfo=UTC)
        local_hour = ref.astimezone(self.schedule_tzinfo()).hour
        if start < end:
            return start <= local_hour < end
        # Wrap-around overnight window (e.g. 23:00 -> 05:00)
        return local_hour >= start or local_hour < end

    @property
    def schedule_window_label(self) -> str:
        tz_name = (self.scheduled_crawl_timezone or "Asia/Ho_Chi_Minh").strip()
        if self.scheduled_crawl_start_hour == self.scheduled_crawl_end_hour:
            return f"00:00-24:00 {tz_name}"
        return f"{self.scheduled_crawl_start_hour:02d}:00-{self.scheduled_crawl_end_hour:02d}:00 {tz_name}"


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    return Settings()
