"""Agent runner — orchestrates the autonomous job-application bot.

This module owns the global agent state (singleton) and exposes
start_agent / stop_agent / get_status as the public interface.

The agent loop:
  1. Load the active profile from the DB.
  2. Instantiate enabled job-board plugins (ENABLED_BOARDS env var).
  3. For each board: search → score each listing → apply if score >= threshold.
  4. Emit WebSocket events at every significant step.
  5. Persist applied jobs to the DB.
  6. Stop when MAX_APPLICATIONS_PER_RUN is reached or status flips to
     "stopping".

Environment variables:
    ENABLED_BOARDS            — comma-separated list, e.g. "indeed,computrabajo"
    MAX_APPLICATIONS_PER_RUN  — hard cap per run (default 5)
    APPLY_SCORE_THRESHOLD     — minimum score to apply (default 70)
"""

import logging
import os
from datetime import UTC, datetime
from typing import Literal

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.db import Job, Profile
from app.plugins.base_board import BaseJobBoard, CaptchaDetectedError, JobListing
from app.services import config_store
from app.services.job_scorer import evaluate_job
from app.services.job_store import upsert_vacancy

logger = logging.getLogger(__name__)

AgentStatus = Literal["idle", "running", "stopping", "stopped", "error"]

# ---------------------------------------------------------------------------
# Singleton state
# ---------------------------------------------------------------------------

_state: dict = {
    "status": "idle",
    "current_job": None,
    "jobs_applied": 0,
    "errors": [],
    "started_at": None,
    "stopped_at": None,
    "profile": None,
}

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _env_max_apps() -> int:
    cfg = config_store.get("max_applications_per_run")
    if cfg is not None:
        return int(cfg)
    return int(os.getenv("MAX_APPLICATIONS_PER_RUN", "5"))


def _env_threshold() -> int:
    return int(os.getenv("APPLY_SCORE_THRESHOLD", "70"))


def _enabled_boards() -> list[str]:
    """Return the list of enabled boards from config_store (Settings UI), falling back to env var."""
    cfg = config_store.get("enabled_boards")
    if cfg and isinstance(cfg, list):
        return [b.strip().lower() for b in cfg if b.strip()]
    raw = os.getenv("ENABLED_BOARDS", "indeed,computrabajo")
    return [b.strip().lower() for b in raw.split(",") if b.strip()]


def _build_plugins() -> list[BaseJobBoard]:
    """Instantiate plugins for every board listed in enabled_boards."""
    boards: list[BaseJobBoard] = []
    enabled = _enabled_boards()
    logger.info("Enabled boards: %s", enabled)

    if "indeed" in enabled:
        try:
            from app.plugins.indeed import IndeedBoard  # noqa: PLC0415
            boards.append(IndeedBoard())
            logger.debug("Indeed plugin loaded")
        except Exception as exc:
            logger.warning("Could not load Indeed plugin: %s", exc)

    if "computrabajo" in enabled:
        try:
            from app.plugins.computrabajo import ComputrabajoBoard  # noqa: PLC0415
            boards.append(ComputrabajoBoard())
            logger.debug("Computrabajo plugin loaded")
        except Exception as exc:
            logger.warning("Could not load Computrabajo plugin: %s", exc)

    return boards


async def _broadcast(event: dict) -> None:
    """Emit a WebSocket event to all connected clients.

    Import is deferred to avoid a circular import between main.py and
    this module.
    """
    try:
        from app.main import broadcast  # noqa: PLC0415
        await broadcast(event)
    except Exception as exc:
        # WebSocket broadcast must never crash the agent loop
        logger.debug("broadcast error (non-fatal): %s", exc)


def _ts() -> str:
    return datetime.now(UTC).isoformat()


def _build_event(
    event_type: str,
    data: dict,
    profile: str | None = None,
) -> dict:
    """Build a standard WebSocket event envelope with profile context."""
    resolved_profile = profile if profile is not None else _state["profile"]
    payload = dict(data)
    if resolved_profile is not None and "profile" not in payload:
        payload["profile"] = resolved_profile
    return {
        "type": event_type,
        "profile": resolved_profile,
        "data": payload,
        "timestamp": _ts(),
    }


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def get_status() -> dict:
    """Return a snapshot of the current agent state."""
    current_job = _state["current_job"]
    return {
        "status": _state["status"],
        "current_job": dict(current_job) if isinstance(current_job, dict) else None,
        "jobs_applied": _state["jobs_applied"],
        "errors": list(_state["errors"]),
        "started_at": _state["started_at"],
        "stopped_at": _state["stopped_at"],
        "profile": _state["profile"],
    }


async def stop_agent() -> None:
    """Request the running agent to stop gracefully."""
    if _state["status"] == "running":
        _state["status"] = "stopping"
        logger.info("Agent stop requested")
        await _broadcast(
            _build_event(
                "status",
                {"status": "stopping", "jobs_applied": _state["jobs_applied"]},
            )
        )


