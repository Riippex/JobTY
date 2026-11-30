"""M3 tests: Computrabajo sanitized fixtures, form classification, verified confirmation,
profile-isolated sessions, and observable headed-login handoff.
"""

from __future__ import annotations

import asyncio
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from app.models.db import CVCache, Profile
from app.plugins.base_board import JobListing
from app.plugins.computrabajo import ComputrabajoBoard
from app.plugins.computrabajo_parser import (
    build_search_url,
    parse_detail_html,
    resolve_computrabajo_base_url,
    verify_submission_confirmation,
)
from app.services import agent_runner, job_scorer, login_manager
from app.services.job_scorer import JobScore
from app.services.run_policy import RunPolicyOverrides
from app.services.session_manager import SessionManager
from tests.conftest import FakeLLMProvider, create_profile_row

FIXTURES_DIR = Path(__file__).resolve().parent / "fixtures" / "computrabajo"


def _fixture(name: str) -> str:
    return (FIXTURES_DIR / name).read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# In-memory fake Playwright Page driven by sanitized HTML fixtures
# ---------------------------------------------------------------------------


class _FakeLocator:
    def __init__(self, page: _FakePage, selector: str, *, scope_html: str | None = None, scope_prefix: str = "") -> None:
        self._page = page
        self._selector = selector
        self._scope_html = scope_html
        self._scope_prefix = scope_prefix

    @property
    def first(self) -> _FakeLocator:
        return self

    def _effective_html(self) -> str:
        return self._scope_html if self._scope_html is not None else self._page._html

    def _full_selector(self) -> str:
        return f"{self._scope_prefix} >> {self._selector}" if self._scope_prefix else self._selector

    def locator(self, child_selector: str) -> _FakeLocator:
        """Scope child locator strictly inside this matched ``<form>`` snippet."""
        html = self._effective_html()
        sel = self._selector.strip().lower()
        scoped_html = ""
        if sel.startswith("form#"):
            fid = sel.removeprefix("form#")
            m = re.search(rf'<form[^>]*id=["\']{re.escape(fid)}["\'][^>]*>.*?</form>', html, re.I | re.S)
            if m:
                scoped_html = m.group(0)
        elif sel.startswith("form[action="):
            m_act = re.search(r"action=['\"]([^'\"]+)['\"]", sel)
            if m_act:
                act = m_act.group(1)
                m = re.search(rf'<form[^>]*action=["\']{re.escape(act)}["\'][^>]*>.*?</form>', html, re.I | re.S)
                if m:
                    scoped_html = m.group(0)
        elif sel == "form":
            m = re.search(r"<form[^>]*>.*?</form>", html, re.I | re.S)
            if m:
                scoped_html = m.group(0)
        else:
            scoped_html = html
        return _FakeLocator(
            self._page,
            child_selector,
            scope_html=scoped_html,
            scope_prefix=self._full_selector(),
        )

    async def count(self) -> int:
        html = self._effective_html().lower()
        sel = self._selector.lower()
        if sel.startswith("form#"):
            fid = sel.removeprefix("form#")
            return 1 if (f'id="{fid}"' in html or f"id='{fid}'" in html) else 0
        if sel.startswith("form[action="):
            m_act = re.search(r"action=['\"]([^'\"]+)['\"]", sel)
            return 1 if (m_act and m_act.group(1) in html) else 0
        if sel == "form":
            return 1 if "<form" in html else 0
        if "btn_apply" in sel or "btn-apply" in sel:
            return 1 if ("btn_apply" in html or "btn-apply" in html) else 0
        if "input[type='file']" in sel:
            return 1 if 'type="file"' in html else 0
        if "button[type='submit']" in sel:
            return 1 if ('type="submit"' in html or "<button" in html) else 0
        for m in re.finditer(r"name=['\"]([^'\"]+)['\"]", sel):
            target = m.group(1)
            if f'name="{target}"' in html or f"name='{target}'" in html:
                return 1
        for m in re.finditer(r"#([a-z0-9_-]+)", sel):
            target = m.group(1)
            if f'id="{target}"' in html or f"id='{target}'" in html:
                return 1
        if "input[type='tel']" in sel:
            return 1 if 'type="tel"' in html else 0
        return 0

    async def click(self) -> None:
        full_sel = self._full_selector()
        self._page.clicks.append(full_sel)
        sel = self._selector.lower()
        if "btn_apply" in sel or "btn-apply" in sel:
            if self._page._on_apply_error is not None:
                raise self._page._on_apply_error
            next_url, next_html = self._page._on_apply_click
            self._page.url = next_url
            self._page._html = next_html
        elif "submit" in sel or "button" in sel:
            next_url, next_html = self._page._on_submit_click
            self._page.url = next_url
            self._page._html = next_html

    async def set_input_files(self, path: str) -> None:
        self._page.uploaded_files.append(path)

    async def fill(self, value: str) -> None:
        self._page.filled_values.append((self._full_selector(), value))

    async def select_option(self, value: str) -> None:
        self._page.selected_options.append((self._full_selector(), value))


class _FakeContext:
    def __init__(self) -> None:
        self.saved_paths: list[str] = []

    async def storage_state(self, *, path: str) -> None:
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        Path(path).write_text('{"cookies": [{"name": "ct_auth", "value": "sanitized"}]}', encoding="utf-8")
        self.saved_paths.append(path)


class _FakePage:
    def __init__(
        self,
        *,
        routes: dict[str, tuple[str, str]],
        on_apply_click: tuple[str, str] = ("", ""),
        on_apply_error: Exception | None = None,
        on_submit_click: tuple[str, str] = ("", ""),
        after_login: tuple[str, str] | None = None,
    ) -> None:
        self._routes = routes
        self._on_apply_click = on_apply_click
        self._on_apply_error = on_apply_error
        self._on_submit_click = on_submit_click
        self._after_login = after_login
        self.url = ""
        self._html = ""
        self.clicks: list[str] = []
        self.uploaded_files: list[str] = []
        self.filled_values: list[tuple[str, str]] = []
        self.selected_options: list[tuple[str, str]] = []
        self.visited_urls: list[str] = []

    async def goto(self, url: str, wait_until: str = "domcontentloaded") -> None:
        self.visited_urls.append(url)
        if url in self._routes:
            self.url, self._html = self._routes[url]
            return
        for prefix, target in self._routes.items():
            if url.startswith(prefix):
                self.url, self._html = target
                return
        self.url = url
        self._html = "<html><body>Not found</body></html>"

    async def content(self) -> str:
        return self._html

    def locator(self, selector: str) -> _FakeLocator:
        return _FakeLocator(self, selector)

    async def wait_for_url(self, predicate, timeout: int = 300_000) -> None:
        if self._after_login is not None:
            self.url, self._html = self._after_login
        if not predicate(self.url):
            raise TimeoutError("Timed out waiting for post-login URL")


