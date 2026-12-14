"""Agent runner — orchestrates durable assisted and automatic runs.

Key M2 guarantees:
  - Atomic run reservation via an ``asyncio.Lock`` + owned background task:
    rejects concurrent starts during ``running`` or ``stopping``.
  - Persists an ``AgentRun`` row with frozen effective policy and frozen
    candidate snapshot (CV hash, parsed CV, preferences) BEFORE launching work,
    so edits mid-run never silently alter active-run inputs.
  - Assisted mode prepares ``awaiting_approval`` attempts and NEVER dispatches
    any external application before explicit user approval.
  - Automatic mode routes eligible vacancies through the exact same
    ``application_service.execute_attempt`` executor under frozen caps
    (source scope, score threshold, evaluation budget, duration, submission cap).
  - Stop prevents new sends while letting any already-dispatched attempt finish
    and record its truthful outcome.
  - Restart reconciliation marks unfinished runs ``interrupted`` and in-flight
    submits ``unknown``.
"""

from __future__ import annotations

import asyncio
import logging
import os
import time
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import AsyncSessionLocal
from app.models.db import AgentRun, ApplicationAttempt, CVCache, Profile
from app.plugins.base_board import BaseJobBoard, CaptchaDetectedError, JobListing
from app.plugins.computrabajo_parser import extract_offer_id, strip_list_tracking_fragment
from app.routers import profiles as profiles_router
from app.services import config_store
from app.services.application_service import (
    ApplicationConflictError,
    create_automatic_attempt,
    execute_attempt,
    prepare_assisted_attempt,
)
from app.services.discovery_planner import (
    collect_approved_role_terms,
    matches_target_role_title,
    resolve_search_terms,
)
from app.services.job_scorer import evaluate_job
from app.services.job_store import upsert_vacancy
from app.services.run_policy import (
    EffectiveRunPolicy,
    RunMode,
    RunPolicyOverrides,
    RunStatus,
    capture_candidate_snapshot,
    cleanup_cv_pdf_snapshot,
    freeze_cv_pdf_snapshot,
    resolve_effective_policy,
)
from app.services.url_normalizer import normalize_job_url

logger = logging.getLogger(__name__)

AgentStatus = RunStatus


class RunConflictError(Exception):
    """Raised when a start/stop request conflicts with current run state (HTTP 409)."""


class ProfileNotFoundError(Exception):
    """Raised when the requested profile does not exist (HTTP 404)."""


# ---------------------------------------------------------------------------
# Singleton state, atomic lock, and owned background task
# ---------------------------------------------------------------------------

_run_lock = asyncio.Lock()
_active_task: asyncio.Task[None] | None = None

_state: dict[str, Any] = {
    "status": "idle",
    "run_id": None,
    "mode": "assisted",
    "policy": None,
    "current_job": None,
    "jobs_discovered": 0,
    "jobs_evaluated": 0,
    "jobs_applied": 0,
    "jobs_skipped": 0,
    "jobs_manual_required": 0,
    "errors": [],
    "started_at": None,
    "stopped_at": None,
    "profile": None,
}

# Module-level plugin registry keyed by (profile_name, source_id) (or ("", source_id))
# so automatic runner execution and assisted POST /jobs/{id}/apply stay profile-isolated.
_plugin_registry: dict[tuple[str, str], BaseJobBoard] = {}


def reset_runner_state() -> None:
    """Reset in-memory runner singletons (used by isolated tests)."""
    global _active_task
    _active_task = None
    _state.update(
        {
            "status": "idle",
            "run_id": None,
            "mode": "assisted",
            "policy": None,
            "current_job": None,
            "jobs_discovered": 0,
            "jobs_evaluated": 0,
            "jobs_applied": 0,
            "jobs_skipped": 0,
            "jobs_manual_required": 0,
            "errors": [],
            "started_at": None,
            "stopped_at": None,
            "profile": None,
        }
    )
    _plugin_registry.clear()


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _enabled_boards(sources_override: list[str] | None = None) -> list[str]:
    """Return enabled browser boards from policy override, config_store, or env."""
    if sources_override is not None:
        return [b.strip().lower() for b in sources_override if b.strip()]
    cfg = config_store.get("enabled_boards")
    if cfg and isinstance(cfg, list):
        return [b.strip().lower() for b in cfg if b.strip()]
    raw = os.getenv("ENABLED_BOARDS", "indeed,computrabajo")
    return [b.strip().lower() for b in raw.split(",") if b.strip()]


