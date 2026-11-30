"""Read-only Remotive public remote-jobs API discovery connector.

Documented constraints (https://remotive.com/api/remote-jobs):
  - Public feed has a 24-hour delay; Remotive advises at most 4 fetches/day.
  - This connector enforces a 6-hour local snapshot cache TTL and filters
    per-profile queries locally against the cached snapshot.
  - Attribution to Remotive and preservation of its listing URL are mandatory.
  - Discovery-only (``can_apply=False``): does not implement fake ``apply()``.
"""

from __future__ import annotations

import json
import logging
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

REMOTIVE_API_URL = "https://remotive.com/api/remote-jobs"
DEFAULT_CACHE_PATH = Path("data/cache/remotive_snapshot.json")
DEFAULT_CACHE_TTL_SECONDS = 6 * 3600  # Max 4 fetches/day per Remotive guidance


def _normalize_job_type(raw: str | None) -> str | None:
    if not raw or not raw.strip():
        return None
    return raw.strip().lower().replace("_", "-").replace(" ", "-")


def _parse_retry_after(header_value: str | None) -> int | None:
    if not header_value:
        return None
    try:
        seconds = int(header_value.strip())
        return max(0, seconds)
    except ValueError:
        return None


class RemotiveSource(BaseDiscoverySource):
    """Discovery-only connector for Remotive's public remote jobs feed."""

    source_id = "remotive"
    capabilities = SourceCapabilities(
        can_discover=True,
        can_apply=False,
        requires_browser=False,
        requires_auth=False,
        attribution_required=True,
        attribution_label="Remotive (https://remotive.com)",
    )

    def __init__(
        self,
        *,
        api_url: str = REMOTIVE_API_URL,
        cache_path: Path | None = None,
        cache_ttl_seconds: int = DEFAULT_CACHE_TTL_SECONDS,
        transport: httpx.AsyncBaseTransport | None = None,
        timeout_seconds: float = 15.0,
    ) -> None:
        self._api_url = api_url
        self._cache_path = cache_path or DEFAULT_CACHE_PATH
        self._cache_ttl_seconds = cache_ttl_seconds
        self._transport = transport
        self._timeout_seconds = timeout_seconds

    def _read_snapshot(self) -> tuple[list[dict[str, Any]], float, str] | None:
        if not self._cache_path.exists():
            return None
        try:
            payload = json.loads(self._cache_path.read_text(encoding="utf-8"))
            jobs = payload.get("jobs")
            fetched_ts = float(payload.get("fetched_ts", 0.0))
            fetched_at = str(payload.get("fetched_at") or "")
            if isinstance(jobs, list) and fetched_ts > 0:
                return jobs, fetched_ts, fetched_at
        except Exception as exc:
            logger.warning("Ignoring corrupt Remotive cache snapshot: %s", exc)
        return None

    def _write_snapshot(self, jobs: list[dict[str, Any]], fetched_ts: float, fetched_at: str) -> None:
        self._cache_path.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = self._cache_path.with_suffix(".tmp")
        tmp_path.write_text(
            json.dumps(
                {
                    "source": self.source_id,
                    "fetched_ts": fetched_ts,
                    "fetched_at": fetched_at,
                    "jobs": jobs,
                },
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        tmp_path.replace(self._cache_path)

    async def discover(
        self,
        *,
        keywords: list[str],
        locations: list[str],
        remote_only: bool,
        max_results: int = 25,
    ) -> DiscoveryResult:
        now_ts = time.time()
        now_iso = datetime.now(UTC).isoformat()
        variants = build_query_variants(keywords, locations, max_variants=6)
        queries_run = [v.label() for v in variants if v.label()]

        snapshot = self._read_snapshot()
        if snapshot is not None:
            cached_jobs, fetched_ts, fetched_at = snapshot
            if (now_ts - fetched_ts) < self._cache_ttl_seconds:
                return self._filter_jobs(
                    cached_jobs,
                    keywords=keywords,
                    locations=locations,
                    max_results=max_results,
                    fetched_at=fetched_at or now_iso,
                    queries_run=queries_run,
                    cached=True,
                    stale=False,
                    status_override=None,
                    message="Served from Remotive local snapshot cache (respecting 6h refresh limit)",
                )

        # Fetch fresh snapshot from Remotive API
        try:
            async with httpx.AsyncClient(
                timeout=self._timeout_seconds,
                transport=self._transport,
                follow_redirects=True,
            ) as client:
                response = await client.get(
                    self._api_url,
                    headers={"User-Agent": "JobTY/0.1 (local job-search assistant)"},
                )
        except httpx.HTTPError as exc:
            if snapshot is not None:
                cached_jobs, _, fetched_at = snapshot
                return self._filter_jobs(
                    cached_jobs,
                    keywords=keywords,
                    locations=locations,
                    max_results=max_results,
                    fetched_at=fetched_at or now_iso,
                    queries_run=queries_run,
                    cached=True,
                    stale=True,
                    status_override="partial",
                    message=f"Remotive network error ({exc}); served stale snapshot from {fetched_at}",
                )
            return DiscoveryResult(
                source=self.source_id,
                status="network_error",
                fetched_at=now_iso,
                queries_run=queries_run,
                message=f"Remotive network error: {exc}",
            )

        if response.status_code == 429:
            retry_after = _parse_retry_after(response.headers.get("retry-after"))
            if snapshot is not None:
                cached_jobs, _, fetched_at = snapshot
                return self._filter_jobs(
                    cached_jobs,
                    keywords=keywords,
                    locations=locations,
                    max_results=max_results,
                    fetched_at=fetched_at or now_iso,
                    queries_run=queries_run,
                    cached=True,
                    stale=True,
                    status_override="partial",
                    retry_after_seconds=retry_after,
                    message=f"Remotive rate limited (429); served stale snapshot from {fetched_at}",
                )
            return DiscoveryResult(
                source=self.source_id,
                status="rate_limited",
                fetched_at=now_iso,
                queries_run=queries_run,
                retry_after_seconds=retry_after,
                message="Remotive API rate limited (HTTP 429)",
            )

        if response.status_code >= 400:
            if snapshot is not None:
                cached_jobs, _, fetched_at = snapshot
                return self._filter_jobs(
                    cached_jobs,
                    keywords=keywords,
                    locations=locations,
                    max_results=max_results,
                    fetched_at=fetched_at or now_iso,
                    queries_run=queries_run,
                    cached=True,
                    stale=True,
                    status_override="partial",
                    message=f"Remotive HTTP {response.status_code}; served stale snapshot from {fetched_at}",
                )
            return DiscoveryResult(
                source=self.source_id,
                status="blocked" if response.status_code in (401, 403) else "network_error",
                fetched_at=now_iso,
                queries_run=queries_run,
                message=f"Remotive returned HTTP {response.status_code}",
            )

        try:
            payload = response.json()
            raw_jobs = payload.get("jobs") if isinstance(payload, dict) else None
            if not isinstance(raw_jobs, list):
                raise ValueError("Missing 'jobs' array in Remotive payload")
        except Exception as exc:
            if snapshot is not None:
                cached_jobs, _, fetched_at = snapshot
                return self._filter_jobs(
                    cached_jobs,
                    keywords=keywords,
                    locations=locations,
                    max_results=max_results,
                    fetched_at=fetched_at or now_iso,
                    queries_run=queries_run,
                    cached=True,
                    stale=True,
                    status_override="partial",
                    message=f"Remotive returned invalid payload ({exc}); served stale snapshot from {fetched_at}",
                )
            return DiscoveryResult(
                source=self.source_id,
                status="invalid_payload",
                fetched_at=now_iso,
                queries_run=queries_run,
                message=f"Remotive returned invalid payload: {exc}",
            )

        self._write_snapshot(raw_jobs, now_ts, now_iso)
        return self._filter_jobs(
            raw_jobs,
            keywords=keywords,
            locations=locations,
            max_results=max_results,
            fetched_at=now_iso,
            queries_run=queries_run,
            cached=False,
            stale=False,
            status_override=None,
            message=None,
        )

    def _filter_jobs(
        self,
        raw_jobs: list[dict[str, Any]],
        *,
        keywords: list[str],
        locations: list[str],
        max_results: int,
        fetched_at: str,
        queries_run: list[str],
        cached: bool,
        stale: bool,
        status_override: str | None,
        message: str | None,
        retry_after_seconds: int | None = None,
    ) -> DiscoveryResult:
        listings: list[JobListing] = []
        eligible_count = 0
        ineligible_count = 0
        unknown_count = 0
        keyword_matched = 0

        for item in raw_jobs:
            if not isinstance(item, dict):
                continue
            url = str(item.get("url") or "").strip()
            title = str(item.get("title") or "").strip()
            company = str(item.get("company_name") or "").strip()
            if not url or not title or not company:
                continue

            description = strip_html_to_text(str(item.get("description") or ""))
            tags = item.get("tags") if isinstance(item.get("tags"), list) else []
            category = str(item.get("category") or "")
            search_blob = " ".join([title, company, category, " ".join(str(t) for t in tags), description])

            if not matches_keywords(search_blob, keywords):
                continue
            keyword_matched += 1

            required_loc = str(item.get("candidate_required_location") or "").strip()
            eligibility, eligibility_note = classify_location_eligibility(
                required_loc,
                target_locations=locations,
            )
            if eligibility == "eligible":
                eligible_count += 1
            elif eligibility == "ineligible":
                ineligible_count += 1
                continue
            else:
                unknown_count += 1

            salary_raw = str(item.get("salary") or "").strip() or None
            job_type = _normalize_job_type(item.get("job_type"))
            published_at = str(item.get("publication_date") or "").strip() or None
            source_job_id = str(item.get("id")) if item.get("id") is not None else None

            attribution = f"Source: Remotive ({url})"
            full_description = (
                f"{description}\n\n{attribution}" if description else attribution
            )

            listings.append(
                JobListing(
                    url=url,
                    title=title,
                    company=company,
                    location=required_loc or "Remote (region unspecified)",
                    description=full_description,
                    salary=salary_raw,
                    easy_apply=False,
                    source=self.source_id,
                    source_job_id=source_job_id,
                    remote=True,
                    job_type=job_type,
                    published_at=published_at,
                    attribution="Remotive",
                    eligibility=eligibility,
                    extra={
                        "category": category,
                        "tags": [str(t) for t in tags],
                        "eligibility_note": eligibility_note,
                        "candidate_required_location": required_loc,
                    },
                )
            )
            if len(listings) >= max(0, max_results):
                break

        computed_status = status_override or ("ok" if listings else "empty")
        return DiscoveryResult(
            source=self.source_id,
            status=computed_status,  # type: ignore[arg-type]
            listings=listings,
            fetched_at=fetched_at,
            cached=cached,
            stale=stale,
            total_fetched=len(raw_jobs),
            matched_count=len(listings),
            queries_run=queries_run,
            message=message,
            retry_after_seconds=retry_after_seconds,
            coverage={
                "total_snapshot": len(raw_jobs),
                "keyword_matched": keyword_matched,
                "eligible": eligible_count,
                "unknown": unknown_count,
                "ineligible": ineligible_count,
            },
        )
