"""Tests for target roles, search languages, AI role suggestions, and targeted Computrabajo search.

Covers all acceptance criteria in docs/target-roles-handoff.md without making
real LLM requests or real application submissions:
  1. Bilingual Spanish/English CV generates editable structured role suggestions
     with language variants; discarding suggestions leaves saved preferences
     untouched; manual role editing still works if CV is unparsed or LLM fails.
  2. Saving multiple roles (Ingeniero de IA / AI Engineer + Desarrollador
     Backend Python / Python Backend Developer) searches separate per-variant
     Computrabajo URLs; disabling English removes English queries on next run.
  3. Duplicate vacancies returned by multiple queries are deduplicated by
     canonical offer ID / URL and evaluated once; off-target titles like
     "Asesor de Call Center" are filtered out BEFORE calling the LLM, while
     case/accent/punctuation/gender variants are preserved.
  4. Legacy keyword-only profiles continue working; empty targeted search
     results never trigger a broad general /empleos fallback.
  5. Shared assisted and automatic runner modes both use the new search flow
     while keeping approval and eligibility policies intact.
"""

from __future__ import annotations

from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db import ApplicationAttempt, CVCache, Job, Profile
from app.models.profile import JobPreferences, TargetRole
from app.plugins.base_board import SubmissionResult
from app.plugins.computrabajo import ComputrabajoBoard
from app.plugins.computrabajo_parser import build_search_urls
from app.services import agent_runner, discovery_service, job_scorer, role_suggester
from app.services.discovery_planner import (
    matches_target_role_title,
    resolve_search_terms,
)
from app.services.job_scorer import JobScore
from app.services.llm_provider import LLMParseError
from app.services.role_suggester import SuggestedRolesLLMOutput
from app.services.run_policy import RunPolicyOverrides
from tests.conftest import FakeLLMProvider, create_profile_row

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "computrabajo"


def _fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


def _search_results_html(links: list[tuple[str, str]]) -> str:
    articles = []
    for href, label in links:
        articles.append(
            f'<article class="box_offer"><h2><a class="js-o-link" href="{href}">{label}</a></h2></article>'
        )
    return f"<!DOCTYPE html><html><body><section>{''.join(articles)}</section></body></html>"


def _detail_html(
    *,
    offer_id: str,
    title: str,
    company: str = "Acme Tech Colombia",
    description: str = "Rol técnico con Python, APIs y modelos de IA. Trabajo remoto en Colombia.",
) -> str:
    return f"""<!DOCTYPE html>
<html lang="es-CO">
<head>
  <title>{title} | Computrabajo</title>
  <script type="application/ld+json">
  {{
    "@context": "https://schema.org/",
    "@type": "JobPosting",
    "title": "{title}",
    "description": "{description}",
    "employmentType": "FULL_TIME",
    "jobLocationType": "TELECOMMUTE",
    "directApply": true,
    "identifier": {{"@type": "PropertyValue", "name": "Computrabajo", "value": "{offer_id}"}},
    "hiringOrganization": {{"@type": "Organization", "name": "{company}"}},
    "jobLocation": {{
      "@type": "Place",
      "address": {{"@type": "PostalAddress", "addressLocality": "Bogotá", "addressCountry": "Colombia"}}
    }}
  }}
  </script>
</head>
<body>
  <main>
    <h1 class="title_offer">{title}</h1>
    <p class="fs16 fc_base">{company}</p>
    <div id="description_offer">{description}</div>
  </main>
</body>
</html>"""


async def _seed_bilingual_cv(db: AsyncSession, profile: Profile) -> None:
    cache = CVCache(
        profile_id=profile.id,
        pdf_hash="bilingual-cv-hash-001",
        parsed_json={
            "parsed": True,
            "summary": "Backend and AI engineer with 4 years building Python APIs and LLM pipelines.",
            "skills": ["Python", "FastAPI", "PyTorch", "LangChain", "PostgreSQL", "Docker"],
            "languages": ["Spanish (Native)", "English (C1)"],
            "experience_years": 4,
            "education": ["BSc Computer Science"],
        },
        parsed_at=datetime.now(UTC),
    )
    db.add(cache)
    await db.commit()


