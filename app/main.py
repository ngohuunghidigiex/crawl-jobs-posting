import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI

from app.api import companies, crawl, health, jobs
from app.config import get_settings
from app.db import close_engine


@asynccontextmanager
async def lifespan(app: FastAPI):
    settings = get_settings()
    logging.basicConfig(level=settings.log_level)
    yield
    await close_engine()


def create_app() -> FastAPI:
    app = FastAPI(
        title="TalentX Job Crawler API",
        version="0.1.0",
        description=(
            "Standalone background AI & Direct-ATS job posting crawler service for TalentX. "
            "Deduplicates companies by (company_id, domain, linkedin_url) and outputs CSV-equivalent job postings."
        ),
        lifespan=lifespan,
    )
    app.include_router(health.router)
    app.include_router(companies.router)
    app.include_router(crawl.router)
    app.include_router(jobs.router)
    return app


app = create_app()
