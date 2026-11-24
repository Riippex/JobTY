"""Effective run policy resolution and candidate input snapshot freezing.

Precedence resolved once at run start:
    environment defaults -> installation config_store -> profile preferences -> validated start overrides

Once frozen on an ``AgentRun`` row, edits to profile preferences, CVs, or
installation settings never silently mutate an active run.
"""

from __future__ import annotations

import copy
import hashlib
import json
import os
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field

from app.models.db import CVCache, Profile
from app.routers import profiles as profiles_router
from app.services import config_store

RunMode = Literal["assisted", "automatic"]
RunStatus = Literal[
    "idle",
    "running",
    "stopping",
    "stopped",
    "completed",
    "blocked",
    "failed",
    "interrupted",
    "error",
]


class EffectiveRunPolicy(BaseModel):
    mode: RunMode = "assisted"
    sources: list[str] = Field(default_factory=list)
    score_threshold: int = Field(default=70, ge=0, le=100)
    max_applications: int = Field(default=5, ge=0, le=100)
    max_evaluations: int = Field(default=25, ge=1, le=200)
    max_discovery_per_source: int = Field(default=20, ge=1, le=100)
    max_duration_seconds: int = Field(default=300, ge=5, le=3600)


class RunPolicyOverrides(BaseModel):
    sources: list[str] | None = None
    score_threshold: int | None = Field(default=None, ge=0, le=100)
    max_applications: int | None = Field(default=None, ge=0, le=100)
    max_evaluations: int | None = Field(default=None, ge=1, le=200)
    max_discovery_per_source: int | None = Field(default=None, ge=1, le=100)
    max_duration_seconds: int | None = Field(default=None, ge=5, le=3600)


def _canonical_hash(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _normalize_sources(raw: list[str]) -> list[str]:
    seen: set[str] = set()
    clean: list[str] = []
    for item in raw:
        norm = str(item).strip().lower()
        if norm and norm not in seen:
            seen.add(norm)
            clean.append(norm)
    return clean


def resolve_effective_policy(
    profile: Profile,
    *,
    mode: RunMode = "assisted",
    overrides: RunPolicyOverrides | None = None,
) -> EffectiveRunPolicy:
    """Resolve effective run policy once from env -> config -> profile -> overrides."""
    prefs = profile.preferences or {}

    # Sources: override -> config_store enabled_boards -> ENABLED_BOARDS env
    env_boards = [
        b.strip().lower()
        for b in os.getenv("ENABLED_BOARDS", "indeed,computrabajo").split(",")
        if b.strip()
    ]
    cfg_boards = config_store.get("enabled_boards")
    resolved_sources = (
        _normalize_sources(cfg_boards)
        if isinstance(cfg_boards, list) and cfg_boards
        else env_boards
    )
    if overrides is not None and overrides.sources is not None:
        resolved_sources = _normalize_sources(overrides.sources)

    # Max applications: env -> config -> profile preference -> override
    max_apps = int(os.getenv("MAX_APPLICATIONS_PER_RUN", "5"))
    cfg_max = config_store.get("max_applications_per_run")
    if cfg_max is not None:
        max_apps = int(cfg_max)
    if prefs.get("max_applications_per_run") is not None:
        max_apps = int(prefs["max_applications_per_run"])
    if overrides is not None and overrides.max_applications is not None:
        max_apps = overrides.max_applications
    max_apps = max(0, min(100, max_apps))

    # Threshold
    threshold = int(os.getenv("APPLY_SCORE_THRESHOLD", "70"))
    if overrides is not None and overrides.score_threshold is not None:
        threshold = overrides.score_threshold
    threshold = max(0, min(100, threshold))

    # Evaluation budget & discovery cap & duration cap
    max_evals = int(os.getenv("MAX_EVALUATIONS_PER_RUN", "25"))
    if overrides is not None and overrides.max_evaluations is not None:
        max_evals = overrides.max_evaluations
    max_evals = max(1, min(200, max_evals))

    max_discovery = int(os.getenv("MAX_DISCOVERY_PER_SOURCE", "20"))
    if overrides is not None and overrides.max_discovery_per_source is not None:
        max_discovery = overrides.max_discovery_per_source
    max_discovery = max(1, min(100, max_discovery))

    max_duration = int(os.getenv("MAX_RUN_DURATION_SECONDS", "300"))
    if overrides is not None and overrides.max_duration_seconds is not None:
        max_duration = overrides.max_duration_seconds
    max_duration = max(5, min(3600, max_duration))

    return EffectiveRunPolicy(
        mode=mode,
        sources=resolved_sources,
        score_threshold=threshold,
        max_applications=max_apps,
        max_evaluations=max_evals,
        max_discovery_per_source=max_discovery,
        max_duration_seconds=max_duration,
    )


def capture_candidate_snapshot(
    profile: Profile,
    cv_cache: CVCache | None,
) -> dict[str, Any]:
    """Freeze candidate preferences and parsed CV at run start."""
    prefs = copy.deepcopy(profile.preferences or {})
    parsed_cv = copy.deepcopy((cv_cache.parsed_json or {}) if cv_cache else {})
    cv_hash = cv_cache.pdf_hash if cv_cache is not None else None
    return {
        "profile_name": profile.name,
        "cv_hash": cv_hash,
        "cv_parsed": bool(parsed_cv.get("parsed")),
        "parsed_cv_hash": _canonical_hash(parsed_cv),
        "preferences_hash": _canonical_hash(prefs),
        "preferences": prefs,
        "parsed_cv": parsed_cv,
    }


def freeze_cv_pdf_snapshot(profile_name: str, run_id: int) -> tuple[str | None, str | None]:
    """Copy the profile's current CV PDF to a run-scoped immutable snapshot file.

    Returns ``(snapshot_path_str, sha256_hex)`` when a CV PDF exists at run
    reservation time, or ``(None, None)`` otherwise. Replacing ``cv.pdf``
    mid-run cannot alter the bytes sent by an already-active run.
    """
    live_cv = profiles_router._cv_path(profile_name)
    if not live_cv.is_file():
        return None, None
    raw_bytes = live_cv.read_bytes()
    pdf_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    snapshot_dir = live_cv.parent / ".run_snapshots"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    snapshot_path = snapshot_dir / f"run_{run_id}_cv.pdf"
    snapshot_path.write_bytes(raw_bytes)
    return str(snapshot_path), pdf_sha256


def cleanup_cv_pdf_snapshot(snapshot: dict[str, Any]) -> None:
    """Remove a run-scoped temporary CV snapshot file after the run ends."""
    raw_path = snapshot.get("cv_snapshot_path")
    if not raw_path:
        return
    snap_path = Path(str(raw_path))
    try:
        snap_path.unlink(missing_ok=True)
        parent = snap_path.parent
        if parent.name == ".run_snapshots" and parent.exists() and not any(parent.iterdir()):
            parent.rmdir()
    except OSError:
        pass