async def start_agent(profile_name: str) -> None:
    """Entry point for the background agent task.

    Loads the profile, iterates over boards, scores and applies to jobs,
    then transitions to "stopped" when done.

    This function is designed to run inside asyncio.create_task() —
    it manages its own DB session internally.
    """
    if _state["status"] == "running":
        logger.warning("start_agent called while already running — ignoring")
        return

    # Reset state
    _state.update(
        {
            "status": "running",
            "current_job": None,
            "jobs_applied": 0,
            "errors": [],
            "started_at": _ts(),
            "stopped_at": None,
            "profile": profile_name,
        }
    )

    await _broadcast(
        _build_event(
            "status",
            {"status": "running", "jobs_applied": 0},
            profile=profile_name,
        )
    )
    logger.info("Agent started for profile '%s'", profile_name)

    try:
        async with AsyncSessionLocal() as db:
            await _run_loop(profile_name, db)
    except Exception as exc:
        logger.exception("Agent run failed with unexpected error: %s", exc)
        _state["status"] = "error"
        _state["errors"].append(str(exc))
        await _broadcast(
            _build_event(
                "error",
                {"message": f"Agent crashed: {exc}"},
                profile=profile_name,
            )
        )
    finally:
        if _state["status"] not in ("error",):
            _state["status"] = "stopped"
        _state["current_job"] = None
        _state["stopped_at"] = _ts()
        await _broadcast(
            _build_event(
                "status",
                {
                    "status": _state["status"],
                    "jobs_applied": _state["jobs_applied"],
                },
                profile=profile_name,
            )
        )
        logger.info(
            "Agent finished — status=%s jobs_applied=%d",
            _state["status"],
            _state["jobs_applied"],
        )


# ---------------------------------------------------------------------------
# Internal loop
# ---------------------------------------------------------------------------


async def _run_loop(profile_name: str, db: AsyncSession) -> None:
    """Main agent work loop — runs inside the open DB session."""
    max_apps = _env_max_apps()
    threshold = _env_threshold()

    # Load the profile
    result = await db.execute(
        select(Profile).where(Profile.name == profile_name)
    )
    profile = result.scalar_one_or_none()
    if profile is None:
        raise ValueError(f"Profile '{profile_name}' not found in DB")

    preferences = profile.preferences or {}
    keywords: list[str] = preferences.get("keywords", [])
    locations: list[str] = preferences.get("locations", [])
    remote_only: bool = preferences.get("remote_only", False)

    cv_path = f"data/profiles/{profile_name}/cv.pdf"

    plugins = _build_plugins()
    if not plugins:
        logger.warning("No job-board plugins available — agent will not run")
        await _broadcast(
            _build_event(
                "error",
                {"message": "No job-board plugins available"},
                profile=profile_name,
            )
        )
        return

    # Populate registry so _process_job can look up boards by source name
    _register_plugins(plugins)

    for board in plugins:
        if _state["status"] == "stopping":
            logger.info("Agent stopping — skipping remaining boards")
            break

        if _state["jobs_applied"] >= max_apps:
            logger.info("MAX_APPLICATIONS_PER_RUN reached — stopping")
            break

        board_name = type(board).__name__
        logger.info("Searching on %s …", board_name)

        try:
            listings = await board.search(keywords, locations, remote_only)
        except CaptchaDetectedError as exc:
            logger.warning("CAPTCHA on %s — isolating source and continuing remaining boards: %s", board_name, exc)
            _state["errors"].append(f"{board_name} blocked (CAPTCHA): {exc}")
            await _broadcast(
                _build_event(
                    "error",
                    {"message": f"{board_name} blocked: {exc}", "source": board.source_id},
                    profile=profile_name,
                )
            )
            continue
        except Exception as exc:
            logger.error("Search on %s failed: %s", board_name, exc)
            _state["errors"].append(str(exc))
            await _broadcast(
                _build_event(
                    "error",
                    {"message": f"{board_name} search error: {exc}", "source": board.source_id},
                    profile=profile_name,
                )
            )
            continue

        for job in listings:
            if _state["status"] == "stopping":
                break

            if _state["jobs_applied"] >= max_apps:
                break

            await _process_job(job, profile, cv_path, preferences, db, threshold)


