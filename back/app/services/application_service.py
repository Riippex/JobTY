"""Shared application execution service for assisted, automatic, and manual modes.

Enforces durable attempts, approval input binding, stale-approval rejection,
atomic conditional claiming before external dispatch, duplicate prevention,
and typed submission outcomes (confirmed/manual/blocked/failed/unknown).
"""

from __future__ import annotations

import asyncio
import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, datetime
from typing import Any, Literal

from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db import ApplicationAttempt, CVCache, Job, Profile
from app.plugins.base_board import BaseJobBoard, JobListing, SubmissionResult

AttemptMode = Literal["assisted", "automatic", "manual"]
AttemptState = Literal[
    "awaiting_approval",
    "ready",
    "submitting",
    "confirmed",
    "failed_before_submit",
    "unknown",
    "cancelled",
]


class ApplicationConflictError(Exception):
    """Raised when an application state transition is invalid or conflicted (HTTP 409)."""


class ApplicationInputError(Exception):
    """Raised when required candidate inputs are missing before approval/apply (HTTP 422)."""


def _canonical_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def compute_approval_fingerprint(
    job: Job,
    cv_cache: CVCache,
    answers: dict[str, Any],
) -> str:
    """Bind assisted approval to exact vacancy, CV, parsed profile, and answers."""
    return _canonical_hash(
        {
            "job_id": job.id,
            "normalized_url": job.normalized_url,
            "title": job.title,
            "company": job.company,
            "description": job.description or "",
            "cv_hash": cv_cache.pdf_hash,
            "parsed_cv": cv_cache.parsed_json or {},
            "answers": answers or {},
        }
    )


async def _load_parsed_cv(profile_id: int, db: AsyncSession) -> CVCache | None:
    result = await db.execute(
        select(CVCache).where(CVCache.profile_id == profile_id)
    )
    cv_cache = result.scalar_one_or_none()
    if cv_cache is None or not (cv_cache.parsed_json or {}).get("parsed"):
        return None
    return cv_cache


async def _find_blocking_attempt(job_id: int, db: AsyncSession) -> ApplicationAttempt | None:
    result = await db.execute(
        select(ApplicationAttempt)
        .where(
            ApplicationAttempt.job_id == job_id,
            ApplicationAttempt.state.in_(("unknown", "submitting", "confirmed")),
        )
        .order_by(ApplicationAttempt.id.desc())
    )
    return result.scalars().first()


async def list_job_attempts(
    job_id: int,
    profile_id: int,
    db: AsyncSession,
) -> list[ApplicationAttempt]:
    result = await db.execute(
        select(ApplicationAttempt)
        .where(
            ApplicationAttempt.job_id == job_id,
            ApplicationAttempt.profile_id == profile_id,
        )
        .order_by(ApplicationAttempt.id.desc())
    )
    return list(result.scalars().all())


async def prepare_assisted_attempt(
    db: AsyncSession,
    job: Job,
    profile: Profile,
    *,
    run_id: int | None = None,
    answers: dict[str, Any] | None = None,
) -> ApplicationAttempt | None:
    """Create or reuse an ``awaiting_approval`` attempt in assisted mode (zero sends)."""
    if job.status == "applied":
        return None

    blocking = await _find_blocking_attempt(job.id, db)
    if blocking is not None:
        return blocking

    existing_res = await db.execute(
        select(ApplicationAttempt)
        .where(
            ApplicationAttempt.job_id == job.id,
            ApplicationAttempt.profile_id == profile.id,
            ApplicationAttempt.mode == "assisted",
            ApplicationAttempt.state.in_(("awaiting_approval", "ready")),
        )
        .order_by(ApplicationAttempt.id.desc())
    )
    existing = existing_res.scalars().first()
    if existing is not None:
        return existing

    now = datetime.now(UTC)
    attempt = ApplicationAttempt(
        job_id=job.id,
        profile_id=profile.id,
        run_id=run_id,
        mode="assisted",
        state="awaiting_approval",
        answers_json=dict(answers or {}),
        diagnostic="Prepared for user review and explicit approval",
        updated_at=now,
    )
    db.add(attempt)
    await db.commit()
    await db.refresh(attempt)
    return attempt


