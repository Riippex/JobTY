import re
import unicodedata
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

SalaryPeriod = Literal["year", "month", "hour"]

_LANGUAGE_ALIASES: dict[str, str] = {
    "es": "es",
    "esp": "es",
    "spa": "es",
    "spanish": "es",
    "espanol": "es",
    "castellano": "es",
    "en": "en",
    "eng": "en",
    "english": "en",
    "ingles": "en",
    "pt": "pt",
    "por": "pt",
    "portuguese": "pt",
    "portugues": "pt",
    "fr": "fr",
    "fra": "fr",
    "fre": "fr",
    "french": "fr",
    "frances": "fr",
    "de": "de",
    "deu": "de",
    "ger": "de",
    "german": "de",
    "aleman": "de",
    "it": "it",
    "ita": "it",
    "italian": "it",
    "italiano": "it",
}

_LANGUAGE_SEPARATOR_RE = re.compile(r"[\(\)\[\],:/|]+|\s+-\s+")


def normalize_language_code(value: str) -> str:
    """Normalize a human language name or locale tag into a compact code (e.g. ``es``, ``en``)."""
    raw = (value or "").strip()
    if not raw:
        return ""
    ascii_text = unicodedata.normalize("NFKD", raw).encode("ascii", "ignore").decode("ascii").lower()
    primary_segment = _LANGUAGE_SEPARATOR_RE.split(ascii_text, maxsplit=1)[0].strip()
    if not primary_segment:
        return ""

    # Handle locale tags like es-CO, en_US, pt-BR
    locale_base = re.split(r"[-_]", primary_segment, maxsplit=1)[0].strip()
    if locale_base in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[locale_base]

    # Handle strings like "English C1" or "Español nativo"
    first_word = primary_segment.split()[0]
    if first_word in _LANGUAGE_ALIASES:
        return _LANGUAGE_ALIASES[first_word]

    cleaned = re.sub(r"[^a-z0-9-]+", "", primary_segment)
    return cleaned[:16]


def normalize_language_list(languages: list[str] | None) -> list[str]:
    """Normalize and deduplicate language codes while preserving order."""
    seen: set[str] = set()
    result: list[str] = []
    for item in languages or []:
        code = normalize_language_code(str(item))
        if code and code not in seen:
            seen.add(code)
            result.append(code)
    return result


class TargetRole(BaseModel):
    title: str = ""
    variants: dict[str, str] = Field(default_factory=dict)

    @model_validator(mode="after")
    def _normalize_role(self) -> "TargetRole":
        clean_variants: dict[str, str] = {}
        for raw_lang, raw_title in (self.variants or {}).items():
            lang = normalize_language_code(str(raw_lang))
            title_text = " ".join(str(raw_title or "").split()).strip()
            if lang and title_text:
                clean_variants[lang] = title_text

        clean_title = " ".join(str(self.title or "").split()).strip()
        if not clean_title and clean_variants:
            clean_title = next(iter(clean_variants.values()))
        if not clean_title:
            raise ValueError("TargetRole must include a non-empty title or at least one variant")

        self.title = clean_title
        self.variants = clean_variants
        return self


class JobPreferences(BaseModel):
    keywords: list[str] = Field(default_factory=list)
    target_roles: list[TargetRole] = Field(default_factory=list)
    search_languages: list[str] | None = None
    locations: list[str] = Field(default_factory=list)
    remote_only: bool = False
    min_salary: int | None = None
    salary_currency: str | None = None
    salary_period: SalaryPeriod | None = None
    max_applications_per_run: int = 10
    job_types: list[str] = Field(default_factory=list)

    @field_validator("search_languages", mode="before")
    @classmethod
    def _normalize_search_languages(cls, value: object) -> list[str] | None:
        if value is None:
            return None
        if not isinstance(value, list):
            return None
        return normalize_language_list([str(item) for item in value if item is not None])


class TargetRoleSuggestRequest(BaseModel):
    languages: list[str] | None = None


class TargetRoleSuggestionsResponse(BaseModel):
    suggested_roles: list[TargetRole] = Field(default_factory=list)
    suggested_languages: list[str] = Field(default_factory=list)
    cv_languages: list[str] = Field(default_factory=list)
    provider: str | None = None
    model: str | None = None


class ProfileCreate(BaseModel):
    name: str
    preferences: JobPreferences = Field(default_factory=JobPreferences)


class ProfileResponse(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    name: str
    is_active: bool
    preferences: JobPreferences
    created_at: datetime


class ProfileUpdate(BaseModel):
    preferences: JobPreferences | None = None


class CVInfo(BaseModel):
    profile_name: str
    filename: str
    size_bytes: int
    parsed: bool
    skills: list[str] = Field(default_factory=list)