# ---------------------------------------------------------------------------
# 1. Profile AI role suggestions, discard safety, and manual fallback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bilingual_cv_suggestions_do_not_mutate_saved_preferences_and_manual_fallback_works(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Bilingual CV produces editable ES/EN suggestions; discarding keeps DB intact; manual edits work even on LLM failure."""
    profile = await create_profile_row(
        db_session,
        "bilingual-dev",
        is_active=True,
        preferences={
            "keywords": ["Python"],
            "locations": ["Bogotá"],
            "remote_only": False,
            "max_applications_per_run": 5,
            "job_types": ["full-time"],
        },
    )
    await _seed_bilingual_cv(db_session, profile)

    fake_llm = FakeLLMProvider(
        {
            SuggestedRolesLLMOutput: SuggestedRolesLLMOutput(
                roles=[
                    TargetRole(
                        title="Ingeniero de IA",
                        variants={"es": "Ingeniero de IA", "en": "AI Engineer"},
                    ),
                    TargetRole(
                        title="Desarrollador Backend Python",
                        variants={
                            "es": "Desarrollador Backend Python",
                            "en": "Python Backend Developer",
                        },
                    ),
                ]
            )
        }
    )
    monkeypatch.setattr(role_suggester, "get_llm_provider", lambda: fake_llm)

    # Suggest roles using the parsed CV languages (es + en)
    resp = await client.post("/profiles/bilingual-dev/suggest-roles", json={})
    assert resp.status_code == 200
    body = resp.json()
    assert body["cv_languages"] == ["es", "en"]
    assert body["suggested_languages"] == ["es", "en"]
    assert len(body["suggested_roles"]) == 2
    assert body["suggested_roles"][0]["variants"] == {
        "es": "Ingeniero de IA",
        "en": "AI Engineer",
    }
    assert body["suggested_roles"][1]["variants"] == {
        "es": "Desarrollador Backend Python",
        "en": "Python Backend Developer",
    }
    # Prompt passes CV as untrusted data block
    assert len(fake_llm.calls) == 1
    assert "<cv_data>" in fake_llm.calls[0][0]
    assert "PyTorch" in fake_llm.calls[0][0]

    # Discarding suggestions (not calling PATCH) leaves persisted preferences untouched
    saved_after_suggest = (await client.get("/profiles/bilingual-dev")).json()
    assert saved_after_suggest["preferences"]["target_roles"] == []
    assert saved_after_suggest["preferences"]["search_languages"] is None
    assert saved_after_suggest["preferences"]["keywords"] == ["Python"]

    # If the LLM fails, suggestions fail cleanly AND manual role creation still works
    monkeypatch.setattr(
        role_suggester,
        "get_llm_provider",
        lambda: FakeLLMProvider(error=RuntimeError("Upstream LLM unavailable")),
    )
    fail_resp = await client.post("/profiles/bilingual-dev/suggest-roles", json={})
    assert fail_resp.status_code == 502

    monkeypatch.setattr(
        role_suggester,
        "get_llm_provider",
        lambda: FakeLLMProvider(error=LLMParseError("Invalid JSON", raw_response="oops")),
    )
    parse_fail_resp = await client.post("/profiles/bilingual-dev/suggest-roles", json={})
    assert parse_fail_resp.status_code == 422

    # Manual add/save still succeeds despite model failure
    patch_resp = await client.patch(
        "/profiles/bilingual-dev",
        json={
            "preferences": {
                "keywords": ["Python"],
                "search_languages": ["Spanish", "English"],
                "target_roles": [
                    {
                        "title": "Ingeniero de IA",
                        "variants": {"es": "Ingeniero de IA", "en": "AI Engineer"},
                    }
                ],
                "locations": ["Bogotá"],
                "remote_only": False,
                "max_applications_per_run": 5,
                "job_types": ["full-time"],
            }
        },
    )
    assert patch_resp.status_code == 200
    saved = patch_resp.json()["preferences"]
    assert saved["search_languages"] == ["es", "en"]
    assert saved["target_roles"] == [
        {
            "title": "Ingeniero de IA",
            "variants": {"es": "Ingeniero de IA", "en": "AI Engineer"},
        }
    ]
    assert saved["keywords"] == ["Python"]