async def _process_job(
    job: JobListing,
    profile: Profile,
    cv_path: str,
    profile_data: dict,
    db: AsyncSession,
    threshold: int,
) -> None:
    """Persist discovery, evaluate against profile, and apply if eligible."""
    profile_name = profile.name

    # Persist discovery BEFORE scoring so company, description, and metadata are retained
    job_row, _ = await upsert_vacancy(
        db,
        profile_id=profile.id,
        url=job.url,
        title=job.title,
        company=job.company,
        description=job.description,
        source=job.source or "board",
        location=job.location or None,
        salary_text=job.salary,
    )

    # Announce discovery
    _state["current_job"] = {
        "title": job.title,
        "company": job.company,
        "url": job.url,
        "source": job.source or None,
    }
    await _broadcast(
        _build_event(
            "job_found",
            {
                "title": job.title,
                "company": job.company,
                "url": job.url,
                "source": job.source,
            },
            profile=profile_name,
        )
    )

    # Never resend a previously applied vacancy
    if job_row.status == "applied":
        await _broadcast(
            _build_event(
                "skipped",
                {
                    "title": job.title,
                    "company": job.company,
                    "url": job.url,
                    "score": job_row.score,
                    "reason": "already applied",
                },
                profile=profile_name,
            )
        )
        return

    # Evaluate via fingerprinted cache + deterministic filters + LLM
    evaluated, _ = await evaluate_job(job_row, profile, db, threshold=threshold)

    if evaluated.evaluation_status in ("needs_profile", "failed"):
        err_msg = evaluated.last_error or f"Evaluation {evaluated.evaluation_status}"
        _state["errors"].append(err_msg)
        await _broadcast(
            _build_event(
                "error",
                {"message": err_msg, "job_url": job.url},
                profile=profile_name,
            )
        )
        return

    eval_data = evaluated.evaluation_json or {}
    await _broadcast(
        _build_event(
            "job_scored",
            {
                "title": job.title,
                "company": job.company,
                "url": job.url,
                "score": evaluated.score,
                "recommendation": eval_data.get("recommendation") or "",
                "reasons": list(eval_data.get("reasons", [])),
                "concerns": list(eval_data.get("concerns", [])),
            },
            profile=profile_name,
        )
    )

    if (
        evaluated.score is None
        or evaluated.score < threshold
        or evaluated.status == "rejected"
    ):
        skip_reason = (
            "; ".join(eval_data.get("concerns", []))
            if eval_data.get("deterministic_rejected")
            else "score too low"
        )
        await _broadcast(
            _build_event(
                "skipped",
                {
                    "title": job.title,
                    "company": job.company,
                    "url": job.url,
                    "score": evaluated.score,
                    "reason": skip_reason,
                },
                profile=profile_name,
            )
        )
        logger.info(
            "Skipped '%s' @ %s (score=%s < threshold=%d)",
            job.title,
            job.company,
            evaluated.score,
            threshold,
        )
        return

    # Determine the right board to apply with
    board_name = job.source.lower()
    board = _get_board_for_source(board_name)

    applied = False
    if board is not None:
        try:
            await _broadcast(
                _build_event(
                    "applying",
                    {
                        "title": job.title,
                        "company": job.company,
                        "url": job.url,
                    },
                    profile=profile_name,
                )
            )
            applied = await board.apply(job, cv_path, profile_data)
        except CaptchaDetectedError as exc:
            _state["errors"].append(str(exc))
            await _broadcast(
                _build_event(
                    "error",
                    {"message": str(exc), "job_url": job.url},
                    profile=profile_name,
                )
            )
            _state["status"] = "stopping"
            return
        except Exception as exc:
            logger.error("Apply failed for %s: %s", job.url, exc)
            _state["errors"].append(str(exc))
            await _broadcast(
                _build_event(
                    "error",
                    {"message": str(exc), "job_url": job.url},
                    profile=profile_name,
                )
            )
    else:
        logger.warning("No board available to apply via source='%s'", board_name)

    if applied:
        _state["jobs_applied"] += 1

        # Persist to DB without erasing evaluation details
        await _persist_application(evaluated, db)

        await _broadcast(
            _build_event(
                "applied",
                {
                    "title": job.title,
                    "company": job.company,
                    "url": job.url,
                    "score": evaluated.score,
                },
                profile=profile_name,
            )
        )
        logger.info(
            "Applied to '%s' @ %s (score=%s) — total=%d",
            job.title,
            job.company,
            evaluated.score,
            _state["jobs_applied"],
        )
    else:
        await _broadcast(
            _build_event(
                "skipped",
                {
                    "title": job.title,
                    "company": job.company,
                    "url": job.url,
                    "score": evaluated.score,
                    "reason": "apply returned False (no compatible form)",
                },
                profile=profile_name,
            )
        )


async def _persist_application(
    job_row: Job,
    db: AsyncSession,
) -> None:
    """Record a submitted application on an existing Job row without losing evaluation data."""
    now = datetime.now(UTC)
    job_row.status = "applied"
    job_row.applied_at = now
    job_row.application_provenance = "agent"
    job_row.updated_at = now
    await db.commit()


# Module-level plugin registry so we can resolve source → board in
# _process_job without re-instantiating on every call.
_plugin_registry: dict[str, BaseJobBoard] = {}


def _get_board_for_source(source: str) -> BaseJobBoard | None:
    """Return the cached plugin instance matching *source*, or None."""
    return _plugin_registry.get(source)


def _register_plugins(plugins: list[BaseJobBoard]) -> None:
    """Populate the module-level plugin registry."""
    for plugin in plugins:
        name = type(plugin).__name__.lower().replace("board", "")
        _plugin_registry[name] = plugin
