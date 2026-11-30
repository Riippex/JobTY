"""Base interfaces for job-board and discovery-only sources.

Read-only discovery and external application submission are separate
capabilities:
  - ``BaseDiscoverySource`` represents read-only API/feed/MCP sources that save
    attributable vacancies without requiring fake ``apply()`` methods.
  - ``BaseJobBoard`` preserves the browser-board plugin contract (search +
    apply + is_available) and exposes a default ``discover()`` adapter with
    typed failure outcomes instead of silently returning empty lists.
"""

from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Literal

SourceHealthStatus = Literal[
    "ok",
    "empty",
    "partial",
    "auth_required",
    "blocked",
    "rate_limited",
    "selector_changed",
    "invalid_payload",
    "network_error",
    "access_unverified",
]

EligibilityStatus = Literal["eligible", "ineligible", "unknown"]
SubmissionOutcomeType = Literal["confirmed", "manual", "blocked", "failed", "unknown"]


@dataclass
class SubmissionResult:
    outcome: SubmissionOutcomeType
    message: str | None = None
    evidence: dict = field(default_factory=dict)
    dispatched: bool = False


@dataclass(frozen=True)
class SourceCapabilities:
    can_discover: bool = True
    can_apply: bool = False
    requires_browser: bool = False
    requires_auth: bool = False
    attribution_required: bool = False
    attribution_label: str | None = None


@dataclass
class JobListing:
    url: str
    title: str
    company: str
    location: str
    description: str
    salary: str | None = None
    easy_apply: bool = False
    source: str = ""
    extra: dict = field(default_factory=dict)
    source_job_id: str | None = None
    remote: bool | None = None
    job_type: str | None = None
    published_at: str | None = None
    attribution: str | None = None
    eligibility: EligibilityStatus = "unknown"


@dataclass
class DiscoveryResult:
    source: str
    status: SourceHealthStatus
    listings: list[JobListing] = field(default_factory=list)
    fetched_at: str = field(default_factory=lambda: datetime.now(UTC).isoformat())
    cached: bool = False
    stale: bool = False
    total_fetched: int = 0
    matched_count: int = 0
    queries_run: list[str] = field(default_factory=list)
    message: str | None = None
    retry_after_seconds: int | None = None
    coverage: dict[str, int] = field(default_factory=dict)


class CaptchaDetectedError(Exception):
    """Raised when a CAPTCHA challenge is encountered on a job board.

    The runner catches this, records source health as ``blocked``, emits a
    WebSocket event, and isolates the failure to the affected source.
    """


class BaseDiscoverySource(ABC):
    """Abstract base class for read-only API/feed/MCP discovery connectors."""

    source_id: str = ""
    capabilities: SourceCapabilities = SourceCapabilities(
        can_discover=True,
        can_apply=False,
        requires_browser=False,
        requires_auth=False,
    )

    @abstractmethod
    async def discover(
        self,
        *,
        keywords: list[str],
        locations: list[str],
        remote_only: bool,
        max_results: int = 25,
    ) -> DiscoveryResult:
        """Discover matching listings and return a typed health outcome."""


class BaseJobBoard(ABC):
    """Abstract base class for browser-based job-board automation plugins."""

    capabilities: SourceCapabilities = SourceCapabilities(
        can_discover=True,
        can_apply=True,
        requires_browser=True,
        requires_auth=False,
    )

    @property
    def source_id(self) -> str:
        return type(self).__name__.lower().replace("board", "")

    @abstractmethod
    async def search(
        self,
        keywords: list[str],
        locations: list[str],
        remote_only: bool,
    ) -> list[JobListing]:
        """Search for job listings matching the given criteria."""

    @abstractmethod
    async def apply(self, job: JobListing, cv_path: str, profile_data: dict) -> bool:
        """Attempt to apply to *job*."""

    @abstractmethod
    async def is_available(self) -> bool:
        """Return True when the board is reachable and credentials are valid."""

    async def submit_application(
        self,
        job: JobListing,
        cv_path: str,
        profile_data: dict,
        *,
        answers: dict | None = None,
    ) -> SubmissionResult:
        """Execute an application and return a typed outcome instead of raw bool.

        Plugins that verify a post-submit confirmation signal MUST override this
        method (or return a typed ``SubmissionResult``) with confirmation evidence.
        A bare ``True`` from legacy ``apply()`` only proves a submit click happened
        without post-submit verification, so it is conservatively recorded as
        ``unknown`` (NEVER ``confirmed``).
        """
        if not self.capabilities.can_apply:
            return SubmissionResult(
                outcome="manual",
                dispatched=False,
                message=f"Source '{self.source_id}' does not support automated application submission",
            )

        try:
            raw = await self.apply(job, cv_path, profile_data)
        except CaptchaDetectedError as exc:
            return SubmissionResult(
                outcome="blocked",
                dispatched=False,
                message=str(exc),
                evidence={"board": self.source_id, "blocked_reason": "captcha"},
            )
        except TimeoutError as exc:
            return SubmissionResult(
                outcome="unknown",
                dispatched=True,
                message=f"Submission timed out after dispatch: {exc}",
                evidence={"board": self.source_id, "uncertain_timeout": True},
            )
        except Exception as exc:
            return SubmissionResult(
                outcome="failed",
                dispatched=False,
                message=str(exc),
                evidence={"board": self.source_id},
            )

        if isinstance(raw, SubmissionResult):
            return raw
        if raw is True:
            return SubmissionResult(
                outcome="unknown",
                dispatched=True,
                message=(
                    f"Board '{self.source_id}' clicked submit without verifiable post-submit "
                    "confirmation evidence — reconcile before retrying"
                ),
                evidence={
                    "board": self.source_id,
                    "url": job.url,
                    "confirmation_verified": False,
                },
            )
        return SubmissionResult(
            outcome="manual",
            dispatched=False,
            message="Application form is not supported for automated submission",
            evidence={"board": self.source_id, "url": job.url},
        )

    async def discover(
        self,
        *,
        keywords: list[str],
        locations: list[str],
        remote_only: bool,
        max_results: int = 25,
    ) -> DiscoveryResult:
        """Wrap ``search()`` in a typed ``DiscoveryResult`` without hiding errors."""
        now_iso = datetime.now(UTC).isoformat()
        try:
            listings = await self.search(keywords, locations, remote_only)
        except CaptchaDetectedError as exc:
            return DiscoveryResult(
                source=self.source_id,
                status="blocked",
                fetched_at=now_iso,
                message=str(exc),
            )
        except Exception as exc:
            return DiscoveryResult(
                source=self.source_id,
                status="network_error",
                fetched_at=now_iso,
                message=str(exc),
            )

        capped = listings[: max(0, max_results)]
        return DiscoveryResult(
            source=self.source_id,
            status="ok" if capped else "empty",
            listings=capped,
            fetched_at=now_iso,
            total_fetched=len(listings),
            matched_count=len(capped),
            queries_run=list(keywords[:5]),
        )
