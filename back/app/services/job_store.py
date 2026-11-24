"""Vacancy persistence and profile-scoped deduplication service."""

from datetime import UTC, datetime

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db import Job
from app.services.url_normalizer import normalize_job_url


def _apply_metadata_updates(
    existing: Job,
    *,
    title: str,
    company: str,
    description: str,
    source: str,
    location: str | None,
    salary_text: str | None,
    salary_min: int | None,
    salary_max: int | None,
    salary_currency: str | None,
    salary_period: str | None,
    remote: bool | None,
    job_type: str | None,
    now: datetime,
) -> None:
    """Update metadata conservatively without erasing application history."""
    if title:
        existing.title = title
    if company:
        existing.company = company
    if description:
        existing.description = description
    if source and not existing.source:
        existing.source = source
    if location is not None:
        existing.location = location
    if salary_text is not None:
        existing.salary_text = salary_text
    if salary_min is not None:
        existing.salary_min = salary_min
    if salary_max is not None:
        existing.salary_max = salary_max
    if salary_currency is not None:
        existing.salary_currency = salary_currency
    if salary_period is not None:
        existing.salary_period = salary_period
    if remote is not None:
        existing.remote = remote
    if job_type is not None:
        existing.job_type = job_type
    existing.updated_at = now


async def upsert_vacancy(
    db: AsyncSession,
    *,
    profile_id: int,
    url: str,
    title: str,
    company: str,
    description: str = "",
    source: str = "manual",
    location: str | None = None,
    salary_text: str | None = None,
    salary_min: int | None = None,
    salary_max: int | None = None,
    salary_currency: str | None = None,
    salary_period: str | None = None,
    remote: bool | None = None,
    job_type: str | None = None,
) -> tuple[Job, bool]:
    """Persist or update a vacancy for *profile_id* before evaluation.

    Deduplicates on ``(profile_id, normalized_url)`` while preserving the
    original URL and never erasing existing application history (``status``,
    ``applied_at``, ``application_provenance``). Safely handles concurrent
    inserts for the same vacancy without returning a 500 IntegrityError.

    Returns ``(job, created)``.
    """
    normalized_url = normalize_job_url(url)
    result = await db.execute(
        select(Job).where(
            Job.profile_id == profile_id,
            Job.normalized_url == normalized_url,
        )
    )
    existing = result.scalar_one_or_none()

    now = datetime.now(UTC)
    if existing is None:
        job = Job(
            profile_id=profile_id,
            url=url,
            normalized_url=normalized_url,
            source=source or "manual",
            title=title,
            company=company,
            description=description,
            location=location,
            salary_text=salary_text,
            salary_min=salary_min,
            salary_max=salary_max,
            salary_currency=salary_currency,
            salary_period=salary_period,
            remote=remote,
            job_type=job_type,
            score=None,
            status="saved",
            evaluation_status="pending",
            updated_at=now,
        )
        db.add(job)
        try:
            await db.commit()
            await db.refresh(job)
            return job, True
        except IntegrityError:
            # Concurrent request inserted the same (profile_id, normalized_url) first
            await db.rollback()
            retry_result = await db.execute(
                select(Job).where(
                    Job.profile_id == profile_id,
                    Job.normalized_url == normalized_url,
                )
            )
            existing = retry_result.scalar_one_or_none()
            if existing is None:
                raise

    _apply_metadata_updates(
        existing,
        title=title,
        company=company,
        description=description,
        source=source,
        location=location,
        salary_text=salary_text,
        salary_min=salary_min,
        salary_max=salary_max,
        salary_currency=salary_currency,
        salary_period=salary_period,
        remote=remote,
        job_type=job_type,
        now=now,
    )
    await db.commit()
    await db.refresh(existing)
    return existing, False