async def approve_assisted_attempt(
    db: AsyncSession,
    job: Job,
    profile: Profile,
    *,
    answers: dict[str, Any] | None = None,
    attempt_id: int | None = None,
) -> ApplicationAttempt:
    """Bind assisted approval to current vacancy, parsed CV, and answers."""
    if job.status == "applied":
        raise ApplicationConflictError(
            "This vacancy is already marked as applied and cannot be resubmitted."
        )

    blocking = await _find_blocking_attempt(job.id, db)
    if blocking is not None:
        if blocking.state == "unknown":
            raise ApplicationConflictError(
                "A previous submission has an uncertain ('unknown') outcome. Reconcile it before retrying."
            )
        if blocking.state == "submitting":
            raise ApplicationConflictError(
                "Another submission attempt is currently in progress for this vacancy."
            )
        raise ApplicationConflictError(
            "This vacancy already has a confirmed application attempt."
        )

    cv_cache = await _load_parsed_cv(profile.id, db)
    if cv_cache is None:
        raise ApplicationInputError(
            "Parsed CV is required before approving an assisted application."
        )

    clean_answers = dict(answers or {})
    fingerprint = compute_approval_fingerprint(job, cv_cache, clean_answers)
    now = datetime.now(UTC)

    attempt: ApplicationAttempt | None = None
    if attempt_id is not None:
        res = await db.execute(
            select(ApplicationAttempt).where(
                ApplicationAttempt.id == attempt_id,
                ApplicationAttempt.job_id == job.id,
                ApplicationAttempt.profile_id == profile.id,
            )
        )
        attempt = res.scalar_one_or_none()
        if attempt is None:
            raise ApplicationConflictError(
                f"Attempt {attempt_id} not found for job {job.id}."
            )
        if attempt.mode != "assisted":
            raise ApplicationConflictError(
                f"Attempt {attempt_id} has mode '{attempt.mode}' and cannot be approved as an assisted attempt."
            )
        if attempt.state not in ("awaiting_approval", "ready", "failed_before_submit"):
            raise ApplicationConflictError(
                f"Attempt {attempt_id} in state '{attempt.state}' cannot be approved."
            )
    else:
        res = await db.execute(
            select(ApplicationAttempt)
            .where(
                ApplicationAttempt.job_id == job.id,
                ApplicationAttempt.profile_id == profile.id,
                ApplicationAttempt.mode == "assisted",
                ApplicationAttempt.state.in_(("awaiting_approval", "ready")),
            )
            .order_by(ApplicationAttempt.id.desc())
        )
        attempt = res.scalars().first()

    if attempt is None:
        attempt = ApplicationAttempt(
            job_id=job.id,
            profile_id=profile.id,
            mode="assisted",
            state="ready",
            approval_fingerprint=fingerprint,
            answers_json=clean_answers,
            approved_at=now,
            diagnostic="Approved by user for current vacancy and candidate inputs",
            updated_at=now,
        )
        db.add(attempt)
    else:
        attempt.state = "ready"
        attempt.outcome = None
        attempt.approval_fingerprint = fingerprint
        attempt.answers_json = clean_answers
        attempt.approved_at = now
        attempt.diagnostic = "Approved by user for current vacancy and candidate inputs"
        attempt.updated_at = now

    await db.commit()
    await db.refresh(attempt)
    return attempt


async def create_automatic_attempt(
    db: AsyncSession,
    job: Job,
    profile: Profile,
    *,
    run_id: int,
    answers: dict[str, Any] | None = None,
) -> ApplicationAttempt | None:
    """Create a ``ready`` attempt under an active automatic run policy."""
    if job.status == "applied":
        return None
    if await _find_blocking_attempt(job.id, db) is not None:
        return None

    now = datetime.now(UTC)
    attempt = ApplicationAttempt(
        job_id=job.id,
        profile_id=profile.id,
        run_id=run_id,
        mode="automatic",
        state="ready",
        answers_json=dict(answers or {}),
        diagnostic="Eligible under frozen automatic run policy",
        updated_at=now,
    )
    db.add(attempt)
    await db.commit()
    await db.refresh(attempt)
    return attempt