def _build_plugins(
    sources: list[str] | None = None,
    *,
    profile_name: str | None = None,
) -> list[BaseJobBoard]:
    """Instantiate board plugins matching *sources* (or enabled_boards) scoped to *profile_name*."""
    boards: list[BaseJobBoard] = []
    enabled = _enabled_boards(sources)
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

            boards.append(ComputrabajoBoard(profile_name=profile_name))
            logger.debug("Computrabajo plugin loaded (profile=%s)", profile_name)
        except Exception as exc:
            logger.warning("Could not load Computrabajo plugin: %s", exc)

    return boards


def _build_plugins_for_run(
    sources: list[str],
    *,
    profile_name: str | None = None,
) -> list[BaseJobBoard]:
    """Build plugins respecting both custom monkeypatched ``_build_plugins()`` and source scope."""
    try:
        plugins = _build_plugins(sources, profile_name=profile_name)
    except TypeError:
        try:
            plugins = _build_plugins(sources)
        except TypeError:
            # Backward compatibility with tests that monkeypatch ``_build_plugins`` as 0-arg lambda
            plugins = _build_plugins()

    if not sources:
        return plugins

    allowed = {s.strip().lower() for s in sources if s.strip()}
    filtered = [p for p in plugins if p.source_id in allowed]
    # If tests injected fake boards without matching default env names, keep them when no explicit override excluded them
    return filtered if filtered else plugins


def _register_plugins(plugins: list[BaseJobBoard], *, profile_name: str | None = None) -> None:
    """Populate the module-level plugin registry scoped by profile."""
    prof_key = (profile_name or "").strip()
    for plugin in plugins:
        _plugin_registry[(prof_key, plugin.source_id)] = plugin


def resolve_board_for_source(
    source: str,
    *,
    profile_name: str | None = None,
) -> BaseJobBoard | None:
    """Resolve a profile-scoped board executor for *source* (used by automatic and assisted apply)."""
    key = (source or "").strip().lower()
    if not key:
        return None
    prof_key = (profile_name or "").strip()
    if (prof_key, key) in _plugin_registry:
        return _plugin_registry[(prof_key, key)]
    if ("", key) in _plugin_registry:
        return _plugin_registry[("", key)]
    if key == "indeed":
        try:
            from app.plugins.indeed import IndeedBoard  # noqa: PLC0415

            board = IndeedBoard()
            _plugin_registry[(prof_key, key)] = board
            return board
        except Exception:
            return None
    if key == "computrabajo":
        try:
            from app.plugins.computrabajo import ComputrabajoBoard  # noqa: PLC0415

            board = ComputrabajoBoard(profile_name=profile_name)
            _plugin_registry[(prof_key, key)] = board
            return board
        except Exception:
            return None
    return None


async def _broadcast(event: dict[str, Any]) -> None:
    """Emit a WebSocket event to all connected clients without crashing the runner."""
    try:
        from app.main import broadcast  # noqa: PLC0415

        await broadcast(event)
    except Exception as exc:
        logger.debug("broadcast error (non-fatal): %s", exc)


def _ts() -> str:
    return datetime.now(UTC).isoformat()


def _build_event(
    event_type: str,
    data: dict[str, Any],
    profile: str | None = None,
    run_id: int | None = None,
) -> dict[str, Any]:
    """Build a standard WebSocket event envelope with profile and run context."""
    resolved_profile = profile if profile is not None else _state["profile"]
    resolved_run_id = run_id if run_id is not None else _state["run_id"]
    payload = dict(data)
    if resolved_profile is not None and "profile" not in payload:
        payload["profile"] = resolved_profile
    if resolved_run_id is not None and "run_id" not in payload:
        payload["run_id"] = resolved_run_id
    return {
        "type": event_type,
        "profile": resolved_profile,
        "run_id": resolved_run_id,
        "data": payload,
        "timestamp": _ts(),
    }