@pytest.mark.asyncio
async def test_suggest_roles_without_parsed_cv_returns_409_and_keeps_manual_editing(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
) -> None:
    await create_profile_row(db_session, "no-cv-user")

    resp = await client.post("/profiles/no-cv-user/suggest-roles", json={})
    assert resp.status_code == 409
    assert "parsed CV" in resp.json()["detail"]

    # Manual role saving still works with no CV parsed
    patch_resp = await client.patch(
        "/profiles/no-cv-user",
        json={
            "preferences": {
                "keywords": [],
                "search_languages": ["es"],
                "target_roles": [
                    {"title": "Desarrollador Backend Python", "variants": {"es": "Desarrollador Backend Python"}}
                ],
                "locations": ["Remote"],
                "remote_only": True,
                "max_applications_per_run": 5,
                "job_types": [],
            }
        },
    )
    assert patch_resp.status_code == 200
    assert len(patch_resp.json()["preferences"]["target_roles"]) == 1


# ---------------------------------------------------------------------------
# 2. Query planning, multi-role search, language toggling, no general fallback
# ---------------------------------------------------------------------------


def test_query_planner_handles_multiple_roles_language_disable_and_dedupe() -> None:
    prefs = JobPreferences(
        keywords=["legacy-kw"],
        search_languages=["es", "en"],
        target_roles=[
            TargetRole(
                title="Ingeniero de IA",
                variants={"es": "Ingeniero de IA", "en": "AI Engineer"},
            ),
            TargetRole(
                title="Desarrollador Backend Python",
                variants={
                    "es": "Desarrollador Backend Python",
                    "en": "Python Backend Developer",
                },
            ),
        ],
        locations=["Bogotá"],
        remote_only=False,
    )

    terms, has_roles = resolve_search_terms(prefs)
    assert has_roles is True
    assert set(terms) == {
        "Ingeniero de IA",
        "AI Engineer",
        "Desarrollador Backend Python",
        "Python Backend Developer",
    }

    urls = build_search_urls("https://co.computrabajo.com", terms, ["Bogotá"], False)
    assert urls == [
        "https://co.computrabajo.com/trabajo-de-ingeniero-de-ia-en-bogota",
        "https://co.computrabajo.com/trabajo-de-desarrollador-backend-python-en-bogota",
        "https://co.computrabajo.com/trabajo-de-ai-engineer-en-bogota",
        "https://co.computrabajo.com/trabajo-de-python-backend-developer-en-bogota",
    ]

    # Disabling English removes English queries completely
    prefs_es_only = prefs.model_copy(update={"search_languages": ["es"]})
    terms_es, has_roles_es = resolve_search_terms(prefs_es_only)
    assert has_roles_es is True
    assert terms_es == ["Ingeniero de IA", "Desarrollador Backend Python"]
    urls_es = build_search_urls("https://co.computrabajo.com", terms_es, ["Bogotá"], False)
    assert urls_es == [
        "https://co.computrabajo.com/trabajo-de-ingeniero-de-ia-en-bogota",
        "https://co.computrabajo.com/trabajo-de-desarrollador-backend-python-en-bogota",
    ]

    # Removing the last enabled language (explicit []) produces ZERO queries — never reactivates all languages
    prefs_none_enabled = prefs.model_copy(update={"search_languages": []})
    terms_none, has_roles_none = resolve_search_terms(prefs_none_enabled)
    assert has_roles_none is True
    assert terms_none == []

    # Never configured languages (None) still uses all approved variants
    prefs_unconfigured = prefs.model_copy(update={"search_languages": None})
    terms_unconfigured, has_roles_unconfigured = resolve_search_terms(prefs_unconfigured)
    assert has_roles_unconfigured is True
    assert set(terms_unconfigured) == {
        "Ingeniero de IA",
        "AI Engineer",
        "Desarrollador Backend Python",
        "Python Backend Developer",
    }

    # Remote-only uses -teletrabajo and deduplicates repeated queries differing only by case/accents
    deduped_urls = build_search_urls(
        "https://co.computrabajo.com",
        ["Ingeniero de IA", "ingeniero de ia", "Ingenieró de IA!"],
        ["Bogotá", "Medellín"],
        True,
    )
    assert deduped_urls == ["https://co.computrabajo.com/trabajo-de-ingeniero-de-ia-teletrabajo"]

    # Empty usable keywords never produce a general /empleos URL
    assert build_search_urls("https://co.computrabajo.com", [], ["Bogotá"], False) == []
    assert build_search_urls("https://co.computrabajo.com", ["   ", "!!!"], ["Bogotá"], True) == []