def _make_page_factory(page: _FakePage, context: _FakeContext | None = None):
    ctx = context or _FakeContext()

    @asynccontextmanager
    async def _factory(**_kwargs: Any):
        yield ctx, page

    return _factory


async def _seed_profile(db_session: AsyncSession, name: str) -> Profile:
    profile = await create_profile_row(
        db_session,
        name,
        is_active=True,
        preferences={
            "keywords": ["python"],
            "locations": ["Colombia"],
            "remote_only": False,
            "min_salary": None,
            "max_applications_per_run": 1,
            "job_types": [],
        },
    )
    db_session.add(
        CVCache(
            profile_id=profile.id,
            pdf_hash=f"hash-{name}",
            parsed_json={
                "parsed": True,
                "skills": ["Python", "FastAPI"],
                "languages": ["Spanish", "English"],
                "experience_years": 5,
                "education": ["BSc CS"],
                "summary": "Backend engineer",
            },
            parsed_at=datetime.now(UTC),
        )
    )
    await db_session.commit()
    return profile


# ---------------------------------------------------------------------------
# 1. URL building, stable URL collection, JSON-LD parsing & failure taxonomy
# ---------------------------------------------------------------------------


def test_computrabajo_url_builder_maps_legacy_country_codes_and_ignores_zero_salary() -> None:
    assert resolve_computrabajo_base_url("com.co") == "https://co.computrabajo.com"
    assert resolve_computrabajo_base_url("com.mx") == "https://mx.computrabajo.com"
    assert resolve_computrabajo_base_url("cl") == "https://cl.computrabajo.com"

    assert (
        build_search_url("https://co.computrabajo.com", ["Python"], ["Colombia"], False)
        == "https://co.computrabajo.com/trabajo-de-python"
    )
    assert (
        build_search_url("https://co.computrabajo.com", ["Python"], ["Bogotá"], True)
        == "https://co.computrabajo.com/trabajo-de-python-teletrabajo"
    )
    assert (
        build_search_url("https://co.computrabajo.com", ["Python"], ["Medellín"], False)
        == "https://co.computrabajo.com/trabajo-de-python-en-medellin"
    )

    # Zero salary from JSON-LD ("A convenir") MUST remain None so deterministic filters don't falsely reject
    zero_salary_html = _fixture("detail_ok.html").replace("6500000", "0")
    listing = parse_detail_html(zero_salary_html, "https://co.computrabajo.com/ofertas-de-trabajo/x-001")
    assert listing is not None
    assert listing.salary is None
    assert listing.extra["salary_min"] is None
    assert listing.extra["salary_max"] is None


async def test_m3_computrabajo_discovery_fixtures_separate_limits_and_distinguish_failures() -> None:
    """Fixture-backed discovery collects stable URLs, parses full jobs, and distinguishes empty vs selector_changed vs blocked."""
    results_ok = _fixture("results_ok.html")
    detail_ok = _fixture("detail_ok.html")

    requested_urls: list[str] = []

    def _handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        requested_urls.append(url)
        if url.endswith("/trabajo-de-python"):
            return httpx.Response(200, text=results_ok)
        if "/ofertas-de-trabajo/" in url:
            return httpx.Response(200, text=detail_ok)
        return httpx.Response(404)

    board = ComputrabajoBoard(
        country="com.co",
        transport=httpx.MockTransport(_handler),
        skip_delays=True,
    )
    # Discovery limit (max_results=2) is independent from submission cap
    res = await board.discover(
        keywords=["python"],
        locations=["Colombia"],
        remote_only=False,
        max_results=2,
    )
    assert res.status == "ok"
    assert res.total_fetched == 3
    assert res.matched_count == 2
    assert len(res.listings) == 2
    # List tracking fragment '#lc=...' was stripped before fetching details
    assert all("#lc=" not in item.url for item in res.listings)
    first = res.listings[0]
    assert first.title == "Desarrollador Python Backend"
    assert first.company == "Acme Tech Colombia"
    assert first.salary == "6,500,000 COP/month"
    assert first.extra["salary_min"] == 6500000
    assert first.extra["salary_currency"] == "COP"
    assert first.extra["salary_period"] == "month"
    assert first.job_type == "full-time"
    assert first.remote is True
    assert "FastAPI" in first.description

    # Verify explicit empty vs selector_changed vs blocked vs auth_required
    for fixture_name, expected_status in (
        ("results_empty.html", "empty"),
        ("results_selector_changed.html", "selector_changed"),
        ("blocked_captcha.html", "blocked"),
        ("session_expired.html", "auth_required"),
    ):
        html = _fixture(fixture_name)
        b = ComputrabajoBoard(
            country="com.co",
            transport=httpx.MockTransport(lambda _req, h=html: httpx.Response(200, text=h)),
            skip_delays=True,
        )
        r = await b.discover(keywords=["python"], locations=["Colombia"], remote_only=False, max_results=5)
        assert r.status == expected_status, f"{fixture_name} expected {expected_status}, got {r.status}"


# ---------------------------------------------------------------------------
# 2. Certified form outcomes: confirmed / unknown / manual / blocked / expired
# ---------------------------------------------------------------------------


