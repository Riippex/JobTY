import json
from datetime import datetime
from typing import Any, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from app.models.db import ApplicationAttempt, Job
from app.models.profile import SalaryPeriod
from app.plugins.base_board import SubmissionOutcomeType
from app.services.url_normalizer import normalize_job_url

VacancyStatus = Literal["saved", "shortlisted", "rejected", "manual_required", "applied"]
EvaluationStatus = Literal["pending", "scored", "needs_profile", "failed"]

# Kept as an alias so existing imports remain readable.
JobStatus = VacancyStatus

_VALID_VACANCY_STATUSES: set[str] = {
    "saved",
    "shortlisted",
    "rejected",
    "manual_required",
    "applied",
}
_VALID_EVALUATION_STATUSES: set[str] = {"pending", "scored", "needs_profile", "failed"}


class JobEvaluationBreakdown(BaseModel):
    score: int | None = Field(default=None, ge=0, le=100)
    reasons: list[str] = Field(default_factory=list)
    concerns: list[str] = Field(default_factory=list)
    recommendation: Literal["apply", "skip", "maybe"] | None = None
    deterministic_notes: list[str] = Field(default_factory=list)
    deterministic_rejected: bool = False
    provider: str | None = None
    model: str | None = None
    prompt_version: str | None = None
    legacy: bool = False


class JobCreate(BaseModel):
    url: str
    company: str
    title: str
    score: int | None = Field(default=None, ge=0, le=100)
    status: VacancyStatus = "saved"


class JobImportRequest(BaseModel):
    profile_name: str = Field(..., min_length=1)
    url: str = Field(..., min_length=1)
    title: str = Field(..., min_length=1)
    company: str = Field(..., min_length=1)
    description: str = Field(..., min_length=1)
    source: str = "manual"
    location: str | None = None
    salary_text: str | None = None
    salary_min: int | None = Field(default=None, ge=0)
    salary_max: int | None = Field(default=None, ge=0)
    salary_currency: str | None = None
    salary_period: SalaryPeriod | None = None
    remote: bool | None = None
    job_type: str | None = None

    @field_validator("profile_name", "url", "title", "company", "description", "source")
    @classmethod
    def _strip_required(cls, value: str) -> str:
        cleaned = value.strip()
        if not cleaned:
            raise ValueError("Field must not be blank")
        return cleaned

    @field_validator("url")
    @classmethod
    def _validate_http_url(cls, value: str) -> str:
        parsed = urlsplit(value)
        if parsed.scheme.lower() not in {"http", "https"} or not parsed.netloc or not parsed.hostname:
            raise ValueError("URL must be a valid http:// or https:// address")
        try:
            _ = parsed.port
        except ValueError as exc:
            raise ValueError(f"URL contains an invalid port: {exc}") from exc
        return value

    @field_validator("location", "salary_text", "salary_currency", "job_type")
    @classmethod
    def _strip_optional(cls, value: str | None) -> str | None:
        if value is None:
            return None
        cleaned = value.strip()
        return cleaned or None

    @field_validator("salary_currency")
    @classmethod
    def _upper_currency(cls, value: str | None) -> str | None:
        return value.upper() if value else None

    @model_validator(mode="after")
    def _validate_salary_range(self) -> "JobImportRequest":
        if (
            self.salary_min is not None
            and self.salary_max is not None
            and self.salary_max < self.salary_min
        ):
            raise ValueError("salary_max must be greater than or equal to salary_min")
        return self


class JobEvaluateRequest(BaseModel):
    force: bool = False


class JobResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    profile_id: int
    url: str
    normalized_url: str
    source: str
    company: str
    title: str
    description: str
    location: str | None = None
    salary_text: str | None = None
    salary_min: int | None = None
    salary_max: int | None = None
    salary_currency: str | None = None
    salary_period: SalaryPeriod | None = None
    remote: bool | None = None
    job_type: str | None = None
    score: int | None = Field(default=None, ge=0, le=100)
    status: VacancyStatus
    evaluation_status: EvaluationStatus
    evaluation: JobEvaluationBreakdown | None = None
    reason: str | None = None
    last_error: str | None = None
    legacy_status: str | None = None
    application_provenance: str | None = None
    applied_at: datetime | None = None
    created_at: datetime
    updated_at: datetime | None = None


class JobEvaluateResponse(BaseModel):
    job: JobResponse
    cached: bool


class ApplicationAttemptResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    job_id: int
    profile_id: int
    run_id: int | None = None
    mode: Literal["assisted", "automatic", "manual"]
    state: Literal[
        "awaiting_approval",
        "ready",
        "submitting",
        "confirmed",
        "failed_before_submit",
        "unknown",
        "cancelled",
    ]
    outcome: SubmissionOutcomeType | None = None
    approval_fingerprint: str | None = None
    answers_json: dict[str, Any] = Field(default_factory=dict)
    approved_at: datetime | None = None
    submitted_at: datetime | None = None
    completed_at: datetime | None = None
    diagnostic: str | None = None
    evidence_json: dict[str, Any] | None = None
    created_at: datetime
    updated_at: datetime | None = None


class JobApproveRequest(BaseModel):
    answers: dict[str, Any] = Field(default_factory=dict)
    attempt_id: int | None = None


class JobApplyRequest(BaseModel):
    attempt_id: int | None = None


class JobApplyResponse(BaseModel):
    job: JobResponse
    attempt: ApplicationAttemptResponse
    outcome: SubmissionOutcomeType
    executed: bool


class JobMarkAppliedRequest(BaseModel):
    note: str | None = None