def _is_active_locked() -> bool:
    if _state["status"] in ("running", "stopping"):
        return True
    if _active_task is not None and not _active_task.done():
        return True
    return False


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def get_status() -> dict[str, Any]:
    """Return a snapshot of the current agent state."""
    current_job = _state["current_job"]
    policy = _state["policy"]
    return {
        "status": _state["status"],
        "run_id": _state["run_id"],
        "mode": _state["mode"],
        "policy": dict(policy) if isinstance(policy, dict) else None,
        "current_job": dict(current_job) if isinstance(current_job, dict) else None,
        "jobs_discovered": _state["jobs_discovered"],
        "jobs_evaluated": _state["jobs_evaluated"],
        "jobs_applied": _state["jobs_applied"],
        "jobs_skipped": _state["jobs_skipped"],
        "jobs_manual_required": _state["jobs_manual_required"],
        "errors": list(_state["errors"]),
        "started_at": _state["started_at"],
        "stopped_at": _state["stopped_at"],
        "profile": _state["profile"],
    }


async def reserve_and_start_run(
    profile_name: str,
    db: AsyncSession,
    *,
    mode: RunMode = "assisted",
    overrides: RunPolicyOverrides | None = None,
) -> tuple[AgentRun, EffectiveRunPolicy, asyncio.Task[None]]:
    """Atomically reserve a durable ``AgentRun`` and launch its owned background task.

    Raises:
        RunConflictError (409) if a run is already ``running`` or ``stopping``.
        ProfileNotFoundError (404) if *profile_name* does not exist.
    """
    global _active_task

    async with _run_lock:
        if _is_active_locked():
            raise RunConflictError(
                f"Agent is already {_state['status']}. Wait for it to finish or stop first."
            )

        prof_res = await db.execute(select(Profile).where(Profile.name == profile_name))
        profile = prof_res.scalar_one_or_none()
        if profile is None:
            raise ProfileNotFoundError(f"Profile '{profile_name}' not found")

        cv_res = await db.execute(select(CVCache).where(CVCache.profile_id == profile.id))
        cv_cache = cv_res.scalar_one_or_none()

        policy = resolve_effective_policy(profile, mode=mode, overrides=overrides)
        snapshot = capture_candidate_snapshot(profile, cv_cache)
        now = datetime.now(UTC)

        run_row = AgentRun(
            profile_id=profile.id,
            profile_name=profile.name,
            mode=policy.mode,
            status="running",
            policy_json=policy.model_dump(),
            candidate_snapshot_json=snapshot,
            started_at=now,
            updated_at=now,
        )
        db.add(run_row)
        await db.commit()
        await db.refresh(run_row)

        # Freeze the CV PDF bytes at run reservation time so mid-run uploads cannot alter active-run sends
        cv_snapshot_path, cv_pdf_sha256 = freeze_cv_pdf_snapshot(profile.name, run_row.id)
        if cv_snapshot_path is not None:
            snapshot["cv_snapshot_path"] = cv_snapshot_path
            snapshot["cv_pdf_sha256"] = cv_pdf_sha256
            run_row.candidate_snapshot_json = dict(snapshot)
            await db.commit()
            await db.refresh(run_row)

        # Reserve state atomically BEFORE yielding control to the background task
        _state.update(
            {
                "status": "running",
                "run_id": run_row.id,
                "mode": policy.mode,
                "policy": policy.model_dump(),
                "current_job": None,
                "jobs_discovered": 0,
                "jobs_evaluated": 0,
                "jobs_applied": 0,
                "jobs_skipped": 0,
                "jobs_manual_required": 0,
                "errors": [],
                "started_at": now.isoformat(),
                "stopped_at": None,
                "profile": profile.name,
            }
        )

        task = asyncio.create_task(
            _execute_reserved_run(run_row.id, profile.name, policy, snapshot)
        )
        _active_task = task
        return run_row, policy, task


async def stop_agent() -> None:
    """Request the running agent to stop gracefully without aborting an in-flight send."""
    async with _run_lock:
        if _state["status"] != "running":
            raise RunConflictError(
                f"Agent is not running (current status: {_state['status']})"
            )
        _state["status"] = "stopping"
        run_id = _state["run_id"]
        profile_name = _state["profile"]

    if run_id is not None:
        async with AsyncSessionLocal() as db:
            res = await db.execute(select(AgentRun).where(AgentRun.id == run_id))
            run_row = res.scalar_one_or_none()
            if run_row is not None and run_row.status == "running":
                run_row.status = "stopping"
                run_row.updated_at = datetime.now(UTC)
                await db.commit()

    logger.info("Agent stop requested for run_id=%s", run_id)
    await _broadcast(
        _build_event(
            "status",
            {
                "status": "stopping",
                "jobs_applied": _state["jobs_applied"],
                "mode": _state["mode"],
            },
            profile=profile_name,
            run_id=run_id,
        )
    )


