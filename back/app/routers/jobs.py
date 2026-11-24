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
    ApplicationAttemptResponse,
    JobApplyRequest,
    JobApplyResponse,
    JobApproveRequest,
    JobEvaluateRequest,
    JobEvaluateResponse,
    JobImportRequest,
    JobMarkAppliedRequest,
    JobReconcileRequest,
    JobResponse,
    serialize_attempt,
    serialize_job,
)
from app.routers import profiles as profiles_router
from app.services.agent_runner import resolve_board_for_source
from app.services.application_service import (
    ApplicationConflictError,
    ApplicationInputError,
    approve_assisted_attempt,
    execute_attempt,
    get_executable_assisted_attempt,
    list_job_attempts,
    mark_job_manually_applied,
    reconcile_unknown_attempt,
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


@router.get("/{job_id}/attempts", response_model=list[ApplicationAttemptResponse])
async def get_job_attempts(
    job_id: int,
    profile: str = Query(..., min_length=1, description="Profile name"),
    db: AsyncSession = Depends(get_db),
) -> list[ApplicationAttemptResponse]:
    """Return durable application attempts for *job_id* scoped strictly to *profile*."""
    profile_row = await _get_profile_or_404(profile, db)
    job = await _get_scoped_job_or_404(job_id, profile_row, db)
    attempts = await list_job_attempts(job.id, profile_row.id, db)
    return [serialize_attempt(a) for a in attempts]


@router.post("/{job_id}/approve", response_model=ApplicationAttemptResponse)
async def approve_job_application(
    job_id: int,
    profile: str = Query(..., min_length=1, description="Profile name"),
    payload: JobApproveRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> ApplicationAttemptResponse:
    """Bind assisted approval to current vacancy, parsed CV, and candidate answers."""
    profile_row = await _get_profile_or_404(profile, db)
    job = await _get_scoped_job_or_404(job_id, profile_row, db)

    req = payload or JobApproveRequest()
    try:
        attempt = await approve_assisted_attempt(
            db,
            job,
            profile_row,
            answers=req.answers,
            attempt_id=req.attempt_id,
        )
    except ApplicationInputError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    except ApplicationConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    return serialize_attempt(attempt)


@router.post("/{job_id}/apply", response_model=JobApplyResponse)
async def apply_approved_job(
    job_id: int,
    profile: str = Query(..., min_length=1, description="Profile name"),
    payload: JobApplyRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> JobApplyResponse:
    """Execute an approved assisted application attempt idempotently."""
    profile_row = await _get_profile_or_404(profile, db)
    job = await _get_scoped_job_or_404(job_id, profile_row, db)
    req = payload or JobApplyRequest()

    try:
        attempt = await get_executable_assisted_attempt(
            db,
            job,
            profile_row,
            attempt_id=req.attempt_id,
        )
        board = resolve_board_for_source(job.source, profile_name=profile_row.name)
        cv_path = str(profiles_router._cv_path(profile_row.name))
        attempt, result, executed = await execute_attempt(
            db,
            job,
            profile_row,
            attempt,
            board=board,
            cv_path=cv_path,
            profile_data=dict(profile_row.preferences or {}),
            enforce_approval_freshness=True,
        )
    except ApplicationInputError as exc:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail=str(exc),
        ) from exc
    except ApplicationConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    return JobApplyResponse(
        job=serialize_job(job),
        attempt=serialize_attempt(attempt),
        outcome=result.outcome,
        executed=executed,
    )


@router.post("/{job_id}/mark-applied", response_model=JobApplyResponse)
async def mark_job_applied_manually(
    job_id: int,
    profile: str = Query(..., min_length=1, description="Profile name"),
    payload: JobMarkAppliedRequest | None = Body(default=None),
    db: AsyncSession = Depends(get_db),
) -> JobApplyResponse:
    """Record a user-reported manual application with distinct provenance."""
    profile_row = await _get_profile_or_404(profile, db)
    job = await _get_scoped_job_or_404(job_id, profile_row, db)
    req = payload or JobMarkAppliedRequest()

    updated_job, attempt = await mark_job_manually_applied(
        db,
        job,
        profile_row,
        note=req.note,
    )
    return JobApplyResponse(
        job=serialize_job(updated_job),
        attempt=serialize_attempt(attempt),
        outcome="confirmed",
        executed=True,
    )


@router.post("/{job_id}/reconcile", response_model=JobApplyResponse)
async def reconcile_job_attempt(
    job_id: int,
    profile: str = Query(..., min_length=1, description="Profile name"),
    payload: JobReconcileRequest = Body(...),
    db: AsyncSession = Depends(get_db),
) -> JobApplyResponse:
    """Reconcile an uncertain ('unknown') submission attempt explicitly."""
    profile_row = await _get_profile_or_404(profile, db)
    job = await _get_scoped_job_or_404(job_id, profile_row, db)

    try:
        updated_job, attempt = await reconcile_unknown_attempt(
            db,
            job,
            profile_row,
            resolution=payload.resolution,
            note=payload.note,
        )
    except ApplicationConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    return JobApplyResponse(
        job=serialize_job(updated_job),
        attempt=serialize_attempt(attempt),
        outcome=attempt.outcome or "failed",  # type: ignore[arg-type]
        executed=True,
    )
