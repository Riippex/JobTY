"""Read-only Greenhouse Job Board API connector for an explicit employer catalog.

Endpoint: ``GET https://boards-api.greenhouse.io/v1/boards/{board_token}/jobs?content=true``

Constraints:
  - Per-company board API; requires an explicit list of configured employer
    tokens (never treated as global search and never guesses tenants).
  - Discovery-only (``can_apply=False``): Greenhouse's write application POST
    endpoint requires an employer-side secret API key.
"""

from __future__ import annotations

import json
import logging
import re
import time
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx

from app.plugins.base_board import (
    BaseDiscoverySource,
    DiscoveryResult,
    JobListing,
    SourceCapabilities,
)
from app.services.discovery_planner import (
    build_query_variants,
    classify_location_eligibility,
    matches_keywords,
    strip_html_to_text,
)

logger = logging.getLogger(__name__)

GREENHOUSE_API_BASE = "https://boards-api.greenhouse.io/v1/boards"
DEFAULT_CACHE_DIR = Path("data/cache")
DEFAULT_CACHE_TTL_SECONDS = 3600  # 1 hour per board
_TOKEN_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")


def sanitize_board_tokens(raw_tokens: list[str]) -> list[str]:
    clean: list[str] = []
    seen: set[str] = set()
    for token in raw_tokens:
        norm = token.strip().lower()
        if norm and _TOKEN_RE.match(norm) and norm not in seen:
            seen.add(norm)
            clean.append(norm)
    return clean