async def start_agent(
    profile_name: str,
    *,
    mode: RunMode = "assisted",
    overrides: RunPolicyOverrides | None = None,
) -> None:
    """Reserve and run an agent execution to completion (used by direct callers/tests)."""
    async with AsyncSessionLocal() as db:
        _, _, task = await reserve_and_start_run(
            profile_name,
            db,
            mode=mode,
            overrides=overrides,
        )
    await task


# ---------------------------------------------------------------------------
# Internal execution loop
# ---------------------------------------------------------------------------


async def _sync_run_row(
    db: AsyncSession,
    run_id: int,
    *,
    final_status: RunStatus | None = None,
    last_error: str | None = None,
) -> None:
    res = await db.execute(select(AgentRun).where(AgentRun.id == run_id))
    run_row = res.scalar_one_or_none()
    if run_row is None:
        return
    now = datetime.now(UTC)
    run_row.jobs_discovered = int(_state["jobs_discovered"])
    run_row.jobs_evaluated = int(_state["jobs_evaluated"])
    run_row.jobs_applied = int(_state["jobs_applied"])
    run_row.jobs_skipped = int(_state["jobs_skipped"])
    run_row.jobs_manual_required = int(_state["jobs_manual_required"])
    run_row.errors_json = list(_state["errors"])
    if last_error is not None:
        run_row.last_error = last_error
    if final_status is not None:
        run_row.status = final_status
        run_row.stopped_at = now
    run_row.updated_at = now
    await db.commit()


async def _execute_reserved_run(
    run_id: int,
    profile_name: str,
    policy: EffectiveRunPolicy,
    snapshot: dict[str, Any],
) -> None:
    """Execute a reserved ``AgentRun`` using ONLY its frozen policy & snapshot."""
    global _active_task

    await _broadcast(
        _build_event(
            "status",
            {
                "status": "running",
                "jobs_applied": 0,
                "mode": policy.mode,
            },
            profile=profile_name,
            run_id=run_id,
        )
    )
    logger.info("Agent run_id=%d started for profile '%s' (mode=%s)", run_id, profile_name, policy.mode)

    final_status: RunStatus = "stopped"
    last_error: str | None = None

    try:
        async with AsyncSessionLocal() as db:
            final_status = await _run_loop(run_id, profile_name, policy, snapshot, db)
    except Exception as exc:
        logger.exception("Agent run_id=%d failed with unexpected error: %s", run_id, exc)
        final_status = "error"
        last_error = str(exc)
        _state["errors"].append(str(exc))
        await _broadcast(
            _build_event(
                "error",
                {"message": f"Agent crashed: {exc}"},
                profile=profile_name,
                run_id=run_id,
            )
        )
    finally:
        cleanup_cv_pdf_snapshot(snapshot)
        async with _run_lock:
            _state["status"] = final_status
            _state["current_job"] = None
            _state["stopped_at"] = _ts()
            _active_task = None

        try:
            async with AsyncSessionLocal() as db:
                await _sync_run_row(
                    db,
                    run_id,
                    final_status=final_status,
                    last_error=last_error,
                )
        except Exception as exc:
            logger.warning("Could not persist final AgentRun state for run_id=%d: %s", run_id, exc)

        await _broadcast(
            _build_event(
                "status",
                {
                    "status": final_status,
                    "jobs_applied": _state["jobs_applied"],
                    "mode": policy.mode,
                },
                profile=profile_name,
                run_id=run_id,
            )
        )
        logger.info(
            "Agent run_id=%d finished — status=%s applied=%d evaluated=%d",
            run_id,
            final_status,
            _state["jobs_applied"],
            _state["jobs_evaluated"],
        )


def _vacancy_identity_keys(job: JobListing, board_source: str) -> tuple[str, ...]:
    """Compute canonical identity keys for cross-query/cross-board deduplication."""
    keys: list[str] = []
    source = (job.source or board_source or "").strip().lower()
    offer_id = (extract_offer_id(job.url) if source == "computrabajo" else None) or job.source_job_id
    if offer_id:
        keys.append(f"id:{source}:{str(offer_id).strip().upper()}")
    clean_url = strip_list_tracking_fragment(job.url) if source == "computrabajo" else job.url
    norm_url = normalize_job_url(clean_url)
    if norm_url:
        keys.append(f"url:{norm_url}")
    return tuple(keys)


