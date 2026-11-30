"""Agent control router.

POST /agent/start   — atomically reserve a durable run and launch it in the background
POST /agent/stop    — request a graceful stop (prevents new sends, preserves in-flight outcome)
GET  /agent/status  — return current durable run state, mode, effective policy, and counts
GET  /agent/runs    — list recent durable runs for a profile
"""

import logging
from datetime import datetime
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Query, status
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_db
from app.models.db import AgentRun, Profile
from app.services.agent_runner import (
    AgentStatus,
    ProfileNotFoundError,
    RunConflictError,
    get_status,
    reserve_and_start_run,
    stop_agent,
)
from app.services.login_manager import (
    VALID_LOGIN_BOARDS,
    get_board_login_status,
    logout_board_session,
    start_board_login,
    verify_board_session,
)
from app.services.run_policy import EffectiveRunPolicy, RunMode, RunPolicyOverrides

logger = logging.getLogger(__name__)

router = APIRouter(tags=["agent"])


# ---------------------------------------------------------------------------
# Request / response schemas
# ---------------------------------------------------------------------------


class StartRequest(BaseModel):
    profile_name: str
    mode: RunMode = "assisted"
    overrides: RunPolicyOverrides | None = None


class StartResponse(BaseModel):
    detail: str
    run_id: int
    mode: RunMode
    policy: EffectiveRunPolicy


class CurrentJobInfo(BaseModel):
    title: str
    company: str
    url: str
    source: str | None = None


class AgentStatusResponse(BaseModel):
    status: AgentStatus
    run_id: int | None = None
    mode: RunMode = "assisted"
    policy: EffectiveRunPolicy | None = None
    current_job: CurrentJobInfo | None
    jobs_discovered: int = 0
    jobs_evaluated: int = 0
    jobs_applied: int
    jobs_skipped: int = 0
    jobs_manual_required: int = 0
    errors: list[str]
    started_at: str | None
    stopped_at: str | None
    profile: str | None


class AgentRunResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    profile_id: int
    profile_name: str
    mode: RunMode
    status: AgentStatus
    policy_json: dict[str, Any]
    jobs_discovered: int
    jobs_evaluated: int
    jobs_applied: int
    jobs_skipped: int
    jobs_manual_required: int
    errors_json: list[str]
    last_error: str | None = None
    started_at: datetime
    stopped_at: datetime | None = None
    updated_at: datetime | None = None


# ---------------------------------------------------------------------------
# Endpoints
# ---------------------------------------------------------------------------


@router.post("/start", response_model=StartResponse, status_code=status.HTTP_202_ACCEPTED)
async def start(
    payload: StartRequest,
    db: AsyncSession = Depends(get_db),
) -> StartResponse:
    """Atomically reserve and start a durable run for *profile_name*.

    Omitted ``mode`` defaults to ``"assisted"``.
    Returns 409 if the agent is already ``running`` or ``stopping``.
    Returns 404 if the profile does not exist.
    """
    try:
        run_row, policy, _ = await reserve_and_start_run(
            payload.profile_name,
            db,
            mode=payload.mode,
            overrides=payload.overrides,
        )
    except RunConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc
    except ProfileNotFoundError as exc:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=str(exc),
        ) from exc

    logger.info(
        "Agent run_id=%d reserved for profile '%s' (mode=%s)",
        run_row.id,
        payload.profile_name,
        policy.mode,
    )
    return StartResponse(
        detail=f"Agent started for profile '{payload.profile_name}' in {policy.mode} mode",
        run_id=run_row.id,
        mode=policy.mode,
        policy=policy,
    )


@router.post("/stop", status_code=status.HTTP_200_OK)
async def stop() -> dict[str, str]:
    """Request the running agent to stop gracefully.

    Returns 409 if the agent is not currently running.
    """
    try:
        await stop_agent()
    except RunConflictError as exc:
        raise HTTPException(
            status_code=status.HTTP_409_CONFLICT,
            detail=str(exc),
        ) from exc

    return {"detail": "Stop signal sent — agent will finish its current step and halt"}


@router.get("/status", response_model=AgentStatusResponse)
async def agent_status() -> AgentStatusResponse:
    """Return the current durable agent state."""
    return AgentStatusResponse(**get_status())


@router.get("/runs", response_model=list[AgentRunResponse])
async def list_runs(
    profile: str = Query(..., min_length=1, description="Profile name"),
    limit: int = Query(default=20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
) -> list[AgentRunResponse]:
    """Return recent durable runs for *profile* newest first."""
    prof_res = await db.execute(select(Profile).where(Profile.name == profile))
    prof = prof_res.scalar_one_or_none()
    if prof is None:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Profile '{profile}' not found",
        )

    runs_res = await db.execute(
        select(AgentRun)
        .where(AgentRun.profile_id == prof.id)
        .order_by(AgentRun.id.desc())
        .limit(limit)
    )
    return [AgentRunResponse.model_validate(r) for r in runs_res.scalars().all()]


# ---------------------------------------------------------------------------
# Board login (profile-isolated session + observable headed-login handoff)
# ---------------------------------------------------------------------------


async def _validate_board_and_profile(
    board: str,
    profile: str | None,
    db: AsyncSession,
) -> tuple[str, str | None]:
    norm_board = board.strip().lower()
    if norm_board not in VALID_LOGIN_BOARDS:
        raise HTTPException(status_code=404, detail=f"Unknown board: {board}")
    if profile is not None:
        prof_res = await db.execute(select(Profile).where(Profile.name == profile))
        if prof_res.scalar_one_or_none() is None:
            raise HTTPException(status_code=404, detail=f"Profile '{profile}' not found")
    return norm_board, profile


@router.get("/login/{board}")
async def board_login_status(
    board: str,
    profile: str | None = Query(default=None, min_length=1, description="Profile name"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Return profile-isolated connection status, live auth state, and viewer handoff info."""
    norm_board, prof_name = await _validate_board_and_profile(board, profile, db)
    return get_board_login_status(norm_board, prof_name)


@router.post("/login/{board}")
async def login_board(
    board: str,
    profile: str | None = Query(default=None, min_length=1, description="Profile name"),
    wait: bool = Query(default=False, description="Wait synchronously for headed login to finish"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Start observable headed browser login for ``(profile, board)`` with viewer URL handoff."""
    norm_board, prof_name = await _validate_board_and_profile(board, profile, db)
    status_payload = await start_board_login(norm_board, prof_name, wait=wait)
    return {"ok": True, **status_payload}


@router.post("/login/{board}/verify")
async def verify_board_login(
    board: str,
    profile: str | None = Query(default=None, min_length=1, description="Profile name"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Verify saved session authentication state live, independent of file age."""
    norm_board, prof_name = await _validate_board_and_profile(board, profile, db)
    status_payload = await verify_board_session(norm_board, prof_name)
    return {"ok": True, **status_payload}


@router.delete("/login/{board}")
async def logout_board(
    board: str,
    profile: str | None = Query(default=None, min_length=1, description="Profile name"),
    db: AsyncSession = Depends(get_db),
) -> dict[str, Any]:
    """Invalidate ONLY the saved session for ``(profile, board)``."""
    norm_board, prof_name = await _validate_board_and_profile(board, profile, db)
    status_payload = logout_board_session(norm_board, prof_name)
    return {"ok": True, **status_payload}
