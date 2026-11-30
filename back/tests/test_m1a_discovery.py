"""M1a tests: discovery capabilities, Remotive/Greenhouse fixtures, caching & isolation."""

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db import CVCache
from app.plugins.base_board import BaseJobBoard, CaptchaDetectedError, JobListing
from app.plugins.greenhouse import GreenhouseBoardSource
from app.plugins.indeed_mcp import IndeedMcpSource
from app.plugins.remotive import RemotiveSource
from app.services import agent_runner, job_scorer
from app.services.discovery_planner import (
    build_query_variants,
    classify_location_eligibility,
)
from app.services.job_scorer import JobScore
from tests.conftest import FakeJobBoard, FakeLLMProvider, create_profile_row

_REMOTIVE_FIXTURE = {
    "0-legal-notice": "Attribute Remotive and link back.",
    "job-count": 4,
    "jobs": [
        {
            "id": 1001,
            "url": "https://remotive.com/remote-jobs/software-dev/python-backend-1001",
            "title": "Senior Python FastAPI Engineer",
            "company_name": "AndesCloud",
            "category": "Software Development",
            "tags": ["python", "fastapi", "postgresql"],
            "job_type": "full_time",
            "publication_date": "2026-11-23T10:00:00",
            "candidate_required_location": "LATAM, Colombia",
            "salary": "$5,000/month",
            "description": "<p>Build <strong>FastAPI</strong> backends in Python.</p>",
        },
        {
            "id": 1002,
            "url": "https://remotive.com/remote-jobs/software-dev/python-worldwide-1002",
            "title": "Python Platform Engineer",
            "company_name": "GlobalTech",
            "category": "Software Development",
            "tags": ["python", "docker"],
            "job_type": "contract",
            "publication_date": "2026-11-23T09:00:00",
            "candidate_required_location": "Worldwide",
            "salary": "",
            "description": "<p>Distributed Python services.</p>",
        },
        {
            "id": 1003,
            "url": "https://remotive.com/remote-jobs/software-dev/python-unknown-1003",
            "title": "Python API Developer",
            "company_name": "UnspecifiedLoc Inc",
            "category": "Software Development",
            "tags": ["python"],
            "job_type": "full_time",
            "publication_date": "2026-11-23T08:00:00",
            "candidate_required_location": "",
            "salary": "",
            "description": "<p>API engineering role.</p>",
        },
        {
            "id": 1004,
            "url": "https://remotive.com/remote-jobs/software-dev/python-usa-only-1004",
            "title": "Python Staff Engineer",
            "company_name": "USOnlyCorp",
            "category": "Software Development",
            "tags": ["python"],
            "job_type": "full_time",
            "publication_date": "2026-11-23T07:00:00",
            "candidate_required_location": "USA only",
            "salary": "$180k/year",
            "description": "<p>Must reside in United States.</p>",
        },
    ],
}


class _BlockedBrowserBoard(BaseJobBoard):
    """Simulated secondary browser board that hits a CAPTCHA on search."""

    async def search(
        self,
        keywords: list[str],
        locations: list[str],
        remote_only: bool,
    ) -> list[JobListing]:
        raise CaptchaDetectedError("Cloudflare challenge detected on browser board")

    async def apply(self, job: JobListing, cv_path: str, profile_data: dict) -> bool:
        return False

    async def is_available(self) -> bool:
        return False


def test_query_planner_separates_aliases_and_locations_within_bounds() -> None:
    variants = build_query_variants(
        ["Python", "Backend Engineer", "FastAPI", "python"],
        ["Colombia", "Remote", "Bogotá"],
        max_variants=5,
    )
    assert len(variants) == 5
    labels = [v.label() for v in variants]
    assert "Python @ Colombia" in labels
    assert "Python @ Remote" in labels
    assert "Python @ Bogotá" in labels
    assert "Backend Engineer @ Colombia" in labels


