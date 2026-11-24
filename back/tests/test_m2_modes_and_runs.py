"""M2 Gate tests: assisted/automatic modes, durable runs, atomic lock, stop & restart."""

import ast
import asyncio
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.migrations import reconcile_interrupted_state
from app.models.db import AgentRun, ApplicationAttempt, CVCache, Job, Profile
from app.plugins.base_board import BaseJobBoard, JobListing, SubmissionResult
from app.services import agent_runner, application_service, job_scorer
from app.services.job_scorer import JobScore
from app.services.run_policy import RunPolicyOverrides
from tests.conftest import FakeJobBoard, FakeLLMProvider, create_profile_row


class _TypedOutcomeBoard(BaseJobBoard):
    """Fake board returning explicit typed SubmissionResult outcomes per URL."""

    def __init__(
        self,
        listings: list[JobListing],
        outcomes: dict[str, SubmissionResult],
        *,
        on_submit=None,
    ) -> None:
        self._listings = listings
        self._outcomes = outcomes
        self._on_submit = on_submit
        self.submitted_urls: list[str] = []

    @property
    def source_id(self) -> str:
        return "typedfake"

    async def search(
        self,
        keywords: list[str],
        locations: list[str],
        remote_only: bool,
    ) -> list[JobListing]:
        return list(self._listings)

    async def apply(self, job: JobListing, cv_path: str, profile_data: dict) -> bool:
        raise AssertionError("submit_application should be called directly")

    async def submit_application(
        self,
        job: JobListing,
        cv_path: str,
        profile_data: dict,
        *,
        answers: dict | None = None,
    ) -> SubmissionResult:
        if self._on_submit is not None:
            await self._on_submit(job)
        self.submitted_urls.append(job.url)
        return self._outcomes[job.url]

    async def is_available(self) -> bool:
        return True


async def _seed_ready_profile(
    db_session: AsyncSession,
    name: str = "alice",
    *,
    preferences: dict | None = None,
) -> Profile:
    profile = await create_profile_row(
        db_session,
        name,
        is_active=True,
        preferences=preferences
        or {
            "keywords": ["python"],
            "locations": ["Remote"],
            "remote_only": True,
            "min_salary": None,
            "max_applications_per_run": 5,
            "job_types": [],
        },
    )
    db_session.add(
        CVCache(
            profile_id=profile.id,
            pdf_hash=f"pdf-hash-{name}",
            parsed_json={
                "parsed": True,
                "skills": ["Python", "FastAPI"],
                "languages": ["English"],
                "experience_years": 5,
                "education": ["BSc CS"],
                "summary": "Backend engineer",
            },
            parsed_at=datetime.now(UTC),
        )
    )
    await db_session.commit()
    return profile


