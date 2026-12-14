"""Computrabajo job-board plugin — M3 certified board implementation.

Key M3 guarantees:
  - Uses current Computrabajo search URLs (``https://{cc}.computrabajo.com/trabajo-de-{slug}``)
    and collects stable vacancy URLs BEFORE navigating to detail pages (never
    reuses detached DOM card handles across navigation).
  - Separates discovery limits (``max_results``) from submission caps
    (``max_applications``) and explicitly distinguishes ``ok``, ``empty``,
    ``blocked``, ``auth_required``, ``selector_changed``, and ``network_error``.
  - Parses complete vacancies from Schema.org ``JobPosting`` JSON-LD (title,
    company, location, description, structured salary, employment type, remote)
    with DOM fallbacks.
  - Isolates browser sessions by ``(profile_name, "computrabajo")`` and
    verifies live authenticated account state independently of file age.
  - Returns typed ``SubmissionResult`` outcomes (``confirmed | manual |
    blocked | failed | unknown``):
      * External ATS redirects -> ``manual``
      * Unsupported required screening questions -> ``manual`` (lists missing fields)
      * CAPTCHA / session expiry -> ``blocked`` (marks session challenge/expired)
      * Click without verified post-submit confirmation -> ``unknown`` (NEVER ``confirmed``)
      * Explicit post-submit confirmation signal -> ``confirmed`` with evidence
"""

from __future__ import annotations

import asyncio
import logging
import random
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import SplitResult, urlsplit

import httpx

from app.plugins.base_board import (
    BaseJobBoard,
    CaptchaDetectedError,
    DiscoveryResult,
    JobListing,
    SourceCapabilities,
    SubmissionResult,
)
from app.plugins.computrabajo_parser import (
    build_search_url,
    build_search_urls,
    classify_apply_page,
    detect_captcha,
    detect_session_state,
    extract_offer_id,
    extract_result_urls,
    parse_detail_html,
    resolve_computrabajo_base_url,
    strip_list_tracking_fragment,
    verify_submission_confirmation,
)
from app.services import config_store
from app.services.session_manager import AuthState, SessionManager
from app.services.url_normalizer import normalize_job_url

if TYPE_CHECKING:
    from playwright.async_api import Browser, BrowserContext, Page

logger = logging.getLogger(__name__)

_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)
_ARGS = [
    "--disable-blink-features=AutomationControlled",
    "--no-sandbox",
    "--disable-dev-shm-usage",
]
_HTTP_HEADERS = {
    "User-Agent": _UA,
    "Accept-Language": "es-CO,es;q=0.9,en;q=0.8",
}


async def _confirm_visible_in_browser(page: Any, signal: str | None) -> bool:
    """When running on a real Playwright Page, also verify browser-computed visibility.

    Catches elements hidden by external stylesheets (``<link rel="stylesheet">``)
    in addition to inline styles and ``<style>`` blocks checked by the HTML parser.
    """
    if signal is None:
        return False
    if signal == "apply_confirmation_testid":
        loc = page.locator("[data-testid='apply-confirmation']").first
        is_vis = getattr(loc, "is_visible", None)
        if callable(is_vis):
            return bool(await is_vis())
        return True
    if signal == "visible_postulated_tag":
        loc = page.locator("[applied-offer-tag], .postulated").first
        is_vis = getattr(loc, "is_visible", None)
        if callable(is_vis):
            return bool(await is_vis())
        return True
    if signal == "confirmation_url":
        return True
    get_by_text = getattr(page, "get_by_text", None)
    if callable(get_by_text):
        text_map = {
            "postulacion_enviada": "postulación",
            "te_has_postulado": "postulado",
            "aplicacion_enviada": "aplicación",
            "ya_estas_postulado": "postulado",
        }
        needle = text_map.get(signal)
        if needle:
            loc = get_by_text(needle, exact=False).first
            is_vis = getattr(loc, "is_visible", None)
            if callable(is_vis):
                return bool(await is_vis())
    return True


async def _pause(low: float = 0.8, high: float = 2.5) -> None:
    await asyncio.sleep(random.uniform(low, high))


def _matches_board_origin(url: SplitResult, board_host: str | None) -> bool:
    return (
        url.scheme == "https"
        and url.hostname == board_host
        and url.port in (None, 443)
        and url.username is None
        and url.password is None
    )