def test_location_eligibility_classifies_colombia_latam_worldwide_us_and_unknown() -> None:
    el_co, _ = classify_location_eligibility("Colombia / LATAM", target_locations=["Colombia"])
    el_ww, _ = classify_location_eligibility("Worldwide", target_locations=["Colombia"])
    el_us, _ = classify_location_eligibility("USA only", target_locations=["Colombia"])
    el_unk, _ = classify_location_eligibility("", target_locations=["Colombia"])
    el_remote_only, _ = classify_location_eligibility("Remote", target_locations=["Colombia"])

    assert el_co == "eligible"
    assert el_ww == "eligible"
    assert el_us == "ineligible"
    assert el_unk == "unknown"
    assert el_remote_only == "unknown"


async def test_remotive_connector_caches_snapshot_tracks_coverage_and_falls_back_stale_on_429(
    tmp_path: Path,
) -> None:
    call_count = 0
    mode = {"response": "ok"}

    def _handler(request: httpx.Request) -> httpx.Response:
        nonlocal call_count
        call_count += 1
        if mode["response"] == "ok":
            return httpx.Response(200, json=_REMOTIVE_FIXTURE)
        if mode["response"] == "429":
            return httpx.Response(429, headers={"Retry-After": "120"}, text="Too Many Requests")
        if mode["response"] == "bad_json":
            return httpx.Response(200, json={"unexpected": True})
        raise httpx.ConnectError("DNS lookup failed", request=request)

    cache_path = tmp_path / "remotive_snapshot.json"
    source = RemotiveSource(
        cache_path=cache_path,
        cache_ttl_seconds=3600,
        transport=httpx.MockTransport(_handler),
    )

    assert source.capabilities.can_discover is True
    assert source.capabilities.can_apply is False
    assert source.capabilities.requires_browser is False
    assert source.capabilities.attribution_required is True

    # 1. Live fetch -> ok, strips HTML, preserves Remotive URL & attribution, excludes USA-only
    res1 = await source.discover(
        keywords=["Python"],
        locations=["Colombia", "Remote"],
        remote_only=True,
        max_results=10,
    )
    assert res1.status == "ok"
    assert res1.cached is False
    assert res1.stale is False
    assert call_count == 1
    assert len(res1.listings) == 3  # LATAM + Worldwide + Unknown (USA-only excluded)
    assert res1.coverage == {
        "total_snapshot": 4,
        "keyword_matched": 4,
        "eligible": 2,
        "unknown": 1,
        "ineligible": 1,
    }
    first = res1.listings[0]
    assert first.url == "https://remotive.com/remote-jobs/software-dev/python-backend-1001"
    assert "Source: Remotive" in first.description
    assert "<strong>" not in first.description
    assert first.job_type == "full-time"
    assert first.remote is True

    # 2. Second call within TTL uses snapshot cache (zero extra HTTP requests)
    res2 = await source.discover(
        keywords=["Python"],
        locations=["Colombia"],
        remote_only=True,
        max_results=2,  # independent collection limit
    )
    assert res2.status == "ok"
    assert res2.cached is True
    assert res2.stale is False
    assert call_count == 1
    assert len(res2.listings) == 2

    # 3. Expired cache + 429 rate limit -> serves stale snapshot explicitly as partial
    expired_source = RemotiveSource(
        cache_path=cache_path,
        cache_ttl_seconds=0,
        transport=httpx.MockTransport(_handler),
    )
    mode["response"] = "429"
    res3 = await expired_source.discover(
        keywords=["Python"],
        locations=["Colombia"],
        remote_only=True,
    )
    assert res3.status == "partial"
    assert res3.cached is True
    assert res3.stale is True
    assert res3.retry_after_seconds == 120
    assert len(res3.listings) == 3

    # 4. Without cache: 429 -> rate_limited, invalid payload -> invalid_payload, network error -> network_error
    fresh_source = RemotiveSource(
        cache_path=tmp_path / "no_cache.json",
        transport=httpx.MockTransport(_handler),
    )
    mode["response"] = "429"
    assert (await fresh_source.discover(keywords=["Python"], locations=[], remote_only=True)).status == "rate_limited"

    mode["response"] = "bad_json"
    assert (await fresh_source.discover(keywords=["Python"], locations=[], remote_only=True)).status == "invalid_payload"

    mode["response"] = "network"
    assert (await fresh_source.discover(keywords=["Python"], locations=[], remote_only=True)).status == "network_error"