async def test_m2_assisted_mode_default_zero_sends_before_approval_stale_rejection_and_idempotent_apply(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate: omitted mode defaults to assisted, zero sends before approval, stale rejected, execute once."""
    await _seed_ready_profile(db_session, "alice")
    await _seed_ready_profile(db_session, "bob")

    listing = JobListing(
        url="https://typed.local/jobs/1",
        title="Backend Engineer",
        company="SafeCo",
        location="Remote",
        description="Python + FastAPI backend.",
        source="typedfake",
        remote=True,
    )
    board = _TypedOutcomeBoard(
        [listing],
        {
            listing.url: SubmissionResult(
                outcome="confirmed",
                dispatched=True,
                message="Confirmation #CONF-100",
                evidence={"confirmation_id": "CONF-100"},
            )
        },
    )
    fake_llm = FakeLLMProvider(
        {JobScore: JobScore(score=90, reasons=["Strong fit"], concerns=[], recommendation="apply")}
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda *_args: [board])

    # Omitted mode in POST /agent/start MUST default to assisted
    start_resp = await client.post("/agent/start", json={"profile_name": "alice"})
    assert start_resp.status_code == 202
    assert start_resp.json()["mode"] == "assisted"
    if agent_runner._active_task is not None:
        await agent_runner._active_task

    # ZERO sends occurred during assisted run!
    assert board.submitted_urls == []

    jobs = (await client.get("/jobs", params={"profile": "alice"})).json()
    assert len(jobs) == 1
    job_id = jobs[0]["id"]
    assert jobs[0]["status"] == "shortlisted"

    attempts = (await client.get(f"/jobs/{job_id}/attempts", params={"profile": "alice"})).json()
    assert len(attempts) == 1
    assert attempts[0]["state"] == "awaiting_approval"

    # Applying BEFORE approval MUST fail with 409 and send ZERO
    unapproved_apply = await client.post(f"/jobs/{job_id}/apply", params={"profile": "alice"})
    assert unapproved_apply.status_code == 409
    assert board.submitted_urls == []

    # Cross-profile approve/apply MUST fail with 404
    assert (
        await client.post(f"/jobs/{job_id}/approve", params={"profile": "bob"})
    ).status_code == 404
    assert (
        await client.post(f"/jobs/{job_id}/apply", params={"profile": "bob"})
    ).status_code == 404

    # Approve exact inputs, then mutate parsed CV -> stale approval MUST be rejected (409) with ZERO sends
    approved1 = await client.post(
        f"/jobs/{job_id}/approve",
        params={"profile": "alice"},
        json={"answers": {"salary_expectation": "6000 USD"}},
    )
    assert approved1.status_code == 200
    assert approved1.json()["state"] == "ready"
    stale_attempt_id = approved1.json()["id"]

    await client.put(
        "/cv/alice/parsed",
        json={
            "skills": ["Python", "FastAPI", "Rust"],
            "languages": ["English"],
            "experience_years": 6,
            "education": ["BSc CS"],
            "summary": "Updated summary invalidates old approval",
        },
    )
    stale_apply = await client.post(
        f"/jobs/{job_id}/apply",
        params={"profile": "alice"},
        json={"attempt_id": stale_attempt_id},
    )
    assert stale_apply.status_code == 409
    assert "stale" in stale_apply.json()["detail"].lower()
    assert board.submitted_urls == []

    # Re-approve with updated CV, execute once -> confirmed, second call is idempotent (still 1 send!)
    approved2 = await client.post(
        f"/jobs/{job_id}/approve",
        params={"profile": "alice"},
        json={"answers": {"salary_expectation": "6500 USD"}},
    )
    assert approved2.status_code == 200
    ready_attempt_id = approved2.json()["id"]

    apply_resp = await client.post(
        f"/jobs/{job_id}/apply",
        params={"profile": "alice"},
        json={"attempt_id": ready_attempt_id},
    )
    assert apply_resp.status_code == 200
    assert apply_resp.json()["outcome"] == "confirmed"
    assert apply_resp.json()["executed"] is True
    assert apply_resp.json()["job"]["status"] == "applied"
    assert apply_resp.json()["job"]["application_provenance"] == "assisted_confirmed"
    assert board.submitted_urls == [listing.url]

    # Idempotent retry of the same confirmed attempt does NOT resend
    retry_resp = await client.post(
        f"/jobs/{job_id}/apply",
        params={"profile": "alice"},
        json={"attempt_id": ready_attempt_id},
    )
    assert retry_resp.status_code == 200
    assert retry_resp.json()["executed"] is False
    assert board.submitted_urls == [listing.url]


async def test_m2_automatic_mode_respects_submission_cap_eval_budget_and_typed_outcomes(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate: automatic submits eligible jobs up to cap without per-item approval and exposes typed outcomes."""
    await _seed_ready_profile(db_session, "auto-user")

    listings = [
        JobListing(
            url=f"https://typed.local/auto/{i}",
            title=f"Python Role {i}",
            company=f"Co {i}",
            location="Remote",
            description=f"FastAPI backend role #{i}.",
            source="typedfake",
            remote=True,
        )
        for i in range(1, 6)
    ]
    board = _TypedOutcomeBoard(
        listings,
        {
            "https://typed.local/auto/1": SubmissionResult(outcome="confirmed", dispatched=True),
            "https://typed.local/auto/2": SubmissionResult(outcome="manual", dispatched=False, message="External ATS"),
            "https://typed.local/auto/3": SubmissionResult(outcome="confirmed", dispatched=True),
            "https://typed.local/auto/4": SubmissionResult(outcome="confirmed", dispatched=True),
            "https://typed.local/auto/5": SubmissionResult(outcome="confirmed", dispatched=True),
        },
    )
    fake_llm = FakeLLMProvider(
        {JobScore: JobScore(score=88, reasons=["Good match"], concerns=[], recommendation="apply")}
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda *_args: [board])

    await agent_runner.start_agent(
        "auto-user",
        mode="automatic",
        overrides=RunPolicyOverrides(max_applications=2, max_evaluations=4),
    )

    # Job 1 confirmed (1/2), Job 2 manual (1/2), Job 3 confirmed (2/2 -> cap reached, Jobs 4 & 5 never sent!)
    assert board.submitted_urls == [
        "https://typed.local/auto/1",
        "https://typed.local/auto/2",
        "https://typed.local/auto/3",
    ]

    runs = (await client.get("/agent/runs", params={"profile": "auto-user"})).json()
    assert len(runs) == 1
    assert runs[0]["mode"] == "automatic"
    assert runs[0]["jobs_applied"] == 2
    assert runs[0]["jobs_manual_required"] == 1
    assert runs[0]["jobs_evaluated"] == 3

    jobs = {j["url"]: j for j in (await client.get("/jobs", params={"profile": "auto-user"})).json()}
    assert jobs["https://typed.local/auto/1"]["status"] == "applied"
    assert jobs["https://typed.local/auto/1"]["application_provenance"] == "automatic_confirmed"
    assert jobs["https://typed.local/auto/2"]["status"] == "manual_required"
    assert jobs["https://typed.local/auto/3"]["status"] == "applied"


async def test_m2_concurrent_starts_cannot_duplicate_sends_and_stop_reconciles_inflight(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate: concurrent starts reject duplicates; stop prevents new sends while finishing in-flight send."""
    await _seed_ready_profile(db_session, "race-user")

    entered_first_send = asyncio.Event()
    release_first_send = asyncio.Event()

    listings = [
        JobListing(
            url="https://typed.local/race/1",
            title="Race Role 1",
            company="RaceCo",
            location="Remote",
            description="Role 1 description.",
            source="typedfake",
            remote=True,
        ),
        JobListing(
            url="https://typed.local/race/2",
            title="Race Role 2",
            company="RaceCo",
            location="Remote",
            description="Role 2 description.",
            source="typedfake",
            remote=True,
        ),
    ]

    async def _on_submit(job: JobListing) -> None:
        if job.url == "https://typed.local/race/1":
            entered_first_send.set()
            await release_first_send.wait()

    board = _TypedOutcomeBoard(
        listings,
        {
            "https://typed.local/race/1": SubmissionResult(outcome="confirmed", dispatched=True),
            "https://typed.local/race/2": SubmissionResult(outcome="confirmed", dispatched=True),
        },
        on_submit=_on_submit,
    )
    fake_llm = FakeLLMProvider(
        {JobScore: JobScore(score=85, reasons=["Fit"], concerns=[], recommendation="apply")}
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda *_args: [board])

    # Fire two concurrent POST /agent/start calls -> exactly one 202 and one 409!
    r1, r2 = await asyncio.gather(
        client.post("/agent/start", json={"profile_name": "race-user", "mode": "automatic"}),
        client.post("/agent/start", json={"profile_name": "race-user", "mode": "automatic"}),
    )
    assert sorted([r1.status_code, r2.status_code]) == [202, 409]

    # Wait until job 1 is mid-send, request stop, verify start during stopping is rejected (409)
    await asyncio.wait_for(entered_first_send.wait(), timeout=5.0)
    stop_resp = await client.post("/agent/stop")
    assert stop_resp.status_code == 200

    start_while_stopping = await client.post(
        "/agent/start",
        json={"profile_name": "race-user", "mode": "automatic"},
    )
    assert start_while_stopping.status_code == 409

    # Release the in-flight send -> job 1 finishes & persists confirmed, job 2 is NEVER sent!
    release_first_send.set()
    if agent_runner._active_task is not None:
        await agent_runner._active_task

    assert board.submitted_urls == ["https://typed.local/race/1"]
    status_body = (await client.get("/agent/status")).json()
    assert status_body["status"] == "stopped"
    assert status_body["jobs_applied"] == 1


async def test_m2_unknown_survives_restart_interrupted_runs_marked_and_reconciliation_unblocks(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    isolated_env: dict,
) -> None:
    """Gate: on restart running runs become interrupted, submitting attempts become unknown & survive restart."""
    alice = await _seed_ready_profile(db_session, "restart-user")
    job = (
        await client.post(
            "/jobs",
            json={
                "profile_name": "restart-user",
                "url": "https://example.com/jobs/crash-mid-send",
                "title": "Crash Test Role",
                "company": "CrashCo",
                "description": "Python engineer.",
            },
        )
    ).json()

    # Simulate an in-flight run and an in-flight 'submitting' attempt right before process crash
    run_row = AgentRun(
        profile_id=alice.id,
        profile_name="restart-user",
        mode="automatic",
        status="running",
        policy_json={"mode": "automatic"},
        candidate_snapshot_json={},
    )
    db_session.add(run_row)
    await db_session.commit()
    await db_session.refresh(run_row)

    inflight_attempt = ApplicationAttempt(
        job_id=job["id"],
        profile_id=alice.id,
        run_id=run_row.id,
        mode="automatic",
        state="submitting",
        submitted_at=datetime.now(UTC),
    )
    db_session.add(inflight_attempt)
    await db_session.commit()
    await db_session.refresh(inflight_attempt)

    # Simulate server restart reconciliation
    reconciled = await reconcile_interrupted_state(isolated_env["engine"])
    assert reconciled == {"runs_interrupted": 1, "attempts_marked_unknown": 1}

    # Verify durable interrupted run and unknown attempt survived restart
    runs = (await client.get("/agent/runs", params={"profile": "restart-user"})).json()
    assert runs[0]["status"] == "interrupted"

    attempts = (await client.get(f"/jobs/{job['id']}/attempts", params={"profile": "restart-user"})).json()
    assert attempts[0]["state"] == "unknown"
    assert attempts[0]["outcome"] == "unknown"

    # Retrying/approving MUST be blocked (409) while unknown attempt is unresolved
    blocked_approve = await client.post(
        f"/jobs/{job['id']}/approve",
        params={"profile": "restart-user"},
    )
    assert blocked_approve.status_code == 409
    assert "unknown" in blocked_approve.json()["detail"].lower()

    # Reconciling via POST /jobs/{id}/mark-applied records distinct manual provenance and resolves unknown
    manual_resp = await client.post(
        f"/jobs/{job['id']}/mark-applied",
        params={"profile": "restart-user"},
        json={"note": "Verified confirmation email in inbox"},
    )
    assert manual_resp.status_code == 200
    assert manual_resp.json()["job"]["status"] == "applied"
    assert manual_resp.json()["job"]["application_provenance"] == "manual_user_reported"
    assert manual_resp.json()["attempt"]["state"] == "confirmed"


async def test_m2_active_run_inputs_stay_frozen_when_profile_changes_mid_run(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Gate: active-run inputs do not silently change if profile preferences/CV change mid-run."""
    await _seed_ready_profile(
        db_session,
        "freeze-user",
        preferences={
            "keywords": ["python"],
            "locations": ["Remote"],
            "remote_only": False,  # Allows on-site job at start!
            "min_salary": None,
            "max_applications_per_run": 5,
            "job_types": [],
        },
    )

    entered_search = asyncio.Event()
    release_search = asyncio.Event()

    class _PausingBoard(FakeJobBoard):
        async def search(self, keywords, locations, remote_only):
            entered_search.set()
            await release_search.wait()
            return await super().search(keywords, locations, remote_only)

    onsite_listing = JobListing(
        url="https://fakejob.local/onsite-1",
        title="On-site Python Engineer",
        company="FreezeCo",
        location="Bogotá",
        description="Build Python APIs on-site.",
        source="fakejob",
        remote=False,
    )
    board = _PausingBoard([onsite_listing], apply_result=True)
    fake_llm = FakeLLMProvider(
        {JobScore: JobScore(score=88, reasons=["Good fit"], concerns=[], recommendation="apply")}
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda *_args: [board])

    start_resp = await client.post(
        "/agent/start",
        json={"profile_name": "freeze-user", "mode": "automatic"},
    )
    assert start_resp.status_code == 202
    await asyncio.wait_for(entered_search.wait(), timeout=5.0)

    # Mutate profile mid-run to remote_only=True — MUST NOT alter the already-running run!
    patch_resp = await client.patch(
        "/profiles/freeze-user",
        json={
            "preferences": {
                "keywords": ["python"],
                "locations": ["Remote"],
                "remote_only": True,
                "min_salary": None,
                "max_applications_per_run": 1,
                "job_types": [],
            }
        },
    )
    assert patch_resp.status_code == 200

    release_search.set()
    if agent_runner._active_task is not None:
        await agent_runner._active_task

    # Because frozen remote_only=False governed the active run, the on-site job was NOT rejected!
    assert board.applied_urls == ["https://fakejob.local/onsite-1"]
    run_row = (await db_session.execute(select(AgentRun).order_by(AgentRun.id.desc()))).scalars().first()
    assert run_row is not None
    assert run_row.candidate_snapshot_json["preferences"]["remote_only"] is False


async def test_m2_stop_before_claim_and_deadline_after_evaluation_prevent_new_sends(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Stop returning 200 or deadline expiring during evaluation MUST prevent unclaimed sends."""
    # Part A: Stop arrives AFTER create_automatic_attempt created a ready attempt, BEFORE claim
    await _seed_ready_profile(db_session, "stop-race-user")

    listing_stop = JobListing(
        url="https://typed.local/stop-before-claim/1",
        title="Stop Race Role",
        company="StopCo",
        location="Remote",
        description="Python role.",
        source="typedfake",
        remote=True,
    )
    board_stop = _TypedOutcomeBoard(
        [listing_stop],
        {listing_stop.url: SubmissionResult(outcome="confirmed", dispatched=True)},
    )
    fake_llm = FakeLLMProvider(
        {JobScore: JobScore(score=90, reasons=["Fit"], concerns=[], recommendation="apply")}
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda *_args: [board_stop])

    attempt_created = asyncio.Event()
    allow_claim_proceed = asyncio.Event()
    real_create_auto = agent_runner.create_automatic_attempt

    async def _pausing_create_auto(*args, **kwargs):
        attempt = await real_create_auto(*args, **kwargs)
        attempt_created.set()
        await allow_claim_proceed.wait()
        return attempt

    monkeypatch.setattr(agent_runner, "create_automatic_attempt", _pausing_create_auto)

    start_resp = await client.post(
        "/agent/start",
        json={"profile_name": "stop-race-user", "mode": "automatic"},
    )
    assert start_resp.status_code == 202
    await asyncio.wait_for(attempt_created.wait(), timeout=5.0)

    stop_resp = await client.post("/agent/stop")
    assert stop_resp.status_code == 200

    allow_claim_proceed.set()
    if agent_runner._active_task is not None:
        await agent_runner._active_task

    assert board_stop.submitted_urls == []
    jobs = (await client.get("/jobs", params={"profile": "stop-race-user"})).json()
    attempts = (
        await client.get(f"/jobs/{jobs[0]['id']}/attempts", params={"profile": "stop-race-user"})
    ).json()
    assert attempts[0]["state"] == "cancelled"

    # Part B: Deadline expires WHILE evaluate_job is running -> ZERO sends
    monkeypatch.setattr(agent_runner, "create_automatic_attempt", real_create_auto)
    await _seed_ready_profile(db_session, "deadline-user")
    listing_deadline = JobListing(
        url="https://typed.local/deadline/1",
        title="Deadline Role",
        company="ClockCo",
        location="Remote",
        description="Python role.",
        source="typedfake",
        remote=True,
    )
    board_deadline = _TypedOutcomeBoard(
        [listing_deadline],
        {listing_deadline.url: SubmissionResult(outcome="confirmed", dispatched=True)},
    )
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda *_args: [board_deadline])

    clock = {"now": 1000.0}
    monkeypatch.setattr(agent_runner.time, "monotonic", lambda: clock["now"])

    real_eval = agent_runner.evaluate_job

    async def _slow_eval(*args, **kwargs):
        res = await real_eval(*args, **kwargs)
        # Advance clock past the 5s max_duration_seconds cap during evaluation
        clock["now"] += 10.0
        return res

    monkeypatch.setattr(agent_runner, "evaluate_job", _slow_eval)

    await agent_runner.start_agent(
        "deadline-user",
        mode="automatic",
        overrides=RunPolicyOverrides(max_duration_seconds=5),
    )
    assert board_deadline.submitted_urls == []


async def test_m2_automatic_cap_counts_unknown_dispatched_outcomes(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With max_applications=1, an 'unknown' dispatched submission MUST consume the cap."""
    await _seed_ready_profile(db_session, "cap-unknown-user")

    listings = [
        JobListing(
            url="https://typed.local/cap/1",
            title="Cap Role 1",
            company="CapCo",
            location="Remote",
            description="Python role 1.",
            source="typedfake",
            remote=True,
        ),
        JobListing(
            url="https://typed.local/cap/2",
            title="Cap Role 2",
            company="CapCo",
            location="Remote",
            description="Python role 2.",
            source="typedfake",
            remote=True,
        ),
    ]
    board = _TypedOutcomeBoard(
        listings,
        {
            "https://typed.local/cap/1": SubmissionResult(
                outcome="unknown",
                dispatched=True,
                message="Network timeout after click",
            ),
            "https://typed.local/cap/2": SubmissionResult(
                outcome="confirmed",
                dispatched=True,
            ),
        },
    )
    fake_llm = FakeLLMProvider(
        {JobScore: JobScore(score=92, reasons=["Fit"], concerns=[], recommendation="apply")}
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda *_args: [board])

    await agent_runner.start_agent(
        "cap-unknown-user",
        mode="automatic",
        overrides=RunPolicyOverrides(max_applications=1),
    )

    assert board.submitted_urls == ["https://typed.local/cap/1"]
    runs = (await client.get("/agent/runs", params={"profile": "cap-unknown-user"})).json()
    assert runs[0]["jobs_applied"] == 0


async def test_m2_active_run_freezes_cv_pdf_bytes_when_cv_is_replaced_mid_run(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    isolated_env: dict,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Replacing cv.pdf mid-run MUST NOT alter the PDF bytes delivered to the board."""
    profile = await _seed_ready_profile(db_session, "pdf-freeze-user")
    original_pdf = b"%PDF-1.4\nORIGINAL-CV-VERSION-1\n%%EOF"
    replaced_pdf = b"%PDF-1.4\nREPLACED-CV-VERSION-2\n%%EOF"

    cv_dir = isolated_env["profiles_dir"] / profile.name
    cv_dir.mkdir(parents=True, exist_ok=True)
    live_cv_file = cv_dir / "cv.pdf"
    live_cv_file.write_bytes(original_pdf)

    entered_search = asyncio.Event()
    release_search = asyncio.Event()
    received_pdf_bytes: list[bytes] = []
    received_cv_paths: list[str] = []

    class _RecordingBoard(BaseJobBoard):
        @property
        def source_id(self) -> str:
            return "recfake"

        async def search(self, keywords, locations, remote_only):
            entered_search.set()
            await release_search.wait()
            return [
                JobListing(
                    url="https://recfake.local/job/1",
                    title="Python Engineer",
                    company="PdfCo",
                    location="Remote",
                    description="Python API role.",
                    source="recfake",
                    remote=True,
                )
            ]

        async def apply(self, job, cv_path, profile_data) -> bool:
            raise AssertionError("submit_application should be called")

        async def submit_application(self, job, cv_path, profile_data, *, answers=None):
            received_cv_paths.append(cv_path)
            received_pdf_bytes.append(Path(cv_path).read_bytes())
            return SubmissionResult(
                outcome="confirmed",
                dispatched=True,
                evidence={"confirmation_verified": True},
            )

        async def is_available(self) -> bool:
            return True

    fake_llm = FakeLLMProvider(
        {JobScore: JobScore(score=88, reasons=["Fit"], concerns=[], recommendation="apply")}
    )
    monkeypatch.setattr(job_scorer, "get_llm_provider", lambda: fake_llm)
    monkeypatch.setattr(agent_runner, "_build_plugins", lambda *_args: [_RecordingBoard()])

    start_resp = await client.post(
        "/agent/start",
        json={"profile_name": "pdf-freeze-user", "mode": "automatic"},
    )
    assert start_resp.status_code == 202
    await asyncio.wait_for(entered_search.wait(), timeout=5.0)

    # Replace CV mid-run through the real upload endpoint
    upload_resp = await client.post(
        "/profiles/pdf-freeze-user/cv",
        files={"file": ("cv_v2.pdf", replaced_pdf, "application/pdf")},
    )
    assert upload_resp.status_code == 201
    assert live_cv_file.read_bytes() == replaced_pdf

    release_search.set()
    if agent_runner._active_task is not None:
        await agent_runner._active_task

    assert received_pdf_bytes == [original_pdf]
    assert len(received_cv_paths) == 1
    # Temporary run snapshot file is cleaned up after the run finishes
    assert not Path(received_cv_paths[0]).exists()


async def test_m2_assisted_endpoints_reject_automatic_attempts(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """POST /jobs/{id}/apply and /approve MUST reject automatic attempts (409) with zero sends."""
    profile = await _seed_ready_profile(db_session, "mode-guard-user")
    job_resp = await client.post(
        "/jobs",
        json={
            "profile_name": "mode-guard-user",
            "url": "https://typed.local/guard/1",
            "title": "Mode Guard Role",
            "company": "GuardCo",
            "description": "Python backend.",
            "source": "typedfake",
        },
    )
    assert job_resp.status_code == 201
    job_id = job_resp.json()["id"]

    # Insert an unapproved automatic attempt in 'ready' state
    auto_attempt = ApplicationAttempt(
        job_id=job_id,
        profile_id=profile.id,
        mode="automatic",
        state="ready",
        answers_json={},
    )
    db_session.add(auto_attempt)
    await db_session.commit()
    await db_session.refresh(auto_attempt)

    board = _TypedOutcomeBoard(
        [],
        {"https://typed.local/guard/1": SubmissionResult(outcome="confirmed", dispatched=True)},
    )
    monkeypatch.setattr("app.routers.jobs.resolve_board_for_source", lambda _s: board)

    apply_resp = await client.post(
        f"/jobs/{job_id}/apply",
        params={"profile": "mode-guard-user"},
        json={"attempt_id": auto_attempt.id},
    )
    assert apply_resp.status_code == 409
    assert "automatic" in apply_resp.json()["detail"].lower()
    assert board.submitted_urls == []

    approve_resp = await client.post(
        f"/jobs/{job_id}/approve",
        params={"profile": "mode-guard-user"},
        json={"attempt_id": auto_attempt.id},
    )
    assert approve_resp.status_code == 409
    assert "automatic" in approve_resp.json()["detail"].lower()

    # Defense-in-depth: execute_attempt(..., enforce_approval_freshness=True) also rejects automatic
    job_row = (await db_session.execute(select(Job).where(Job.id == job_id))).scalar_one()
    with pytest.raises(application_service.ApplicationConflictError, match="automatic"):
        await application_service.execute_attempt(
            db_session,
            job_row,
            profile,
            auto_attempt,
            board=board,
            cv_path="cv.pdf",
            profile_data={},
            enforce_approval_freshness=True,
        )
    assert board.submitted_urls == []


async def test_m2_legacy_click_true_without_confirmation_evidence_is_unknown_never_confirmed(
    client: httpx.AsyncClient,
    db_session: AsyncSession,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """BaseJobBoard.apply()->True (used by Indeed & Computrabajo) MUST map to unknown, NEVER confirmed."""
    await _seed_ready_profile(db_session, "truthful-board-user")
    listing = JobListing(
        url="https://co.indeed.com/viewjob?jk=unverified-1",
        title="Backend Dev",
        company="ClickOnlyCo",
        location="Remote",
        description="Python role.",
        source="indeed",
        remote=True,
    )

    class _ClickOnlyLegacyBoard(BaseJobBoard):
        @property
        def source_id(self) -> str:
            return "indeed"

        async def search(self, keywords, locations, remote_only):
            return [listing]

        async def apply(self, job, cv_path, profile_data) -> bool:
            return True

        async def is_available(self) -> bool:
            return True

    legacy_board = _ClickOnlyLegacyBoard()
    res = await legacy_board.submit_application(listing, "cv.pdf", {})
    assert res.outcome == "unknown"
    assert res.dispatched is True
    assert res.evidence.get("confirmation_verified") is False

    # Verify IndeedBoard and ComputrabajoBoard both rely on BaseJobBoard.submit_application
    # (neither overrides submit_application to claim unverified confirmation)
    plugins_dir = Path(__file__).resolve().parents[1] / "app" / "plugins"
    for filename, class_name in (
        ("indeed.py", "IndeedBoard"),
        ("computrabajo.py", "ComputrabajoBoard"),
    ):
        tree = ast.parse((plugins_dir / filename).read_text(encoding="utf-8"))
        board_cls = next(
            node for node in tree.body if isinstance(node, ast.ClassDef) and node.name == class_name
        )
        method_names = {
            node.name
            for node in board_cls.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
        }
        assert "submit_application" not in method_names

    # Verify through POST /jobs/{id}/apply: job is NOT marked 'applied', attempt persists 'unknown'
    job_resp = await client.post(
        "/jobs",
        json={
            "profile_name": "truthful-board-user",
            "url": listing.url,
            "title": listing.title,
            "company": listing.company,
            "description": listing.description,
            "source": "indeed",
        },
    )
    assert job_resp.status_code == 201
    job_id = job_resp.json()["id"]

    approve_resp = await client.post(
        f"/jobs/{job_id}/approve",
        params={"profile": "truthful-board-user"},
    )
    assert approve_resp.status_code == 200

    monkeypatch.setattr(
        "app.routers.jobs.resolve_board_for_source",
        lambda _s: legacy_board,
    )
    apply_resp = await client.post(
        f"/jobs/{job_id}/apply",
        params={"profile": "truthful-board-user"},
        json={"attempt_id": approve_resp.json()["id"]},
    )
    assert apply_resp.status_code == 200
    body = apply_resp.json()
    assert body["outcome"] == "unknown"
    assert body["attempt"]["state"] == "unknown"
    assert body["job"]["status"] != "applied"
    assert body["job"]["application_provenance"] is None