def test_title_relevance_filter_normalizes_formatting_and_rejects_off_target() -> None:
    approved = [
        "Ingeniero de IA",
        "AI Engineer",
        "Desarrollador Backend Python",
        "Python Backend Developer",
        "Desarrollador Python",
    ]

    # Valid formatting, case, accents, punctuation, gender, abbreviation, and product-domain variations
    assert matches_target_role_title("INGENIERO DE IA - REMOTO", approved) is True
    assert matches_target_role_title("Ingeniera de Inteligencia Artificial", approved) is True
    assert matches_target_role_title("Especialista en IA Generativa", approved) is True
    assert matches_target_role_title("AI / ML Engineer (Senior)", approved) is True
    assert matches_target_role_title("Desarrollador/a Backend - Python", approved) is True
    assert matches_target_role_title("Python Backend Developer (Remote)", approved) is True
    assert matches_target_role_title("Desarrollador Python Senior", approved) is True
    assert matches_target_role_title("Backend Python Senior", approved) is True
    assert matches_target_role_title("Desarrollador Python para software de facturación", approved) is True
    assert matches_target_role_title("Ingeniero Backend Python - Plataforma de ventas y facturación", approved) is True
    assert matches_target_role_title("Ingeniero de IA para servicio al cliente", approved) is True
    assert matches_target_role_title("Ingeniero de IA para agente conversacional", approved) is True
    assert matches_target_role_title("Ingeniero de IA para asistente virtual", approved) is True

    # Clearly off-target titles (including topic-adjacent non-engineering & presales roles!)
    assert matches_target_role_title("Ingeniero de Preventa de IA", approved) is False
    assert matches_target_role_title("Pre-sales AI Engineer", approved) is False
    assert matches_target_role_title("Ingeniero de Ventas IA", approved) is False
    assert matches_target_role_title("Agente de Ventas IA", approved) is False
    assert matches_target_role_title("Asesor para cursos de Python", approved) is False
    assert matches_target_role_title("Asesor de ventas de soluciones IA", approved) is False
    assert matches_target_role_title("Especialista en ventas de soluciones IA", approved) is False
    assert matches_target_role_title("Auxiliar de facturación con Python", approved) is False
    assert matches_target_role_title("Instructor de Python", approved) is False
    assert matches_target_role_title("Reclutador IT - Ingeniero de IA", approved) is False
    assert matches_target_role_title("Soluciones IA", approved) is False
    assert matches_target_role_title("Asesor de Call Center", approved) is False
    assert matches_target_role_title("Auxiliar Contable y Financiera", approved) is False
    assert matches_target_role_title("Ejecutivo Comercial Inmobiliaria", approved) is False
    assert matches_target_role_title("Retail Sales Representative", approved) is False
    assert matches_target_role_title("Ingeniero Civil Residente", approved) is False

    # A profile explicitly targeting commercial roles still matches commercial titles
    assert matches_target_role_title("Asesor Comercial de Soluciones IA", ["Asesor Comercial"]) is True
    assert matches_target_role_title("Ingeniero de Preventa de IA", ["Ingeniero de Preventa de IA"]) is True

    # Symmetric rule: saving an engineering target with a product-domain noun ("agente", "facturación")
    # must NOT grant permission to match presales/commercial or clerical roles!
    agent_target = ["Ingeniero de IA para agente conversacional"]
    assert matches_target_role_title("Ingeniero de IA para agente conversacional", agent_target) is True
    assert matches_target_role_title("Ingeniero de Preventa de IA", agent_target) is False
    assert matches_target_role_title("Asesor de ventas de soluciones IA", agent_target) is False
    assert matches_target_role_title("Agente de Ventas IA", agent_target) is False

    billing_target = ["Desarrollador Python para software de facturación"]
    assert matches_target_role_title("Desarrollador Python para software de facturación", billing_target) is True
    assert matches_target_role_title("Auxiliar de facturación con Python", billing_target) is False