def _deadline_exceeded(monotonic_start: float, max_duration_seconds: int) -> bool:
    return (time.monotonic() - monotonic_start) >= max_duration_seconds


async def _run_loop(
    run_id: int,
    profile_name: str,
    policy: EffectiveRunPolicy,
    snapshot: dict[str, Any],
    db: AsyncSession,
) -> RunStatus:
    """Main work loop operating strictly on the frozen *policy* and *snapshot*."""
    monotonic_start = time.monotonic()

    result = await db.execute(select(Profile).where(Profile.name == profile_name))
    profile = result.scalar_one_or_none()
    if profile is None:
        raise ValueError(f"Profile '{profile_name}' not found in DB")

    # Frozen inputs from start snapshot — never silently re-read mutated profile fields
    frozen_prefs: dict[str, Any] = dict(snapshot.get("preferences") or {})
    frozen_parsed_cv: dict[str, Any] = dict(snapshot.get("parsed_cv") or {})
    frozen_cv_hash: str | None = snapshot.get("cv_hash")

    search_terms, has_target_roles = resolve_search_terms(frozen_prefs)
    approved_role_terms = collect_approved_role_terms(frozen_prefs) if has_target_roles else []
    locations: list[str] = [str(loc) for loc in frozen_prefs.get("locations", []) if loc]
    remote_only: bool = bool(frozen_prefs.get("remote_only", False))
    cv_path = str(snapshot.get("cv_snapshot_path") or profiles_router._cv_path(profile_name))
    budget: dict[str, int] = {"dispatched_submissions": 0}
    seen_vacancy_keys: set[str] = set()

    if has_target_roles and not search_terms:
        msg = (
            "No active target role variants match the selected search languages — "
            "enable a language or add a matching variant before running"
        )
        logger.info(msg)
        await _broadcast(
            _build_event(
                "skipped",
                {
                    "title": "Targeted search",
                    "company": "",
                    "url": "",
                    "reason": msg,
                },
                profile=profile_name,
                run_id=run_id,
            )
        )
        return "stopped"

    plugins = _build_plugins_for_run(policy.sources, profile_name=profile_name)
    if not plugins:
        msg = "No job-board plugins available for configured source scope"
        logger.warning(msg)
        _state["errors"].append(msg)
        await _broadcast(
            _build_event("error", {"message": msg}, profile=profile_name, run_id=run_id)
        )
        return "blocked"

    _register_plugins(plugins, profile_name=profile_name)

    for board in plugins:
        if _state["status"] == "stopping":
            logger.info("Agent stopping — skipping remaining boards")
            return "stopped"

        if _deadline_exceeded(monotonic_start, policy.max_duration_seconds):
            logger.info("Run duration cap (%ds) reached — stopping", policy.max_duration_seconds)
            return "stopped"

        if policy.mode == "automatic" and budget["dispatched_submissions"] >= policy.max_applications:
            logger.info("max_applications (%d) reached — stopping", policy.max_applications)
            break

        if _state["jobs_evaluated"] >= policy.max_evaluations:
            logger.info("max_evaluations (%d) reached — stopping", policy.max_evaluations)
            break

        board_name = type(board).__name__
        logger.info("Searching on %s with terms=%s …", board_name, search_terms)

        try:
            listings = await board.search(search_terms, locations, remote_only)
        except CaptchaDetectedError as exc:
            logger.warning(
                "CAPTCHA on %s — isolating source and continuing remaining boards: %s",
                board_name,
                exc,
            )
            _state["errors"].append(f"{board_name} blocked (CAPTCHA): {exc}")
            await _broadcast(
                _build_event(
                    "error",
                    {"message": f"{board_name} blocked: {exc}", "source": board.source_id},
                    profile=profile_name,
                    run_id=run_id,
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
                    run_id=run_id,
                )
            )
            continue

        if not listings:
            logger.info("Targeted search on %s returned 0 vacancies", board_name)
            await _broadcast(
                _build_event(
                    "skipped",
                    {
                        "title": board_name,
                        "company": "",
                        "url": "",
                        "reason": f"No vacancies found on {board.source_id} for the configured target queries",
                    },
                    profile=profile_name,
                    run_id=run_id,
                )
            )
            continue

        # Deduplicate across queries/boards by canonical identity and filter off-target titles BEFORE LLM evaluation
        candidate_listings: list[JobListing] = []
        for job in listings:
            vkeys = _vacancy_identity_keys(job, board.source_id)
            if vkeys and any(k in seen_vacancy_keys for k in vkeys):
                logger.debug("Skipping duplicate vacancy across queries: %s (%s)", job.title, job.url)
                continue
            seen_vacancy_keys.update(vkeys)

            if has_target_roles and not matches_target_role_title(job.title, approved_role_terms):
                _state["jobs_skipped"] += 1
                logger.debug("Filtering off-target title before LLM evaluation: %s", job.title)
                await _broadcast(
                    _build_event(
                        "skipped",
                        {
                            "title": job.title,
                            "company": job.company,
                            "url": job.url,
                            "reason": "title outside target roles",
                        },
                        profile=profile_name,
                        run_id=run_id,
                    )
                )
                continue

            candidate_listings.append(job)
            if len(candidate_listings) >= policy.max_discovery_per_source:
                break

        for job in candidate_listings:
            if _state["status"] == "stopping":
                return "stopped"

            if _deadline_exceeded(monotonic_start, policy.max_duration_seconds):
                logger.info("Run duration cap reached mid-board — stopping")
                return "stopped"

            if policy.mode == "automatic" and budget["dispatched_submissions"] >= policy.max_applications:
                break

            if _state["jobs_evaluated"] >= policy.max_evaluations:
                break

            await _process_job(
                job=job,
                board=board,
                profile=profile,
                run_id=run_id,
                policy=policy,
                cv_path=cv_path,
                frozen_prefs=frozen_prefs,
                frozen_parsed_cv=frozen_parsed_cv,
                frozen_cv_hash=frozen_cv_hash,
                monotonic_start=monotonic_start,
                budget=budget,
                db=db,
            )
            await _sync_run_row(db, run_id)

    return "stopped"