async def test_m3_computrabajo_certified_apply_outcomes_shared_by_assisted_and_automatic(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    isolated_env: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate: supported form -> verified confirmation; unverified click -> unknown;
    unsupported questions & external ATS -> manual; CAPTCHA & expiry -> blocked.
    """
    profile = await _seed_profile(db_session, "m3-user")
    cv_dir = isolated_env["profiles_dir"] / profile.name
    cv_dir.mkdir(parents=True, exist_ok=True)
    cv_file = cv_dir / "cv.pdf"
    cv_file.write_bytes(b"%PDF-1.4 M3-TEST-CV")

    detail_url = "https://co.computrabajo.com/ofertas-de-trabajo/oferta-python-OFFER001"
    form_url = "https://co.computrabajo.com/ofertas-de-trabajo/aplicar/OFFER001"
    confirm_url = "https://co.computrabajo.com/ofertas-de-trabajo/postulacion-confirmada/OFFER001"

    # Case 1: Assisted flow on supported form with explicit confirmation -> confirmed
    ok_page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(form_url, _fixture("form_supported.html")),
        on_submit_click=(confirm_url, _fixture("confirmation_ok.html")),
    )
    ok_board = ComputrabajoBoard(
        profile_name="m3-user",
        page_factory=_make_page_factory(ok_page),
        skip_delays=True,
    )

    job_resp = await client.post(
        "/jobs",
        json={
            "profile_name": "m3-user",
            "url": detail_url,
            "title": "Desarrollador Python Backend",
            "company": "Acme Tech Colombia",
            "description": "Python FastAPI backend.",
            "source": "computrabajo",
        },
    )
    assert job_resp.status_code == 201
    job_id = job_resp.json()["id"]

    approve_resp = await client.post(
        f"/jobs/{job_id}/approve",
        params={"profile": "m3-user"},
        json={"answers": {"phone": "+573001112233"}},
    )
    assert approve_resp.status_code == 200

    monkeypatch.setattr("app.routers.jobs.resolve_board_for_source", lambda *_a, **_kw: ok_board)
    apply_resp = await client.post(
        f"/jobs/{job_id}/apply",
        params={"profile": "m3-user"},
        json={"attempt_id": approve_resp.json()["id"]},
    )
    assert apply_resp.status_code == 200
    body = apply_resp.json()
    assert body["outcome"] == "confirmed"
    assert body["attempt"]["state"] == "confirmed"
    assert body["attempt"]["evidence_json"]["confirmation_verified"] is True
    assert body["attempt"]["evidence_json"]["confirmation_signal"] is not None
    assert body["job"]["status"] == "applied"
    assert body["job"]["application_provenance"] == "assisted_confirmed"
    assert ok_page.uploaded_files == [str(cv_file)]

    # Case 2: Submit clicked, post-submit page has NO confirmation marker -> MUST be 'unknown'
    unverified_page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(form_url, _fixture("form_supported.html")),
        on_submit_click=(form_url, "<html><body><h1>Gracias por tu interés</h1></body></html>"),
    )
    unverified_board = ComputrabajoBoard(
        profile_name="m3-user",
        page_factory=_make_page_factory(unverified_page),
        skip_delays=True,
    )
    listing = JobListing(
        url=detail_url,
        title="Backend",
        company="Acme",
        location="Bogotá",
        description="Python",
        source="computrabajo",
    )
    unverified_res = await unverified_board.submit_application(listing, str(cv_file), {})
    assert unverified_res.outcome == "unknown"
    assert unverified_res.dispatched is True
    assert unverified_res.evidence["confirmation_verified"] is False

    # Case 3: Unsupported required screening questions -> manual (zero submit clicks!)
    questions_page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(form_url, _fixture("form_unsupported_questions.html").replace("OFFER002", "OFFER001")),
    )
    questions_board = ComputrabajoBoard(
        profile_name="m3-user",
        page_factory=_make_page_factory(questions_page),
        skip_delays=True,
    )
    q_res = await questions_board.submit_application(listing, str(cv_file), {})
    assert q_res.outcome == "manual"
    assert q_res.dispatched is False
    assert q_res.evidence["classification"] == "manual_unsupported_questions"
    assert len(q_res.evidence["missing_required_fields"]) == 2
    assert not any("submit" in c for c in questions_page.clicks)

    # Case 4: External ATS redirect -> manual
    ext_page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=("https://jobs.lever.co/acme/123", "<html><body>External Lever ATS</body></html>"),
    )
    ext_board = ComputrabajoBoard(
        profile_name="m3-user",
        page_factory=_make_page_factory(ext_page),
        skip_delays=True,
    )
    ext_res = await ext_board.submit_application(listing, str(cv_file), {})
    assert ext_res.outcome == "manual"
    assert ext_res.dispatched is False
    assert ext_res.evidence["external_host"] == "jobs.lever.co"

    # Case 5: CAPTCHA blocks apply & marks profile session 'challenge'
    captcha_page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(form_url, _fixture("blocked_captcha.html")),
    )
    captcha_board = ComputrabajoBoard(
        profile_name="m3-user",
        page_factory=_make_page_factory(captcha_page),
        skip_delays=True,
    )
    cap_res = await captcha_board.submit_application(listing, str(cv_file), {})
    assert cap_res.outcome == "blocked"
    assert cap_res.dispatched is False
    assert SessionManager("computrabajo", profile_name="m3-user").get_status()["auth_state"] == "challenge"

    # Case 6: Session expiry redirects to login -> blocked + auth_required + session marked 'expired'
    expired_page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(
            "https://co.computrabajo.com/candidato/login",
            _fixture("session_expired.html"),
        ),
    )
    expired_board = ComputrabajoBoard(
        profile_name="m3-user",
        page_factory=_make_page_factory(expired_page),
        skip_delays=True,
    )
    exp_res = await expired_board.submit_application(listing, str(cv_file), {})
    assert exp_res.outcome == "blocked"
    assert exp_res.dispatched is False
    assert exp_res.evidence["auth_required"] is True
    assert SessionManager("computrabajo", profile_name="m3-user").get_status()["auth_state"] == "expired"

    # Case 7: Automatic mode uses the exact same validated ComputrabajoBoard executor
    auto_profile = await _seed_profile(db_session, "m3-auto")
    auto_cv = isolated_env["profiles_dir"] / auto_profile.name / "cv.pdf"
    auto_cv.parent.mkdir(parents=True, exist_ok=True)
    auto_cv.write_bytes(b"%PDF-1.4 AUTO-CV")

    auto_detail_url = "https://co.computrabajo.com/ofertas-de-trabajo/oferta-de-trabajo-de-desarrollador-python-backend-en-bogota-OFFER001"
    auto_page = _FakePage(
        routes={auto_detail_url: (auto_detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(form_url, _fixture("form_supported.html")),
        on_submit_click=(confirm_url, _fixture("confirmation_ok.html")),
    )
    results_ok_html = _fixture("results_ok.html")
    detail_ok_html = _fixture("detail_ok.html")

    def _auto_http(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/trabajo-de-python"):
            return httpx.Response(200, text=results_ok_html)
        return httpx.Response(200, text=detail_ok_html)

    auto_board = ComputrabajoBoard(
        profile_name="m3-auto",
        country="com.co",
        transport=httpx.MockTransport(_auto_http),
        page_factory=_make_page_factory(auto_page),
        skip_delays=True,
    )
    fake_llm = FakeLLMProvider(
        {JobScore: JobScore(score=91, reasons=["Strong match"], concerns=[], recommendation="apply")}
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda *_a, **_kw: [auto_board])

    await agent_runner.start_agent(
        "m3-auto",
        mode="automatic",
        overrides=RunPolicyOverrides(max_applications=1, max_discovery_per_source=2),
    )

    auto_jobs = (await client.get("/jobs", params={"profile": "m3-auto"})).json()
    applied_jobs = [j for j in auto_jobs if j["status"] == "applied"]
    assert len(applied_jobs) == 1
    assert applied_jobs[0]["application_provenance"] == "automatic_confirmed"
    assert applied_jobs[0]["salary_currency"] == "COP"


# ---------------------------------------------------------------------------
# 3. Profile-isolated sessions, live auth check (not file age) & login handoff
# ---------------------------------------------------------------------------


async def test_m3_profile_isolated_sessions_live_auth_verification_and_novnc_login_handoff(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Sessions are isolated per (profile, board), verified independently of file age,
    and headed login exposes observable progress + noVNC viewer URL.
    """
    await _seed_profile(db_session, "alice")
    await _seed_profile(db_session, "bob")

    # Simulate Docker noVNC display environment
    monkeypatch.setenv("DISPLAY", ":99")

    # Unknown profile or board -> 404
    assert (await client.get("/agent/login/computrabajo", params={"profile": "ghost"})).status_code == 404
    assert (await client.get("/agent/login/unknownboard", params={"profile": "alice"})).status_code == 404

    # Headed login for alice verifies authenticated account DOM state and saves ONLY alice's session
    ctx_alice = _FakeContext()
    login_page = _FakePage(
        routes={
            "https://co.computrabajo.com/candidato/login": (
                "https://co.computrabajo.com/candidato/login",
                _fixture("session_expired.html"),
            ),
            "https://co.computrabajo.com/candidato/mi-cuenta": (
                "https://co.computrabajo.com/candidato/mi-cuenta",
                _fixture("form_supported.html"),  # contains candidate-menu authenticated marker
            ),
        },
        after_login=(
            "https://co.computrabajo.com/candidato/mi-cuenta",
            _fixture("form_supported.html"),
        ),
    )

    def _build_login_board(board: str, profile_name: str | None):
        return ComputrabajoBoard(
            profile_name=profile_name,
            country="com.co",
            page_factory=_make_page_factory(login_page, ctx_alice),
            skip_delays=True,
        )

    monkeypatch.setattr(login_manager, "_build_board_for_login", _build_login_board)

    login_resp = await client.post(
        "/agent/login/computrabajo",
        params={"profile": "alice", "wait": "true"},
    )
    assert login_resp.status_code == 200
    login_body = login_resp.json()
    assert login_body["connected"] is True
    assert login_body["auth_state"] == "authenticated"
    assert login_body["viewer_url"] == "http://localhost:6080/vnc.html"
    assert login_body["viewer_mode"] == "novnc"
    assert login_body["verified_at"] is not None

    # Bob MUST remain unconnected — zero cross-profile session leakage!
    bob_status = (
        await client.get("/agent/login/computrabajo", params={"profile": "bob"})
    ).json()
    assert bob_status["connected"] is False
    assert bob_status["auth_state"] == "unconnected"

    # Even though alice's session file is <1 second old, live verification hitting login page
    # MUST mark it 'expired' and connected=False (proving validity is NOT file age!)
    expired_verify_page = _FakePage(
        routes={
            "https://co.computrabajo.com/candidato/mi-cuenta": (
                "https://co.computrabajo.com/candidato/login",
                _fixture("session_expired.html"),
            )
        }
    )
    monkeypatch.setattr(
        login_manager,
        "_build_board_for_login",
        lambda board, prof: ComputrabajoBoard(
            profile_name=prof,
            country="com.co",
            page_factory=_make_page_factory(expired_verify_page),
            skip_delays=True,
        ),
    )

    verify_resp = await client.post(
        "/agent/login/computrabajo/verify",
        params={"profile": "alice"},
    )
    assert verify_resp.status_code == 200
    verify_body = verify_resp.json()
    assert verify_body["connected"] is False
    assert verify_body["auth_state"] == "expired"

    # Verify non-blocking headed login returns in_progress=True immediately with viewer_url
    release_login = asyncio.Event()

    class _SlowLoginPage(_FakePage):
        async def wait_for_url(self, predicate, timeout: int = 300_000) -> None:
            await release_login.wait()
            await super().wait_for_url(predicate, timeout=timeout)

    slow_page = _SlowLoginPage(
        routes={
            "https://co.computrabajo.com/candidato/login": (
                "https://co.computrabajo.com/candidato/login",
                _fixture("session_expired.html"),
            )
        },
        after_login=(
            "https://co.computrabajo.com/candidato/mi-cuenta",
            _fixture("form_supported.html"),
        ),
    )
    monkeypatch.setattr(
        login_manager,
        "_build_board_for_login",
        lambda board, prof: ComputrabajoBoard(
            profile_name=prof,
            country="com.co",
            page_factory=_make_page_factory(slow_page),
            skip_delays=True,
        ),
    )

    nonblocking_resp = await client.post(
        "/agent/login/computrabajo",
        params={"profile": "bob"},
    )
    assert nonblocking_resp.status_code == 200
    nb_body = nonblocking_resp.json()
    assert nb_body["in_progress"] is True
    assert nb_body["viewer_url"] == "http://localhost:6080/vnc.html"
    assert nb_body["auth_state"] in ("launching", "waiting_for_login")

    release_login.set()
    task = login_manager._login_tasks.get(("bob", "computrabajo"))
    if task is not None:
        await task

    bob_after = (await client.get("/agent/login/computrabajo", params={"profile": "bob"})).json()
    assert bob_after["connected"] is True
    assert bob_after["auth_state"] == "authenticated"

    # Logging out bob does not delete alice's session file metadata
    logout_resp = await client.delete("/agent/login/computrabajo", params={"profile": "bob"})
    assert logout_resp.status_code == 200
    assert logout_resp.json()["connected"] is False
    assert SessionManager("computrabajo", profile_name="alice").has_storage_state() is True


# ---------------------------------------------------------------------------
# 4. Regression tests for M3 review findings (5/5)
# ---------------------------------------------------------------------------


async def test_m3_hidden_confirmation_template_is_unknown_and_one_click_apply_is_confirmed(
    isolated_env: dict,
) -> None:
    """Invisible confirmation templates/scripts MUST NOT confirm; genuine one-click confirmation MUST confirm."""
    hidden_html = """<!DOCTYPE html>
    <html><body>
      <template>
        <section data-testid="apply-confirmation">
          <h1>¡Tu postulación ha sido enviada!</h1>
          <span class="tag postulated" applied-offer-tag>Postulado</span>
        </section>
      </template>
      <div hidden data-testid="apply-confirmation">Te has postulado</div>
      <div class="hide">Aplicación enviada</div>
      <div style="display: none">¡Tu postulación ha sido enviada!</div>
      <script>window.__CONF_MSG = "Postulación enviada";</script>
      <main><p>Procesando solicitud...</p></main>
    </body></html>
    """
    verified, sig = verify_submission_confirmation(
        hidden_html, "https://co.computrabajo.com/ofertas-de-trabajo/aplicar/OFFER001"
    )
    assert verified is False
    assert sig is None

    detail_url = "https://co.computrabajo.com/ofertas-de-trabajo/oferta-OFFER001"
    form_url = "https://co.computrabajo.com/ofertas-de-trabajo/aplicar/OFFER001"
    confirm_url = "https://co.computrabajo.com/ofertas-de-trabajo/postulacion-confirmada/OFFER001"
    listing = JobListing(
        url=detail_url,
        title="Backend",
        company="Acme",
        location="Bogotá",
        description="Python",
        source="computrabajo",
    )

    # 1a. Hidden template after submit click -> MUST be 'unknown', NEVER 'confirmed'
    hidden_page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(form_url, _fixture("form_supported.html")),
        on_submit_click=(form_url, hidden_html),
    )
    hidden_board = ComputrabajoBoard(
        profile_name="hidden-check",
        page_factory=_make_page_factory(hidden_page),
        skip_delays=True,
    )
    hidden_res = await hidden_board.submit_application(listing, "", {})
    assert hidden_res.outcome == "unknown"
    assert hidden_res.dispatched is True
    assert hidden_res.evidence["confirmation_verified"] is False

    # 1b. One-click apply: confirmation appears right after clicking Aplicar -> MUST be 'confirmed' + dispatched=True
    one_click_page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(confirm_url, _fixture("confirmation_ok.html")),
    )
    one_click_board = ComputrabajoBoard(
        profile_name="oneclick-check",
        page_factory=_make_page_factory(one_click_page),
        skip_delays=True,
    )
    oc_res = await one_click_board.submit_application(listing, "", {})
    assert oc_res.outcome == "confirmed"
    assert oc_res.dispatched is True
    assert oc_res.evidence["confirmation_verified"] is True
    assert oc_res.evidence["one_click"] is True


