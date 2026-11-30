"""Installation configuration store with explicit env -> saved Settings precedence.

Precedence:
    environment defaults -> saved Settings in ``data/config.json``
    (profile preferences and run overrides layer on top in ``run_policy.py``).

Read-only lookups never snapshot environment variables/secrets into
``data/config.json``; only values explicitly saved via Settings are written to
disk so environment defaults stay live until overridden by the user.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

CONFIG_PATH = Path("data/config.json")


def _default_config() -> dict[str, Any]:
    return {
        # LLM
        "llm_provider": os.getenv("LLM_PROVIDER", "openai"),
        "openai_api_key": os.getenv("OPENAI_API_KEY", ""),
        "openai_model": os.getenv("OPENAI_MODEL", "gpt-4.1"),
        "groq_api_key": os.getenv("GROQ_API_KEY", ""),
        "groq_model": os.getenv("GROQ_MODEL", "llama-3.3-70b-versatile"),
        "anthropic_api_key": os.getenv("ANTHROPIC_API_KEY", ""),
        "anthropic_model": os.getenv("ANTHROPIC_MODEL", "claude-sonnet-4-6"),
        "gemini_api_key": os.getenv("GEMINI_API_KEY", ""),
        "gemini_model": os.getenv("GEMINI_MODEL", "gemini-2.5-flash"),
        "ollama_base_url": os.getenv("OLLAMA_BASE_URL", "http://localhost:11434"),
        "ollama_model": os.getenv("OLLAMA_MODEL", "llama3"),
        # Bot
        "playwright_headless": os.getenv("PLAYWRIGHT_HEADLESS", "true").lower() == "true",
        "playwright_slow_mo": int(os.getenv("PLAYWRIGHT_SLOW_MO", "0")),
        "playwright_timeout": int(os.getenv("PLAYWRIGHT_TIMEOUT", "30000")),
        "max_applications_per_run": int(os.getenv("MAX_APPLICATIONS_PER_RUN", "5")),
        "enabled_boards": [
            b.strip()
            for b in os.getenv("ENABLED_BOARDS", "indeed,computrabajo").split(",")
            if b.strip()
        ],
        # Discovery API / feed sources (no browser scraping required)
        "discovery_sources": [
            s.strip()
            for s in os.getenv("DISCOVERY_SOURCES", "remotive").split(",")
            if s.strip()
        ],
        "greenhouse_boards": [
            b.strip()
            for b in os.getenv("GREENHOUSE_BOARDS", "").split(",")
            if b.strip()
        ],
        # Job board settings
        "computrabajo_country": os.getenv("COMPUTRABAJO_COUNTRY", "com.co"),
    }


def _read_saved_overrides() -> dict[str, Any]:
    if not CONFIG_PATH.exists():
        return {}
    try:
        stored = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
        return stored if isinstance(stored, dict) else {}
    except Exception:
        return {}


def load_config() -> dict[str, Any]:
    """Return effective installation settings (env defaults overlaid with saved overrides)."""
    return {**_default_config(), **_read_saved_overrides()}


def save_config(updates: dict[str, Any]) -> dict[str, Any]:
    """Persist explicit user Settings overrides to disk and return merged config."""
    CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    stored = _read_saved_overrides()
    stored.update(updates)
    CONFIG_PATH.write_text(json.dumps(stored, indent=2), encoding="utf-8")
    return {**_default_config(), **stored}


def get(key: str) -> Any:
    return load_config().get(key)