async def _process_job(
    *,
    job: JobListing,
    board: BaseJobBoard | None = None,
    profile: Profile,
    run_id: int,
    policy: EffectiveRunPolicy,
    cv_path: str,
    frozen_prefs: dict[str, Any],
    frozen_parsed_cv: dict[str, Any],
    frozen_cv_hash: str | None,
    monotonic_start: float,
    budget: dict[str, int],
    db: AsyncSession,
) -> None:
    """Persist discovery, evaluate using frozen inputs, and route by mode."""
    profile_name = profile.name

    # Persist discovery BEFORE scoring so company, description, and metadata are retained
    extra = job.extra if isinstance(job.extra, dict) else {}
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
        salary_min=extra.get("salary_min"),
        salary_max=extra.get("salary_max"),
        salary_currency=extra.get("salary_currency"),
        salary_period=extra.get("salary_period"),
        remote=job.remote,
        job_type=job.job_type,
    )
    _state["jobs_discovered"] += 1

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
            run_id=run_id,
        )
    )

    # Never resend a previously applied vacancy
    if job_row.status == "applied":
        _state["jobs_skipped"] += 1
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
                run_id=run_id,
            )
        )
        return

    # Evaluate against FROZEN candidate snapshot & threshold
    _state["jobs_evaluated"] += 1
    evaluated, _ = await evaluate_job(
        job_row,
        profile,
        db,
        threshold=policy.score_threshold,
        preferences_override=frozen_prefs,
        parsed_cv_override=frozen_parsed_cv,
        cv_hash_override=frozen_cv_hash,
    )

    if evaluated.evaluation_status in ("needs_profile", "failed"):
        err_msg = evaluated.last_error or f"Evaluation {evaluated.evaluation_status}"
        _state["errors"].append(err_msg)
        await _broadcast(
            _build_event(
                "error",
                {"message": err_msg, "job_url": job.url},
                profile=profile_name,
                run_id=run_id,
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
            run_id=run_id,
        )
    )

    if (
        evaluated.score is None
        or evaluated.score < policy.score_threshold
        or evaluated.status == "rejected"
    ):
        _state["jobs_skipped"] += 1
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
                run_id=run_id,
            )
        )
        return

    # Assisted mode: prepare pending approval attempt and NEVER send externally
    if policy.mode == "assisted":
        attempt = await prepare_assisted_attempt(
            db,
            evaluated,
            profile,
            run_id=run_id,
        )
        await _broadcast(
            _build_event(
                "skipped",
                {
                    "title": job.title,
                    "company": job.company,
                    "url": job.url,
                    "score": evaluated.score,
                    "reason": "awaiting_approval (assisted mode)",
                    "attempt_id": attempt.id if attempt else None,
                },
                profile=profile_name,
                run_id=run_id,
            )
        )
        return

    # Automatic mode: check stop, deadline & dispatched cap before creating/claiming
    def _automatic_claim_guard() -> str | None:
        if _state["status"] == "stopping":
            return "Run is stopping — new submission prevented before claim"
        if _deadline_exceeded(monotonic_start, policy.max_duration_seconds):
            return "Run duration cap reached — new submission prevented before claim"
        if budget["dispatched_submissions"] >= policy.max_applications:
            return "Submission cap reached — new submission prevented before claim"
        return None

    if _automatic_claim_guard() is not None:
        return

    active_board = (
        board
        if board is not None
        else resolve_board_for_source(job.source or evaluated.source, profile_name=profile_name)
    )
    attempt = await create_automatic_attempt(db, evaluated, profile, run_id=run_id)
    if attempt is None:
        _state["jobs_skipped"] += 1
        await _broadcast(
            _build_event(
                "skipped",
                {
                    "title": job.title,
                    "company": job.company,
                    "url": job.url,
                    "score": evaluated.score,
                    "reason": "blocked by existing applied or uncertain attempt",
                },
                profile=profile_name,
                run_id=run_id,
            )
        )
        return

    async def _emit_applying(claimed_attempt: ApplicationAttempt) -> None:
        await _broadcast(
            _build_event(
                "applying",
                {
                    "title": job.title,
                    "company": job.company,
                    "url": job.url,
                    "attempt_id": claimed_attempt.id,
                },
                profile=profile_name,
                run_id=run_id,
            )
        )

    try:
        attempt, submission_result, _ = await execute_attempt(
            db,
            evaluated,
            profile,
            attempt,
            board=active_board,
            cv_path=cv_path,
            profile_data=frozen_prefs,
            enforce_approval_freshness=False,
            claim_lock=_run_lock,
            can_claim=_automatic_claim_guard,
            on_claimed=_emit_applying,
        )
    except ApplicationConflictError as exc:
        _state["jobs_skipped"] += 1
        await _broadcast(
            _build_event(
                "skipped",
                {
                    "title": job.title,
                    "company": job.company,
                    "url": job.url,
                    "score": evaluated.score,
                    "reason": str(exc),
                },
                profile=profile_name,
                run_id=run_id,
            )
        )
        return

    # Count BOTH confirmed and uncertain ('unknown') dispatched attempts against max_applications
    if submission_result.outcome in ("confirmed", "unknown") or submission_result.dispatched:
        budget["dispatched_submissions"] += 1

    if submission_result.outcome == "confirmed":
        _state["jobs_applied"] += 1
        await _broadcast(
            _build_event(
                "applied",
                {
                    "title": job.title,
                    "company": job.company,
                    "url": job.url,
                    "score": evaluated.score,
                    "attempt_id": attempt.id,
                    "outcome": "confirmed",
                },
                profile=profile_name,
                run_id=run_id,
            )
        )
    elif submission_result.outcome == "manual":
        _state["jobs_manual_required"] += 1
        await _broadcast(
            _build_event(
                "skipped",
                {
                    "title": job.title,
                    "company": job.company,
                    "url": job.url,
                    "score": evaluated.score,
                    "reason": submission_result.message or "manual application required",
                    "outcome": "manual",
                },
                profile=profile_name,
                run_id=run_id,
            )
        )
    else:
        # blocked / failed / unknown
        msg = submission_result.message or f"Submission outcome: {submission_result.outcome}"
        _state["errors"].append(msg)
        await _broadcast(
            _build_event(
                "error",
                {
                    "message": msg,
                    "job_url": job.url,
                    "attempt_id": attempt.id,
                    "outcome": submission_result.outcome,
                },
                profile=profile_name,
                run_id=run_id,
            )
        )