async def test_greenhouse_explicit_employer_catalog_isolates_board_failures(tmp_path: Path) -> None:
    empty_source = GreenhouseBoardSource(board_tokens=[], cache_dir=tmp_path)
    empty_res = await empty_source.discover(keywords=["Python"], locations=[], remote_only=False)
    assert empty_res.status == "empty"
    assert "employer catalog" in (empty_res.message or "").lower()

    def _gh_handler(request: httpx.Request) -> httpx.Response:
        if "/boards/acme/jobs" in str(request.url):
            return httpx.Response(
                200,
                json={
                    "jobs": [
                        {
                            "id": 77,
                            "title": "Senior Python Backend Engineer",
                            "company_name": "Acme",
                            "absolute_url": "https://boards.greenhouse.io/acme/jobs/77",
                            "location": {"name": "Remote - LATAM"},
                            "content": "<p>Python and FastAPI.</p>",
                            "first_published": "2026-11-22T12:00:00Z",
                        }
                    ]
                },
            )
        return httpx.Response(404, text="Board not found")

    gh_source = GreenhouseBoardSource(
        board_tokens=["acme", "missing-board"],
        cache_dir=tmp_path,
        transport=httpx.MockTransport(_gh_handler),
    )
    res = await gh_source.discover(
        keywords=["Python"],
        locations=["Colombia"],
        remote_only=True,
    )
    assert gh_source.capabilities.can_apply is False
    assert res.status == "partial"
    assert len(res.listings) == 1
    assert res.listings[0].company == "Acme"
    assert res.listings[0].source == "greenhouse:acme"
    assert "missing-board: HTTP 404" in (res.message or "")


async def test_indeed_mcp_reports_access_unverified_and_read_only_capabilities() -> None:
    src = IndeedMcpSource()
    assert src.capabilities.can_discover is True
    assert src.capabilities.can_apply is False
    assert src.capabilities.requires_auth is True

    res = await src.discover(keywords=["Python"], locations=["Colombia"], remote_only=True)
    assert res.status == "access_unverified"
    assert res.listings == []
    assert "no submission scope" in (res.message or "").lower()