class GreenhouseBoardSource(BaseDiscoverySource):
    """Discovery-only connector across an explicit employer catalog on Greenhouse."""

    source_id = "greenhouse"
    capabilities = SourceCapabilities(
        can_discover=True,
        can_apply=False,
        requires_browser=False,
        requires_auth=False,
        attribution_required=False,
    )

    def __init__(
        self,
        board_tokens: list[str],
        *,
        api_base: str = GREENHOUSE_API_BASE,
        cache_dir: Path | None = None,
        cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._board_tokens = sanitize_board_tokens(board_tokens)
        self._api_base = api_base.rstrip("/")
        self._cache_dir = cache_dir or DEFAULT_CACHE_DIR
        self._cache_ttl_seconds = cache_ttl_seconds
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    def _board_cache_path(self, token: str) -> Path:
        return self._cache_dir / f"greenhouse_{token}.json"

    def _read_board_cache(self, token: str) -> tuple[list[dict[str, Any]], float, str] | None:
        path = self._board_cache_path(token)
        if not path.exists():
            return None
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
            jobs = payload.get("jobs")
            fetched_ts = float(payload.get("fetched_ts", 0.0))
            fetched_at = str(payload.get("fetched_at") or "")
            if isinstance(jobs, list) and fetched_ts > 0:
                return jobs, fetched_ts, fetched_at
        except Exception as exc:
            logger.warning("Ignoring corrupt Greenhouse cache for '%s': %s", token, exc)
        return None

    def _write_board_cache(
        self,
        token: str,
        jobs: list[dict[str, Any]],
        fetched_ts: float,
        fetched_at: str,
    ) -> None:
        path = self._board_cache_path(token)
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".tmp")
        tmp.write_text(
            json.dumps(
                {
                    "board_token": token,
                    "fetched_ts": fetched_ts,
                    "fetched_at": fetched_at,
                    "jobs": jobs,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        tmp.replace(path)

    async def discover(
        self,
        *,
        keywords: list[str],
        locations: list[str],
        remote_only: bool,
        max_results: int = 25,
    ) -> DiscoveryResult:
        now_iso = datetime.now(UTC).isoformat()
        variants = build_query_variants(keywords, locations, max_variants=6)
        queries_run = [v.label() for v in variants if v.label()]

        if not self._board_tokens:
            return DiscoveryResult(
                source=self.source_id,
                status="empty",
                fetched_at=now_iso,
                queries_run=queries_run,
                message="No Greenhouse employer board tokens configured in employer catalog",
            )

        listings: list[JobListing] = []
        errors: list[str] = []
        any_cached = False
        any_stale = False
        succeeded_boards = 0
        total_fetched = 0
        eligible_count = 0
        ineligible_count = 0
        unknown_count = 0
        keyword_matched = 0

        async with httpx.AsyncClient(
            timeout=self._timeout_seconds,
            transport=self._transport,
            follow_redirects=True,
        ) as client:
            for token in self._board_tokens:
                raw_jobs, board_cached, board_stale, board_err = await self._fetch_board(
                    client, token
                )
                if board_err:
                    errors.append(f"{token}: {board_err}")
                if raw_jobs is None:
                    continue

                succeeded_boards += 1
                any_cached = any_cached or board_cached
                any_stale = any_stale or board_stale
                total_fetched += len(raw_jobs)

                for item in raw_jobs:
                    if not isinstance(item, dict):
                        continue
                    url = str(item.get("absolute_url") or "").strip()
                    title = str(item.get("title") or "").strip()
                    company = str(item.get("company_name") or token).strip()
                    if not url or not title:
                        continue

                    loc_obj = item.get("location")
                    loc_name = (
                        str(loc_obj.get("name") or "").strip()
                        if isinstance(loc_obj, dict)
                        else ""
                    )
                    description = strip_html_to_text(str(item.get("content") or ""))
                    search_blob = " ".join([title, company, loc_name, description])
                    if not matches_keywords(search_blob, keywords):
                        continue
                    keyword_matched += 1

                    is_remote: bool | None = (
                        True if "remote" in loc_name.lower() else None
                    )
                    if remote_only and is_remote is False:
                        ineligible_count += 1
                        continue

                    eligibility, eligibility_note = classify_location_eligibility(
                        loc_name,
                        target_locations=locations,
                    )
                    if eligibility == "eligible":
                        eligible_count += 1
                    elif eligibility == "ineligible":
                        ineligible_count += 1
                        continue
                    else:
                        unknown_count += 1

                    listings.append(
                        JobListing(
                            url=url,
                            title=title,
                            company=company,
                            location=loc_name or "Location unspecified",
                            description=description,
                            salary=None,
                            easy_apply=False,
                            source=f"{self.source_id}:{token}",
                            source_job_id=str(item.get("id")) if item.get("id") is not None else None,
                            remote=is_remote,
                            job_type=None,
                            published_at=str(item.get("first_published") or item.get("updated_at") or "") or None,
                            attribution=f"Greenhouse ({company})",
                            eligibility=eligibility,
                            extra={
                                "board_token": token,
                                "eligibility_note": eligibility_note,
                            },
                        )
                    )
                    if len(listings) >= max(0, max_results):
                        break
                if len(listings) >= max(0, max_results):
                    break

        if succeeded_boards == 0:
            status = "network_error"
            if any("429" in e for e in errors):
                status = "rate_limited"
            elif any("invalid payload" in e.lower() for e in errors):
                status = "invalid_payload"
            return DiscoveryResult(
                source=self.source_id,
                status=status,  # type: ignore[arg-type]
                fetched_at=now_iso,
                queries_run=queries_run,
                message="; ".join(errors),
            )

        final_status = "partial" if (errors or any_stale) else ("ok" if listings else "empty")
        return DiscoveryResult(
            source=self.source_id,
            status=final_status,  # type: ignore[arg-type]
            listings=listings,
            fetched_at=now_iso,
            cached=any_cached,
            stale=any_stale,
            total_fetched=total_fetched,
            matched_count=len(listings),
            queries_run=queries_run,
            message="; ".join(errors) if errors else None,
            coverage={
                "boards_queried": len(self._board_tokens),
                "boards_succeeded": succeeded_boards,
                "total_snapshot": total_fetched,
                "keyword_matched": keyword_matched,
                "eligible": eligible_count,
                "unknown": unknown_count,
                "ineligible": ineligible_count,
            },
        )

    async def _fetch_board(
        self,
        client: httpx.AsyncClient,
        token: str,
    ) -> tuple[list[dict[str, Any]] | None, bool, bool, str | None]:
        now_ts = time.time()
        now_iso = datetime.now(UTC).isoformat()
        cached = self._read_board_cache(token)
        if cached is not None:
            jobs, fetched_ts, _ = cached
            if (now_ts - fetched_ts) < self._cache_ttl_seconds:
                return jobs, True, False, None

        url = f"{self._api_base}/{token}/jobs?content=true"
        try:
            response = await client.get(
                url,
                headers={"User-Agent": "JobTY/0.1 (local job-search assistant)"},
            )
        except httpx.HTTPError as exc:
            if cached is not None:
                return cached[0], True, True, f"network error ({exc}); served stale snapshot"
            return None, False, False, f"network error ({exc})"

        if response.status_code >= 400:
            err = f"HTTP {response.status_code}"
            if cached is not None:
                return cached[0], True, True, f"{err}; served stale snapshot"
            return None, False, False, err

        try:
            payload = response.json()
            raw_jobs = payload.get("jobs") if isinstance(payload, dict) else None
            if not isinstance(raw_jobs, list):
                raise ValueError("Missing 'jobs' array")
        except Exception as exc:
            if cached is not None:
                return cached[0], True, True, f"invalid payload ({exc}); served stale snapshot"
            return None, False, False, f"invalid payload ({exc})"

        self._write_board_cache(token, raw_jobs, now_ts, now_iso)
        return raw_jobs, False, False, None
