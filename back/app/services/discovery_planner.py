"""Bounded query-variant planning and geographic eligibility classification.

Prevents concatenating all keywords into a single overly restrictive query or
dropping secondary locations, and classifies Colombia/LATAM/Worldwide/unknown
eligibility without assuming that ``remote=True`` implies global eligibility.
"""

from __future__ import annotations

import html
import re
import unicodedata
from dataclasses import dataclass
from typing import Any

from app.models.profile import JobPreferences, normalize_language_list
from app.plugins.base_board import EligibilityStatus

_TAG_RE = re.compile(r"<[^>]+>")
_SPACE_RE = re.compile(r"[ \t\r\f\v]+")
_NEWLINE_RE = re.compile(r"\n{3,}")

_WORLDWIDE_TOKENS = ("worldwide", "anywhere", "global", "remote - anywhere")
_LATAM_TOKENS = (
    "colombia",
    "bogota",
    "bogotá",
    "medellin",
    "medellín",
    "cali",
    "latam",
    "latin america",
    "south america",
    "americas",
    "hispanic",
)
_RESTRICTED_OTHER_REGION_TOKENS = (
    "usa",
    "u.s.",
    "us only",
    "united states",
    "canada only",
    "uk only",
    "united kingdom",
    "europe only",
    "eu only",
    "emea",
    "apac",
    "australia",
    "germany",
    "france",
    "spain",
    "india",
)


@dataclass(frozen=True)
class QueryVariant:
    keyword: str
    location: str | None = None

    def label(self) -> str:
        if self.location:
            return f"{self.keyword} @ {self.location}"
        return self.keyword


def build_query_variants(
    keywords: list[str],
    locations: list[str],
    *,
    max_variants: int = 6,
    allow_empty_keyword: bool = True,
) -> list[QueryVariant]:
    """Expand role aliases and locations into a bounded, deduplicated list."""
    clean_keywords = _dedupe_preserving_order([k.strip() for k in keywords if k and k.strip()])
    clean_locations = _dedupe_preserving_order([loc.strip() for loc in locations if loc and loc.strip()])

    if not clean_keywords:
        if not allow_empty_keyword:
            return []
        if clean_locations:
            return [QueryVariant(keyword="", location=loc) for loc in clean_locations[:max_variants]]
        return [QueryVariant(keyword="", location=None)]

    variants: list[QueryVariant] = []
    if not clean_locations:
        for kw in clean_keywords[:max_variants]:
            variants.append(QueryVariant(keyword=kw, location=None))
        return variants

    # Interleave across locations so secondary locations are always represented
    for kw in clean_keywords:
        for loc in clean_locations:
            variants.append(QueryVariant(keyword=kw, location=loc))
            if len(variants) >= max_variants:
                return variants
    return variants


# ---------------------------------------------------------------------------
# Target role resolution & pre-LLM title relevance filtering
# ---------------------------------------------------------------------------

_ROLE_STOPWORDS: frozenset[str] = frozenset(
    {
        "de",
        "del",
        "la",
        "las",
        "el",
        "los",
        "en",
        "con",
        "para",
        "por",
        "y",
        "e",
        "o",
        "u",
        "a",
        "al",
        "un",
        "una",
        "of",
        "in",
        "for",
        "and",
        "or",
        "the",
        "with",
        "to",
        "at",
        "on",
        "sr",
        "jr",
        "ssr",
        "senior",
        "junior",
        "mid",
        "semi",
        "lead",
        "staff",
        "principal",
        "remoto",
        "remote",
        "hibrido",
        "hybrid",
        "presencial",
        "onsite",
        "bilingue",
        "bilingual",
        "ingles",
        "english",
        "espanol",
        "spanish",
        "tiempo",
        "completo",
        "full",
        "time",
        "part",
        "i",
        "ii",
        "iii",
    }
)

_GENERIC_ROLE_HEADS: frozenset[str] = frozenset(
    {
        "ingeniero",
        "engineer",
        "engineering",
        "ingenieria",
        "desarrollador",
        "developer",
        "dev",
        "programador",
        "programmer",
        "analista",
        "analyst",
        "especialista",
        "specialist",
        "consultor",
        "consultant",
        "arquitecto",
        "architect",
        "coordinador",
        "coordinator",
        "manager",
        "gerente",
        "lider",
        "leader",
        "tecnico",
        "technician",
        "auxiliar",
        "asistente",
        "assistant",
        "asesor",
        "advisor",
        "cientifico",
        "scientist",
        "disenador",
        "designer",
        "ejecutivo",
        "executive",
        "jefe",
        "director",
        "operador",
        "operator",
        "administrador",
        "administrator",
        "software",
        "sistemas",
        "systems",
    }
)