class ComputrabajoBoard(BaseJobBoard):
    """Computrabajo automation plugin with HTTP/Playwright discovery and verified apply."""

    capabilities = SourceCapabilities(
        can_discover=True,
        can_apply=True,
        requires_browser=True,
        requires_auth=False,
        attribution_required=False,
        attribution_label="Computrabajo",
    )

    def __init__(
        self,
        *,
        profile_name: str | None = None,
        country: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        page_factory: Callable[..., Any] | None = None,
        skip_delays: bool = False,
    ) -> None:
        resolved_country = country or str(config_store.get("computrabajo_country") or "com.co")
        self._base = resolve_computrabajo_base_url(resolved_country)
        self._profile_name = profile_name
        self._transport = transport
        self._page_factory = page_factory
        self._skip_delays = skip_delays

        self._headless: bool = bool(
            config_store.get("playwright_headless")
            if config_store.get("playwright_headless") is not None
            else True
        )
        self._slow_mo: float = float(config_store.get("playwright_slow_mo") or 0)
        self._timeout: float = float(config_store.get("playwright_timeout") or 30_000)
        self._max_discovery: int = int(config_store.get("max_discovery_per_source") or 20)

    @property
    def source_id(self) -> str:
        return "computrabajo"

    def session_manager(self) -> SessionManager:
        return SessionManager("computrabajo", profile_name=self._profile_name)

    def _build_search_url(
        self,
        keywords: list[str],
        locations: list[str],
        remote_only: bool,
    ) -> str:
        return build_search_url(self._base, keywords, locations, remote_only)

    def _build_search_urls(
        self,
        keywords: list[str],
        locations: list[str],
        remote_only: bool,
        *,
        max_queries: int = 12,
    ) -> list[str]:
        return build_search_urls(
            self._base,
            keywords,
            locations,
            remote_only,
            max_queries=max_queries,
        )

    @staticmethod
    def _canonical_vacancy_keys(url: str, source_job_id: str | None = None) -> tuple[str, ...]:
        keys: list[str] = []
        offer_id = extract_offer_id(url) or source_job_id
        if offer_id:
            keys.append(f"id:{offer_id.upper()}")
        norm = normalize_job_url(strip_list_tracking_fragment(url))
        if norm:
            keys.append(f"url:{norm}")
        return tuple(keys)

    async def _maybe_pause(self, low: float = 0.8, high: float = 2.5) -> None:
        if not self._skip_delays:
            await _pause(low, high)

    # ------------------------------------------------------------------
    # Session login & live verification (profile-isolated)
    # ------------------------------------------------------------------

    async def verify_session(self) -> AuthState:
        """Verify saved session against Computrabajo account page independently of file age."""
        sm = self.session_manager()
        if not sm.has_storage_state():
            sm.write_metadata(auth_state="unconnected", message="No saved session for this profile")
            return "unconnected"

        account_url = f"{self._base}/candidato/mi-cuenta"
        try:
            async with self._open_page(storage_state=sm.storage_state_path()) as (_, page):
                await page.goto(account_url, wait_until="domcontentloaded")
                await self._maybe_pause(0.4, 1.0)
                html = await page.content()
                state = detect_session_state(html, page.url)
                if state == "authenticated":
                    sm.mark_authenticated(message="Verified authenticated Computrabajo account")
                    return "authenticated"
                if state == "challenge":
                    sm.mark_challenge("CAPTCHA challenge encountered during session verification")
                    return "challenge"
                sm.mark_expired("Computrabajo session is expired or unauthenticated")
                return "expired"
        except Exception as exc:
            sm.mark_error(f"Session verification failed: {exc}")
            return "error"

    async def manual_login(
        self,
        *,
        on_progress: Callable[[AuthState, str], None] | None = None,
    ) -> None:
        """Open a headed browser for manual login, verify authenticated DOM state, then save."""
        sm = self.session_manager()
        login_url = f"{self._base}/candidato/login"
        account_url = f"{self._base}/candidato/mi-cuenta"

        if on_progress:
            on_progress("launching", "Opening Computrabajo login page")

        async with self._open_page(headless=False, timeout_ms=300_000) as (context, page):
            await page.goto(login_url, wait_until="domcontentloaded")
            if on_progress:
                on_progress("waiting_for_login", "Complete sign-in in the Computrabajo browser window")

            await page.wait_for_url(
                lambda url: "computrabajo" in url
                and not any(p in url.lower() for p in ("login", "acceso", "signin", "ingresar")),
                timeout=300_000,
            )
            if on_progress:
                on_progress("verifying", "Verifying authenticated Computrabajo account state")

            await self._maybe_pause(1.0, 2.0)
            html = await page.content()
            state = detect_session_state(html, page.url)
            if state != "authenticated":
                # Explicitly navigate to candidate account page to verify real auth
                await page.goto(account_url, wait_until="domcontentloaded")
                await self._maybe_pause(0.5, 1.0)
                html = await page.content()
                state = detect_session_state(html, page.url)

            if state == "challenge":
                sm.mark_challenge("Security challenge detected during Computrabajo login")
                raise CaptchaDetectedError("CAPTCHA or security challenge encountered during login")
            if state != "authenticated":
                sm.mark_expired("Login did not reach a verified authenticated candidate account")
                raise RuntimeError("Could not verify authenticated Computrabajo account after login")

            await sm.save(
                context,
                verified=True,
                message="Verified authenticated Computrabajo session",
            )
            if on_progress:
                on_progress("authenticated", "Computrabajo account verified and session saved")

    async def is_available(self) -> bool:
        return True

    # ------------------------------------------------------------------
    # Discovery — stable URLs first, separate limit, typed health outcomes
    # ------------------------------------------------------------------

    async def discover(
        self,
        *,
        keywords: list[str],
        locations: list[str],
        remote_only: bool,
        max_results: int = 20,
    ) -> DiscoveryResult:
        """Discover complete vacancies via read-only HTTP (or injected transport).

        Executes separate targeted search URLs per role/keyword variant (never
        concatenating titles into one URL and never falling back to a general
        ``/empleos`` search when targeted queries are empty), deduplicates
        vacancies across queries by canonical offer ID / URL, then fetches
        each detail page independently without holding DOM handles.
        """
        now_iso = datetime.now(UTC).isoformat()
        search_urls = self._build_search_urls(keywords, locations, remote_only)
        limit = max(0, max_results)

        if not search_urls:
            return DiscoveryResult(
                source=self.source_id,
                status="empty",
                fetched_at=now_iso,
                queries_run=[],
                message=(
                    "No target roles or search keywords configured for targeted "
                    "Computrabajo search"
                ),
            )

        queries_run: list[str] = []
        per_query_urls: list[list[str]] = []
        query_failure_kinds: list[str] = []
        query_errors: list[str] = []
        retry_after_seconds: int | None = None

        try:
            async with httpx.AsyncClient(
                headers=_HTTP_HEADERS,
                follow_redirects=True,
                timeout=self._timeout / 1000.0,
                transport=self._transport,
            ) as client:
                for search_url in search_urls:
                    queries_run.append(search_url)
                    try:
                        resp = await client.get(search_url)
                    except httpx.HTTPError as exc:
                        query_failure_kinds.append("network_error")
                        query_errors.append(f"Computrabajo network error ({search_url}): {exc}")
                        continue

                    if resp.status_code == 429:
                        ra = resp.headers.get("Retry-After")
                        if ra and ra.isdigit():
                            retry_after_seconds = int(ra)
                        return DiscoveryResult(
                            source=self.source_id,
                            status="rate_limited",
                            fetched_at=now_iso,
                            queries_run=queries_run,
                            message="Computrabajo returned HTTP 429 rate limit",
                            retry_after_seconds=retry_after_seconds,
                        )
                    if resp.status_code in (401, 403):
                        return DiscoveryResult(
                            source=self.source_id,
                            status="blocked",
                            fetched_at=now_iso,
                            queries_run=queries_run,
                            message=f"Computrabajo blocked search request (HTTP {resp.status_code})",
                        )
                    if resp.status_code >= 400:
                        query_failure_kinds.append("network_error")
                        query_errors.append(
                            f"Computrabajo search returned HTTP {resp.status_code}"
                        )
                        continue

                    parsed_search = extract_result_urls(resp.text, self._base)
                    if parsed_search.status == "empty":
                        continue
                    if parsed_search.status != "ok":
                        if parsed_search.status in ("blocked", "rate_limited"):
                            return DiscoveryResult(
                                source=self.source_id,
                                status=parsed_search.status,
                                fetched_at=now_iso,
                                queries_run=queries_run,
                                message=parsed_search.message,
                                retry_after_seconds=retry_after_seconds,
                            )
                        query_failure_kinds.append(parsed_search.status)
                        if parsed_search.message:
                            query_errors.append(parsed_search.message)
                        continue

                    if parsed_search.urls:
                        per_query_urls.append(parsed_search.urls)

                # Interleave across queries (round-robin) and deduplicate by canonical identity
                # so every target role variant is represented within max_results.
                deduped_urls: list[str] = []
                seen_url_keys: set[str] = set()
                max_depth = max((len(group) for group in per_query_urls), default=0)
                for idx in range(max_depth):
                    for group in per_query_urls:
                        if idx >= len(group):
                            continue
                        candidate_url = group[idx]
                        keys = self._canonical_vacancy_keys(candidate_url)
                        if any(k in seen_url_keys for k in keys):
                            continue
                        seen_url_keys.update(keys)
                        deduped_urls.append(candidate_url)

                if not deduped_urls:
                    if query_failure_kinds:
                        if "rate_limited" in query_failure_kinds:
                            status = "rate_limited"
                        elif "blocked" in query_failure_kinds:
                            status = "blocked"
                        elif "auth_required" in query_failure_kinds:
                            status = "auth_required"
                        elif "network_error" in query_failure_kinds:
                            status = "network_error"
                        else:
                            status = "selector_changed"
                        return DiscoveryResult(
                            source=self.source_id,
                            status=status,  # type: ignore[arg-type]
                            fetched_at=now_iso,
                            queries_run=queries_run,
                            message="; ".join(query_errors[:3]) if query_errors else None,
                            retry_after_seconds=retry_after_seconds,
                        )

                    return DiscoveryResult(
                        source=self.source_id,
                        status="empty",
                        fetched_at=now_iso,
                        queries_run=queries_run,
                        message=(
                            "No Computrabajo vacancies matched the targeted search queries"
                        ),
                    )

                # Snapshot stable deduplicated URLs BEFORE fetching any details
                target_urls = deduped_urls[:limit]
                listings: list[JobListing] = []
                seen_listing_keys: set[str] = set()
                detail_errors: list[str] = []
                detail_failure_kinds: list[str] = []

                for job_url in target_urls:
                    try:
                        d_resp = await client.get(job_url)
                        if d_resp.status_code == 429:
                            ra = d_resp.headers.get("Retry-After")
                            if ra and ra.isdigit():
                                retry_after_seconds = int(ra)
                            return DiscoveryResult(
                                source=self.source_id,
                                status="rate_limited",
                                fetched_at=now_iso,
                                total_fetched=len(deduped_urls),
                                matched_count=0,
                                queries_run=queries_run,
                                message=f"{job_url}: HTTP 429 rate limited",
                                retry_after_seconds=retry_after_seconds,
                            )
                        if d_resp.status_code in (401, 403):
                            return DiscoveryResult(
                                source=self.source_id,
                                status="blocked",
                                fetched_at=now_iso,
                                total_fetched=len(deduped_urls),
                                matched_count=0,
                                queries_run=queries_run,
                                message=f"{job_url}: HTTP {d_resp.status_code} blocked",
                            )
                        if d_resp.status_code >= 400:
                            detail_failure_kinds.append("network_error")
                            detail_errors.append(f"{job_url}: HTTP {d_resp.status_code}")
                            continue
                        if detect_captcha(d_resp.text):
                            return DiscoveryResult(
                                source=self.source_id,
                                status="blocked",
                                fetched_at=now_iso,
                                total_fetched=len(deduped_urls),
                                matched_count=0,
                                queries_run=queries_run,
                                message=f"{job_url}: CAPTCHA detected",
                            )
                        if detect_session_state(d_resp.text, str(d_resp.url)) == "expired":
                            detail_failure_kinds.append("auth_required")
                            detail_errors.append(f"{job_url}: login wall / session expired")
                            continue
                        listing = parse_detail_html(d_resp.text, str(d_resp.url))
                        if listing is not None:
                            listing_keys = self._canonical_vacancy_keys(
                                listing.url, listing.source_job_id
                            )
                            if any(k in seen_listing_keys for k in listing_keys):
                                continue
                            seen_listing_keys.update(listing_keys)
                            listings.append(listing)
                        else:
                            detail_failure_kinds.append("selector_changed")
                            detail_errors.append(f"{job_url}: could not extract job details")
                    except httpx.HTTPError as exc:
                        detail_failure_kinds.append("network_error")
                        detail_errors.append(f"{job_url}: {exc}")

                all_errors = query_errors + detail_errors
                all_failure_kinds = query_failure_kinds + detail_failure_kinds

                if not listings and all_errors:
                    if "rate_limited" in all_failure_kinds:
                        status = "rate_limited"
                    elif "blocked" in all_failure_kinds:
                        status = "blocked"
                    elif "auth_required" in all_failure_kinds:
                        status = "auth_required"
                    elif "network_error" in all_failure_kinds:
                        status = "network_error"
                    else:
                        status = "selector_changed"
                    return DiscoveryResult(
                        source=self.source_id,
                        status=status,  # type: ignore[arg-type]
                        fetched_at=now_iso,
                        total_fetched=len(deduped_urls),
                        matched_count=0,
                        queries_run=queries_run,
                        message="; ".join(all_errors[:3]),
                        retry_after_seconds=retry_after_seconds,
                    )

                final_status = "partial" if all_errors else ("ok" if listings else "empty")
                return DiscoveryResult(
                    source=self.source_id,
                    status=final_status,  # type: ignore[arg-type]
                    listings=listings,
                    fetched_at=now_iso,
                    total_fetched=len(deduped_urls),
                    matched_count=len(listings),
                    queries_run=queries_run,
                    message="; ".join(all_errors[:3]) if all_errors else None,
                    retry_after_seconds=retry_after_seconds,
                )
        except httpx.HTTPError as exc:
            return DiscoveryResult(
                source=self.source_id,
                status="network_error",
                fetched_at=now_iso,
                queries_run=queries_run or search_urls[:1],
                message=f"Computrabajo network error: {exc}",
            )

    async def search(
        self,
        keywords: list[str],
        locations: list[str],
        remote_only: bool,
    ) -> list[JobListing]:
        """Search Computrabajo using typed ``discover()`` and raise on CAPTCHA/block."""
        result = await self.discover(
            keywords=keywords,
            locations=locations,
            remote_only=remote_only,
            max_results=self._max_discovery,
        )
        if result.status == "blocked":
            raise CaptchaDetectedError(result.message or "Computrabajo search blocked")
        if result.status in ("network_error", "rate_limited", "selector_changed", "auth_required"):
            raise RuntimeError(result.message or f"Computrabajo discovery failed ({result.status})")
        return result.listings

    # ------------------------------------------------------------------
    # Typed application executor — verified confirmation, NEVER click-only
    # ------------------------------------------------------------------

    async def apply(self, job: JobListing, cv_path: str, profile_data: dict) -> bool:
        """Legacy boolean shim delegating to ``submit_application()``."""
        res = await self.submit_application(job, cv_path, profile_data)
        return res.outcome == "confirmed"

    async def submit_application(
        self,
        job: JobListing,
        cv_path: str,
        profile_data: dict,
        *,
        answers: dict[str, Any] | None = None,
    ) -> SubmissionResult:
        """Execute a Computrabajo application and verify explicit post-submit confirmation.

        Shared by BOTH assisted and automatic modes via ``application_service.execute_attempt``.
        """
        sm = self.session_manager()
        storage_state = sm.storage_state_path() if sm.has_storage_state() else None
        dispatched = False

        try:
            board_host = urlsplit(self._base).hostname
            job_url = urlsplit(job.url)
            target_offer_id = (job.source_job_id or extract_offer_id(job.url) or "").strip().lower()
            if not _matches_board_origin(job_url, board_host) or not target_offer_id:
                return SubmissionResult(
                    outcome="manual",
                    dispatched=False,
                    message="Vacancy URL does not identify a verifiable offer on the configured Computrabajo site",
                    evidence={"board": self.source_id, "url": job.url},
                )

            async with self._open_page(storage_state=storage_state) as (_, page):
                await page.goto(job.url, wait_until="domcontentloaded")
                await self._maybe_pause(0.5, 1.2)
                detail_html = await page.content()

                if detect_captcha(detail_html):
                    sm.mark_challenge("CAPTCHA blocked vacancy page on Computrabajo")
                    return SubmissionResult(
                        outcome="blocked",
                        dispatched=False,
                        message="CAPTCHA detected on Computrabajo vacancy page",
                        evidence={"board": self.source_id, "url": page.url, "blocked_reason": "captcha"},
                    )

                if detect_session_state(detail_html, page.url) == "expired":
                    sm.mark_expired("Computrabajo session expired before opening apply form")
                    return SubmissionResult(
                        outcome="blocked",
                        dispatched=False,
                        message="Computrabajo login required or session expired — reconnect in Settings",
                        evidence={"board": self.source_id, "url": page.url, "auth_required": True},
                    )

                # Verify detail page actually belongs to the target vacancy before clicking Aplicar
                detail_url = urlsplit(page.url)
                detail_offer_id = (extract_offer_id(page.url) or "").strip().lower()
                if not _matches_board_origin(detail_url, board_host) or detail_offer_id != target_offer_id:
                    return SubmissionResult(
                        outcome="manual",
                        dispatched=False,
                        message=(
                            f"Vacancy page could not be verified as target '{target_offer_id}' "
                            "on the configured Computrabajo site — review manually"
                        ),
                        evidence={
                            "board": self.source_id,
                            "url": page.url,
                            "expected_offer_id": target_offer_id,
                            "observed_offer_id": detail_offer_id or None,
                        },
                    )

                # If vacancy already displays confirmed Postulado tag for this vacancy, never double-submit
                already_confirmed, already_sig = verify_submission_confirmation(
                    detail_html,
                    page.url,
                    expected_url=job.url,
                    expected_offer_id=job.source_job_id,
                    expected_title=job.title,
                    expected_company=job.company,
                )
                if already_confirmed:
                    return SubmissionResult(
                        outcome="manual",
                        dispatched=False,
                        message="Computrabajo already displays this vacancy as applied — review manually",
                        evidence={"board": self.source_id, "url": page.url, "signal": already_sig},
                    )

                apply_btn = page.locator(
                    "a.btn_apply, a[data-testid='btn-apply'], button[data-testid='btn-apply']"
                ).first
                if await apply_btn.count() == 0:
                    return SubmissionResult(
                        outcome="manual",
                        dispatched=False,
                        message="No on-site Apply button found on Computrabajo vacancy",
                        evidence={"board": self.source_id, "url": page.url},
                    )

                # Clicking Aplicar can trigger a one-click submission; if the response is lost
                # before we inspect the next page, the attempt MUST remain 'unknown' (not retryable).
                dispatched = True
                await apply_btn.click()
                await self._maybe_pause(1.0, 2.0)

                form_html = await page.content()
                classification = classify_apply_page(
                    form_html,
                    page.url,
                    answers=answers,
                    profile_data=profile_data,
                    expected_url=job.url,
                    expected_offer_id=job.source_job_id,
                    expected_title=job.title,
                    expected_company=job.company,
                )

                if classification.kind == "blocked_captcha":
                    dispatched = False
                    sm.mark_challenge(classification.message)
                    return SubmissionResult(
                        outcome="blocked",
                        dispatched=False,
                        message=classification.message,
                        evidence={"board": self.source_id, **classification.evidence},
                    )
                if classification.kind == "blocked_auth_required":
                    dispatched = False
                    sm.mark_expired(classification.message)
                    return SubmissionResult(
                        outcome="blocked",
                        dispatched=False,
                        message=classification.message,
                        evidence={"board": self.source_id, **classification.evidence},
                    )
                if classification.kind == "already_applied":
                    # Because detail_html was NOT already applied BEFORE clicking Aplicar,
                    # a visible confirmation bound to this vacancy appearing right after
                    # the Apply click is a verified one-click submission!
                    sig = classification.evidence.get("confirmation_signal")
                    if await _confirm_visible_in_browser(page, sig):
                        sm.mark_authenticated(message="Verified active session on one-click confirmed submission")
                        return SubmissionResult(
                            outcome="confirmed",
                            dispatched=True,
                            message=f"Computrabajo one-click application confirmed ({sig})",
                            evidence={
                                "board": self.source_id,
                                "url": job.url,
                                "final_url": page.url,
                                "confirmation_verified": True,
                                "confirmation_signal": sig,
                                "one_click": True,
                            },
                        )
                    return SubmissionResult(
                        outcome="unknown",
                        dispatched=True,
                        message="Confirmation element was not visible in browser after Aplicar click — reconcile before retrying",
                        evidence={
                            "board": self.source_id,
                            "url": job.url,
                            "final_url": page.url,
                            "confirmation_verified": False,
                        },
                    )
                if classification.kind == "manual_no_form":
                    # After clicking Aplicar (which may be a one-click submit), an on-site page
                    # with NEITHER a multi-step form NOR a verified confirmation is uncertain
                    # (e.g. a processing/spinner screen). Keep dispatched=True & outcome='unknown'
                    # so JobTY NEVER automatically retries a potentially sent application!
                    return SubmissionResult(
                        outcome="unknown",
                        dispatched=True,
                        message=(
                            "Clicked Apply on Computrabajo and landed on an ambiguous page with "
                            "neither an application form nor verified confirmation — reconcile before retrying"
                        ),
                        evidence={
                            "board": self.source_id,
                            "classification": classification.kind,
                            "confirmation_verified": False,
                            **classification.evidence,
                        },
                    )
                if classification.kind in (
                    "manual_external_ats",
                    "manual_unsupported_questions",
                    "manual_vacancy_mismatch",
                ):
                    dispatched = False
                    return SubmissionResult(
                        outcome="manual",
                        dispatched=False,
                        message=classification.message,
                        evidence={
                            "board": self.source_id,
                            "classification": classification.kind,
                            **classification.evidence,
                        },
                    )

                # We confirmed the first click opened a multi-step form (not yet submitted).
                dispatched = False

                form_selector = classification.form_selector or "form"
                submit_selector = classification.submit_selector or "button[type='submit'], input[type='submit']"
                form_root = page.locator(form_selector).first
                if await form_root.count() == 0:
                    return SubmissionResult(
                        outcome="manual",
                        dispatched=False,
                        message=f"Application form '{form_selector}' not found on page — complete manually",
                        evidence={"board": self.source_id, "url": page.url, "form_selector": form_selector},
                    )

                # Supported on-site quick-apply form: attach frozen CV PDF + fill EVERY resolved field
                # strictly inside form_root (never touching header/search forms)
                cv_input = form_root.locator("input[type='file']").first
                if await cv_input.count() > 0 and cv_path and Path(cv_path).is_file():
                    await cv_input.set_input_files(cv_path)
                    await self._maybe_pause(0.4, 0.9)

                for fld in classification.fields_to_fill:
                    selectors: list[str] = []
                    if fld.name:
                        escaped_name = fld.name.replace("'", "\\'")
                        selectors.append(f"{fld.tag}[name='{escaped_name}']")
                    if fld.field_id:
                        escaped_id = fld.field_id.replace("'", "\\'")
                        selectors.append(f"#{escaped_id}")
                    if not selectors and fld.field_type == "tel":
                        selectors.append("input[type='tel']")
                    if not selectors:
                        return SubmissionResult(
                            outcome="manual",
                            dispatched=False,
                            message=f"Could not build stable selector for approved field '{fld.label}'",
                            evidence={"board": self.source_id, "url": page.url, "field": fld.label},
                        )

                    loc = form_root.locator(", ".join(selectors)).first
                    if await loc.count() == 0:
                        return SubmissionResult(
                            outcome="manual",
                            dispatched=False,
                            message=f"Approved field '{fld.label}' was not found inside application form — complete manually",
                            evidence={"board": self.source_id, "url": page.url, "field": fld.label},
                        )
                    if fld.tag == "select":
                        await loc.select_option(fld.value)
                    else:
                        await loc.fill(fld.value)
                    await self._maybe_pause(0.2, 0.4)

                submit = form_root.locator(submit_selector).first
                if await submit.count() == 0:
                    return SubmissionResult(
                        outcome="manual",
                        dispatched=False,
                        message="Submit button missing inside Computrabajo application form — complete manually",
                        evidence={
                            "board": self.source_id,
                            "url": page.url,
                            "form_selector": form_selector,
                            "submit_selector": submit_selector,
                        },
                    )

                # Mark dispatched right as we click submit; any post-click uncertainty -> 'unknown'
                dispatched = True
                await submit.click()
                await self._maybe_pause(1.0, 2.0)

                post_html = await page.content()
                post_url = page.url

                verified, signal = verify_submission_confirmation(
                    post_html,
                    post_url,
                    expected_url=job.url,
                    expected_offer_id=job.source_job_id,
                    expected_title=job.title,
                    expected_company=job.company,
                )
                if verified and await _confirm_visible_in_browser(page, signal):
                    sm.mark_authenticated(message="Verified active session on confirmed submission")
                    return SubmissionResult(
                        outcome="confirmed",
                        dispatched=True,
                        message=f"Computrabajo application confirmed ({signal})",
                        evidence={
                            "board": self.source_id,
                            "url": job.url,
                            "final_url": post_url,
                            "confirmation_verified": True,
                            "confirmation_signal": signal,
                        },
                    )

                # Submit clicked, but NO verifiable confirmation signal -> MUST be 'unknown'!
                post_session = detect_session_state(post_html, post_url)
                if post_session == "challenge":
                    sm.mark_challenge("CAPTCHA appeared after submit click")
                elif post_session == "expired":
                    sm.mark_expired("Session expired after submit click")

                return SubmissionResult(
                    outcome="unknown",
                    dispatched=True,
                    message=(
                        "Submit button clicked on Computrabajo, but no explicit post-submit "
                        "confirmation signal was detected — reconcile before retrying"
                    ),
                    evidence={
                        "board": self.source_id,
                        "url": job.url,
                        "final_url": post_url,
                        "confirmation_verified": False,
                        "post_session_state": post_session,
                    },
                )

        except CaptchaDetectedError as exc:
            sm.mark_challenge(str(exc))
            return SubmissionResult(
                outcome="unknown" if dispatched else "blocked",
                dispatched=dispatched,
                message=str(exc),
                evidence={"board": self.source_id, "url": job.url, "blocked_reason": "captcha"},
            )
        except Exception as exc:
            logger.error("Computrabajo submit_application error for %s: %s", job.url, exc)
            return SubmissionResult(
                outcome="unknown" if dispatched else "failed",
                dispatched=dispatched,
                message=f"Computrabajo submission error: {exc}",
                evidence={"board": self.source_id, "url": job.url},
            )

    # ------------------------------------------------------------------
    # Browser context manager (supports injected fake page for tests)
    # ------------------------------------------------------------------

    def _open_page(
        self,
        *,
        storage_state: str | None = None,
        headless: bool | None = None,
        timeout_ms: float | None = None,
    ) -> _BrowserPageContext:
        return _BrowserPageContext(
            page_factory=self._page_factory,
            headless=self._headless if headless is None else headless,
            slow_mo=self._slow_mo,
            timeout_ms=self._timeout if timeout_ms is None else timeout_ms,
            storage_state=storage_state,
        )