async def test_m3_approved_required_answers_are_filled_before_submit_and_invalid_select_rejected(
    isolated_env: dict,
) -> None:
    """When approved answers satisfy required textarea & select fields, executor MUST fill BOTH before Enviar."""
    detail_url = "https://co.computrabajo.com/ofertas-de-trabajo/oferta-OFFER002"
    form_url = "https://co.computrabajo.com/ofertas-de-trabajo/aplicar/OFFER002"
    confirm_url = "https://co.computrabajo.com/ofertas-de-trabajo/postulacion-confirmada/OFFER002"
    listing = JobListing(
        url=detail_url,
        title="Kafka Engineer",
        company="Andina",
        location="Medellín",
        description="Python + Kafka",
        source="computrabajo",
    )

    page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(form_url, _fixture("form_unsupported_questions.html")),
        on_submit_click=(confirm_url, _fixture("confirmation_ok.html")),
    )
    board = ComputrabajoBoard(
        profile_name="answers-user",
        page_factory=_make_page_factory(page),
        skip_delays=True,
    )
    res = await board.submit_application(
        listing,
        "",
        {},
        answers={
            "question_kafka": "4 years running production Kafka clusters",
            "english_level": "C1",
        },
    )
    assert res.outcome == "confirmed"
    assert res.dispatched is True
    assert any(
        "question_kafka" in sel and val == "4 years running production Kafka clusters"
        for sel, val in page.filled_values
    )
    assert any(
        "english_level" in sel and val == "C1"
        for sel, val in page.selected_options
    )

    # Invalid select option MUST NOT be submitted blindly -> manual
    bad_page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(form_url, _fixture("form_unsupported_questions.html")),
        on_submit_click=(confirm_url, _fixture("confirmation_ok.html")),
    )
    bad_board = ComputrabajoBoard(
        profile_name="answers-user",
        page_factory=_make_page_factory(bad_page),
        skip_delays=True,
    )
    bad_res = await bad_board.submit_application(
        listing,
        "",
        {},
        answers={"question_kafka": "4 years", "english_level": "A1"},
    )
    assert bad_res.outcome == "manual"
    assert bad_res.dispatched is False
    assert not any("submit" in c for c in bad_page.clicks)


