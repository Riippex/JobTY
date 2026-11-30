"""Job scoring and deterministic preference evaluation service.

Evaluates a persisted vacancy against a profile's preferences and parsed CV:
  1. Validates required inputs (job description + parsed CV).
     Missing parsed CV produces ``evaluation_status='needs_profile'`` with
     ``score=None`` (never a fake 50 fallback).
  2. Applies supported deterministic preference filters before calling the LLM.
     Salary comparisons require known matching currency and pay period;
     otherwise salary is retained as unknown for review.
  3. Checks a fingerprinted evaluation cache keyed by description/metadata,
     CV hash, parsed CV JSON, profile preferences, prompt version, and
     provider/model.
  4. Calls the LLM via ``llm_provider.py`` with strict ``0..100`` score bounds.
     Provider or schema failures persist ``evaluation_status='failed'`` with
     ``score=None`` and ``last_error`` (never a fake 0 fallback).
  5. Re-evaluation never erases existing ``status='applied'`` history.
"""

from __future__ import annotations

import hashlib
import json
import logging
from datetime import UTC, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db import CVCache, Job, Profile
from app.models.profile import JobPreferences
from app.services.job_store import upsert_vacancy
from app.services.llm_provider import get_llm_provider

logger = logging.getLogger(__name__)

SCORER_VERSION = "m1-v1"


# ------------------------------------------------------------------
# Output schema
# ------------------------------------------------------------------


class JobScore(BaseModel):
    score: int = Field(ge=0, le=100)
    """Fit score from 0 (no match) to 100 (perfect match)."""

    reasons: list[str]
    """Positive matching points."""

    concerns: list[str]
    """Gaps or potential red flags."""

    recommendation: Literal["apply", "skip", "maybe"]


# ------------------------------------------------------------------
# Prompts
# ------------------------------------------------------------------

_SYSTEM_PROMPT = """You are a senior technical recruiter evaluating job fit.
Given a candidate profile and a job description, return a JSON fit score.
Respond ONLY with a valid JSON object — no markdown, no explanation, no code fences.

JSON schema you must follow exactly:
{
  "score": integer (0-100),
  "reasons": ["string"],
  "concerns": ["string"],
  "recommendation": "apply" | "skip" | "maybe"
}

Scoring guide:
- 80-100 → strong match, recommend "apply"
- 50-79  → partial match, recommend "maybe"
- 0-49   → poor match, recommend "skip"

Few-shot example output:
{
  "score": 82,
  "reasons": ["Python and FastAPI are core requirements and match candidate skills", "5 years experience meets the 3+ years requirement"],
  "concerns": ["Job requires AWS certification which candidate does not hold"],
  "recommendation": "apply"
}"""


def _build_prompt(
    job_title: str,
    job_description: str,
    cv_summary: str,
) -> str:
    return (
        f"CANDIDATE PROFILE:\n{cv_summary}\n\n"
        f"JOB TITLE: {job_title}\n\n"
        f"JOB DESCRIPTION:\n{job_description}\n\n"
        "Evaluate the fit and return the JSON score object now."
    )


# ------------------------------------------------------------------
# Fingerprinting & deterministic preference filtering
# ------------------------------------------------------------------


def _canonical_hash(payload: dict[str, Any]) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _provider_identity(provider: Any) -> tuple[str, str]:
    prov = getattr(provider, "_provider", None)
    model = getattr(provider, "_model", None)
    provider_name = str(prov) if prov else type(provider).__name__
    model_name = str(model) if model else "default"
    return provider_name, model_name


def compute_evaluation_fingerprint(
    job: Job,
    profile: Profile,
    cv_cache: CVCache,
    *,
    provider_name: str,
    model_name: str,
    preferences_override: dict[str, Any] | None = None,
    parsed_cv_override: dict[str, Any] | None = None,
    cv_hash_override: str | None = None,
) -> str:
    """Compute a deterministic cache key sensitive to all evaluation inputs."""
    return _canonical_hash(
        {
            "scorer_version": SCORER_VERSION,
            "provider": provider_name,
            "model": model_name,
            "job": {
                "title": job.title,
                "company": job.company,
                "description": job.description,
                "location": job.location,
                "remote": job.remote,
                "job_type": job.job_type,
                "salary_min": job.salary_min,
                "salary_max": job.salary_max,
                "salary_currency": job.salary_currency,
                "salary_period": job.salary_period,
                "salary_text": job.salary_text,
            },
            "cv_hash": cv_hash_override if cv_hash_override is not None else cv_cache.pdf_hash,
            "parsed_cv": parsed_cv_override if parsed_cv_override is not None else (cv_cache.parsed_json or {}),
            "preferences": preferences_override if preferences_override is not None else (profile.preferences or {}),
        }
    )


