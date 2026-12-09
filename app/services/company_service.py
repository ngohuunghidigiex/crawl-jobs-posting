from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models import CrawledJob, CrawlerCompany, CrawlerCompanyMapping, utc_now
from app.normalization import (
    extract_canonical_domain,
    extract_linkedin_slug,
    normalize_company_name,
)
from app.schemas import (
    CompanyDeleteResponse,
    CompanyDetailItem,
    CompanySyncItem,
    CompanySyncResponse,
    CompanySyncResultItem,
)


async def sync_companies(
    session: AsyncSession, items: list[CompanySyncItem]
) -> CompanySyncResponse:
    """
    Idempotently sync TalentX companies into deduplicated CrawlerCompany entities.

    Resolution order (strict anti-duplicate company guarantee):
    1. Existing `company_id` mapping (exact TalentX sales_lead.id)
    2. Matching `canonical_domain` (stripped website domain, excluding generic/social domains)
    3. Matching `linkedin_slug` (canonical /company/<slug>)
    4. Matching `apollo_account_id` or `apollo_organization_id` in existing mappings
    Otherwise, create a brand-new CrawlerCompany.
    """
    results: list[CompanySyncResultItem] = []
    created = 0
    updated = 0
    merged_existing = 0

    for item in items:
        cid = item.company_id.strip()
        company_name = item.company_name.strip()
        norm_name = normalize_company_name(company_name) or company_name.lower()[:255]
        domain = extract_canonical_domain(item.website)
        linkedin_slug = extract_linkedin_slug(item.linkedin_url)
        apollo_acc = item.apollo_account_id.strip() if item.apollo_account_id and item.apollo_account_id.strip() else None
        apollo_org = item.apollo_organization_id.strip() if item.apollo_organization_id and item.apollo_organization_id.strip() else None

        existing_mapping = await session.get(CrawlerCompanyMapping, cid)
        if existing_mapping is not None:
            company = await session.get(CrawlerCompany, existing_mapping.crawler_company_id)
            assert company is not None
            await _enrich_company_fields(
                session, company, company_name, norm_name, item.website, domain, item.linkedin_url, linkedin_slug
            )
            existing_mapping.talentx_company_name = company_name
            if apollo_acc:
                existing_mapping.apollo_account_id = apollo_acc
            if apollo_org:
                existing_mapping.apollo_organization_id = apollo_org
            existing_mapping.updated_at = utc_now()
            updated += 1
            results.append(
                CompanySyncResultItem(
                    company_id=cid,
                    crawler_company_id=company.id,
                    action="UPDATED",
                    canonical_domain=company.canonical_domain,
                    linkedin_slug=company.linkedin_slug,
                )
            )
            continue

        # Try matching an existing canonical entity via strong identity keys
        matched_company, merged_by = await _find_existing_company(
            session, domain=domain, linkedin_slug=linkedin_slug, apollo_acc=apollo_acc, apollo_org=apollo_org
        )

        if matched_company is not None:
            await _enrich_company_fields(
                session,
                matched_company,
                company_name,
                norm_name,
                item.website,
                domain,
                item.linkedin_url,
                linkedin_slug,
            )
            mapping = CrawlerCompanyMapping(
                company_id=cid,
                crawler_company_id=matched_company.id,
                apollo_account_id=apollo_acc,
                apollo_organization_id=apollo_org,
                talentx_company_name=company_name,
                is_primary=False,
            )
            session.add(mapping)
            await session.flush()
            merged_existing += 1
            results.append(
                CompanySyncResultItem(
                    company_id=cid,
                    crawler_company_id=matched_company.id,
                    action="MERGED_EXISTING",
                    merged_by=merged_by,
                    canonical_domain=matched_company.canonical_domain,
                    linkedin_slug=matched_company.linkedin_slug,
                )
            )
            continue

        # Create brand-new canonical company + primary mapping
        new_company = CrawlerCompany(
            company_name=company_name,
            normalized_name=norm_name,
            website=item.website.strip() if item.website and item.website.strip() else None,
            canonical_domain=domain,
            linkedin_url=item.linkedin_url.strip() if item.linkedin_url and item.linkedin_url.strip() else None,
            linkedin_slug=linkedin_slug,
        )
        session.add(new_company)
        await session.flush()

        mapping = CrawlerCompanyMapping(
            company_id=cid,
            crawler_company_id=new_company.id,
            apollo_account_id=apollo_acc,
            apollo_organization_id=apollo_org,
            talentx_company_name=company_name,
            is_primary=True,
        )
        session.add(mapping)
        await session.flush()
        created += 1
        results.append(
            CompanySyncResultItem(
                company_id=cid,
                crawler_company_id=new_company.id,
                action="CREATED",
                canonical_domain=new_company.canonical_domain,
                linkedin_slug=new_company.linkedin_slug,
            )
        )

    await session.commit()
    return CompanySyncResponse(
        total=len(items),
        created=created,
        updated=updated,
        merged_existing=merged_existing,
        items=results,
    )