async def get_executable_assisted_attempt(
    db: AsyncSession,
    job: Job,
    profile: Profile,
    *,
    attempt_id: int | None = None,
) -> ApplicationAttempt:
    """Locate the approved (or already-confirmed) assisted attempt for ``POST /jobs/{id}/apply``."""
    if attempt_id is not None:
        res = await db.execute(
            select(ApplicationAttempt).where(
                ApplicationAttempt.id == attempt_id,
                ApplicationAttempt.job_id == job.id,
                ApplicationAttempt.profile_id == profile.id,
            )
        )
        attempt = res.scalar_one_or_none()
        if attempt is None:
            raise ApplicationConflictError(f"Attempt {attempt_id} not found for job {job.id}.")
        if attempt.mode != "assisted":
            raise ApplicationConflictError(
                f"Attempt {attempt_id} has mode '{attempt.mode}' and cannot be executed via the assisted apply endpoint."
            )
        return attempt

    res = await db.execute(
        select(ApplicationAttempt)
        .where(
            ApplicationAttempt.job_id == job.id,
            ApplicationAttempt.profile_id == profile.id,
            ApplicationAttempt.mode == "assisted",
            ApplicationAttempt.state.in_(("ready", "confirmed", "unknown", "submitting")),
        )
        .order_by(ApplicationAttempt.id.desc())
    )
    attempt = res.scalars().first()
    if attempt is None:
        raise ApplicationConflictError(
            "No approved attempt found. Call POST /jobs/{id}/approve before applying."
        )
    return attempt