def _normalize_token(value: str) -> str:
    return value.strip().lower().replace("_", "-").replace(" ", "-")


def check_deterministic_preferences(
    job: Job,
    preferences: JobPreferences,
) -> tuple[list[str], list[str]]:
    """Evaluate supported deterministic preferences before LLM scoring.

    Returns ``(reject_reasons, review_notes)``.
    Missing or incompatible metadata (such as unknown salary currency/period
    or unknown remote flag) is retained in ``review_notes`` rather than
    silently rejecting or inventing equivalence.
    """
    reject_reasons: list[str] = []
    review_notes: list[str] = []

    # 1. Remote-only preference
    if preferences.remote_only:
        if job.remote is False:
            reject_reasons.append(
                "Listing is not remote, but profile requires remote-only roles"
            )
        elif job.remote is None:
            review_notes.append(
                "Remote eligibility is unknown — verify listing manually"
            )

    # 2. Job type preference
    if preferences.job_types:
        preferred_types = {_normalize_token(t) for t in preferences.job_types if t.strip()}
        if preferred_types:
            if job.job_type and job.job_type.strip():
                if _normalize_token(job.job_type) not in preferred_types:
                    reject_reasons.append(
                        f"Job type '{job.job_type}' does not match preferred types "
                        f"({', '.join(preferences.job_types)})"
                    )
            else:
                review_notes.append(
                    "Job type is unknown — verify listing manually"
                )

    # 3. Location preference (only reject explicitly non-remote listings with known mismatch)
    if preferences.locations and job.remote is False:
        non_remote_locs = [
            loc.strip().lower()
            for loc in preferences.locations
            if loc.strip() and loc.strip().lower() != "remote"
        ]
        if non_remote_locs:
            if job.location and job.location.strip():
                job_loc = job.location.strip().lower()
                if not any(pref in job_loc or job_loc in pref for pref in non_remote_locs):
                    reject_reasons.append(
                        f"On-site location '{job.location}' does not match preferred locations "
                        f"({', '.join(preferences.locations)})"
                    )
            else:
                review_notes.append(
                    "On-site location is unknown — verify listing manually"
                )

    # 4. Salary preference — requires known matching currency and pay period
    if preferences.min_salary is not None:
        pref_currency = (preferences.salary_currency or "").strip().upper()
        pref_period = (preferences.salary_period or "").strip().lower()
        job_currency = (job.salary_currency or "").strip().upper()
        job_period = (job.salary_period or "").strip().lower()
        offered = job.salary_max if job.salary_max is not None else job.salary_min

        if (
            pref_currency
            and pref_period
            and job_currency
            and job_period
            and pref_currency == job_currency
            and pref_period == job_period
            and offered is not None
        ):
            if offered < preferences.min_salary:
                reject_reasons.append(
                    f"Offered salary ({offered} {job_currency}/{job_period}) is below "
                    f"minimum ({preferences.min_salary} {pref_currency}/{pref_period})"
                )
        else:
            review_notes.append(
                "Salary comparison skipped: currency or pay period is unknown or incompatible — review manually"
            )

    return reject_reasons, review_notes


# ------------------------------------------------------------------
# Public API
# ------------------------------------------------------------------