class _BrowserPageContext:
    """Async context manager yielding ``(context, page)`` via Playwright or injected fake."""

    def __init__(
        self,
        *,
        page_factory: Callable[..., Any] | None,
        headless: bool,
        slow_mo: float,
        timeout_ms: float,
        storage_state: str | None,
    ) -> None:
        self._page_factory = page_factory
        self._headless = headless
        self._slow_mo = slow_mo
        self._timeout_ms = timeout_ms
        self._storage_state = storage_state
        self._pw_cm: Any = None
        self._browser: Browser | None = None
        self._context: BrowserContext | None = None
        self._custom_cm: Any = None

    async def __aenter__(self) -> tuple[Any, Any]:
        if self._page_factory is not None:
            self._custom_cm = self._page_factory(
                storage_state=self._storage_state,
                headless=self._headless,
                timeout_ms=self._timeout_ms,
            )
            return await self._custom_cm.__aenter__()

        from playwright.async_api import async_playwright  # noqa: PLC0415

        self._pw_cm = async_playwright()
        pw = await self._pw_cm.__aenter__()
        self._browser = await pw.chromium.launch(
            headless=self._headless,
            slow_mo=self._slow_mo,
            args=_ARGS,
        )
        ctx_kwargs: dict[str, Any] = {
            "viewport": {"width": 1366, "height": 768},
            "user_agent": _UA,
            "locale": "es-CO",
        }
        if self._storage_state and Path(self._storage_state).is_file():
            ctx_kwargs["storage_state"] = self._storage_state
        self._context = await self._browser.new_context(**ctx_kwargs)
        page: Page = await self._context.new_page()
        page.set_default_timeout(self._timeout_ms)
        return self._context, page

    async def __aexit__(self, exc_type, exc, tb) -> None:
        if self._custom_cm is not None:
            await self._custom_cm.__aexit__(exc_type, exc, tb)
            return
        try:
            if self._context is not None:
                await self._context.close()
        finally:
            try:
                if self._browser is not None:
                    await self._browser.close()
            finally:
                if self._pw_cm is not None:
                    await self._pw_cm.__aexit__(exc_type, exc, tb)