async def execute_attempt(
    db: AsyncSession,
    job: Job,
    profile: Profile,
    attempt: ApplicationAttempt,
    *,
    board: BaseJobBoard | None,
    cv_path: str,
    profile_data: dict[str, Any],
    enforce_approval_freshness: bool = True,
    claim_lock: asyncio.Lock | None = None,
    can_claim: Callable[[], str | None] | None = None,
    on_claimed: Callable[[ApplicationAttempt], Awaitable[None]] | None = None,
) -> tuple[ApplicationAttempt, SubmissionResult, bool]:
    """Claim *attempt* atomically and execute it through *board*.

    Shared by BOTH assisted and automatic modes.
    Optional ``claim_lock`` + ``can_claim`` serialize claiming against runner
    stop/deadline/cap transitions so no unclaimed attempt can slip through
    after Stop returns 200 or after the run deadline.
    Returns ``(attempt, submission_result, executed)`` where ``executed=False``
    indicates an idempotent return for an already-confirmed attempt.
    """
    # Idempotent return if this exact attempt already confirmed
    if attempt.state == "confirmed":
        if enforce_approval_freshness and attempt.mode != "assisted":
            raise ApplicationConflictError(
                f"Attempt {attempt.id} has mode '{attempt.mode}' and cannot be executed via the assisted apply endpoint."
            )
        return (
            attempt,
            SubmissionResult(
                outcome="confirmed",
                dispatched=True,
                message=attempt.diagnostic or "Application already confirmed",
                evidence=dict(attempt.evidence_json or {}),
            ),
            False,
        )

    if attempt.state == "unknown":
        raise ApplicationConflictError(
            "Attempt has an uncertain ('unknown') outcome — reconcile before retrying."
        )

    if attempt.state == "submitting":
        raise ApplicationConflictError(
            "Submission attempt is already in progress."
        )

    if job.status == "applied":
        raise ApplicationConflictError(
            "This vacancy is already marked as applied and cannot be resubmitted."
        )

    blocking = await _find_blocking_attempt(job.id, db)
    if blocking is not None and blocking.id != attempt.id:
        if blocking.state == "unknown":
            raise ApplicationConflictError(
                "Another attempt for this vacancy is in 'unknown' state — reconcile before retrying."
            )
        raise ApplicationConflictError(
            f"Vacancy already has an active/confirmed attempt (state={blocking.state})."
        )

    if enforce_approval_freshness:
        if attempt.mode != "assisted":
            raise ApplicationConflictError(
                f"Attempt {attempt.id} has mode '{attempt.mode}' and requires an approved assisted attempt."
            )
        if (
            attempt.state != "ready"
            or attempt.approved_at is None
            or not attempt.approval_fingerprint
        ):
            raise ApplicationConflictError(
                "Assisted application requires explicit approval before execution."
            )

        cv_cache = await _load_parsed_cv(profile.id, db)
        if cv_cache is None:
            raise ApplicationInputError(
                "Parsed CV is required before executing an assisted application."
            )

        current_fp = compute_approval_fingerprint(
            job, cv_cache, attempt.answers_json or {}
        )
        if current_fp != attempt.approval_fingerprint:
            now_stale = datetime.now(UTC)
            attempt.state = "cancelled"
            attempt.diagnostic = (
                "Approval is stale: vacancy, CV, or answers changed after approval. "
                "Review and re-approve before applying."
            )
            attempt.completed_at = now_stale
            attempt.updated_at = now_stale
            await db.commit()
            await db.refresh(attempt)
            raise ApplicationConflictError(attempt.diagnostic)

    # Atomic conditional transition: ready -> submitting (serialized with claim_lock when provided)
    async def _do_claim() -> tuple[ApplicationAttempt, SubmissionResult, bool] | None:
        claim_time = datetime.now(UTC)
        if can_claim is not None:
            block_reason = can_claim()
            if block_reason is not None:
                attempt.state = "cancelled"
                attempt.diagnostic = block_reason
                attempt.completed_at = claim_time
                attempt.updated_at = claim_time
                await db.commit()
                await db.refresh(attempt)
                raise ApplicationConflictError(block_reason)

        try:
            claim_res = await db.execute(
                update(ApplicationAttempt)
                .where(
                    ApplicationAttempt.id == attempt.id,
                    ApplicationAttempt.state == "ready",
                )
                .values(
                    state="submitting",
                    submitted_at=claim_time,
                    updated_at=claim_time,
                )
            )
            if (claim_res.rowcount or 0) != 1:
                await db.rollback()
                await db.refresh(attempt)
                if attempt.state == "confirmed":
                    return (
                        attempt,
                        SubmissionResult(
                            outcome="confirmed",
                            dispatched=True,
                            message=attempt.diagnostic or "Application already confirmed",
                            evidence=dict(attempt.evidence_json or {}),
                        ),
                        False,
                    )
                raise ApplicationConflictError(
                    f"Attempt {attempt.id} could not be claimed (current state: '{attempt.state}')."
                )
            await db.commit()
        except IntegrityError as exc:
            await db.rollback()
            raise ApplicationConflictError(
                "Another submission is already in progress for this vacancy."
            ) from exc
        return None

    if claim_lock is not None:
        async with claim_lock:
            early_return = await _do_claim()
    else:
        early_return = await _do_claim()

    if early_return is not None:
        return early_return

    await db.refresh(attempt)
    if on_claimed is not None:
        await on_claimed(attempt)

    # Build listing payload for board executor
    listing = JobListing(
        url=job.url,
        title=job.title,
        company=job.company,
        location=job.location or "",
        description=job.description or "",
        salary=job.salary_text,
        source=job.source,
        remote=job.remote,
        job_type=job.job_type,
    )

    if board is None or not board.capabilities.can_apply:
        result = SubmissionResult(
            outcome="manual",
            dispatched=False,
            message=f"No automated application executor available for source '{job.source}'.",
            evidence={"source": job.source, "url": job.url},
        )
    else:
        try:
            result = await board.submit_application(
                listing,
                cv_path,
                profile_data,
                answers=attempt.answers_json or {},
            )
        except Exception as exc:
            result = SubmissionResult(
                outcome="unknown",
                dispatched=True,
                message=f"Unexpected error during submission dispatch: {exc}",
                evidence={"board": board.source_id, "url": job.url},
            )

    done_time = datetime.now(UTC)
    attempt.outcome = result.outcome
    attempt.evidence_json = dict(result.evidence or {})
    attempt.updated_at = done_time

    if result.outcome == "confirmed":
        attempt.state = "confirmed"
        attempt.diagnostic = result.message or "Application confirmed"
        attempt.completed_at = done_time
        job.status = "applied"
        job.applied_at = done_time
        job.application_provenance = f"{attempt.mode}_confirmed"
        job.last_error = None
    elif result.outcome == "manual":
        attempt.state = "failed_before_submit"
        attempt.diagnostic = result.message or "Manual application required"
        attempt.completed_at = done_time
        if job.status != "applied":
            job.status = "manual_required"
    elif result.outcome == "blocked":
        attempt.state = "failed_before_submit"
        attempt.diagnostic = result.message or "Submission blocked (CAPTCHA/challenge)"
        attempt.completed_at = done_time
        job.last_error = attempt.diagnostic
    elif result.outcome == "failed":
        attempt.state = "failed_before_submit"
        attempt.diagnostic = result.message or "Submission failed before dispatch"
        attempt.completed_at = done_time
        job.last_error = attempt.diagnostic
    else:  # unknown
        attempt.state = "unknown"
        attempt.diagnostic = (
            result.message
            or "Submission outcome uncertain — reconcile before retrying"
        )
        job.last_error = attempt.diagnostic

    job.updated_at = done_time
    await db.commit()
    await db.refresh(attempt)
    await db.refresh(job)
    return attempt, result, True