async def test_m3_session_paths_never_collide_and_live_verification_overrides_old_file_mtime(
    isolated_env: dict,
) -> None:
    """Distinct profiles ('alice smith' vs 'alice_smith', 'Alice' vs 'alice') NEVER share a session file;
    and a live-verified session stays authenticated even when the cookie file is >6h old.
    """
    sm_space = SessionManager("computrabajo", profile_name="alice smith")
    sm_under = SessionManager("computrabajo", profile_name="alice_smith")
    sm_upper = SessionManager("computrabajo", profile_name="Alice")
    sm_lower = SessionManager("computrabajo", profile_name="alice")

    paths = {
        sm_space.storage_state_path().lower(),
        sm_under.storage_state_path().lower(),
        sm_upper.storage_state_path().lower(),
        sm_lower.storage_state_path().lower(),
    }
    assert len(paths) == 4

    # Write a cookie file for 'alice smith' and backdate its mtime by 24 hours
    session_file = Path(sm_space.storage_state_path())
    session_file.parent.mkdir(parents=True, exist_ok=True)
    session_file.write_text('{"cookies": [{"name": "ct_auth", "value": "still-valid"}]}', encoding="utf-8")
    old_mtime = time.time() - (24 * 3600)
    os.utime(session_file, (old_mtime, old_mtime))

    # Before live verification, an old unverified file is expired/unconnected
    assert sm_space.get_status()["connected"] is False
    assert sm_under.has_storage_state() is False

    # Run live verify_session() returning authenticated DOM -> MUST be connected=True, auth_state='authenticated'
    auth_page = _FakePage(
        routes={
            "https://co.computrabajo.com/candidato/mi-cuenta": (
                "https://co.computrabajo.com/candidato/mi-cuenta",
                _fixture("form_supported.html"),
            )
        }
    )
    board = ComputrabajoBoard(
        profile_name="alice smith",
        page_factory=_make_page_factory(auth_page),
        skip_delays=True,
    )
    verified_state = await board.verify_session()
    assert verified_state == "authenticated"
    status_after = sm_space.get_status()
    assert status_after["connected"] is True
    assert status_after["auth_state"] == "authenticated"
    assert sm_space.exists_and_fresh() is True
    # Neighboring profile 'alice_smith' stays strictly unconnected
    assert sm_under.get_status()["connected"] is False


async def test_m3_detail_page_429_503_403_errors_report_truthful_health_not_selector_changed() -> None:
    """When all detail fetches return 429/403/503, discover() MUST report rate_limited/blocked/network_error."""
    results_ok = _fixture("results_ok.html")

    for status_code, headers, expected_health in (
        (429, {"Retry-After": "60"}, "rate_limited"),
        (403, {}, "blocked"),
        (503, {}, "network_error"),
    ):
        def _handler(
            request: httpx.Request,
            code: int = status_code,
            hdrs: dict[str, str] = headers,
        ) -> httpx.Response:
            if str(request.url).endswith("/trabajo-de-python"):
                return httpx.Response(200, text=results_ok)
            return httpx.Response(code, headers=hdrs, text="error")

        board = ComputrabajoBoard(
            country="com.co",
            transport=httpx.MockTransport(_handler),
            skip_delays=True,
        )
        res = await board.discover(
            keywords=["python"],
            locations=["Colombia"],
            remote_only=False,
            max_results=3,
        )
        assert res.status == expected_health
        if expected_health == "rate_limited":
            assert res.retry_after_seconds == 60

    # And when detail pages return 200 OK with broken/unparseable markup, THEN selector_changed is reported
    def _broken_detail(request: httpx.Request) -> httpx.Response:
        if str(request.url).endswith("/trabajo-de-python"):
            return httpx.Response(200, text=results_ok)
        return httpx.Response(200, text="<html><body><div>Redesigned empty detail</div></body></html>")

    broken_board = ComputrabajoBoard(
        country="com.co",
        transport=httpx.MockTransport(_broken_detail),
        skip_delays=True,
    )
    broken_res = await broken_board.discover(
        keywords=["python"],
        locations=["Colombia"],
        remote_only=False,
        max_results=2,
    )
    assert broken_res.status == "selector_changed"