_GENDER_NORMALIZATION: dict[str, str] = {
    "ingeniera": "ingeniero",
    "desarrolladora": "desarrollador",
    "programadora": "programador",
    "arquitecta": "arquitecto",
    "tecnica": "tecnico",
    "cientifica": "cientifico",
    "disenadora": "disenador",
    "consultora": "consultor",
    "coordinadora": "coordinador",
    "administradora": "administrador",
    "ejecutiva": "ejecutivo",
    "asesora": "asesor",
    "operadora": "operador",
    "directora": "director",
    "jefa": "jefe",
}

_TOKEN_EQUIVALENCES: dict[str, tuple[str, ...]] = {
    "ia": ("ia", "ai", "inteligencia artificial", "artificial intelligence", "genai"),
    "ai": ("ai", "ia", "artificial intelligence", "inteligencia artificial", "genai"),
    "ml": ("ml", "machine learning", "aprendizaje automatico"),
    "qa": ("qa", "quality assurance", "calidad"),
    "bi": ("bi", "business intelligence", "inteligencia de negocios"),
    "sre": ("sre", "site reliability"),
    "backend": ("backend", "back end"),
    "frontend": ("frontend", "front end"),
    "fullstack": ("fullstack", "full stack"),
    "devops": ("devops", "dev ops"),
    "datos": ("datos", "data"),
    "data": ("data", "datos"),
}

_COMPOUND_PHRASE_COLLAPSES: tuple[tuple[str, str], ...] = (
    ("back end", "backend"),
    ("front end", "frontend"),
    ("full stack", "fullstack"),
    ("dev ops", "devops"),
)

_INCLUSIVE_SUFFIX_RE = re.compile(r"(?<=[a-z])(?:/[ao]s?|\([ao]s?\)|@)(?=\b|$)")
_SPECIAL_TECH_RE = re.compile(r"(?<![a-z0-9])(\.net|c\+\+|c#|f#)(?![a-z0-9])", re.I)
_PUNCT_SPLIT_RE = re.compile(r"[^a-z0-9+#.]+")


def _strip_accents_lower(text: str) -> str:
    return unicodedata.normalize("NFKD", text).encode("ascii", "ignore").decode("ascii").lower()


def _normalize_role_tokens(text: str) -> list[str]:
    """Normalize case, accents, gender suffixes, and punctuation into clean tokens."""
    if not text or not text.strip():
        return []
    cleaned = _strip_accents_lower(text)
    cleaned = _INCLUSIVE_SUFFIX_RE.sub("", cleaned)

    # Protect tech symbols like .net, c++, c# before splitting on punctuation
    placeholders: dict[str, str] = {}

    def _stash(match: re.Match[str]) -> str:
        tok = match.group(1).lower()
        key = f"techsym{len(placeholders)}"
        placeholders[key] = tok
        return f" {key} "

    cleaned = _SPECIAL_TECH_RE.sub(_stash, cleaned)
    cleaned = _PUNCT_SPLIT_RE.sub(" ", cleaned)
    cleaned = " ".join(cleaned.split())
    for phrase, collapsed in _COMPOUND_PHRASE_COLLAPSES:
        cleaned = re.sub(rf"\b{re.escape(phrase)}\b", collapsed, cleaned)

    tokens: list[str] = []
    for raw_tok in cleaned.split():
        tok = placeholders.get(raw_tok, raw_tok.strip("."))
        if not tok:
            continue
        tok = _GENDER_NORMALIZATION.get(tok, tok)
        tokens.append(tok)
    return tokens