async def mark_job_manually_applied(
    db: AsyncSession,
    job: Job,
    profile: Profile,
    *,
    note: str | None = None,
) -> tuple[Job, ApplicationAttempt]:
    """Record a user-reported manual application with distinct provenance.

    Also reconciles any open ``unknown`` or ``awaiting_approval`` attempt on *job*.
    """
    now = datetime.now(UTC)

    # Reconcile an existing unknown attempt if present
    unknown_res = await db.execute(
        select(ApplicationAttempt)
        .where(
            ApplicationAttempt.job_id == job.id,
            ApplicationAttempt.profile_id == profile.id,
            ApplicationAttempt.state == "unknown",
        )
        .order_by(ApplicationAttempt.id.desc())
    )
    unknown_attempt = unknown_res.scalars().first()

    if unknown_attempt is not None:
        unknown_attempt.state = "confirmed"
        unknown_attempt.outcome = "confirmed"
        unknown_attempt.completed_at = now
        unknown_attempt.updated_at = now
        unknown_attempt.diagnostic = note or "Reconciled as applied by user"
        unknown_attempt.evidence_json = {
            **(unknown_attempt.evidence_json or {}),
            "provenance": "manual_user_reported",
            "reconciled_from_unknown": True,
        }
        attempt = unknown_attempt
    else:
        attempt = ApplicationAttempt(
            job_id=job.id,
            profile_id=profile.id,
            mode="manual",
            state="confirmed",
            outcome="confirmed",
            submitted_at=now,
            completed_at=now,
            updated_at=now,
            diagnostic=note or "Reported as manually applied by user",
            evidence_json={"provenance": "manual_user_reported", "url": job.url},
        )
        db.add(attempt)

    job.status = "applied"
    job.applied_at = job.applied_at or now
    job.application_provenance = "manual_user_reported"
    job.last_error = None
    job.updated_at = now

    await db.commit()
    await db.refresh(job)
    await db.refresh(attempt)
    return job, attempt


async def reconcile_unknown_attempt(
    db: AsyncSession,
    job: Job,
    profile: Profile,
    *,
    resolution: Literal["applied", "not_applied"],
    note: str | None = None,
) -> tuple[Job, ApplicationAttempt]:
    """Resolve an ``unknown`` submission attempt explicitly."""
    if resolution == "applied":
        return await mark_job_manually_applied(db, job, profile, note=note)

    res = await db.execute(
        select(ApplicationAttempt)
        .where(
            ApplicationAttempt.job_id == job.id,
            ApplicationAttempt.profile_id == profile.id,
            ApplicationAttempt.state == "unknown",
        )
        .order_by(ApplicationAttempt.id.desc())
    )
    attempt = res.scalars().first()
    if attempt is None:
        raise ApplicationConflictError(
            "No uncertain ('unknown') attempt exists for this vacancy."
        )

    now = datetime.now(UTC)
    attempt.state = "failed_before_submit"
    attempt.outcome = "failed"
    attempt.completed_at = now
    attempt.updated_at = now
    attempt.diagnostic = note or "Reconciled by user as not submitted"
    attempt.evidence_json = {
        **(attempt.evidence_json or {}),
        "reconciled_not_applied": True,
    }
    job.last_error = None
    job.updated_at = now

    await db.commit()
    await db.refresh(job)
    await db.refresh(attempt)
    return job, attempt
