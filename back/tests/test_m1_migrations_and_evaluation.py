"""M1 behavioral tests: migrations, legacy preservation, import, evaluation & cache."""

import json
import sqlite3
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from app.migrations import run_migrations
from app.models.db import CVCache, Job
from app.plugins.base_board import JobListing
from app.services import agent_runner, job_scorer
from app.services.job_scorer import JobScore
from app.services.url_normalizer import normalize_job_url
from tests.conftest import FakeJobBoard, FakeLLMProvider, create_job_row, create_profile_row


def test_normalize_job_url_strips_tracking_params_but_preserves_job_ids() -> None:
    url_a = "HTTPS://Example.COM/viewjob/?jk=abc123&utm_source=email&fbclid=zzz#top"
    url_b = "https://example.com/viewjob?jk=abc123&trk=feed"
    url_other = "https://example.com/viewjob?jk=def456&utm_source=email"

    assert normalize_job_url(url_a) == normalize_job_url(url_b)
    assert normalize_job_url(url_a) == "https://example.com/viewjob?jk=abc123"
    assert normalize_job_url(url_a) != normalize_job_url(url_other)


async def test_versioned_migration_preserves_legacy_data_merges_duplicates_and_is_idempotent(
    tmp_path: Path,
) -> None:
    """Create a realistic pre-M1 SQLite DB, migrate it, and verify preservation."""
    legacy_db = tmp_path / "legacy_jobty.db"
    conn = sqlite3.connect(legacy_db)
    try:
        conn.executescript(
            """
            CREATE TABLE profiles (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                name VARCHAR NOT NULL UNIQUE,
                preferences JSON NOT NULL,
                is_active BOOLEAN NOT NULL,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
            );
            CREATE TABLE jobs (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                profile_id INTEGER NOT NULL,
                url VARCHAR NOT NULL,
                company VARCHAR NOT NULL,
                title VARCHAR NOT NULL,
                score INTEGER,
                status VARCHAR NOT NULL,
                applied_at DATETIME,
                created_at DATETIME DEFAULT CURRENT_TIMESTAMP NOT NULL
            );
            """
        )
        conn.execute(
            "INSERT INTO profiles (id, name, preferences, is_active) VALUES (1, 'rafa', '{}', 1)"
        )
        legacy_score_json = json.dumps(
            {
                "score": 84,
                "reasons": ["FastAPI match"],
                "concerns": ["No AWS cert"],
                "recommendation": "apply",
            }
        )
        # Row 1: legacy score JSON stored in status (must become saved, NEVER applied)
        conn.execute(
            """
            INSERT INTO jobs (id, profile_id, url, company, title, score, status, applied_at)
            VALUES (10, 1, 'https://boards.test/job?jk=111&utm_source=alert', '', 'Python Dev', 84, ?, NULL)
            """,
            (legacy_score_json,),
        )
        # Row 2: duplicate normalized URL of Row 1 that was actually applied with company & applied_at
        conn.execute(
            """
            INSERT INTO jobs (id, profile_id, url, company, title, score, status, applied_at)
            VALUES (11, 1, 'https://boards.test/job?jk=111&fbclid=xyz', 'Acme', 'Python Dev', 84, 'applied', '2026-10-01T12:00:00+00:00')
            """
        )
        # Row 3: distinct job ID with legacy score JSON only -> must stay saved (reviewable)
        conn.execute(
            """
            INSERT INTO jobs (id, profile_id, url, company, title, score, status, applied_at)
            VALUES (12, 1, 'https://boards.test/job?jk=222', 'Beta', 'Backend Eng', 78, ?, NULL)
            """,
            (legacy_score_json,),
        )
        # Row 4: unknown legacy status string -> must be retained in legacy_status and mapped to saved
        conn.execute(
            """
            INSERT INTO jobs (id, profile_id, url, company, title, score, status, applied_at)
            VALUES (13, 1, 'https://boards.test/job?jk=333', 'Gamma', 'Data Eng', NULL, 'mystery_old_state', NULL)
            """
        )
        conn.commit()
    finally:
        conn.close()

    engine = create_async_engine(f"sqlite+aiosqlite:///{legacy_db.as_posix()}")
    try:
        applied_first = await run_migrations(engine)
        assert applied_first == [1]

        # Pre-migration backup file was created alongside the DB
        backups = list(tmp_path.glob("legacy_jobty.db.pre_001_m1_jobs_evaluation_and_identity_*.bak"))
        assert len(backups) == 1

        # Second run is strictly idempotent
        applied_second = await run_migrations(engine)
        assert applied_second == []

        async with engine.connect() as aconn:
            rows = (
                await aconn.execute(
                    text(
                        """
                        SELECT id, url, normalized_url, company, score, status,
                               evaluation_status, evaluation_json, legacy_status,
                               application_provenance, applied_at
                        FROM jobs
                        ORDER BY id ASC
                        """
                    )
                )
            ).mappings().all()

        assert len(rows) == 3  # Rows 10 & 11 merged; rows 12 & 13 preserved
        by_norm = {r["normalized_url"]: r for r in rows}

        merged = by_norm["https://boards.test/job?jk=111"]
        assert merged["status"] == "applied"
        assert merged["applied_at"] == "2026-10-01T12:00:00+00:00"
        assert merged["application_provenance"] == "legacy_unverified"
        assert merged["company"] == "Acme"
        assert merged["score"] == 84
        assert merged["evaluation_status"] == "scored"

        scored_only = by_norm["https://boards.test/job?jk=222"]
        assert scored_only["id"] == 12
        assert scored_only["status"] == "saved"  # NEVER applied
        assert scored_only["evaluation_status"] == "scored"
        assert scored_only["score"] == 84
        assert scored_only["legacy_status"] == legacy_score_json
        assert json.loads(scored_only["evaluation_json"])["reasons"] == ["FastAPI match"]

        unknown = by_norm["https://boards.test/job?jk=333"]
        assert unknown["id"] == 13
        assert unknown["status"] == "saved"
        assert unknown["legacy_status"] == "mystery_old_state"
        assert unknown["score"] is None
        assert unknown["evaluation_status"] == "pending"

        # Unique index enforces (profile_id, normalized_url) uniqueness
        with pytest.raises(IntegrityError):
            async with engine.begin() as aconn:
                await aconn.execute(
                    text(
                        """
                        INSERT INTO jobs (profile_id, url, normalized_url, source, company, title, description, status, evaluation_status)
                        VALUES (1, 'https://boards.test/job?jk=222&utm_campaign=dup', 'https://boards.test/job?jk=222', 'manual', 'Beta', 'Dup', '', 'saved', 'pending')
                        """
                    )
                )
    finally:
        await engine.dispose()