def test_m3_docker_compose_and_start_sh_bind_novnc_and_local_ports_to_localhost() -> None:
    """noVNC and unauthenticated local ports MUST bind strictly to 127.0.0.1 in Docker Compose."""
    repo_root = Path(__file__).resolve().parents[2]
    compose_text = (repo_root / "docker-compose.yml").read_text(encoding="utf-8")
    assert '"127.0.0.1:6080:6080"' in compose_text
    assert '"127.0.0.1:${BACKEND_PORT:-8000}:8000"' in compose_text
    assert '"127.0.0.1:3000:3000"' in compose_text

    start_sh = (repo_root / "back" / "start.sh").read_text(encoding="utf-8")
    assert "-localhost -listen 127.0.0.1" in start_sh
    assert "VNC_PASSWORD" in start_sh


async def test_m3_lost_response_after_apply_click_is_unknown_and_blocks_retry(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the response is lost after clicking Aplicar (which may one-click submit), outcome MUST be unknown + dispatched=True."""
    await _seed_profile(db_session, "lost-click-user")
    detail_url = "https://co.computrabajo.com/ofertas-de-trabajo/oferta-python-OFFER777"
    page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_error=TimeoutError("Response lost after Aplicar click"),
    )
    board = ComputrabajoBoard(
        profile_name="lost-click-user",
        page_factory=_make_page_factory(page),
        skip_delays=True,
    )

    job_id = (
        await client.post(
            "/jobs",
            json={
                "profile_name": "lost-click-user",
                "url": detail_url,
                "title": "Python Engineer",
                "company": "Acme Tech Colombia",
                "description": "Python FastAPI.",
                "source": "computrabajo",
            },
        )
    ).json()["id"]
    attempt_id = (
        await client.post(f"/jobs/{job_id}/approve", params={"profile": "lost-click-user"})
    ).json()["id"]

    monkeypatch.setattr("app.routers.jobs.resolve_board_for_source", lambda *_a, **_kw: board)
    apply_resp = await client.post(
        f"/jobs/{job_id}/apply",
        params={"profile": "lost-click-user"},
        json={"attempt_id": attempt_id},
    )
    assert apply_resp.status_code == 200
    body = apply_resp.json()
    assert body["outcome"] == "unknown"
    assert body["attempt"]["state"] == "unknown"
    assert body["job"]["status"] != "applied"

    # Retrying without reconciling MUST be blocked (409) to prevent duplicate sends
    retry_approve = await client.post(
        f"/jobs/{job_id}/approve",
        params={"profile": "lost-click-user"},
    )
    assert retry_approve.status_code == 409
    assert "unknown" in retry_approve.json()["detail"].lower()


async def test_m3_wrong_vacancy_receipt_and_css_hidden_confirmation_are_rejected_as_unknown(
    isolated_env: dict,
) -> None:
    """Confirmation from a different vacancy OR hidden via CSS <style> rules MUST NEVER confirm."""
    detail_url = "https://co.computrabajo.com/ofertas-de-trabajo/oferta-python-OFFER001"
    form_url = "https://co.computrabajo.com/ofertas-de-trabajo/aplicar/OFFER001"
    wrong_confirm_url = "https://co.computrabajo.com/ofertas-de-trabajo/postulacion-confirmada/OFFER999"
    listing = JobListing(
        url=detail_url,
        title="Desarrollador Python Backend",
        company="Acme Tech Colombia",
        location="Bogotá",
        description="Python",
        source="computrabajo",
    )

    # 1. Receipt URL belongs to OFFER999 instead of OFFER001 -> MUST NOT confirm!
    wrong_page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(form_url, _fixture("form_supported.html")),
        on_submit_click=(wrong_confirm_url, _fixture("confirmation_ok.html")),
    )
    wrong_board = ComputrabajoBoard(
        profile_name="mismatch-user",
        page_factory=_make_page_factory(wrong_page),
        skip_delays=True,
    )
    wrong_res = await wrong_board.submit_application(listing, "", {})
    assert wrong_res.outcome == "unknown"
    assert wrong_res.dispatched is True
    assert wrong_res.evidence["confirmation_verified"] is False

    # 2. Receipt on generic URL naming a DIFFERENT company -> MUST NOT confirm!
    other_company_html = """<!DOCTYPE html>
    <html><body>
      <section data-testid="apply-confirmation">
        <h1>¡Tu postulación ha sido enviada!</h1>
        <p>Hemos enviado tu hoja de vida a OtraEmpresa Inexistente SAS.</p>
      </section>
    </body></html>
    """
    assert verify_submission_confirmation(
        other_company_html,
        "https://co.computrabajo.com/confirmacion",
        expected_url=detail_url,
        expected_title=listing.title,
        expected_company=listing.company,
    ) == (False, None)

    # 3. Confirmation hidden via a CSS <style> rule -> MUST NOT confirm!
    css_hidden_html = """<!DOCTYPE html>
    <html>
    <head>
      <style>
        .confirm-toast { display: none; }
        #confirmed-banner { visibility: hidden; }
      </style>
    </head>
    <body>
      <section class="confirm-toast" data-testid="apply-confirmation" data-offer-id="OFFER001">
        <h1>¡Tu postulación ha sido enviada!</h1>
        <p>Acme Tech Colombia</p>
      </section>
      <p id="confirmed-banner">Te has postulado a Desarrollador Python Backend</p>
      <main><p>Esperando respuesta del servidor...</p></main>
    </body>
    </html>
    """
    css_page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(form_url, _fixture("form_supported.html")),
        on_submit_click=(form_url, css_hidden_html),
    )
    css_board = ComputrabajoBoard(
        profile_name="css-hidden-user",
        page_factory=_make_page_factory(css_page),
        skip_delays=True,
    )
    css_res = await css_board.submit_application(listing, "", {})
    assert css_res.outcome == "unknown"
    assert css_res.dispatched is True
    assert css_res.evidence["confirmation_verified"] is False


async def test_m3_fields_and_submit_stay_scoped_to_application_form_ignoring_header_search(
    isolated_env: dict,
) -> None:
    """Header search <form> submit buttons and inputs MUST NEVER be clicked or treated as apply form."""
    detail_url = "https://co.computrabajo.com/ofertas-de-trabajo/oferta-python-OFFER001"
    form_url = "https://co.computrabajo.com/ofertas-de-trabajo/aplicar/OFFER001"
    confirm_url = "https://co.computrabajo.com/ofertas-de-trabajo/postulacion-confirmada/OFFER001"
    listing = JobListing(
        url=detail_url,
        title="Desarrollador Python Backend",
        company="Acme Tech Colombia",
        location="Bogotá",
        description="Python",
        source="computrabajo",
    )

    # Page with a header search form BEFORE the real application form
    page_with_header_search = """<!DOCTYPE html>
    <html lang="es-CO">
    <body>
      <header>
        <form id="header-search" action="/buscar" method="get">
          <input type="search" name="q" required />
          <button type="submit" id="btn-header-search">Buscar</button>
        </form>
      </header>
      <main>
        <form id="apply-form" action="/ofertas-de-trabajo/enviar/OFFER001" method="post">
          <label for="phone">Teléfono</label>
          <input id="phone" type="tel" name="phone" required />
          <button type="submit" name="submit_apply">Enviar</button>
        </form>
      </main>
    </body>
    </html>
    """
    page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(form_url, page_with_header_search),
        on_submit_click=(confirm_url, _fixture("confirmation_ok.html")),
    )
    board = ComputrabajoBoard(
        profile_name="scoped-form-user",
        page_factory=_make_page_factory(page),
        skip_delays=True,
    )
    res = await board.submit_application(
        listing,
        "",
        {},
        answers={"phone": "+573001112233"},
    )
    assert res.outcome == "confirmed"
    assert res.dispatched is True
    # Every filled field and the submit click MUST be scoped strictly under form#apply-form!
    assert any(sel.startswith("form#apply-form >>") and val == "+573001112233" for sel, val in page.filled_values)
    submit_clicks = [c for c in page.clicks if "submit_apply" in c or "submit" in c]
    assert len(submit_clicks) == 1
    assert submit_clicks[0].startswith("form#apply-form >>")
    assert not any("header-search" in c for c in page.clicks)

    # Page with ONLY a header search form and NO apply form after clicking Aplicar:
    # NEVER clicks Buscar, AND stays unknown + dispatched=True because Aplicar may have submitted!
    search_only_html = """<!DOCTYPE html>
    <html><body>
      <header>
        <form id="header-search" action="/buscar" method="get">
          <input type="search" name="q" />
          <button type="submit">Buscar</button>
        </form>
      </header>
      <main><p>Procesando solicitud...</p></main>
    </body></html>
    """
    search_only_page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=(form_url, search_only_html),
    )
    search_only_board = ComputrabajoBoard(
        profile_name="scoped-form-user",
        page_factory=_make_page_factory(search_only_page),
        skip_delays=True,
    )
    so_res = await search_only_board.submit_application(listing, "", {})
    assert so_res.outcome == "unknown"
    assert so_res.dispatched is True
    assert so_res.evidence["confirmation_verified"] is False
    assert not any("submit" in c or "buscar" in c for c in search_only_page.clicks)


async def test_m3_processing_screen_after_apply_click_stays_unknown_and_blocks_retry(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Processing screen without form or confirmation after clicking Aplicar MUST be unknown + dispatched=True."""
    await _seed_profile(db_session, "proc-screen-user")
    detail_url = "https://co.computrabajo.com/ofertas-de-trabajo/oferta-python-OFFER555"
    processing_html = "<!DOCTYPE html><html><body><main><h2>Procesando tu postulación…</h2></main></body></html>"

    page = _FakePage(
        routes={detail_url: (detail_url, _fixture("detail_ok.html"))},
        on_apply_click=("https://co.computrabajo.com/ofertas-de-trabajo/aplicar/OFFER555", processing_html),
    )
    board = ComputrabajoBoard(
        profile_name="proc-screen-user",
        page_factory=_make_page_factory(page),
        skip_delays=True,
    )

    job_id = (
        await client.post(
            "/jobs",
            json={
                "profile_name": "proc-screen-user",
                "url": detail_url,
                "title": "Python Dev",
                "company": "Acme Tech Colombia",
                "description": "FastAPI backend.",
                "source": "computrabajo",
            },
        )
    ).json()["id"]
    attempt_id = (
        await client.post(f"/jobs/{job_id}/approve", params={"profile": "proc-screen-user"})
    ).json()["id"]

    monkeypatch.setattr("app.routers.jobs.resolve_board_for_source", lambda *_a, **_kw: board)
    apply_resp = await client.post(
        f"/jobs/{job_id}/apply",
        params={"profile": "proc-screen-user"},
        json={"attempt_id": attempt_id},
    )
    assert apply_resp.status_code == 200
    body = apply_resp.json()
    assert body["outcome"] == "unknown"
    assert body["attempt"]["state"] == "unknown"
    assert body["job"]["status"] != "applied"

    # Retrying without reconciling MUST fail with 409
    retry_approve = await client.post(
        f"/jobs/{job_id}/approve",
        params={"profile": "proc-screen-user"},
    )
    assert retry_approve.status_code == 409


async def test_m3_redirect_to_other_vacancy_form_aborts_before_submit_and_company_only_receipt_rejected(
    isolated_env: dict,
) -> None:
    """Redirecting to vacancy B's form aborts BEFORE clicking Enviar; employer name alone NEVER confirms."""
    vacancy_a_url = "https://co.computrabajo.com/ofertas-de-trabajo/oferta-python-OFFER001"
    vacancy_b_form_url = "https://co.computrabajo.com/ofertas-de-trabajo/aplicar/OFFER002"
    vacancy_b_form_html = _fixture("form_supported.html").replace("OFFER001", "OFFER002")

    listing_a = JobListing(
        url=vacancy_a_url,
        title="Desarrollador Python Backend",
        company="Acme Tech Colombia",
        location="Bogotá",
        description="Python",
        source="computrabajo",
    )

    # 1. Aplicar on OFFER001 redirects to OFFER002's apply form -> MUST abort as manual with ZERO submit clicks!
    redirect_page = _FakePage(
        routes={vacancy_a_url: (vacancy_a_url, _fixture("detail_ok.html"))},
        on_apply_click=(vacancy_b_form_url, vacancy_b_form_html),
        on_submit_click=(
            "https://co.computrabajo.com/ofertas-de-trabajo/postulacion-confirmada/OFFER002",
            _fixture("confirmation_ok.html"),
        ),
    )
    redirect_board = ComputrabajoBoard(
        profile_name="redirect-guard-user",
        page_factory=_make_page_factory(redirect_page),
        skip_delays=True,
    )
    res = await redirect_board.submit_application(listing_a, "", {})
    assert res.outcome == "manual"
    assert res.dispatched is False
    assert res.evidence["classification"] == "manual_vacancy_mismatch"
    assert not any("submit" in c for c in redirect_page.clicks)

    # 2. Generic confirmation mentioning ONLY the same employer name (no vacancy ID, no vacancy title) -> REJECTED!
    company_only_receipt = """<!DOCTYPE html>
    <html><body>
      <section data-testid="apply-confirmation">
        <h1>¡Tu postulación ha sido enviada!</h1>
        <p>Hemos enviado tu hoja de vida a Acme Tech Colombia.</p>
      </section>
    </body></html>
    """
    assert verify_submission_confirmation(
        company_only_receipt,
        "https://co.computrabajo.com/confirmacion",
        expected_url=vacancy_a_url,
        expected_title=listing_a.title,
        expected_company=listing_a.company,
    ) == (False, None)

    # Full flow check: submitting OFFER001 and getting a generic employer-only receipt -> MUST be 'unknown'!
    generic_page = _FakePage(
        routes={vacancy_a_url: (vacancy_a_url, _fixture("detail_ok.html"))},
        on_apply_click=(
            "https://co.computrabajo.com/ofertas-de-trabajo/aplicar/OFFER001",
            _fixture("form_supported.html"),
        ),
        on_submit_click=("https://co.computrabajo.com/confirmacion", company_only_receipt),
    )
    generic_board = ComputrabajoBoard(
        profile_name="generic-receipt-user",
        page_factory=_make_page_factory(generic_page),
        skip_delays=True,
    )
    gen_res = await generic_board.submit_application(listing_a, "", {})
    assert gen_res.outcome == "unknown"
    assert gen_res.dispatched is True
    assert gen_res.evidence["confirmation_verified"] is False


@pytest.mark.parametrize("redirect_path", ["/candidato/oferta", "/ofertas-de-trabajo/oferta-python-OFFER002"])
async def test_m3_unverified_detail_redirect_never_clicks_apply(redirect_path: str) -> None:
    base = "https://co.computrabajo.com"
    target_url = f"{base}/ofertas-de-trabajo/oferta-python-OFFER001"
    page = _FakePage(routes={target_url: (f"{base}{redirect_path}", _fixture("detail_ok.html"))})
    board = ComputrabajoBoard(country="co", page_factory=_make_page_factory(page), skip_delays=True)
    job = JobListing(
        url=target_url,
        title="Backend developer",
        company="Fixture employer",
        location="Bogota",
        description="Sanitized listing",
        source="computrabajo",
    )

    result = await board.submit_application(job, "", {})

    assert result.outcome == "manual"
    assert not result.dispatched
    assert result.evidence["expected_offer_id"] == "offer001"
    assert page.clicks == []


async def test_m3_form_without_vacancy_id_aborts_before_submit_and_sidebar_recommendation_cannot_confirm(
    isolated_env: dict,
) -> None:
    """Forms lacking positive vacancy-ID binding MUST abort BEFORE submit;
    a generic confirmation with target title+company in a separate recommendation MUST NOT confirm.
    """
    vacancy_a_url = "https://co.computrabajo.com/ofertas-de-trabajo/oferta-python-OFFER001"
    listing_a = JobListing(
        url=vacancy_a_url,
        title="Desarrollador Python Backend",
        company="Acme Tech Colombia",
        location="Bogotá",
        description="Python",
        source="computrabajo",
    )

    # 1. Apply form on generic URL with generic action (NO vacancy ID linking it to OFFER001)
    unbound_form_html = """<!DOCTYPE html>
    <html lang="es-CO">
    <body>
      <main>
        <form id="apply-form" action="/ofertas-de-trabajo/enviar" method="post">
          <input id="phone" type="tel" name="phone" />
          <button type="submit" name="submit_apply">Enviar</button>
        </form>
      </main>
    </body>
    </html>
    """
    unbound_page = _FakePage(
        routes={vacancy_a_url: (vacancy_a_url, _fixture("detail_ok.html"))},
        on_apply_click=("https://co.computrabajo.com/aplicar", unbound_form_html),
        on_submit_click=(
            "https://co.computrabajo.com/ofertas-de-trabajo/postulacion-confirmada/OFFER001",
            _fixture("confirmation_ok.html"),
        ),
    )
    unbound_board = ComputrabajoBoard(
        profile_name="unbound-form-user",
        page_factory=_make_page_factory(unbound_page),
        skip_delays=True,
    )
    unbound_res = await unbound_board.submit_application(listing_a, "", {})
    assert unbound_res.outcome == "manual"
    assert unbound_res.dispatched is False
    assert unbound_res.evidence["classification"] == "manual_vacancy_mismatch"
    assert not any("submit" in c for c in unbound_page.clicks)

    # 2. Generic confirmation page whose ONLY mention of title/company/link is in a separate recommendation aside!
    sidebar_recommendation_receipt = """<!DOCTYPE html>
    <html lang="es-CO">
    <body>
      <main>
        <section data-testid="apply-confirmation">
          <h1>¡Tu postulación ha sido enviada!</h1>
          <p>Tu solicitud fue procesada correctamente.</p>
        </section>
      </main>
      <aside class="recommended-jobs">
        <h2>Otras vacantes recomendadas</h2>
        <article class="box_offer" data-id="OFFER001">
          <a href="/ofertas-de-trabajo/oferta-python-OFFER001">Desarrollador Python Backend</a>
          <p>Acme Tech Colombia</p>
        </article>
      </aside>
    </body>
    </html>
    """
    assert verify_submission_confirmation(
        sidebar_recommendation_receipt,
        "https://co.computrabajo.com/confirmacion",
        expected_url=vacancy_a_url,
        expected_title=listing_a.title,
        expected_company=listing_a.company,
    ) == (False, None)

    rec_page = _FakePage(
        routes={vacancy_a_url: (vacancy_a_url, _fixture("detail_ok.html"))},
        on_apply_click=(
            "https://co.computrabajo.com/ofertas-de-trabajo/aplicar/OFFER001",
            _fixture("form_supported.html"),
        ),
        on_submit_click=(
            "https://co.computrabajo.com/confirmacion",
            sidebar_recommendation_receipt,
        ),
    )
    rec_board = ComputrabajoBoard(
        profile_name="rec-receipt-user",
        page_factory=_make_page_factory(rec_page),
        skip_delays=True,
    )
    rec_res = await rec_board.submit_application(listing_a, "", {})
    assert rec_res.outcome == "unknown"
    assert rec_res.dispatched is True
    assert rec_res.evidence["confirmation_verified"] is False