@pytest.mark.asyncio
async def test_computrabajo_empty_targeted_search_never_falls_back_to_general_search() -> None:
    empty_html = _fixture("results_empty.html")
    requested_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        return httpx.Response(200, text=empty_html)

    board = ComputrabajoBoard(
        country="com.co",
        transport=httpx.MockTransport(_handler),
        skip_delays=True,
    )
    res = await board.discover(
        keywords=["Ingeniero de IA", "AI Engineer"],
        locations=["Bogotá"],
        remote_only=False,
        max_results=10,
    )
    assert res.status == "empty"
    assert res.listings == []
    assert requested_urls == [
        "https://co.computrabajo.com/trabajo-de-ingeniero-de-ia-en-bogota",
        "https://co.computrabajo.com/trabajo-de-ai-engineer-en-bogota",
    ]
    assert not any("/empleos" in u for u in requested_urls)

    # Even with empty keywords, Computrabajo refuses to fire a general /empleos query
    requested_urls.clear()
    empty_kw_res = await board.discover(
        keywords=[],
        locations=["Bogotá"],
        remote_only=True,
        max_results=10,
    )
    assert empty_kw_res.status == "empty"
    assert requested_urls == []


@pytest.mark.asyncio
async def test_computrabajo_429_stops_all_further_requests_immediately() -> None:
    """After HTTP 429 on a later search query or detail page, Computrabajo makes ZERO further HTTP requests."""
    requested_urls: list[str] = []

    def _search_429_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if "ingeniero-de-ia" in url:
            return httpx.Response(
                200,
                text=_search_results_html(
                    [
                        ("/ofertas-de-trabajo/oferta-de-trabajo-de-ia-AAAA111122223333", "Ingeniero de IA"),
                        ("/ofertas-de-trabajo/oferta-de-trabajo-de-ia-BBBB444455556666", "AI Engineer"),
                    ]
                ),
            )
        if "ai-engineer" in url:
            return httpx.Response(429, headers={"Retry-After": "45"}, text="Too Many Requests")
        return httpx.Response(200, text=_fixture("results_ok.html"))

    board = ComputrabajoBoard(
        country="com.co",
        transport=httpx.MockTransport(_search_429_handler),
        skip_delays=True,
    )
    res = await board.discover(
        keywords=["Ingeniero de IA", "AI Engineer", "Desarrollador Backend Python"],
        locations=["Bogotá"],
        remote_only=False,
        max_results=10,
    )

    assert res.status == "rate_limited"
    assert res.retry_after_seconds == 45
    assert res.listings == []
    # Stopped immediately after query 2 returned 429: no query 3 AND no detail fetches!
    assert requested_urls == [
        "https://co.computrabajo.com/trabajo-de-ingeniero-de-ia-en-bogota",
        "https://co.computrabajo.com/trabajo-de-ai-engineer-en-bogota",
    ]
    assert not any("/ofertas-de-trabajo/" in u for u in requested_urls)

    # Also verify HTTP 429 during detail fetching stops remaining detail requests immediately
    detail_requests: list[str] = []

    def _detail_429_handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        detail_requests.append(url)
        if "/trabajo-de-python" in url:
            return httpx.Response(200, text=_fixture("results_ok.html"))
        return httpx.Response(429, headers={"Retry-After": "30"}, text="Too Many Requests")

    detail_board = ComputrabajoBoard(
        country="com.co",
        transport=httpx.MockTransport(_detail_429_handler),
        skip_delays=True,
    )
    detail_res = await detail_board.discover(
        keywords=["python"],
        locations=["Colombia"],
        remote_only=False,
        max_results=3,
    )
    assert detail_res.status == "rate_limited"
    assert detail_res.retry_after_seconds == 30
    # 1 search request + ONLY 1 detail request (did NOT fetch details #2 and #3 after 429!)
    assert len(detail_requests) == 2