async def evaluate_job(
    job: Job,
    profile: Profile,
    db: AsyncSession,
    *,
    threshold: int = 70,
    force: bool = False,
    preferences_override: dict[str, Any] | None = None,
    parsed_cv_override: dict[str, Any] | None = None,
    cv_hash_override: str | None = None,
) -> tuple[Job, bool]:
    """Evaluate a persisted *job* for *profile* with deterministic filters and fingerprinted cache.

    Optional ``*_override`` parameters allow an active ``AgentRun`` to evaluate
    against its frozen candidate snapshot so concurrent profile/CV edits do not
    silently mutate an in-flight run.

    Never returns fake 50/0 scores and never erases ``status='applied'`` history.
    Returns ``(updated_job, cached)``.
    """
    now = datetime.now(UTC)

    # Validate description presence first
    if not (job.description or "").strip():
        job.evaluation_status = "failed"
        job.score = None
        job.evaluation_fingerprint = None
        job.last_error = "Job description is required for evaluation"
        if job.status != "applied":
            job.status = "saved"
        job.updated_at = now
        await db.commit()
        await db.refresh(job)
        return job, False

    # Load parsed CV (or use frozen snapshot when provided by an active run)
    if parsed_cv_override is not None:
        cv_data = parsed_cv_override
        cv_cache = CVCache(
            profile_id=profile.id,
            pdf_hash=cv_hash_override or "",
            parsed_json=cv_data,
            parsed_at=now,
        )
        has_parsed_cv = bool(cv_data.get("parsed"))
    else:
        cv_result = await db.execute(
            select(CVCache).where(CVCache.profile_id == profile.id)
        )
        cv_cache = cv_result.scalar_one_or_none()
        cv_data = (cv_cache.parsed_json or {}) if cv_cache is not None else {}
        has_parsed_cv = bool(cv_cache is not None and cv_data.get("parsed"))

    if not has_parsed_cv or cv_cache is None:
        logger.warning(
            "No parsed CV for profile '%s' — recording needs_profile for job id=%s",
            profile.name,
            job.id,
        )
        job.evaluation_status = "needs_profile"
        job.score = None
        job.evaluation_fingerprint = None
        job.last_error = "Parsed CV is required before evaluating jobs"
        job.evaluation_json = {
            "score": None,
            "reasons": [],
            "concerns": [
                "CV has not been parsed yet — upload and parse a CV before evaluating"
            ],
            "recommendation": None,
            "deterministic_notes": [],
            "deterministic_rejected": False,
            "prompt_version": SCORER_VERSION,
        }
        if job.status != "applied":
            job.status = "saved"
        job.updated_at = now
        await db.commit()
        await db.refresh(job)
        return job, False

    effective_prefs = preferences_override if preferences_override is not None else (profile.preferences or {})
    preferences = JobPreferences.model_validate(effective_prefs)
    reject_reasons, review_notes = check_deterministic_preferences(job, preferences)

    if reject_reasons:
        det_fp = compute_evaluation_fingerprint(
            job,
            profile,
            cv_cache,
            provider_name="deterministic",
            model_name="preferences",
            preferences_override=effective_prefs,
            parsed_cv_override=cv_data,
            cv_hash_override=cv_cache.pdf_hash,
        )
        if (
            not force
            and job.evaluation_status == "scored"
            and job.evaluation_fingerprint == det_fp
            and job.evaluation_json is not None
        ):
            return job, True

        job.evaluation_status = "scored"
        job.score = None
        job.evaluation_fingerprint = det_fp
        job.last_error = None
        job.evaluation_json = {
            "score": None,
            "reasons": [],
            "concerns": reject_reasons,
            "recommendation": "skip",
            "deterministic_notes": review_notes,
            "deterministic_rejected": True,
            "provider": "deterministic",
            "model": "preferences",
            "prompt_version": SCORER_VERSION,
        }
        if job.status != "applied":
            job.status = "rejected"
        job.updated_at = now
        await db.commit()
        await db.refresh(job)
        return job, False

    # Resolve LLM provider (capture configuration/init errors explicitly)
    try:
        provider = get_llm_provider()
    except Exception as exc:
        logger.warning("LLM provider unavailable for job id=%s: %s", job.id, exc)
        job.evaluation_status = "failed"
        job.score = None
        job.evaluation_fingerprint = None
        job.last_error = f"LLM provider error: {exc}"
        if job.status != "applied":
            job.status = "saved"
        job.updated_at = now
        await db.commit()
        await db.refresh(job)
        return job, False

    provider_name, model_name = _provider_identity(provider)
    fingerprint = compute_evaluation_fingerprint(
        job,
        profile,
        cv_cache,
        provider_name=provider_name,
        model_name=model_name,
        preferences_override=effective_prefs,
        parsed_cv_override=cv_data,
        cv_hash_override=cv_cache.pdf_hash,
    )

    if (
        not force
        and job.evaluation_status == "scored"
        and job.evaluation_fingerprint == fingerprint
        and job.evaluation_json is not None
    ):
        logger.debug("Evaluation cache hit for job id=%s profile=%s", job.id, profile.name)
        return job, True

    cv_summary = (
        f"Summary: {cv_data.get('summary', 'N/A')}\n"
        f"Skills: {', '.join(cv_data.get('skills', []))}\n"
        f"Experience: {cv_data.get('experience_years', '?')} years\n"
        f"Education: {', '.join(cv_data.get('education', []))}\n"
        f"Languages: {', '.join(cv_data.get('languages', []))}"
    )
    prompt = _build_prompt(job.title, job.description, cv_summary)

    try:
        raw_result = await provider.complete_structured(
            prompt, JobScore, system=_SYSTEM_PROMPT
        )
        # Validate bounds even if a custom/fake provider returns an unvalidated object
        job_score = JobScore.model_validate(raw_result, from_attributes=True)
    except Exception as exc:
        logger.warning("LLM evaluation failed for job id=%s: %s", job.id, exc)
        job.evaluation_status = "failed"
        job.score = None
        job.evaluation_fingerprint = None
        job.last_error = f"Evaluation failed: {exc}"
        if job.status != "applied":
            job.status = "saved"
        job.updated_at = now
        await db.commit()
        await db.refresh(job)
        return job, False

    combined_concerns = list(job_score.concerns)
    for note in review_notes:
        if note not in combined_concerns:
            combined_concerns.append(note)

    job.score = job_score.score
    job.evaluation_status = "scored"
    job.evaluation_fingerprint = fingerprint
    job.last_error = None
    job.evaluation_json = {
        "score": job_score.score,
        "reasons": list(job_score.reasons),
        "concerns": combined_concerns,
        "recommendation": job_score.recommendation,
        "deterministic_notes": review_notes,
        "deterministic_rejected": False,
        "provider": provider_name,
        "model": model_name,
        "prompt_version": SCORER_VERSION,
    }
    if job.status != "applied":
        if job_score.score >= threshold and job_score.recommendation != "skip":
            job.status = "shortlisted"
        else:
            job.status = "rejected"
    job.updated_at = now

    await db.commit()
    await db.refresh(job)
    return job, False