async def test_m1a_gate_discovery_pipeline_persists_evaluates_and_isolates_blocked_browser_source(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1a Gate: blocked browser source + unverified Indeed MCP do not prevent Remotive save/eval."""
    alice = await create_profile_row(
        db_session,
        "alice",
        preferences={
            "keywords": ["Python", "FastAPI"],
            "locations": ["Colombia", "Remote"],
            "remote_only": True,
            "min_salary": None,
            "max_applications_per_run": 1,  # distinct from discovery limit!
            "job_types": [],
        },
    )
    db_session.add(
        CVCache(
            profile_id=alice.id,
            pdf_hash="hash-alice",
            parsed_json={
                "parsed": True,
                "skills": ["Python", "FastAPI"],
                "languages": ["English", "Spanish"],
                "experience_years": 5,
                "education": ["BSc CS"],
                "summary": "Backend engineer",
            },
            parsed_at=datetime.now(UTC),
        )
    )
    await db_session.commit()

    remotive = RemotiveSource(
        cache_path=tmp_path / "gate_remotive.json",
        transport=httpx.MockTransport(lambda _req: httpx.Response(200, json=_REMOTIVE_FIXTURE)),
    )
    blocked_browser = _BlockedBrowserBoard()
    indeed_mcp = IndeedMcpSource()

    fake_llm = FakeLLMProvider(
        {
            JobScore: JobScore(
                score=88,
                reasons=["Python & FastAPI match"],
                concerns=[],
                recommendation="apply",
            )
        }
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)

    def _fake_builder(source_id: str, *, greenhouse_boards=None):
        if source_id == "remotive":
            return remotive
        if source_id == "indeed_mcp":
            return indeed_mcp
        if source_id == "indeed":
            return blocked_browser
        raise ValueError(source_id)

    monkeypatch.setattr("app.routers.discovery.build_discovery_source", _fake_builder)

    # Validation checks
    assert (await client.post("/discovery/run", json={"profile_name": "ghost"})).status_code == 404
    assert (
        await client.post(
            "/discovery/run",
            json={"profile_name": "alice", "sources": ["nonexistent"]},
        )
    ).status_code == 422

    # Run discovery with blocked browser source + unverified Indeed MCP + healthy Remotive
    run_resp = await client.post(
        "/discovery/run",
        json={
            "profile_name": "alice",
            "sources": ["indeed", "indeed_mcp", "remotive"],
            "max_results_per_source": 10,
            "evaluate": True,
        },
    )
    assert run_resp.status_code == 200
    body = run_resp.json()

    assert body["saved_count"] == 3
    assert body["new_count"] == 3
    assert body["evaluated_count"] == 3
    assert body["coverage_summary"] == {"eligible": 2, "unknown": 1, "ineligible": 1}

    by_source = {sr["source"]: sr for sr in body["source_results"]}
    assert by_source["_blockedbrowser"]["status"] == "blocked"
    assert by_source["indeed_mcp"]["status"] == "access_unverified"
    assert by_source["remotive"]["status"] == "ok"
    assert by_source["remotive"]["capabilities"]["can_apply"] is False

    # Persisted vacancies are readable from GET /jobs with attribution, description & scores
    saved_jobs = (await client.get("/jobs", params={"profile": "alice"})).json()
    assert len(saved_jobs) == 3
    assert all(j["status"] == "shortlisted" for j in saved_jobs)
    assert all(j["score"] == 88 for j in saved_jobs)
    assert all("Source: Remotive" in j["description"] for j in saved_jobs)

    # GET /discovery/sources reflects recorded health and capabilities
    sources_resp = await client.get("/discovery/sources")
    assert sources_resp.status_code == 200
    catalog = {item["source"]: item for item in sources_resp.json()}
    assert catalog["remotive"]["status"] == "ok"
    assert catalog["indeed_mcp"]["status"] == "access_unverified"
    assert catalog["greenhouse"]["capabilities"]["can_apply"] is False


async def test_runner_isolates_captcha_on_one_board_and_continues_healthy_board(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = await create_profile_row(db_session, "runner-isolation")
    db_session.add(
        CVCache(
            profile_id=alice.id,
            pdf_hash="hash-iso",
            parsed_json={
                "parsed": True,
                "skills": ["Python"],
                "languages": ["English"],
                "experience_years": 4,
                "education": [],
                "summary": "Python dev",
            },
            parsed_at=datetime.now(UTC),
        )
    )
    await db_session.commit()

    fake_llm = FakeLLMProvider(
        {JobScore: JobScore(score=85, reasons=["Match"], concerns=[], recommendation="apply")}
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)

    blocked = _BlockedBrowserBoard()
    healthy = FakeJobBoard(
        [
            JobListing(
                url="https://healthy.local/jobs/1",
                title="Python Engineer",
                company="HealthyCo",
                location="Remote",
                description="Healthy board job description.",
                source="fakejob",
            )
        ],
        apply_result=True,
    )
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda: [blocked, healthy])

    await agent_runner.start_agent("runner-isolation", mode="automatic")

    # Healthy board still ran and applied even though the first board hit a CAPTCHA
    assert healthy.applied_urls == ["https://healthy.local/jobs/1"]
    status_data = (await client.get("/agent/status")).json()
    assert status_data["status"] == "stopped"
    assert status_data["jobs_applied"] == 1
    assert any("blocked" in err.lower() for err in status_data["errors"])
