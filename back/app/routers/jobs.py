"""Job history, manual import, and evaluation router.

GET  /jobs?profile=<name>             — list persisted jobs scoped to a profile
GET  /jobs/{job_id}?profile=<name>    — get a single job detail scoped to a profile
POST /jobs                            — import a vacancy before evaluation
POST /jobs/{job_id}/evaluate?profile=<name> — evaluate or reuse fingerprinted cache
"""

import os

from fastapi import APIRouter, Body, Depends, HTTPException, Query, status
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.db import Job, Profile
from app.models.job import (
    JobEvaluateRequest,
    JobEvaluateResponse,
    JobImportRequest,
    JobResponse,
    serialize_job,
)
from app.services.job_scorer import evaluate_job
from app.services.job_store import upsert_vacancy

router = APIRouter(tags=["jobs"])


def _apply_threshold() -> int:
    return int(os.getenv("APPLY_SCORE_THRESHOLD", "70"))


async def _get_profile_or_404(profile_name: str, db: AsyncSession) -> Profile:
    result = await db.execute(select(Profile).where(Profile.name == profile_name))
    profile_row = result.scalar_one_or_none()
    if profile_row is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Profile '{profile_name}' not found",
        )
    return profile_row


async def _get_scoped_job_or_404(
    job_id: int,
    profile_row: Profile,
    db: AsyncSession,
) -> Job:
    result = await db.execute(
        select(Job).where(Job.id == job_id, Job.profile_id == profile_row.id)
    )
    job = result.scalar_one_or_none()
    if job is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Job {job_id} not found for profile '{profile_row.name}'",
        )
    return job


@router.get("", response_model=list[JobResponse])
async def list_jobs(
    profile: str = Query(..., min_length=1, description="Profile name"),
    db: AsyncSession = Depends(get_db),
) -> list[JobResponse]:
    """Return persisted jobs for *profile* ordered newest first."""
    profile_row = await _get_profile_or_404(profile, db)

    jobs_result = await db.execute(
        select(Job)
        .where(Job.profile_id == profile_row.id)
        .order_by(Job.created_at.desc(), Job.id.desc())
    )
    jobs = jobs_result.scalars().all()
    return [serialize_job(job) for job in jobs]


@router.get("/{job_id}", response_model=JobResponse)
async def get_job_detail(
    job_id: int,
    profile: str = Query(..., min_length=1, description="Profile name"),
    db: AsyncSession = Depends(get_db),
) -> JobResponse:
    """Return a single persisted job scoped strictly to *profile*."""
    profile_row = await _get_profile_or_404(profile, db)
    job = await _get_scoped_job_or_404(job_id, profile_row, db)
    return serialize_job(job)


@router.post("", response_model=JobResponse, status_code=status.HTTP_201_CREATED)
async def import_job(
    payload: JobImportRequest,
    db: AsyncSession = Depends(get_db),
) -> JobResponse:
    """Persist a manually imported vacancy before evaluation."""
    profile_row = await _get_profile_or_404(payload.profile_name, db)

    job, _ = await upsert_vacancy(
        db,
        profile_id=profile_row.id,
        url=payload.url,
        title=payload.title,
        company=payload.company,
        description=payload.description,
        source=payload.source,
        location=payload.location,
        salary_text=payload.salary_text,
        salary_min=payload.salary_min,
        salary_max=payload.salary_max,
        salary_currency=payload.salary_currency,
        salary_period=payload.salary_period,
        remote=payload.remote,
        job_type=payload.job_type,
    )
    return serialize_job(job)


@router.post("/{job_id}/evaluate", response_model=JobEvaluateResponse)
async def evaluate_job_endpoint(
    job_id: int,
    profile: str = Query(..., min_length=1, description="Profile name"),
    payload: JobEvaluateRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> JobEvaluateResponse:
    """Evaluate a persisted job for *profile* or reuse its valid cached evaluation.

    Returns explicit HTTP errors after persisting failure state:
      - 404 when profile or profile-scoped job does not exist
      - 422 when parsed CV or job description is missing
      - 502 when the LLM provider or structured output validation fails
    """
    profile_row = await _get_profile_or_404(profile, db)
    job = await _get_scoped_job_or_404(job_id, profile_row, db)

    force = payload.force if payload is not None else False
    evaluated, cached = await evaluate_job(
        job,
        profile_row,
        db,
        threshold=_apply_threshold(),
        force=force,
    )

    if evaluated.evaluation_status == "needs_profile":
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=evaluated.last_error or "Parsed CV is required before evaluating jobs",
        )

    if evaluated.evaluation_status == "failed":
        detail = evaluated.last_error or "Job evaluation failed"
        if "description is required" in detail.lower():
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=detail,
            )
        raise HTTPException(
            status_code=status.HTTP_502_BAD_GATEWAY,
            detail=detail,
        )

    return JobEvaluateResponse(job=serialize_job(evaluated), cached=cached)
