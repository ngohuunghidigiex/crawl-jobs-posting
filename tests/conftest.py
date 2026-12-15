from collections.abc import AsyncIterator

import pytest
import pytest_asyncio
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.config import Settings, get_settings
from app.db import Base, get_db_session
from app.main import create_app


@pytest.fixture
def test_settings() -> Settings:
    return Settings(
        app_env="test",
        crawler_api_key="test-secret-key",
        database_url="sqlite+aiosqlite:///:memory:",
        redis_url="redis://localhost:6399/0",
        openai_api_key="sk-test-dummy",
        openai_base_url="https://api.openai.com/v1",
        openai_model="gpt-4.1-mini",
        ai_api_mode="auto",
        allowed_work_types="Remote,Hybrid",
        include_unknown_work_type=False,
        only_tech_roles=True,
        max_jobs_per_company=15,
        max_job_age_days=45,
        crawl_concurrency=5,
        daily_ai_search_cap=10,
        stale_miss_threshold=2,
        scheduled_crawl_enabled=False,
        tavily_api_key="",
        serper_api_key="",
        exa_api_key="",
        searxng_base_url="",
        agent_browser_enabled=False,
        jina_reader_enabled=False,
        vcodex_web_search_enabled=False,
    )


@pytest_asyncio.fixture
async def db_session() -> AsyncIterator[AsyncSession]:
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    factory = async_sessionmaker(bind=engine, class_=AsyncSession, expire_on_commit=False)
    async with factory() as session:
        yield session

    await engine.dispose()


@pytest_asyncio.fixture
async def api_client(
    db_session: AsyncSession, test_settings: Settings
) -> AsyncIterator[AsyncClient]:
    app = create_app()

    async def override_db():
        yield db_session

    app.dependency_overrides[get_db_session] = override_db
    app.dependency_overrides[get_settings] = lambda: test_settings

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client
