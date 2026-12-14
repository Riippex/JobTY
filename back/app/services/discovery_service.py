"""Discovery orchestrator, source registry, and per-source health tracking.

Coordinates read-only discovery connectors (Remotive, Greenhouse employer
catalog, Indeed MCP status, and optional browser sources) into the shared M1
``upsert_vacancy`` -> ``evaluate_job`` pipeline while isolating source failures
so one blocked or failing source never stops healthy sources.
"""

from __future__ import annotations

import logging
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db import Job, Profile
from app.plugins.base_board import (
    BaseDiscoverySource,
    BaseJobBoard,
    DiscoveryResult,
    SourceCapabilities,
    SourceHealthStatus,
)
from app.plugins.computrabajo_parser import extract_offer_id, strip_list_tracking_fragment
from app.plugins.greenhouse import GreenhouseBoardSource, sanitize_board_tokens
from app.plugins.indeed_mcp import IndeedMcpSource
from app.plugins.remotive import RemotiveSource
from app.services import config_store
from app.services.discovery_planner import (
    collect_approved_role_terms,
    matches_target_role_title,
    resolve_search_terms,
)
from app.services.job_scorer import evaluate_job
from app.services.job_store import upsert_vacancy
from app.services.url_normalizer import normalize_job_url

logger = logging.getLogger(__name__)

KNOWN_DISCOVERY_SOURCES: tuple[str, ...] = (
    "remotive",
    "greenhouse",
    "indeed_mcp",
    "indeed",
    "computrabajo",
)


@dataclass
class SourceHealthRecord:
    source: str
    status: SourceHealthStatus
    capabilities: SourceCapabilities
    configured: bool = True
    last_checked_at: str | None = None
    last_success_at: str | None = None
    cached: bool = False
    stale: bool = False
    total_fetched: int = 0
    matched_count: int = 0
    queries_run: list[str] = field(default_factory=list)
    message: str | None = None
    retry_after_seconds: int | None = None
    coverage: dict[str, int] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source": self.source,
            "status": self.status,
            "capabilities": asdict(self.capabilities),
            "configured": self.configured,
            "last_checked_at": self.last_checked_at,
            "last_success_at": self.last_success_at,
            "cached": self.cached,
            "stale": self.stale,
            "total_fetched": self.total_fetched,
            "matched_count": self.matched_count,
            "queries_run": list(self.queries_run),
            "message": self.message,
            "retry_after_seconds": self.retry_after_seconds,
            "coverage": dict(self.coverage),
        }


# In-memory source health snapshot (updated after every discovery call).
_source_health: dict[str, SourceHealthRecord] = {}


def reset_source_health() -> None:
    _source_health.clear()


def _default_capabilities_for(source_id: str) -> SourceCapabilities:
    if source_id == "remotive":
        return RemotiveSource.capabilities
    if source_id == "greenhouse":
        return GreenhouseBoardSource.capabilities
    if source_id == "indeed_mcp":
        return IndeedMcpSource.capabilities
    return BaseJobBoard.capabilities


def _is_source_configured(source_id: str) -> bool:
    if source_id == "remotive":
        return True
    if source_id == "greenhouse":
        raw = config_store.get("greenhouse_boards")
        return bool(isinstance(raw, list) and sanitize_board_tokens(raw))
    if source_id == "indeed_mcp":
        return False
    enabled_boards = config_store.get("enabled_boards") or []
    return source_id in [str(b).strip().lower() for b in enabled_boards]


def list_source_catalog() -> list[dict[str, Any]]:
    """Return all known sources with their capabilities and latest health."""
    entries: list[dict[str, Any]] = []
    for source_id in KNOWN_DISCOVERY_SOURCES:
        existing = _source_health.get(source_id)
        if existing is not None:
            record = existing
            record.configured = _is_source_configured(source_id)
        else:
            default_status: SourceHealthStatus = (
                "access_unverified" if source_id == "indeed_mcp" else "empty"
            )
            default_msg = (
                "Indeed official MCP requires independent OAuth/CIMD authorization (read-only scopes; no submission scope)."
                if source_id == "indeed_mcp"
                else None
            )
            record = SourceHealthRecord(
                source=source_id,
                status=default_status,
                capabilities=_default_capabilities_for(source_id),
                configured=_is_source_configured(source_id),
                message=default_msg,
            )
        entries.append(record.to_dict())
    return entries


def build_discovery_source(
    source_id: str,
    *,
    greenhouse_boards: list[str] | None = None,
) -> BaseDiscoverySource | BaseJobBoard:
    """Instantiate a single discovery source by ID without touching Chromium for API feeds."""
    norm = source_id.strip().lower()
    if norm == "remotive":
        return RemotiveSource()
    if norm == "greenhouse":
        tokens = (
            greenhouse_boards
            if greenhouse_boards is not None
            else list(config_store.get("greenhouse_boards") or [])
        )
        return GreenhouseBoardSource(board_tokens=tokens)
    if norm == "indeed_mcp":
        return IndeedMcpSource()
    if norm == "indeed":
        from app.plugins.indeed import IndeedBoard  # noqa: PLC0415

        return IndeedBoard()
    if norm == "computrabajo":
        from app.plugins.computrabajo import ComputrabajoBoard  # noqa: PLC0415

        return ComputrabajoBoard()
    raise ValueError(f"Unknown discovery source: '{source_id}'")


