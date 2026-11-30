"""M4 release verification suite: fresh startup, restart, legacy migration,
lightweight core packaging, setting precedence, localhost bindings, and
offline fixture demo across both assisted and automatic modes.
"""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app import database
from app import main as app_main
from app.models.db import AgentRun, ApplicationAttempt, CVCache, Profile
from app.plugins.computrabajo import ComputrabajoBoard
from app.services import agent_runner, config_store, job_scorer
from app.services.job_scorer import JobScore
from app.services.run_policy import RunPolicyOverrides, resolve_effective_policy
from tests.conftest import FakeLLMProvider
from tests.test_m3_certified_board_and_sessions import (
    _FakePage,
    _fixture,
    _make_page_factory,
)

REPO_ROOT = Path(__file__).resolve().parents[2]


async def test_m4_fresh_startup_restart_and_legacy_migration_through_init_db(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate: verify fresh startup in a new nested DB dir, restart persistence + reconciliation,
    and legacy pre-M1 migration via ``database.init_db()``.
    """
    # 1. Fresh startup in an uncreated nested directory
    fresh_db = tmp_path / "fresh_checkout" / "nested" / "jobty.db"
    fresh_engine = create_async_engine(
        f"sqlite+aiosqlite:///{fresh_db.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    fresh_sessions = async_sessionmaker(
        bind=fresh_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
        autocommit=False,
    )
    monkeypatch.setattr(database, "engine", fresh_engine)
    monkeypatch.setattr(database, "AsyncSessionLocal", fresh_sessions)
    monkeypatch.setattr(agent_runner, "AsyncSessionLocal", fresh_sessions)

    async def _override_db():
        async with fresh_sessions() as s:
            yield s

    app_main.app.dependency_overrides[database.get_db] = _override_db
    try:
        await database.init_db()
        assert fresh_db.is_file()

        transport = httpx.ASGITransport(app=app_main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            health = await ac.get("/health")
            assert health.status_code == 200
            assert health.json()["status"] == "ok"

            prof = await ac.post("/profiles", json={"name": "checkout-user", "preferences": {}})
            assert prof.status_code == 201
            job = await ac.post(
                "/jobs",
                json={
                    "profile_name": "checkout-user",
                    "url": "https://co.computrabajo.com/ofertas-de-trabajo/oferta-python-OFFER001",
                    "title": "Backend Engineer",
                    "company": "Acme Tech Colombia",
                    "description": "Python FastAPI backend.",
                    "source": "computrabajo",
                },
            )
            assert job.status_code == 201
            job_id = job.json()["id"]

            # Seed an unfinished running AgentRun + submitting ApplicationAttempt to simulate crash
            async with fresh_sessions() as db:
                prof_row = (
                    await db.execute(select(Profile).where(Profile.name == "checkout-user"))
                ).scalar_one()
                run_row = AgentRun(
                    profile_id=prof_row.id,
                    profile_name=prof_row.name,
                    mode="automatic",
                    status="running",
                    policy_json={"mode": "automatic"},
                    candidate_snapshot_json={},
                )
                db.add(run_row)
                await db.commit()
                await db.refresh(run_row)
                db.add(
                    ApplicationAttempt(
                        job_id=job_id,
                        profile_id=prof_row.id,
                        run_id=run_row.id,
                        mode="automatic",
                        state="submitting",
                        submitted_at=datetime.now(UTC),
                    )
                )
                await db.commit()

            # 2. Restart against the exact same DB -> history preserved & crash reconciled
            await database.init_db()

            jobs_after = await ac.get("/jobs", params={"profile": "checkout-user"})
            assert jobs_after.status_code == 200
            assert len(jobs_after.json()) == 1
            runs_after = (await ac.get("/agent/runs", params={"profile": "checkout-user"})).json()
            assert runs_after[0]["status"] == "interrupted"
            attempts_after = (
                await ac.get(f"/jobs/{job_id}/attempts", params={"profile": "checkout-user"})
            ).json()
            assert attempts_after[0]["state"] == "unknown"
    finally:
        app_main.app.dependency_overrides.clear()
        await fresh_engine.dispose()

    # 3. Legacy pre-M1 SQLite DB opened via full init_db() -> backup + migration + readable history
    legacy_db = tmp_path / "legacy_upgrade" / "jobty.db"
    legacy_db.parent.mkdir(parents=True, exist_ok=True)
    with closing(sqlite3.connect(legacy_db)) as conn:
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
            INSERT INTO profiles (id, name, preferences, is_active) VALUES (1, 'legacy-rafa', '{}', 1);
            INSERT INTO jobs (id, profile_id, url, company, title, score, status, applied_at)
            VALUES (1, 1, 'https://co.computrabajo.com/ofertas-de-trabajo/oferta-python-OLD001', 'LegacyCo', 'Python Dev', 85, 'applied', '2026-09-01T10:00:00+00:00');
            """
        )
        conn.commit()

    legacy_engine = create_async_engine(
        f"sqlite+aiosqlite:///{legacy_db.as_posix()}",
        connect_args={"check_same_thread": False, "timeout": 30},
    )
    legacy_sessions = async_sessionmaker(
        bind=legacy_engine,
        class_=AsyncSession,
        expire_on_commit=False,
        autoflush=False,
        autocommit=False,
    )
    monkeypatch.setattr(database, "engine", legacy_engine)
    monkeypatch.setattr(database, "AsyncSessionLocal", legacy_sessions)

    async def _override_legacy_db():
        async with legacy_sessions() as s:
            yield s

    app_main.app.dependency_overrides[database.get_db] = _override_legacy_db
    try:
        await database.init_db()
        backups = list(legacy_db.parent.glob("jobty.db.pre_001_*.bak"))
        assert len(backups) == 1

        transport = httpx.ASGITransport(app=app_main.app)
        async with httpx.AsyncClient(transport=transport, base_url="http://testserver") as ac:
            migrated_jobs = (await ac.get("/jobs", params={"profile": "legacy-rafa"})).json()
            assert len(migrated_jobs) == 1
            assert migrated_jobs[0]["status"] == "applied"
            assert migrated_jobs[0]["application_provenance"] == "legacy_unverified"
    finally:
        app_main.app.dependency_overrides.clear()
        await legacy_engine.dispose()