class JobReconcileRequest(BaseModel):
    resolution: Literal["applied", "not_applied"]
    note: str | None = None


def serialize_attempt(attempt: ApplicationAttempt) -> ApplicationAttemptResponse:
    return ApplicationAttemptResponse.model_validate(attempt)


class JobUpdate(BaseModel):
    score: int | None = Field(default=None, ge=0, le=100)
    status: VacancyStatus | None = None
    applied_at: datetime | None = None


def _coerce_valid_score(value: Any) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if 0 <= parsed <= 100 else None


def _parse_evaluation_breakdown(raw: Any) -> JobEvaluationBreakdown | None:
    if raw is None:
        return None
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except (json.JSONDecodeError, TypeError):
            return None
    if not isinstance(raw, dict):
        return None

    score = _coerce_valid_score(raw.get("score"))
    reasons = (
        [str(x) for x in raw.get("reasons", []) if x]
        if isinstance(raw.get("reasons"), list)
        else []
    )
    concerns = (
        [str(x) for x in raw.get("concerns", []) if x]
        if isinstance(raw.get("concerns"), list)
        else []
    )
    notes = (
        [str(x) for x in raw.get("deterministic_notes", []) if x]
        if isinstance(raw.get("deterministic_notes"), list)
        else []
    )
    rec = raw.get("recommendation")
    if rec not in {"apply", "skip", "maybe"}:
        rec = None

    return JobEvaluationBreakdown(
        score=score,
        reasons=reasons,
        concerns=concerns,
        recommendation=rec,
        deterministic_notes=notes,
        deterministic_rejected=bool(raw.get("deterministic_rejected", False)),
        provider=str(raw["provider"]) if raw.get("provider") else None,
        model=str(raw["model"]) if raw.get("model") else None,
        prompt_version=str(raw["prompt_version"]) if raw.get("prompt_version") else None,
        legacy=bool(raw.get("legacy", False)),
    )


def _normalize_vacancy_status(
    raw_status: str,
    existing_eval: JobEvaluationBreakdown | None,
) -> tuple[VacancyStatus, JobEvaluationBreakdown | None, str | None]:
    """Read-only fallback normalization if an unmigrated legacy status is read."""
    if raw_status in _VALID_VACANCY_STATUSES:
        return raw_status, existing_eval, None  # type: ignore[return-value]

    if raw_status == "pending":
        return "saved", existing_eval, None
    if raw_status == "skipped":
        return "rejected", existing_eval, None
    if raw_status == "error":
        return "saved", existing_eval, "Legacy error state"

    parsed: Any = None
    try:
        parsed = json.loads(raw_status)
    except (json.JSONDecodeError, TypeError):
        parsed = None

    if isinstance(parsed, dict):
        eval_obj = existing_eval or _parse_evaluation_breakdown({**parsed, "legacy": True})
        return "saved", eval_obj, None

    return "saved", existing_eval, f"Legacy status: {raw_status}"


def _build_summary_reason(
    evaluation: JobEvaluationBreakdown | None,
    last_error: str | None,
    legacy_note: str | None,
    legacy_status: str | None,
) -> str | None:
    if last_error:
        return last_error
    if evaluation is not None:
        parts: list[str] = []
        if evaluation.deterministic_rejected and evaluation.concerns:
            return "Rejected by preferences: " + "; ".join(evaluation.concerns)
        if evaluation.recommendation:
            parts.append(f"Recommendation: {evaluation.recommendation}")
        if evaluation.reasons:
            parts.append("; ".join(evaluation.reasons))
        if evaluation.concerns:
            parts.append("Concerns: " + "; ".join(evaluation.concerns))
        if parts:
            return " | ".join(parts)
    if legacy_note:
        return legacy_note
    if legacy_status and legacy_status not in {"pending", "skipped", "applied"}:
        try:
            json.loads(legacy_status)
        except (json.JSONDecodeError, TypeError):
            return f"Legacy status: {legacy_status}"
    return None


def serialize_job(job: Job) -> JobResponse:
    """Build a truthful M1 JobResponse from an ORM Job row."""
    evaluation = _parse_evaluation_breakdown(job.evaluation_json)
    vacancy_status, evaluation, legacy_note = _normalize_vacancy_status(job.status, evaluation)

    raw_eval_status = job.evaluation_status if job.evaluation_status in _VALID_EVALUATION_STATUSES else "pending"
    score = _coerce_valid_score(job.score) if raw_eval_status == "scored" else None

    salary_period = job.salary_period if job.salary_period in {"year", "month", "hour"} else None
    reason = _build_summary_reason(evaluation, job.last_error, legacy_note, job.legacy_status)

    return JobResponse(
        id=job.id,
        profile_id=job.profile_id,
        url=job.url,
        normalized_url=job.normalized_url or normalize_job_url(job.url),
        source=job.source or "manual",
        company=job.company or "",
        title=job.title,
        description=job.description or "",
        location=job.location,
        salary_text=job.salary_text,
        salary_min=job.salary_min,
        salary_max=job.salary_max,
        salary_currency=job.salary_currency,
        salary_period=salary_period,
        remote=job.remote,
        job_type=job.job_type,
        score=score,
        status=vacancy_status,
        evaluation_status=raw_eval_status,  # type: ignore[arg-type]
        evaluation=evaluation,
        reason=reason,
        last_error=job.last_error,
        legacy_status=job.legacy_status,
        application_provenance=job.application_provenance,
        applied_at=job.applied_at,
        created_at=job.created_at,
        updated_at=job.updated_at,
    )