async def _find_existing_company(
    session: AsyncSession,
    *,
    domain: str | None,
    linkedin_slug: str | None,
    apollo_acc: str | None,
    apollo_org: str | None,
) -> tuple[CrawlerCompany | None, str | None]:
    if domain:
        stmt = select(CrawlerCompany).where(CrawlerCompany.canonical_domain == domain)
        found = (await session.execute(stmt)).scalar_one_or_none()
        if found is not None:
            return found, "canonical_domain"

    if linkedin_slug:
        stmt = select(CrawlerCompany).where(CrawlerCompany.linkedin_slug == linkedin_slug)
        found = (await session.execute(stmt)).scalar_one_or_none()
        if found is not None:
            return found, "linkedin_slug"

    if apollo_acc:
        stmt = select(CrawlerCompanyMapping).where(
            CrawlerCompanyMapping.apollo_account_id == apollo_acc
        )
        mapping = (await session.execute(stmt)).scalars().first()
        if mapping is not None:
            found = await session.get(CrawlerCompany, mapping.crawler_company_id)
            if found is not None:
                return found, "apollo_account_id"

    if apollo_org:
        stmt = select(CrawlerCompanyMapping).where(
            CrawlerCompanyMapping.apollo_organization_id == apollo_org
        )
        mapping = (await session.execute(stmt)).scalars().first()
        if mapping is not None:
            found = await session.get(CrawlerCompany, mapping.crawler_company_id)
            if found is not None:
                return found, "apollo_organization_id"

    return None, None


async def _enrich_company_fields(
    session: AsyncSession,
    company: CrawlerCompany,
    company_name: str,
    norm_name: str,
    website: str | None,
    domain: str | None,
    linkedin_url: str | None,
    linkedin_slug: str | None,
) -> None:
    if company_name and not company.company_name:
        company.company_name = company_name
        company.normalized_name = norm_name

    if website and website.strip() and not company.website:
        company.website = website.strip()

    # Only backfill canonical_domain / linkedin_slug if no other company already owns them
    if domain and not company.canonical_domain:
        conflict = (
            await session.execute(
                select(CrawlerCompany.id).where(CrawlerCompany.canonical_domain == domain)
            )
        ).scalar_one_or_none()
        if conflict is None:
            company.canonical_domain = domain

    if linkedin_url and linkedin_url.strip() and not company.linkedin_url:
        company.linkedin_url = linkedin_url.strip()

    if linkedin_slug and not company.linkedin_slug:
        conflict = (
            await session.execute(
                select(CrawlerCompany.id).where(CrawlerCompany.linkedin_slug == linkedin_slug)
            )
        ).scalar_one_or_none()
        if conflict is None:
            company.linkedin_slug = linkedin_slug

    company.updated_at = utc_now()


async def list_companies(
    session: AsyncSession, limit: int = 50, offset: int = 0
) -> list[CompanyDetailItem]:
    stmt = (
        select(CrawlerCompany)
        .order_by(CrawlerCompany.updated_at.desc())
        .offset(offset)
        .limit(limit)
    )
    companies = (await session.execute(stmt)).scalars().all()
    if not companies:
        return []

    company_ids = [c.id for c in companies]
    mappings_rows = (
        await session.execute(
            select(CrawlerCompanyMapping).where(
                CrawlerCompanyMapping.crawler_company_id.in_(company_ids)
            )
        )
    ).scalars().all()
    mappings_by_cid: dict[str, list[str]] = {}
    for m in mappings_rows:
        mappings_by_cid.setdefault(m.crawler_company_id, []).append(m.company_id)

    job_counts_rows = (
        await session.execute(
            select(CrawledJob.crawler_company_id, func.count(CrawledJob.id))
            .where(
                CrawledJob.crawler_company_id.in_(company_ids),
                CrawledJob.job_status == "OPEN",
            )
            .group_by(CrawledJob.crawler_company_id)
        )
    ).all()
    counts_by_cid = {row[0]: int(row[1]) for row in job_counts_rows}

    return [
        CompanyDetailItem(
            crawler_company_id=c.id,
            company_name=c.company_name,
            website=c.website,
            canonical_domain=c.canonical_domain,
            linkedin_url=c.linkedin_url,
            linkedin_slug=c.linkedin_slug,
            ats_provider=c.ats_provider,
            ats_slug=c.ats_slug,
            last_crawled_at=c.last_crawled_at,
            last_crawl_status=c.last_crawl_status,
            linked_company_ids=mappings_by_cid.get(c.id, []),
            open_jobs_count=counts_by_cid.get(c.id, 0),
        )
        for c in companies
    ]


async def delete_company_mapping(
    session: AsyncSession, company_id: str
) -> CompanyDeleteResponse | None:
    """
    Delete a TalentX company mapping. If it was the last mapping for its canonical CrawlerCompany,
    delete the CrawlerCompany (cascading its jobs and tasks). Otherwise promote another mapping
    to primary if needed so remaining leads keep receiving crawled jobs.
    """
    cid = company_id.strip()
    mapping = await session.get(CrawlerCompanyMapping, cid)
    if mapping is None:
        return None

    crawler_company_id = mapping.crawler_company_id
    was_primary = mapping.is_primary
    await session.delete(mapping)
    await session.flush()

    remaining = list(
        (
            await session.execute(
                select(CrawlerCompanyMapping)
                .where(CrawlerCompanyMapping.crawler_company_id == crawler_company_id)
                .order_by(CrawlerCompanyMapping.created_at.asc())
            )
        )
        .scalars()
        .all()
    )

    company_deleted = False
    if not remaining:
        company = await session.get(CrawlerCompany, crawler_company_id)
        if company is not None:
            await session.delete(company)
            company_deleted = True
    elif was_primary and not any(m.is_primary for m in remaining):
        remaining[0].is_primary = True
        remaining[0].updated_at = utc_now()

    await session.commit()
    return CompanyDeleteResponse(
        company_id=cid,
        crawler_company_id=crawler_company_id,
        company_deleted=company_deleted,
        remaining_mappings=len(remaining),
    )