def _dedupe_normalized_terms(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        cleaned = " ".join(str(item or "").split()).strip()
        if not cleaned:
            continue
        key = " ".join(_normalize_role_tokens(cleaned)) or _strip_accents_lower(cleaned)
        if key not in seen:
            seen.add(key)
            out.append(cleaned)
    return out


def _coerce_preferences(preferences: dict[str, Any] | JobPreferences | None) -> JobPreferences:
    if isinstance(preferences, JobPreferences):
        return preferences
    if not preferences:
        return JobPreferences()
    try:
        return JobPreferences.model_validate(preferences)
    except Exception:
        return JobPreferences(
            keywords=[str(k) for k in preferences.get("keywords", []) if k],
            locations=[str(loc) for loc in preferences.get("locations", []) if loc],
            remote_only=bool(preferences.get("remote_only", False)),
            search_languages=normalize_language_list(
                [str(lang) for lang in preferences.get("search_languages", []) if lang]
            ),
        )


def resolve_search_terms(
    preferences: dict[str, Any] | JobPreferences | None,
) -> tuple[list[str], bool]:
    """Resolve active search terms from saved target roles + languages, or legacy keywords.

    Returns ``(terms, has_target_roles)``.
    When ``target_roles`` are configured, queries are interleaved across roles
    per enabled search language so secondary roles are never starved by caps.
    Disabling a language excludes its variants from the returned list.
    When ``target_roles`` is empty, falls back to legacy ``keywords``.
    """
    prefs = _coerce_preferences(preferences)
    if not prefs.target_roles:
        return _dedupe_normalized_terms(list(prefs.keywords)), False

    active_langs = normalize_language_list(prefs.search_languages)
    ordered_terms: list[str] = []

    if active_langs:
        # Round-robin by language across all roles so every saved role is searched
        for lang in active_langs:
            for role in prefs.target_roles:
                if role.variants:
                    variant = role.variants.get(lang)
                    if variant:
                        ordered_terms.append(variant)
        # Include language-agnostic manual roles (no variants map) once
        for role in prefs.target_roles:
            if not role.variants and role.title:
                ordered_terms.append(role.title)
    else:
        # No language filter configured: interleave across roles using all approved variants
        max_variants_per_role = max((len(r.variants) for r in prefs.target_roles), default=0)
        for idx in range(max_variants_per_role):
            for role in prefs.target_roles:
                vals = list(role.variants.values())
                if idx < len(vals):
                    ordered_terms.append(vals[idx])
        for role in prefs.target_roles:
            if role.title:
                ordered_terms.append(role.title)

    return _dedupe_normalized_terms(ordered_terms), True


def collect_approved_role_terms(
    preferences: dict[str, Any] | JobPreferences | None,
) -> list[str]:
    """Collect all approved titles and language variants across saved target roles."""
    prefs = _coerce_preferences(preferences)
    terms: list[str] = []
    for role in prefs.target_roles:
        if role.title:
            terms.append(role.title)
        for variant in role.variants.values():
            if variant:
                terms.append(variant)
    return _dedupe_normalized_terms(terms)


def _phrase_in_tokens(phrase_tokens: list[str], title_tokens: list[str]) -> bool:
    if not phrase_tokens or len(phrase_tokens) > len(title_tokens):
        return False
    width = len(phrase_tokens)
    for start in range(len(title_tokens) - width + 1):
        if title_tokens[start : start + width] == phrase_tokens:
            return True
    return False


def _domain_token_matches(domain_tok: str, title_token_set: set[str], title_tokens: list[str]) -> bool:
    if domain_tok in title_token_set:
        return True
    for equiv in _TOKEN_EQUIVALENCES.get(domain_tok, ()):
        equiv_tokens = _normalize_role_tokens(equiv)
        if len(equiv_tokens) == 1:
            if equiv_tokens[0] in title_token_set:
                return True
        elif _phrase_in_tokens(equiv_tokens, title_tokens):
            return True
    return False


def matches_target_role_title(job_title: str, approved_terms: list[str]) -> bool:
    """Return True if *job_title* plausibly matches any approved target role variant.

    Normalizes case, accents, gender suffixes, and punctuation while requiring
    whole-token domain overlap so clearly off-target titles (e.g. ``Asesor de
    Call Center`` or ``Ingeniero Civil`` for an AI/Python profile) are discarded
    before calling the LLM.
    """
    clean_terms = [t for t in approved_terms if t and t.strip()]
    if not clean_terms:
        return True

    title_tokens = _normalize_role_tokens(job_title)
    if not title_tokens:
        return False
    title_token_set = set(title_tokens)

    for term in clean_terms:
        term_tokens = _normalize_role_tokens(term)
        if not term_tokens:
            continue

        # 1. Exact normalized phrase match on whole token boundaries
        if _phrase_in_tokens(term_tokens, title_tokens):
            return True

        meaningful = [t for t in term_tokens if t not in _ROLE_STOPWORDS]
        if not meaningful:
            meaningful = term_tokens

        domain_tokens = [t for t in meaningful if t not in _GENERIC_ROLE_HEADS]
        generic_tokens = [t for t in meaningful if t in _GENERIC_ROLE_HEADS]

        # 2. Roles with domain-specific tokens (e.g. AI, IA, Python, Backend, Data)
        if domain_tokens:
            matched_domain = sum(
                1
                for dt in domain_tokens
                if _domain_token_matches(dt, title_token_set, title_tokens)
            )
            if matched_domain == len(domain_tokens):
                return True
            if (
                len(domain_tokens) >= 2
                and matched_domain >= 1
                and (
                    not generic_tokens
                    or bool(title_token_set & _GENERIC_ROLE_HEADS)
                )
            ):
                return True
            continue

        # 3. Single-concept / generic-only role (e.g. "Desarrollador", "Arquitecto")
        if all(tok in title_token_set for tok in meaningful):
            return True

    return False


def strip_html_to_text(raw: str) -> str:
    """Convert HTML job descriptions to clean, readable plain text."""
    if not raw:
        return ""
    with_breaks = re.sub(r"</?(?:p|div|br|li|h[1-6]|tr)[^>]*>", "\n", raw, flags=re.IGNORECASE)
    no_tags = _TAG_RE.sub(" ", with_breaks)
    unescaped = html.unescape(no_tags)
    lines = [_SPACE_RE.sub(" ", line).strip() for line in unescaped.splitlines()]
    joined = "\n".join(line for line in lines if line)
    return _NEWLINE_RE.sub("\n\n", joined).strip()


def matches_keywords(text: str, keywords: list[str]) -> bool:
    """Return True if *keywords* is empty or any keyword alias matches *text*."""
    clean = [k.strip().lower() for k in keywords if k and k.strip()]
    if not clean:
        return True
    haystack = text.lower()
    for alias in clean:
        if alias in haystack:
            return True
        # Match multi-word alias if every meaningful token is present
        tokens = [t for t in re.split(r"[\s/,+-]+", alias) if len(t) >= 2]
        if len(tokens) > 1 and all(tok in haystack for tok in tokens):
            return True
    return False


def classify_location_eligibility(
    required_location: str | None,
    *,
    target_locations: list[str],
) -> tuple[EligibilityStatus, str | None]:
    """Classify candidate geographic eligibility honestly (eligible/ineligible/unknown).

    Remote alone does NOT imply Colombia/LATAM eligibility. Missing or generic
    location strings remain ``unknown`` for human review.
    """
    raw = (required_location or "").strip()
    if not raw or raw.lower() in {"remote", "anywhere?"}:
        return "unknown", "Geographic eligibility is unspecified — verify listing manually"

    lowered = raw.lower()

    if any(tok in lowered for tok in _WORLDWIDE_TOKENS):
        return "eligible", f"Worldwide remote ({raw}) — verify contractor/tax terms"

    clean_targets = [loc.strip().lower() for loc in target_locations if loc and loc.strip() and loc.strip().lower() != "remote"]
    wants_latam_or_colombia = not clean_targets or any(
        any(tok in target for tok in _LATAM_TOKENS) for target in clean_targets
    )

    # Direct match against any explicitly configured target location
    for target in clean_targets:
        if target in lowered:
            return "eligible", f"Matches configured location '{raw}'"

    if wants_latam_or_colombia and any(tok in lowered for tok in _LATAM_TOKENS):
        return "eligible", f"LATAM/Colombia eligible ({raw})"

    # If the listing specifies another region/country that excludes our targets
    if any(tok in lowered for tok in _RESTRICTED_OTHER_REGION_TOKENS):
        return "ineligible", f"Location restricted to '{raw}'"

    return "unknown", f"Geographic eligibility unclear ('{raw}') — verify listing manually"


def _dedupe_preserving_order(items: list[str]) -> list[str]:
    seen: set[str] = set()
    out: list[str] = []
    for item in items:
        key = item.lower()
        if key not in seen:
            seen.add(key)
            out.append(item)
    return out