async def test_m4_offline_fixture_demo_both_modes_with_zero_network_or_chromium(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    isolated_env: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate: offline fixture demo passes BOTH assisted and automatic modes against Computrabajo fixtures."""
    for pname in ("demo-assisted", "demo-auto"):
        resp = await client.post(
            "/profiles",
            json={
                "name": pname,
                "preferences": {
                    "keywords": ["python"],
                    "locations": ["Colombia"],
                    "remote_only": False,
                    "min_salary": None,
                    "max_applications_per_run": 1,
                    "job_types": [],
                },
            },
        )
        assert resp.status_code == 201
        cv_file = isolated_env["profiles_dir"] / pname / "cv.pdf"
        cv_file.parent.mkdir(parents=True, exist_ok=True)
        cv_file.write_bytes(b"%PDF-1.4 OFFLINE-DEMO-CV")
        prof_row = (await db_session.execute(select(Profile).where(Profile.name == pname))).scalar_one()
        db_session.add(
            CVCache(
                profile_id=prof_row.id,
                pdf_hash=f"demo-hash-{pname}",
                parsed_json={
                    "parsed": True,
                    "skills": ["Python", "FastAPI"],
                    "languages": ["Spanish", "English"],
                    "experience_years": 5,
                    "education": ["BSc CS"],
                    "summary": "Offline demo candidate",
                },
                parsed_at=datetime.now(UTC),
            )
        )
    await db_session.commit()

    results_html = _fixture("results_ok.html")
    detail_html = _fixture("detail_ok.html")
    offer1_url = "https://co.computrabajo.com/ofertas-de-trabajo/oferta-de-trabajo-de-desarrollador-python-backend-en-bogota-OFFER001"
    offer1_form_url = "https://co.computrabajo.com/ofertas-de-trabajo/aplicar/OFFER001"
    offer1_confirm_url = "https://co.computrabajo.com/ofertas-de-trabajo/postulacion-confirmada/OFFER001"

    def _offline_http(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/trabajo-de-python"):
            return httpx.Response(200, text=results_html)
        return httpx.Response(200, text=detail_html)

    fake_llm = FakeLLMProvider(
        {JobScore: JobScore(score=90, reasons=["Offline fixture fit"], concerns=[], recommendation="apply")}
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)

    # 1. Assisted demo: zero sends during run -> explicit approve -> verified confirmed submission
    assisted_page = _FakePage(
        routes={offer1_url: (offer1_url, detail_html)},
        on_apply_click=(offer1_form_url, _fixture("form_supported.html")),
        on_submit_click=(offer1_confirm_url, _fixture("confirmation_ok.html")),
    )
    assisted_board = ComputrabajoBoard(
        profile_name="demo-assisted",
        country="com.co",
        transport=httpx.MockTransport(_offline_http),
        page_factory=_make_page_factory(assisted_page),
        skip_delays=True,
    )
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda *_a, **_kw: [assisted_board])

    await agent_runner.start_agent(
        "demo-assisted",
        mode="assisted",
        overrides=RunPolicyOverrides(max_discovery_per_source=1),
    )
    assert assisted_page.clicks == []  # ZERO sends before explicit approval

    assisted_jobs = (await client.get("/jobs", params={"profile": "demo-assisted"})).json()
    assert len(assisted_jobs) == 1
    assisted_job_id = assisted_jobs[0]["id"]

    approved = (
        await client.post(
            f"/jobs/{assisted_job_id}/approve",
            params={"profile": "demo-assisted"},
            json={"answers": {"phone": "+573001112233"}},
        )
    ).json()
    monkeypatch.setattr("app.routers.jobs.resolve_board_for_source", lambda *_a, **_kw: assisted_board)
    applied = (
        await client.post(
            f"/jobs/{assisted_job_id}/apply",
            params={"profile": "demo-assisted"},
            json={"attempt_id": approved["id"]},
        )
    ).json()
    assert applied["outcome"] == "confirmed"
    assert applied["job"]["status"] == "applied"
    assert applied["job"]["application_provenance"] == "assisted_confirmed"

    # 2. Automatic demo: submits eligible supported fixture up to cap without per-item approval
    auto_page = _FakePage(
        routes={offer1_url: (offer1_url, detail_html)},
        on_apply_click=(offer1_form_url, _fixture("form_supported.html")),
        on_submit_click=(offer1_confirm_url, _fixture("confirmation_ok.html")),
    )
    auto_board = ComputrabajoBoard(
        profile_name="demo-auto",
        country="com.co",
        transport=httpx.MockTransport(_offline_http),
        page_factory=_make_page_factory(auto_page),
        skip_delays=True,
    )
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda *_a, **_kw: [auto_board])

    await agent_runner.start_agent(
        "demo-auto",
        mode="automatic",
        overrides=RunPolicyOverrides(max_applications=1, max_discovery_per_source=2),
    )
    auto_jobs = (await client.get("/jobs", params={"profile": "demo-auto"})).json()
    applied_auto = [j for j in auto_jobs if j["status"] == "applied"]
    assert len(applied_auto) == 1
    assert applied_auto[0]["application_provenance"] == "automatic_confirmed"


def test_m4_setting_precedence_env_config_profile_override(
    isolated_env: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Verify exact precedence: env default < saved Settings < profile preference < run override."""
    monkeypatch.setenv("MAX_APPLICATIONS_PER_RUN", "7")
    # Read-only load must NOT snapshot env into config.json
    assert config_store.get("max_applications_per_run") == 7
    assert not isolated_env["config_path"].exists()

    profile_no_pref = Profile(name="p1", preferences={}, is_active=True)
    assert resolve_effective_policy(profile_no_pref).max_applications == 7

    # Saved Settings override env default
    config_store.save_config({"max_applications_per_run": 12})
    assert resolve_effective_policy(profile_no_pref).max_applications == 12

    # Profile preference overrides saved installation default
    profile_with_pref = Profile(name="p2", preferences={"max_applications_per_run": 3}, is_active=True)
    assert resolve_effective_policy(profile_with_pref).max_applications == 3

    # Explicit run override wins over everything
    assert (
        resolve_effective_policy(
            profile_with_pref,
            overrides=RunPolicyOverrides(max_applications=1),
        ).max_applications
        == 1
    )


def test_m4_packaging_pins_lightweight_core_and_readme_support_matrix() -> None:
    """Verify pinned core/test dependencies, no unused legacy packages, and truthful README matrix."""
    core_lines = [
        line.strip()
        for line in (REPO_ROOT / "back" / "requirements-core.txt").read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert core_lines, "requirements-core.txt must not be empty"
    for line in core_lines:
        assert "==" in line, f"Core dependency must be pinned with ==: {line}"

    core_text = "\n".join(core_lines).lower()
    for forbidden in ("playwright", "browser-use", "python-jose", "passlib", "psycopg2"):
        assert forbidden not in core_text

    full_req_text = (REPO_ROOT / "back" / "requirements.txt").read_text(encoding="utf-8").lower()
    assert "-r requirements-core.txt" in full_req_text
    for removed in ("browser-use", "python-jose", "passlib", "psycopg2"):
        assert removed not in full_req_text

    # Dockerfile copies requirements-core.txt alongside requirements.txt
    dockerfile = (REPO_ROOT / "back" / "Dockerfile").read_text(encoding="utf-8")
    assert "requirements-core.txt" in dockerfile

    # Compose binds all local ports to 127.0.0.1
    compose = (REPO_ROOT / "docker-compose.yml").read_text(encoding="utf-8")
    published_ports = re.findall(r'^\s*-\s*"([^"]+)"', compose, re.M)
    assert published_ports
    for mapping in published_ports:
        assert mapping.startswith("127.0.0.1:"), f"Unauthenticated port must bind localhost: {mapping}"

    # README names Computrabajo quick-apply scope and Next.js 16.2.4 honestly
    readme = (REPO_ROOT / "README.md").read_text(encoding="utf-8")
    assert "Next.js 16.2.4" in readme
    assert "Computrabajo" in readme
    assert "requirements-core.txt" in readme
    assert "127.0.0.1:6080/vnc.html" in readme
