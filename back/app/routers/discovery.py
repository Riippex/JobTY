"""Discovery sources and read-only collection router.

GET  /discovery/sources — list sources, capabilities, and latest health
POST /discovery/run     — run read-only discovery into the shared M1 pipeline
"""

import os
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, status
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.db import Profile
from app.models.job import JobResponse, serialize_job
from app.plugins.base_board import SourceHealthStatus
from app.services import config_store
from app.services.discovery_service import (
    KNOWN_DISCOVERY_SOURCES,
    build_discovery_source,
    list_source_catalog,
    run_discovery,
)

router = APIRouter(tags=["discovery"])


class SourceCapabilitiesResponse(BaseModel):
    can_discover: bool
    can_apply: bool
    requires_browser: bool
    requires_auth: bool
    attribution_required: bool
    attribution_label: str | None = None


class SourceHealthResponse(BaseModel):
    source: str
    status: SourceHealthStatus
    capabilities: SourceCapabilitiesResponse
    configured: bool
    last_checked_at: str | None = None
    last_success_at: str | None = None
    cached: bool = False
    stale: bool = False
    total_fetched: int = 0
    matched_count: int = 0
    queries_run: list[str] = Field(default_factory=list)
    message: str | None = None
    retry_after_seconds: int | None = None
    coverage: dict[str, int] = Field(default_factory=dict)


class DiscoveryRunRequest(BaseModel):
    profile_name: str = Field(..., min_length=1)
    sources: list[str] | None = None
    max_results_per_source: int = Field(default=20, ge=1, le=100)
    evaluate: bool = False
    greenhouse_boards: list[str] | None = None


class DiscoveryRunResponse(BaseModel):
    profile_name: str
    saved_count: int
    new_count: int
    evaluated_count: int
    source_results: list[SourceHealthResponse]
    jobs: list[JobResponse]
    coverage_summary: dict[str, int]


def _apply_threshold() -> int:
    return int(os.getenv("APPLY_SCORE_THRESHOLD", "70"))


@router.get("/sources", response_model=list[SourceHealthResponse])
async def get_discovery_sources() -> list[SourceHealthResponse]:
    """Return registered discovery sources, their capabilities, and latest health."""
    return [SourceHealthResponse.model_validate(item) for item in list_source_catalog()]


@router.post("/run", response_model=DiscoveryRunResponse)
async def trigger_discovery(
    payload: DiscoveryRunRequest,
    db: AsyncSession = Depends(get_db),
) -> DiscoveryRunResponse:
    """Discover vacancies from read-only API/feed sources and persist them for *profile_name*."""
    profile_result = await db.execute(
        select(Profile).where(Profile.name == payload.profile_name)
    )
    profile = profile_result.scalar_one_or_none()
    if profile is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Profile '{payload.profile_name}' not found",
        )

    requested_ids = (
        payload.sources
        if payload.sources is not None
        else list(config_store.get("discovery_sources") or ["remotive"])
    )
    if not requested_ids:
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="At least one discovery source must be specified",
        )

    built_sources: list[Any] = []
    for raw_id in requested_ids:
        norm_id = raw_id.strip().lower()
        if norm_id not in KNOWN_DISCOVERY_SOURCES:
            raise HTTPException(
                status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
                detail=f"Unknown discovery source '{raw_id}'. Valid sources: {', '.join(KNOWN_DISCOVERY_SOURCES)}",
            )
        try:
            built_sources.append(
                build_discovery_source(
                    norm_id,
                    greenhouse_boards=payload.greenhouse_boards,
                )
            )
        except Exception as exc:
            raise HTTPException(
                status_code=status.HTTP_500_INTERNAL_SERVER_ERROR,
                detail=f"Could not initialize source '{norm_id}': {exc}",
            ) from exc

    summary = await run_discovery(
        profile=profile,
        db=db,
        sources=built_sources,
        max_results_per_source=payload.max_results_per_source,
        evaluate=payload.evaluate,
        threshold=_apply_threshold(),
    )

    return DiscoveryRunResponse(
        profile_name=summary["profile_name"],
        saved_count=summary["saved_count"],
        new_count=summary["new_count"],
        evaluated_count=summary["evaluated_count"],
        source_results=[
            SourceHealthResponse.model_validate(item)
            for item in summary["source_results"]
        ],
        jobs=[serialize_job(job) for job in summary["jobs"]],
        coverage_summary=summary["coverage_summary"],
    )