async def score_job(
    job_url: str,
    job_title: str,
    job_description: str,
    profile_name: str,
    db: AsyncSession,
    *,
    company: str = "",
    source: str = "legacy",
) -> JobScore | None:
    """Compatibility helper that persists a vacancy and runs ``evaluate_job``.

    Returns ``JobScore`` when a numeric LLM score was produced, or ``None``
    when the job needs a parsed profile, was rejected deterministically, or
    failed evaluation.
    """
    profile_result = await db.execute(
        select(Profile).where(Profile.name == profile_name)
    )
    profile = profile_result.scalar_one_or_none()
    if profile is None:
        raise ValueError(f"Profile '{profile_name}' not found")

    job, _ = await upsert_vacancy(
        db,
        profile_id=profile.id,
        url=job_url,
        title=job_title,
        company=company,
        description=job_description,
        source=source,
    )
    evaluated, _ = await evaluate_job(job, profile, db)
    if evaluated.evaluation_status == "scored" and evaluated.score is not None:
        ev_json = evaluated.evaluation_json or {}
        return JobScore(
            score=evaluated.score,
            reasons=list(ev_json.get("reasons", [])),
            concerns=list(ev_json.get("concerns", [])),
            recommendation=ev_json.get("recommendation") or _score_to_recommendation(evaluated.score),
        )
    return None


def _score_to_recommendation(score: int) -> Literal["apply", "skip", "maybe"]:
    if score >= 80:
        return "apply"
    if score >= 50:
        return "maybe"
    return "skip"