async def test_m1_gate_import_evaluate_cache_invalidation_and_cross_profile_isolation(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """M1 Gate: profile -> parsed CV -> import 3 jobs -> evaluate -> reload -> cache & invalidation."""
    # 1. Create two profiles (alice and bob)
    create_alice = await client.post(
        "/profiles",
        json={
            "name": "alice",
            "preferences": {
                "keywords": ["Python", "FastAPI"],
                "locations": ["Remote"],
                "remote_only": True,
                "min_salary": 4000,
                "salary_currency": "USD",
                "salary_period": "month",
                "max_applications_per_run": 5,
                "job_types": ["full-time"],
            },
        },
    )
    assert create_alice.status_code == 201
    create_bob = await client.post("/profiles", json={"name": "bob", "preferences": {}})
    assert create_bob.status_code == 201

    # Save parsed CV for alice via manual review endpoint
    cv_resp = await client.put(
        "/cv/alice/parsed",
        json={
            "skills": ["Python", "FastAPI", "SQLite"],
            "languages": ["English", "Spanish"],
            "experience_years": 5,
            "education": ["BSc Computer Science"],
            "summary": "Backend Python engineer.",
        },
    )
    assert cv_resp.status_code == 200

    # 2. Import three representative jobs for alice
    job_match = (
        await client.post(
            "/jobs",
            json={
                "profile_name": "alice",
                "url": "https://careers.example.com/jobs/101?utm_source=ref",
                "title": "Senior FastAPI Engineer",
                "company": "CloudNine",
                "description": "Build FastAPI services with Python and SQLite.",
                "remote": True,
                "job_type": "full-time",
                "salary_min": 5000,
                "salary_max": 6500,
                "salary_currency": "USD",
                "salary_period": "month",
            },
        )
    ).json()
    job_onsite_mismatch = (
        await client.post(
            "/jobs",
            json={
                "profile_name": "alice",
                "url": "https://careers.example.com/jobs/102",
                "title": "On-site Python Engineer",
                "company": "OfficeCorp",
                "description": "Must work 5 days in office.",
                "remote": False,
                "job_type": "full-time",
            },
        )
    ).json()
    job_unknown_salary = (
        await client.post(
            "/jobs",
            json={
                "profile_name": "alice",
                "url": "https://careers.example.com/jobs/103",
                "title": "Backend Developer",
                "company": "MysteryPay",
                "description": "Python APIs. Competitive salary.",
                "remote": True,
                "job_type": "full-time",
                "salary_text": "Competitive",
            },
        )
    ).json()

    assert job_match["status"] == "saved"
    assert job_match["evaluation_status"] == "pending"
    assert job_match["score"] is None
    assert job_match["url"] == "https://careers.example.com/jobs/101?utm_source=ref"
    assert job_match["normalized_url"] == "https://careers.example.com/jobs/101"

    fake_llm = FakeLLMProvider(
        {
            JobScore: JobScore(
                score=87,
                reasons=["Strong FastAPI and Python fit"],
                concerns=["Requires Kubernetes familiarity"],
                recommendation="apply",
            )
        }
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)

    # 3a. Evaluate strong match -> shortlisted via LLM
    eval_match = await client.post(f"/jobs/{job_match['id']}/evaluate", params={"profile": "alice"})
    assert eval_match.status_code == 200
    eval_match_body = eval_match.json()
    assert eval_match_body["cached"] is False
    assert eval_match_body["job"]["status"] == "shortlisted"
    assert eval_match_body["job"]["evaluation_status"] == "scored"
    assert eval_match_body["job"]["score"] == 87
    assert len(fake_llm.calls) == 1

    # 3b. Evaluate on-site job -> deterministic rejection BEFORE LLM (0 extra LLM calls!)
    eval_onsite = await client.post(
        f"/jobs/{job_onsite_mismatch['id']}/evaluate",
        params={"profile": "alice"},
    )
    assert eval_onsite.status_code == 200
    onsite_body = eval_onsite.json()
    assert onsite_body["job"]["status"] == "rejected"
    assert onsite_body["job"]["evaluation_status"] == "scored"
    assert onsite_body["job"]["score"] is None
    assert onsite_body["job"]["evaluation"]["deterministic_rejected"] is True
    assert len(fake_llm.calls) == 1  # LLM was NOT called

    # 3c. Evaluate unknown-salary job -> NOT rejected on salary; flagged for manual review
    eval_unknown = await client.post(
        f"/jobs/{job_unknown_salary['id']}/evaluate",
        params={"profile": "alice"},
    )
    assert eval_unknown.status_code == 200
    unknown_body = eval_unknown.json()
    assert unknown_body["job"]["status"] == "shortlisted"
    assert unknown_body["job"]["score"] == 87
    assert any(
        "salary comparison skipped" in note.lower()
        for note in unknown_body["job"]["evaluation"]["deterministic_notes"]
    )
    assert len(fake_llm.calls) == 2

    # 4. Reload persisted history and detail view
    reloaded_list = (await client.get("/jobs", params={"profile": "alice"})).json()
    assert len(reloaded_list) == 3
    detail = (
        await client.get(f"/jobs/{job_match['id']}", params={"profile": "alice"})
    ).json()
    assert detail["description"] == "Build FastAPI services with Python and SQLite."
    assert detail["evaluation"]["reasons"] == ["Strong FastAPI and Python fit"]

    # 5. Repeated unchanged evaluation hits fingerprinted cache (no new LLM call)
    eval_cached = await client.post(
        f"/jobs/{job_match['id']}/evaluate",
        params={"profile": "alice"},
    )
    assert eval_cached.status_code == 200
    assert eval_cached.json()["cached"] is True
    assert len(fake_llm.calls) == 2

    # 6. Manual parsed-CV edit invalidates evaluation cache
    await client.put(
        "/cv/alice/parsed",
        json={
            "skills": ["Python", "FastAPI", "SQLite", "Kubernetes"],
            "languages": ["English", "Spanish"],
            "experience_years": 6,
            "education": ["BSc Computer Science"],
            "summary": "Senior Backend Python + K8s engineer.",
        },
    )
    eval_after_cv = await client.post(
        f"/jobs/{job_match['id']}/evaluate",
        params={"profile": "alice"},
    )
    assert eval_after_cv.status_code == 200
    assert eval_after_cv.json()["cached"] is False
    assert len(fake_llm.calls) == 3

    # 7. Profile preference change also invalidates evaluation cache
    await client.patch(
        "/profiles/alice",
        json={
            "preferences": {
                "keywords": ["Python", "FastAPI", "Kubernetes"],
                "locations": ["Remote"],
                "remote_only": True,
                "min_salary": 4500,
                "salary_currency": "USD",
                "salary_period": "month",
                "max_applications_per_run": 5,
                "job_types": ["full-time"],
            }
        },
    )
    eval_after_prefs = await client.post(
        f"/jobs/{job_match['id']}/evaluate",
        params={"profile": "alice"},
    )
    assert eval_after_prefs.status_code == 200
    assert eval_after_prefs.json()["cached"] is False
    assert len(fake_llm.calls) == 4

    # 8. Cross-profile reads and mutations MUST fail with 404
    cross_read = await client.get(f"/jobs/{job_match['id']}", params={"profile": "bob"})
    assert cross_read.status_code == 404

    cross_eval = await client.post(
        f"/jobs/{job_match['id']}/evaluate",
        params={"profile": "bob"},
    )
    assert cross_eval.status_code == 404
    assert len(fake_llm.calls) == 4


async def test_salary_below_min_with_matching_currency_and_period_rejects_deterministically(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await client.post(
        "/profiles",
        json={
            "name": "sal-user",
            "preferences": {
                "min_salary": 6000,
                "salary_currency": "USD",
                "salary_period": "month",
                "remote_only": False,
                "keywords": [],
                "locations": [],
                "max_applications_per_run": 5,
                "job_types": [],
            },
        },
    )
    await client.put(
        "/cv/sal-user/parsed",
        json={
            "skills": ["Python"],
            "languages": ["English"],
            "experience_years": 4,
            "education": [],
            "summary": "Python dev",
        },
    )
    job = (
        await client.post(
            "/jobs",
            json={
                "profile_name": "sal-user",
                "url": "https://example.com/low-pay",
                "title": "Python Dev",
                "company": "LowPay Inc",
                "description": "Python backend role.",
                "salary_min": 3000,
                "salary_max": 4500,
                "salary_currency": "USD",
                "salary_period": "month",
            },
        )
    ).json()

    fake_llm = FakeLLMProvider({JobScore: JobScore(score=90, reasons=["Match"], concerns=[], recommendation="apply")})
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)

    resp = await client.post(f"/jobs/{job['id']}/evaluate", params={"profile": "sal-user"})
    assert resp.status_code == 200
    body = resp.json()["job"]
    assert body["status"] == "rejected"
    assert body["score"] is None
    assert body["evaluation"]["deterministic_rejected"] is True
    assert len(fake_llm.calls) == 0


async def test_missing_cv_returns_needs_profile_and_provider_error_returns_failed_without_fake_scores(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    await create_profile_row(db_session, "no-cv-user")
    imported = (
        await client.post(
            "/jobs",
            json={
                "profile_name": "no-cv-user",
                "url": "https://example.com/jobs/need-cv",
                "title": "Python Engineer",
                "company": "Acme",
                "description": "FastAPI and Python.",
            },
        )
    ).json()

    # Without parsed CV -> 422 and persisted needs_profile with score=None (no fake 50!)
    resp_no_cv = await client.post(
        f"/jobs/{imported['id']}/evaluate",
        params={"profile": "no-cv-user"},
    )
    assert resp_no_cv.status_code == 422

    after_no_cv = (
        await client.get(f"/jobs/{imported['id']}", params={"profile": "no-cv-user"})
    ).json()
    assert after_no_cv["evaluation_status"] == "needs_profile"
    assert after_no_cv["score"] is None
    assert after_no_cv["status"] == "saved"
    assert after_no_cv["last_error"] is not None

    # Upload parsed CV, then trigger LLM provider error -> 502 and failed with score=None (no fake 0!)
    await client.put(
        "/cv/no-cv-user/parsed",
        json={
            "skills": ["Python"],
            "languages": ["English"],
            "experience_years": 3,
            "education": [],
            "summary": "Backend engineer",
        },
    )
    failing_llm = FakeLLMProvider(error=RuntimeError("Upstream LLM timeout"))
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: failing_llm)

    resp_fail = await client.post(
        f"/jobs/{imported['id']}/evaluate",
        params={"profile": "no-cv-user"},
    )
    assert resp_fail.status_code == 502

    after_fail = (
        await client.get(f"/jobs/{imported['id']}", params={"profile": "no-cv-user"})
    ).json()
    assert after_fail["evaluation_status"] == "failed"
    assert after_fail["score"] is None
    assert after_fail["status"] == "saved"
    assert "Upstream LLM timeout" in (after_fail["last_error"] or "")

    # Out-of-bounds score (>100) from LLM must also fail cleanly instead of saving invalid score
    bad_score_llm = FakeLLMProvider(
        {
            JobScore: {
                "score": 150,
                "reasons": ["Too high"],
                "concerns": [],
                "recommendation": "apply",
            }
        }
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: bad_score_llm)
    resp_oob = await client.post(
        f"/jobs/{imported['id']}/evaluate",
        params={"profile": "no-cv-user"},
    )
    assert resp_oob.status_code == 502
    after_oob = (
        await client.get(f"/jobs/{imported['id']}", params={"profile": "no-cv-user"})
    ).json()
    assert after_oob["evaluation_status"] == "failed"
    assert after_oob["score"] is None


async def test_reevaluation_never_erases_applied_history(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    alice = await create_profile_row(db_session, "applied-keeper")
    db_session.add(
        CVCache(
            profile_id=alice.id,
            pdf_hash="h1",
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
    applied_at = datetime(2026, 10, 15, 9, 0, tzinfo=UTC)
    applied_job = await create_job_row(
        db_session,
        alice.id,
        title="Applied Role",
        company="GoodCo",
        url="https://example.com/jobs/already-applied",
        description="Python backend role.",
        score=88,
        status="applied",
        evaluation_status="scored",
        applied_at=applied_at,
        application_provenance="legacy_unverified",
    )

    low_llm = FakeLLMProvider(
        {
            JobScore: JobScore(
                score=25,
                reasons=[],
                concerns=["Low match now"],
                recommendation="skip",
            )
        }
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: low_llm)

    resp = await client.post(
        f"/jobs/{applied_job.id}/evaluate",
        params={"profile": "applied-keeper"},
        json={"force": True},
    )
    assert resp.status_code == 200
    body = resp.json()["job"]
    assert body["score"] == 25
    assert body["status"] == "applied"
    assert body["applied_at"] is not None
    assert body["application_provenance"] == "legacy_unverified"


async def test_runner_persists_discovered_job_with_company_and_description_before_scoring(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Even if CV is missing, runner persists discovered listing with company & description."""
    await create_profile_row(db_session, "discovery-user")

    listing = JobListing(
        url="https://fake-board.local/jobs/999",
        title="Discovered Python Role",
        company="PersistCo",
        location="Remote",
        description="Full description preserved before evaluation.",
        source="fakejob",
    )
    fake_board = FakeJobBoard([listing], apply_result=True)
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda: [fake_board])

    await agent_runner.start_agent("discovery-user")

    # Never submitted because CV is missing (needs_profile)
    assert fake_board.applied_urls == []

    jobs = (await client.get("/jobs", params={"profile": "discovery-user"})).json()
    assert len(jobs) == 1
    assert jobs[0]["company"] == "PersistCo"
    assert jobs[0]["description"] == "Full description preserved before evaluation."
    assert jobs[0]["evaluation_status"] == "needs_profile"
    assert jobs[0]["score"] is None
    assert jobs[0]["status"] == "saved"

    row = (await db_session.execute(select(Job).where(Job.id == jobs[0]["id"]))).scalar_one()
    assert row.company == "PersistCo"
    assert row.description == "Full description preserved before evaluation."