@pytest.mark.asyncio
async def test_automatic_mode_does_not_apply_after_detail_429_following_successful_vacancy(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If detail #1 succeeds and detail #2 hits HTTP 429, discover() aborts as rate_limited
    with no partial listings and automatic mode performs ZERO evaluations or submissions.
    """
    profile = await create_profile_row(
        db_session,
        "auto-429-guard",
        is_active=True,
        preferences={
            "keywords": [],
            "search_languages": ["es"],
            "target_roles": [
                {"title": "Ingeniero de IA", "variants": {"es": "Ingeniero de IA"}}
            ],
            "locations": ["Bogotá"],
            "remote_only": False,
            "max_applications_per_run": 3,
            "job_types": ["full-time"],
        },
    )
    await _seed_bilingual_cv(db_session, profile)

    ok_id = "AAAA111122223333"
    throttled_id = "BBBB444455556666"
    never_fetched_id = "CCCC777788889999"
    requested_urls: list[str] = []
    submitted_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if "/trabajo-de-ingeniero-de-ia-en-bogota" in url:
            return httpx.Response(
                200,
                text=_search_results_html(
                    [
                        (f"/ofertas-de-trabajo/oferta-de-trabajo-de-ia-{ok_id}", "Ingeniero de IA 1"),
                        (f"/ofertas-de-trabajo/oferta-de-trabajo-de-ia-{throttled_id}", "Ingeniero de IA 2"),
                        (f"/ofertas-de-trabajo/oferta-de-trabajo-de-ia-{never_fetched_id}", "Ingeniero de IA 3"),
                    ]
                ),
            )
        if ok_id in url:
            return httpx.Response(200, text=_detail_html(offer_id=ok_id, title="Ingeniero de IA"))
        if throttled_id in url:
            return httpx.Response(429, headers={"Retry-After": "60"}, text="Too Many Requests")
        return httpx.Response(200, text=_detail_html(offer_id=never_fetched_id, title="Ingeniero de IA 3"))

    async def _track_submit(job, *_args, **_kwargs) -> SubmissionResult:
        submitted_urls.append(job.url)
        return SubmissionResult(outcome="confirmed", dispatched=True, message="should never run")

    def _build_board(*_args, **_kwargs) -> list[ComputrabajoBoard]:
        b = ComputrabajoBoard(
            profile_name="auto-429-guard",
            country="com.co",
            transport=httpx.MockTransport(_handler),
            skip_delays=True,
        )
        b.submit_application = _track_submit  # type: ignore[method-assign]
        return [b]

    fake_llm = FakeLLMProvider(
        {JobScore: JobScore(score=95, reasons=["Perfect match"], concerns=[], recommendation="apply")}
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)
    monkeypatch.setattr(agent_runner, "_build_plugins", _build_board)

    # First verify discover() directly returns rate_limited with empty listings
    direct_res = await _build_board()[0].discover(
        keywords=["Ingeniero de IA"],
        locations=["Bogotá"],
        remote_only=False,
        max_results=5,
    )
    assert direct_res.status == "rate_limited"
    assert direct_res.retry_after_seconds == 60
    assert direct_res.listings == []
    assert not any(never_fetched_id in u for u in requested_urls)

    # Now verify automatic mode does NOT evaluate or submit vac1 after the 429
    requested_urls.clear()
    await agent_runner.start_agent(
        "auto-429-guard",
        mode="automatic",
        overrides=RunPolicyOverrides(sources=["computrabajo"], max_applications=3),
    )
    assert submitted_urls == []
    assert fake_llm.calls == []
    assert not any(never_fetched_id in u for u in requested_urls)


# ---------------------------------------------------------------------------
# 3. End-to-end assisted & automatic runs: multi-role, language disable,
#    deduplication, pre-LLM filtering, and legacy keyword compatibility
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_shared_runner_searches_both_roles_deduplicates_filters_off_target_and_respects_language_toggle(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both saved roles are searched separately; duplicate vacancy evaluated once;
    'Asesor de Call Center' never reaches the LLM; disabling English drops English queries.
    """
    profile = await create_profile_row(
        db_session,
        "target-roles-runner",
        is_active=True,
        preferences={
            "keywords": [],
            "search_languages": ["es", "en"],
            "target_roles": [
                {
                    "title": "Ingeniero de IA",
                    "variants": {"es": "Ingeniero de IA", "en": "AI Engineer"},
                },
                {
                    "title": "Desarrollador Backend Python",
                    "variants": {
                        "es": "Desarrollador Backend Python",
                        "en": "Python Backend Developer",
                    },
                },
            ],
            "locations": ["Bogotá"],
            "remote_only": False,
            "max_applications_per_run": 5,
            "job_types": ["full-time"],
        },
    )
    await _seed_bilingual_cv(db_session, profile)

    shared_ai_id = "ABCDEF1234567890"
    py_id = "1122334455667788"
    call_center_id = "9988776655443322"

    detail_pages = {
        shared_ai_id: _detail_html(
            offer_id=shared_ai_id,
            title="INGENIERO DE IA (Remoto)",
            company="NeuralCo",
        ),
        py_id: _detail_html(
            offer_id=py_id,
            title="Desarrollador/a Backend - Python",
            company="PyStack",
        ),
        call_center_id: _detail_html(
            offer_id=call_center_id,
            title="Asesor de Call Center Bilingüe",
            company="BPO Corp",
            description="Atención telefónica a clientes y ventas outbound.",
        ),
    }

    requested_search_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "/trabajo-de-" in url:
            requested_search_urls.append(url)
            if "ingeniero-de-ia" in url:
                return httpx.Response(
                    200,
                    text=_search_results_html(
                        [
                            (
                                f"/ofertas-de-trabajo/oferta-de-trabajo-de-ingeniero-de-ia-en-bogota-{shared_ai_id}#lc=ListMotor-1",
                                "Ingeniero de IA",
                            ),
                            (
                                f"/ofertas-de-trabajo/oferta-de-trabajo-de-asesor-de-call-center-{call_center_id}#lc=ListMotor-2",
                                "Asesor de Call Center",
                            ),
                        ]
                    ),
                )
            if "ai-engineer" in url:
                # Returns the EXACT SAME offer ID with a different slug/tracking param
                return httpx.Response(
                    200,
                    text=_search_results_html(
                        [
                            (
                                f"/ofertas-de-trabajo/oferta-de-trabajo-de-ai-engineer-bogota-{shared_ai_id}?utm_source=ct#lc=ListMotor-9",
                                "AI Engineer",
                            )
                        ]
                    ),
                )
            if "desarrollador-backend-python" in url or "python-backend-developer" in url:
                return httpx.Response(
                    200,
                    text=_search_results_html(
                        [
                            (
                                f"/ofertas-de-trabajo/oferta-de-trabajo-de-desarrollador-backend-python-{py_id}",
                                "Desarrollador Backend Python",
                            )
                        ]
                    ),
                )
        for oid, html_body in detail_pages.items():
            if oid in url:
                return httpx.Response(200, text=html_body)
        return httpx.Response(404)

    fake_llm = FakeLLMProvider(
        {
            JobScore: JobScore(
                score=88,
                reasons=["Strong role and stack match"],
                concerns=[],
                recommendation="apply",
            )
        }
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)
    monkeypatch.setattr(
        agent_runner,
        "_build_plugins",
        lambda *_args, **_kwargs: [
            ComputrabajoBoard(
                profile_name="target-roles-runner",
                country="com.co",
                transport=httpx.MockTransport(_handler),
                skip_delays=True,
            )
        ],
    )

    # Run 1 (assisted mode): ES + EN enabled -> all 4 targeted URLs queried separately
    await agent_runner.start_agent(
        "target-roles-runner",
        mode="assisted",
        overrides=RunPolicyOverrides(sources=["computrabajo"], max_discovery_per_source=10),
    )

    assert requested_search_urls == [
        "https://co.computrabajo.com/trabajo-de-ingeniero-de-ia-en-bogota",
        "https://co.computrabajo.com/trabajo-de-desarrollador-backend-python-en-bogota",
        "https://co.computrabajo.com/trabajo-de-ai-engineer-en-bogota",
        "https://co.computrabajo.com/trabajo-de-python-backend-developer-en-bogota",
    ]

    # Duplicate shared_ai_id was evaluated ONLY ONCE; Asesor de Call Center NEVER reached the LLM
    evaluated_prompts = [prompt for prompt, _ in fake_llm.calls]
    assert len(evaluated_prompts) == 2
    assert any("INGENIERO DE IA (Remoto)" in p for p in evaluated_prompts)
    assert any("Desarrollador/a Backend - Python" in p for p in evaluated_prompts)
    assert not any("Call Center" in p for p in evaluated_prompts)

    # Persisted jobs contain only the 2 unique on-target vacancies, with assisted awaiting_approval attempts
    jobs = (
        await db_session.execute(select(Job).where(Job.profile_id == profile.id))
    ).scalars().all()
    assert len(jobs) == 2
    assert {j.title for j in jobs} == {
        "INGENIERO DE IA (Remoto)",
        "Desarrollador/a Backend - Python",
    }
    attempts = (
        await db_session.execute(
            select(ApplicationAttempt).where(ApplicationAttempt.profile_id == profile.id)
        )
    ).scalars().all()
    assert len(attempts) == 2
    assert all(a.mode == "assisted" and a.state == "awaiting_approval" for a in attempts)

    # Now disable English on the profile and run again in automatic mode with a
    # no-submit stub (zero real applications sent): English search URLs must
    # NOT be queried, and off-target titles remain filtered before LLM scoring.
    updated_prefs = dict(profile.preferences)
    updated_prefs["search_languages"] = ["es"]
    profile.preferences = updated_prefs
    await db_session.commit()

    async def _no_real_submit(*_args, **_kwargs) -> SubmissionResult:
        return SubmissionResult(
            outcome="manual",
            dispatched=False,
            message="Stubbed manual outcome — no external submission in tests",
        )

    def _build_auto_board(*_args, **_kwargs) -> list[ComputrabajoBoard]:
        b = ComputrabajoBoard(
            profile_name="target-roles-runner",
            country="com.co",
            transport=httpx.MockTransport(_handler),
            skip_delays=True,
        )
        b.submit_application = _no_real_submit  # type: ignore[method-assign]
        return [b]

    monkeypatch.setattr(agent_runner, "_build_plugins", _build_auto_board)

    requested_search_urls.clear()
    await agent_runner.start_agent(
        "target-roles-runner",
        mode="automatic",
        overrides=RunPolicyOverrides(
            sources=["computrabajo"],
            max_discovery_per_source=10,
            max_applications=2,
        ),
    )

    assert requested_search_urls == [
        "https://co.computrabajo.com/trabajo-de-ingeniero-de-ia-en-bogota",
        "https://co.computrabajo.com/trabajo-de-desarrollador-backend-python-en-bogota",
    ]
    assert not any("ai-engineer" in u or "python-backend-developer" in u for u in requested_search_urls)
    assert not any("Call Center" in prompt for prompt, _ in fake_llm.calls)

    # Removing the last active language (explicit []) must execute ZERO queries (never reactivate ES/EN)
    disabled_all_prefs = dict(profile.preferences)
    disabled_all_prefs["search_languages"] = []
    profile.preferences = disabled_all_prefs
    await db_session.commit()

    requested_search_urls.clear()
    await agent_runner.start_agent(
        "target-roles-runner",
        mode="assisted",
        overrides=RunPolicyOverrides(sources=["computrabajo"], max_discovery_per_source=10),
    )
    assert requested_search_urls == []


@pytest.mark.asyncio
async def test_legacy_keyword_profile_continues_working_through_discovery_and_runner(
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Existing profiles with only keywords (no target_roles/search_languages) remain fully functional."""
    profile = await create_profile_row(
        db_session,
        "legacy-profile",
        is_active=True,
        preferences={
            "keywords": ["Python", "FastAPI"],
            "locations": ["Medellín"],
            "remote_only": False,
            "max_applications_per_run": 5,
            "job_types": ["full-time"],
        },
    )
    await _seed_bilingual_cv(db_session, profile)

    oid = "CAFEBABE12345678"
    requested_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if "/trabajo-de-python-en-medellin" in url:
            return httpx.Response(
                200,
                text=_search_results_html(
                    [(f"/ofertas-de-trabajo/oferta-de-trabajo-de-python-en-medellin-{oid}", "Python Dev")]
                ),
            )
        if "/trabajo-de-fastapi-en-medellin" in url:
            return httpx.Response(200, text=_fixture("results_empty.html"))
        if oid in url:
            return httpx.Response(
                200,
                text=_detail_html(offer_id=oid, title="Backend Engineer", company="LegacyCo"),
            )
        return httpx.Response(404)

    fake_llm = FakeLLMProvider(
        {
            JobScore: JobScore(
                score=84,
                reasons=["Matches legacy Python profile"],
                concerns=[],
                recommendation="apply",
            )
        }
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)

    board = ComputrabajoBoard(
        profile_name="legacy-profile",
        country="com.co",
        transport=httpx.MockTransport(_handler),
        skip_delays=True,
    )
    summary = await discovery_service.run_discovery(
        profile=profile,
        db=db_session,
        sources=[board],
        max_results_per_source=10,
        evaluate=True,
    )

    assert summary["saved_count"] == 1
    assert summary["evaluated_count"] == 1
    assert summary["jobs"][0].title == "Backend Engineer"
    assert "https://co.computrabajo.com/trabajo-de-python-en-medellin" in requested_urls
    assert "https://co.computrabajo.com/trabajo-de-fastapi-en-medellin" in requested_urls
    assert not any("/empleos" in u for u in requested_urls)