def _record_health(
    source: BaseDiscoverySource | BaseJobBoard,
    result: DiscoveryResult,
) -> SourceHealthRecord:
    prev = _source_health.get(source.source_id)
    now_iso = result.fetched_at or datetime.now(UTC).isoformat()
    last_success_at = (
        now_iso
        if result.status in ("ok", "empty", "partial")
        else (prev.last_success_at if prev else None)
    )
    record = SourceHealthRecord(
        source=source.source_id,
        status=result.status,
        capabilities=source.capabilities,
        configured=_is_source_configured(source.source_id),
        last_checked_at=now_iso,
        last_success_at=last_success_at,
        cached=result.cached,
        stale=result.stale,
        total_fetched=result.total_fetched,
        matched_count=result.matched_count,
        queries_run=list(result.queries_run),
        message=result.message,
        retry_after_seconds=result.retry_after_seconds,
        coverage=dict(result.coverage),
    )
    _source_health[source.source_id] = record
    return record


async def run_discovery(
    *,
    profile: Profile,
    db: AsyncSession,
    sources: list[BaseDiscoverySource | BaseJobBoard],
    max_results_per_source: int = 20,
    evaluate: bool = False,
    threshold: int = 70,
) -> dict[str, Any]:
    """Run discovery across *sources*, isolating failures and persisting before evaluation.

    Never submits any application. Healthy sources complete and save vacancies
    even if another source returns ``blocked``, ``rate_limited``, ``network_error``,
    or ``access_unverified``.
    """
    prefs = profile.preferences or {}
    keywords, has_target_roles = resolve_search_terms(prefs)
    approved_role_terms = collect_approved_role_terms(prefs) if has_target_roles else []
    locations = [str(loc) for loc in prefs.get("locations", []) if loc]
    remote_only = bool(prefs.get("remote_only", False))

    source_records: list[dict[str, Any]] = []
    persisted_jobs: list[Job] = []
    seen_job_ids: set[int] = set()
    seen_listing_keys: set[str] = set()
    new_count = 0
    evaluated_count = 0
    coverage_summary: dict[str, int] = {
        "eligible": 0,
        "unknown": 0,
        "ineligible": 0,
    }

    for source in sources:
        if has_target_roles and not keywords:
            result = DiscoveryResult(
                source=source.source_id,
                status="empty",
                fetched_at=datetime.now(UTC).isoformat(),
                message="No active target role variants match the selected search languages",
            )
        else:
            try:
                result = await source.discover(
                    keywords=keywords,
                    locations=locations,
                    remote_only=remote_only,
                    max_results=max_results_per_source,
                )
            except Exception as exc:
                logger.warning("Discovery source '%s' raised unexpected error: %s", source.source_id, exc)
                result = DiscoveryResult(
                    source=source.source_id,
                    status="network_error",
                    fetched_at=datetime.now(UTC).isoformat(),
                    message=str(exc),
                )

        record = _record_health(source, result)
        source_records.append(record.to_dict())

        for key in ("eligible", "unknown", "ineligible"):
            coverage_summary[key] += int(result.coverage.get(key, 0))

        for listing in result.listings:
            listing_source = (listing.source or source.source_id or "").strip().lower()
            offer_id = (
                extract_offer_id(listing.url) if listing_source == "computrabajo" else None
            ) or listing.source_job_id
            clean_url = (
                strip_list_tracking_fragment(listing.url)
                if listing_source == "computrabajo"
                else listing.url
            )
            norm_url = normalize_job_url(clean_url)
            keys = [f"url:{norm_url}"] if norm_url else []
            if offer_id:
                keys.append(f"id:{listing_source}:{str(offer_id).strip().upper()}")
            if keys and any(k in seen_listing_keys for k in keys):
                continue
            seen_listing_keys.update(keys)

            if has_target_roles and not matches_target_role_title(listing.title, approved_role_terms):
                continue

            extra = listing.extra if isinstance(listing.extra, dict) else {}
            job_row, created = await upsert_vacancy(
                db,
                profile_id=profile.id,
                url=listing.url,
                title=listing.title,
                company=listing.company,
                description=listing.description,
                source=listing.source or source.source_id,
                location=listing.location or None,
                salary_text=listing.salary,
                salary_min=extra.get("salary_min"),
                salary_max=extra.get("salary_max"),
                salary_currency=extra.get("salary_currency"),
                salary_period=extra.get("salary_period"),
                remote=listing.remote,
                job_type=listing.job_type,
            )
            if created:
                new_count += 1

            if evaluate:
                job_row, _ = await evaluate_job(
                    job_row,
                    profile,
                    db,
                    threshold=threshold,
                )
                evaluated_count += 1

            if job_row.id not in seen_job_ids:
                seen_job_ids.add(job_row.id)
                persisted_jobs.append(job_row)

    return {
        "profile_name": profile.name,
        "saved_count": len(persisted_jobs),
        "new_count": new_count,
        "evaluated_count": evaluated_count,
        "source_results": source_records,
        "jobs": persisted_jobs,
        "coverage_summary": coverage_summary,
    }
